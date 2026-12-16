"""Table model for offline / live CAN trace frames (timeline + collapsed-by-ID).

Supports optional DBC signal expand: frame rows can insert decoded signal child
rows on demand (flattened tree in a QTableView).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt

from xcp_pcan.can.error_frame import decode_pcan_error_frame, error_frame_flags_suffix
from xcp_pcan.trace_log.dbc_decode import DbcDatabase, DecodedSignal
from xcp_pcan.trace_log.types import TraceFrame

# Timeline — Name sits after CAN-ID and is shown only when a DBC is loaded.
_COLUMNS_TIMELINE = (
    "#",
    "Time (s)",
    "CAN-ID",
    "Name",
    "Dir",
    "Type",
    "Length",
    "Data",
)

# Collapsed (by ID) — same Name placement.
_COLUMNS_COLLAPSED = (
    "#",
    "CAN-ID",
    "Name",
    "Dir",
    "Type",
    "Length",
    "Data",
    "Cycle (ms)",
    "Count",
)

# Column indices used by header click filters (depend on mode).
TIME_COLUMN_TIMELINE = 1
ID_COLUMN_TIMELINE = 2
NAME_COLUMN_TIMELINE = 3
DIR_COLUMN_TIMELINE = 4
TYPE_COLUMN_TIMELINE = 5
DATA_COLUMN_TIMELINE = 7
ID_COLUMN_COLLAPSED = 1
NAME_COLUMN_COLLAPSED = 2
DIR_COLUMN_COLLAPSED = 3
TYPE_COLUMN_COLLAPSED = 4
DATA_COLUMN_COLLAPSED = 6

# Back-compat aliases (timeline defaults; dialog uses model helpers).
ID_COLUMN = ID_COLUMN_TIMELINE
DIR_COLUMN = DIR_COLUMN_TIMELINE

_ExpandKey = Any  # int (timeline frame.index) | collapse key tuple


@dataclass(slots=True)
class _CollapsedEntry:
    frame: TraceFrame
    count: int
    cycle_ms: float | None
    first_index: int  # stable row order = first-seen order


@dataclass(slots=True)
class _DispRow:
    """One visible table row: a CAN frame or a decoded DBC signal under it."""

    frame: TraceFrame
    is_signal: bool = False
    signal: DecodedSignal | None = None
    expanded: bool = False
    count: int = 1
    cycle_ms: float | None = None
    expand_key: _ExpandKey | None = None


def _collapse_key(fr: TraceFrame) -> tuple[int, bool, bool]:
    """Group by CAN-ID (+ RX/TX and error) like PCAN receive rows."""
    return (fr.arbitration_id, fr.is_rx, fr.is_error)


def parse_text_filter(text: str) -> list[str] | None:
    """Parse search box: ``488&486`` keeps frames matching any term (OR)."""
    raw = text.strip()
    if not raw:
        return None
    terms = [t.strip().lower() for t in raw.lower().split("&") if t.strip()]
    return terms or None


class TraceViewerModel(QAbstractTableModel):
    def __init__(self, parent=None, *, live_maxlen: int = 50_000) -> None:
        super().__init__(parent)
        self._all: list[TraceFrame] = []
        self._rows: list[TraceFrame] = []  # timeline filtered frames
        self._collapsed: list[_CollapsedEntry] = []
        self._collapsed_map: dict[tuple[int, bool, bool], int] = {}
        self._disp: list[_DispRow] = []
        self._by_id = False
        self._dbc: DbcDatabase | None = None
        self._dbc_names: dict[int, str] = {}
        self._expanded_keys: set[_ExpandKey] = set()
        self._id_filter: set[int] | None = None
        self._id_mask: int | None = None
        self._text = ""
        self._text_terms: list[str] | None = None
        self._rx_only: bool | None = None  # True=RX, False=TX, None=all
        self._errors_only = False
        self._live_maxlen = max(1000, live_maxlen)
        self._time_delta = False  # timeline Time column: abs seconds vs Δt ms

    # --- Mode -----------------------------------------------------------------

    def is_collapsed(self) -> bool:
        return self._by_id

    def set_collapsed(self, collapsed: bool) -> None:
        collapsed = bool(collapsed)
        if collapsed == self._by_id:
            return
        self.beginResetModel()
        self._by_id = collapsed
        self._expanded_keys.clear()
        if collapsed:
            self._rebuild_collapsed(self._rows)
        self._rebuild_disp()
        self.endResetModel()
        self._emit_filter_headers()

    def id_column(self) -> int:
        return ID_COLUMN_COLLAPSED if self._by_id else ID_COLUMN_TIMELINE

    def dir_column(self) -> int:
        return DIR_COLUMN_COLLAPSED if self._by_id else DIR_COLUMN_TIMELINE

    def name_column(self) -> int:
        return NAME_COLUMN_COLLAPSED if self._by_id else NAME_COLUMN_TIMELINE

    def data_column(self) -> int:
        return DATA_COLUMN_COLLAPSED if self._by_id else DATA_COLUMN_TIMELINE

    def type_column(self) -> int:
        return TYPE_COLUMN_COLLAPSED if self._by_id else TYPE_COLUMN_TIMELINE

    def has_dbc_names(self) -> bool:
        return bool(self._dbc_names)

    def time_column(self) -> int | None:
        return None if self._by_id else TIME_COLUMN_TIMELINE

    def time_delta_mode(self) -> bool:
        return self._time_delta

    def set_time_delta_mode(self, enabled: bool) -> None:
        """Toggle timeline Time column between absolute (s) and Δt (ms)."""
        enabled = bool(enabled)
        if enabled == self._time_delta or self._by_id:
            return
        self._time_delta = enabled
        col = TIME_COLUMN_TIMELINE
        self.headerDataChanged.emit(Qt.Orientation.Horizontal, col, col)
        n = len(self._disp)
        if n > 0:
            self.dataChanged.emit(self.index(0, col), self.index(n - 1, col))

    def toggle_time_delta_mode(self) -> bool:
        self.set_time_delta_mode(not self._time_delta)
        return self._time_delta

    def delta_ms_at(self, row: int) -> float | None:
        """Interval to previous *frame* timeline row; None for first / signal / collapsed."""
        if self._by_id or not (0 <= row < len(self._disp)):
            return None
        if self._disp[row].is_signal:
            return None
        prev = row - 1
        while prev >= 0 and self._disp[prev].is_signal:
            prev -= 1
        if prev < 0:
            return None
        return (self._disp[row].frame.timestamp - self._disp[prev].frame.timestamp) * 1000.0

    def _columns(self) -> tuple[str, ...]:
        return _COLUMNS_COLLAPSED if self._by_id else _COLUMNS_TIMELINE

    def _emit_filter_headers(self) -> None:
        id_c = self.id_column()
        dir_c = self.dir_column()
        self.headerDataChanged.emit(Qt.Orientation.Horizontal, id_c, id_c)
        self.headerDataChanged.emit(Qt.Orientation.Horizontal, dir_c, dir_c)
        tc = self.time_column()
        if tc is not None:
            self.headerDataChanged.emit(Qt.Orientation.Horizontal, tc, tc)

    # --- Display / expand -----------------------------------------------------

    def _expand_key_for_frame(self, fr: TraceFrame) -> _ExpandKey:
        if self._by_id:
            return _collapse_key(fr)
        return int(fr.index)

    def _rebuild_disp(self) -> None:
        """Rebuild visible rows from frame sources; re-apply expanded keys."""
        out: list[_DispRow] = []
        if self._by_id:
            for entry in self._collapsed:
                key = _collapse_key(entry.frame)
                expanded = key in self._expanded_keys and self._can_decode(entry.frame)
                out.append(
                    _DispRow(
                        frame=entry.frame,
                        expanded=expanded,
                        count=entry.count,
                        cycle_ms=entry.cycle_ms,
                        expand_key=key,
                    )
                )
                if expanded:
                    for sig in self._signals_for(entry.frame):
                        out.append(
                            _DispRow(
                                frame=entry.frame,
                                is_signal=True,
                                signal=sig,
                                expand_key=key,
                            )
                        )
        else:
            for fr in self._rows:
                key = int(fr.index)
                expanded = key in self._expanded_keys and self._can_decode(fr)
                out.append(
                    _DispRow(frame=fr, expanded=expanded, expand_key=key)
                )
                if expanded:
                    for sig in self._signals_for(fr):
                        out.append(
                            _DispRow(
                                frame=fr,
                                is_signal=True,
                                signal=sig,
                                expand_key=key,
                            )
                        )
        self._disp = out

    def _can_decode(self, fr: TraceFrame) -> bool:
        if self._dbc is None or fr.is_error:
            return False
        return self._dbc.has_message(fr.arbitration_id)

    def _signals_for(self, fr: TraceFrame) -> tuple[DecodedSignal, ...]:
        if self._dbc is None:
            return ()
        decoded = self._dbc.decode(fr)
        if decoded is None or decoded.error:
            return ()
        return decoded.signals

    def can_expand(self, row: int) -> bool:
        if not (0 <= row < len(self._disp)):
            return False
        disp = self._disp[row]
        return (not disp.is_signal) and self._can_decode(disp.frame)

    def is_expanded(self, row: int) -> bool:
        if not (0 <= row < len(self._disp)):
            return False
        return (not self._disp[row].is_signal) and self._disp[row].expanded

    def is_signal_row(self, row: int) -> bool:
        if not (0 <= row < len(self._disp)):
            return False
        return self._disp[row].is_signal

    def signal_key_at(self, row: int) -> tuple[int, str] | None:
        """``(can_id, signal_name)`` for an expanded DBC signal row."""
        if not self.is_signal_row(row):
            return None
        disp = self._disp[row]
        sig = disp.signal
        if sig is None:
            return None
        return (int(disp.frame.arbitration_id) & 0x1FFFFFFF, sig.name)

    def toggle_expand(self, row: int) -> bool:
        """Expand/collapse signal children under a frame row. Returns new expanded state."""
        if not self.can_expand(row):
            return False
        disp = self._disp[row]
        key = disp.expand_key
        if key is None:
            return False
        if disp.expanded:
            self._collapse_at(row, key)
            return False
        self._expand_at(row, key, disp.frame)
        return True

    def _expand_at(self, row: int, key: _ExpandKey, fr: TraceFrame) -> None:
        signals = self._signals_for(fr)
        self._expanded_keys.add(key)
        self._disp[row].expanded = True
        if not signals:
            self.dataChanged.emit(
                self.index(row, self.name_column()),
                self.index(row, self.name_column()),
            )
            return
        first = row + 1
        last = row + len(signals)
        self.beginInsertRows(QModelIndex(), first, last)
        children = [
            _DispRow(frame=fr, is_signal=True, signal=sig, expand_key=key)
            for sig in signals
        ]
        self._disp[first:first] = children
        self.endInsertRows()
        self.dataChanged.emit(
            self.index(row, self.name_column()),
            self.index(row, self.name_column()),
        )

    def _collapse_at(self, row: int, key: _ExpandKey) -> None:
        self._expanded_keys.discard(key)
        self._disp[row].expanded = False
        start = row + 1
        end = start
        while end < len(self._disp) and self._disp[end].is_signal:
            end += 1
        if end > start:
            self.beginRemoveRows(QModelIndex(), start, end - 1)
            del self._disp[start:end]
            self.endRemoveRows()
        self.dataChanged.emit(
            self.index(row, self.name_column()),
            self.index(row, self.name_column()),
        )

    def _refresh_expanded_signals(self, frame_row: int) -> None:
        """Re-decode signal children under an already-expanded frame row."""
        if not (0 <= frame_row < len(self._disp)):
            return
        disp = self._disp[frame_row]
        if disp.is_signal or not disp.expanded or disp.expand_key is None:
            return
        key = disp.expand_key
        start = frame_row + 1
        end = start
        while end < len(self._disp) and self._disp[end].is_signal:
            end += 1
        signals = self._signals_for(disp.frame)
        n_old = end - start
        if n_old == len(signals) and signals:
            # Same signal list: rewrite values in place. remove+insert every
            # live flush made the view rebuild the whole expanded block.
            for i, sig in enumerate(signals):
                row = self._disp[start + i]
                row.signal = sig
                row.frame = disp.frame
            cols = self.columnCount() - 1
            self.dataChanged.emit(self.index(start, 0), self.index(end - 1, cols))
            return
        if end > start:
            self.beginRemoveRows(QModelIndex(), start, end - 1)
            del self._disp[start:end]
            self.endRemoveRows()
        if not signals:
            return
        first = frame_row + 1
        last = frame_row + len(signals)
        self.beginInsertRows(QModelIndex(), first, last)
        children = [
            _DispRow(frame=disp.frame, is_signal=True, signal=sig, expand_key=key)
            for sig in signals
        ]
        self._disp[first:first] = children
        self.endInsertRows()

    def _find_frame_disp_row(self, key: _ExpandKey) -> int | None:
        for i, disp in enumerate(self._disp):
            if not disp.is_signal and disp.expand_key == key:
                return i
        return None

    # --- Data load / append ---------------------------------------------------

    def set_frames(self, frames: list[TraceFrame]) -> None:
        self.beginResetModel()
        self._all = frames
        self._expanded_keys.clear()
        self._rows = self._filtered(frames)
        if self._by_id:
            self._rebuild_collapsed(self._rows)
        self._rebuild_disp()
        self.endResetModel()
        self._emit_filter_headers()

    def append_live(self, frame: TraceFrame) -> None:
        self.append_live_batch([frame])

    def append_live_batch(self, frames: list[TraceFrame]) -> None:
        if not frames:
            return
        self._all.extend(frames)
        if len(self._all) > self._live_maxlen:
            drop = len(self._all) - self._live_maxlen
            # In-place so a list shared with ``_rows`` stays consistent.
            del self._all[:drop]
            if self._by_id:
                # Collapsed rows stay in first-seen order. Rebuilding from the
                # retained window reshuffles IDs every time the ring drops the
                # oldest frames.
                self._trim_collapsed_history()
            else:
                self.beginResetModel()
                self._expanded_keys.clear()
                self._rows = self._filtered(self._all)
                self._rebuild_disp()
                self.endResetModel()
                return

        accepted = [fr for fr in frames if self._passes(fr)]
        if not accepted:
            return

        if self._by_id:
            self._append_collapsed(accepted)
        else:
            first = len(self._disp)
            new_disp = [
                _DispRow(frame=fr, expand_key=int(fr.index)) for fr in accepted
            ]
            last = first + len(new_disp) - 1
            self.beginInsertRows(QModelIndex(), first, last)
            self._rows.extend(accepted)
            self._disp.extend(new_disp)
            self.endInsertRows()

    def _trim_collapsed_history(self) -> None:
        """Forget old payloads without moving ID rows or resetting counts."""
        if self._rows is self._all:
            # Next append must not insert into ``_all`` a second time.
            self._rows = list(self._all)
            return
        if (
            not self._errors_only
            and self._rx_only is None
            and not self._id_filter
            and not self._text_terms
        ):
            extra = len(self._rows) - len(self._all)
            if extra > 0:
                del self._rows[:extra]
            return
        self._rows = self._filtered(self._all)

    def _append_collapsed(self, frames: list[TraceFrame]) -> None:
        """Update existing ID rows in place; insert only for new IDs."""
        updated: set[int] = set()  # collapsed entry indices
        new_entries: list[_CollapsedEntry] = []
        pending: dict[tuple[int, bool, bool], int] = {}

        def _bump(entry: _CollapsedEntry, fr: TraceFrame) -> None:
            dt = (fr.timestamp - entry.frame.timestamp) * 1000.0
            entry.cycle_ms = dt if dt >= 0 else None
            entry.frame = fr
            entry.count += 1

        for fr in frames:
            self._rows.append(fr)
            key = _collapse_key(fr)
            idx = self._collapsed_map.get(key)
            if idx is not None:
                _bump(self._collapsed[idx], fr)
                updated.add(idx)
                continue
            pend = pending.get(key)
            if pend is not None:
                _bump(new_entries[pend], fr)
                continue
            pending[key] = len(new_entries)
            new_entries.append(
                _CollapsedEntry(
                    frame=fr,
                    count=1,
                    cycle_ms=None,
                    first_index=fr.index,
                )
            )

        # Refresh expanded signal children for updated IDs (before inserting new).
        for idx in sorted(updated):
            entry = self._collapsed[idx]
            key = _collapse_key(entry.frame)
            disp_row = self._find_frame_disp_row(key)
            if disp_row is None:
                continue
            self._disp[disp_row].frame = entry.frame
            self._disp[disp_row].count = entry.count
            self._disp[disp_row].cycle_ms = entry.cycle_ms
            cols = self.columnCount() - 1
            self.dataChanged.emit(self.index(disp_row, 0), self.index(disp_row, cols))
            if self._disp[disp_row].expanded:
                self._refresh_expanded_signals(disp_row)

        if new_entries:
            base = len(self._collapsed)
            for i, entry in enumerate(new_entries):
                self._collapsed_map[_collapse_key(entry.frame)] = base + i
            # Append at end of display (after any trailing signals of last row).
            insert_at = len(self._disp)
            children = [
                _DispRow(
                    frame=entry.frame,
                    count=entry.count,
                    cycle_ms=entry.cycle_ms,
                    expand_key=_collapse_key(entry.frame),
                )
                for entry in new_entries
            ]
            first = insert_at
            last = insert_at + len(children) - 1
            self.beginInsertRows(QModelIndex(), first, last)
            self._collapsed.extend(new_entries)
            self._disp.extend(children)
            self.endInsertRows()

    def _rebuild_collapsed(self, frames: list[TraceFrame]) -> None:
        self._collapsed = []
        self._collapsed_map = {}
        for fr in frames:
            key = _collapse_key(fr)
            idx = self._collapsed_map.get(key)
            if idx is None:
                self._collapsed_map[key] = len(self._collapsed)
                self._collapsed.append(
                    _CollapsedEntry(
                        frame=fr,
                        count=1,
                        cycle_ms=None,
                        first_index=fr.index,
                    )
                )
            else:
                entry = self._collapsed[idx]
                dt = (fr.timestamp - entry.frame.timestamp) * 1000.0
                entry.cycle_ms = dt if dt >= 0 else None
                entry.frame = fr
                entry.count += 1

    # --- DBC / filters --------------------------------------------------------

    def set_dbc(self, dbc: DbcDatabase | None) -> None:
        """Attach DBC for names + on-demand signal expand."""
        self.beginResetModel()
        self._dbc = dbc
        self._dbc_names = {} if dbc is None else dbc.message_names()
        self._expanded_keys.clear()
        self._rows = self._filtered(self._all)
        if self._by_id:
            self._rebuild_collapsed(self._rows)
        self._rebuild_disp()
        self.endResetModel()

    def set_dbc_names(self, names: dict[int, str] | None) -> None:
        """Compatibility: set names only (clears expand decode unless set_dbc used)."""
        self.beginResetModel()
        if names is None:
            self._dbc = None
            self._dbc_names = {}
        else:
            self._dbc_names = dict(names)
        self._expanded_keys.clear()
        self._rows = self._filtered(self._all)
        if self._by_id:
            self._rebuild_collapsed(self._rows)
        self._rebuild_disp()
        self.endResetModel()

    def dbc_names(self) -> dict[int, str]:
        return self._dbc_names

    def display_name(self, fr: TraceFrame) -> str:
        if fr.is_error:
            decoded = decode_pcan_error_frame(fr.arbitration_id, fr.data)
            if decoded:
                return decoded
        return self._dbc_names.get(fr.arbitration_id) or fr.name

    def id_filter(self) -> set[int] | None:
        return None if self._id_filter is None else set(self._id_filter)

    def set_id_filter(self, ids: set[int] | None, mask: int | None = None) -> int:
        self._id_filter = None if not ids else set(ids)
        self._id_mask = mask
        return self.reapply_filter()

    def dir_filter(self) -> bool | None:
        return self._rx_only

    def set_dir_filter(self, rx_only: bool | None) -> int:
        self._rx_only = rx_only
        return self.reapply_filter()

    def errors_only(self) -> bool:
        return self._errors_only

    def set_errors_only(self, enabled: bool) -> int:
        self._errors_only = bool(enabled)
        return self.reapply_filter()

    def set_text_filter(self, text: str) -> int:
        self._text = text
        self._text_terms = parse_text_filter(text)
        return self.reapply_filter()

    def apply_filter(
        self,
        *,
        id_values: set[int] | None = None,
        id_mask: int | None = None,
        text: str = "",
        rx_only: bool | None = None,
        errors_only: bool = False,
        update_id_filter: bool = True,
    ) -> int:
        if update_id_filter:
            self._id_filter = None if not id_values else set(id_values)
            self._id_mask = id_mask
        self._text = text
        self._text_terms = parse_text_filter(text)
        self._rx_only = rx_only
        self._errors_only = errors_only
        return self.reapply_filter()

    def reapply_filter(self) -> int:
        self.beginResetModel()
        self._expanded_keys.clear()
        self._rows = self._filtered(self._all)
        if self._by_id:
            self._rebuild_collapsed(self._rows)
        self._rebuild_disp()
        self.endResetModel()
        self._emit_filter_headers()
        return self.rowCount()

    def id_counts(self) -> list[tuple[int, int]]:
        counts = Counter(fr.arbitration_id for fr in self._all)
        return sorted(counts.items(), key=lambda x: (-x[1], x[0]))

    def clear(self) -> None:
        self.beginResetModel()
        self._all = []
        self._rows = []
        self._collapsed = []
        self._collapsed_map = {}
        self._disp = []
        self._expanded_keys.clear()
        self.endResetModel()

    def frame_at(self, row: int) -> TraceFrame | None:
        if 0 <= row < len(self._disp):
            return self._disp[row].frame
        return None

    def all_frames(self) -> list[TraceFrame]:
        return self._all

    def _passes(self, fr: TraceFrame) -> bool:
        if self._errors_only and not fr.is_error:
            return False
        if self._rx_only is True and not fr.is_rx:
            return False
        if self._rx_only is False and fr.is_rx:
            return False
        ids = self._id_filter
        if ids:
            if self._id_mask is not None and len(ids) == 1:
                only = next(iter(ids))
                if (fr.arbitration_id & self._id_mask) != (only & self._id_mask):
                    return False
            elif fr.arbitration_id not in ids:
                return False
        terms = self._text_terms
        if terms:
            dbc = self._dbc_names.get(fr.arbitration_id, "")
            direction = "rx" if fr.is_rx else "tx"
            flags = [fr.type_label().lower()]
            blob = (
                f"{fr.id_hex()} {fr.data_hex()} {fr.name} {dbc} {fr.channel} "
                f"{direction} {' '.join(flags)}"
            ).lower()
            if not any(term in blob for term in terms):
                return False
        return True

    def _filtered(self, frames: list[TraceFrame]) -> list[TraceFrame]:
        # Fast path: no active filters → keep the same list object (large BLFs).
        if (
            not self._errors_only
            and self._rx_only is None
            and not self._id_filter
            and not self._text_terms
        ):
            return frames
        return [fr for fr in frames if self._passes(fr)]

    def _type_display(self, fr: TraceFrame) -> str:
        label = fr.type_label()
        if fr.is_error:
            suffix = error_frame_flags_suffix(fr.arbitration_id, fr.data)
            if suffix:
                return f"{label} {suffix}"
        return label

    # --- Qt model -------------------------------------------------------------

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(self._disp)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(self._columns())

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if orientation != Qt.Orientation.Horizontal:
            return None
        cols = self._columns()
        id_c = self.id_column()
        dir_c = self.dir_column()
        time_c = self.time_column()
        if role == Qt.ItemDataRole.DisplayRole:
            if section == id_c:
                n = len(self._id_filter) if self._id_filter else 0
                return f"CAN-ID▾({n})" if n else "CAN-ID▾"
            if section == dir_c:
                if self._errors_only and self._rx_only is None:
                    return "Dir▾(ERR)"
                if self._rx_only is True:
                    return "Dir▾(RX)" + ("+E" if self._errors_only else "")
                if self._rx_only is False:
                    return "Dir▾(TX)" + ("+E" if self._errors_only else "")
                return "Dir▾"
            if time_c is not None and section == time_c:
                return "Δt (ms)" if self._time_delta else "Time (s)"
            if 0 <= section < len(cols):
                return cols[section]
        if role == Qt.ItemDataRole.ToolTipRole:
            if section == id_c:
                return "Click to multi-select CAN IDs for filtering"
            if section == dir_c:
                return "Click to filter RX / TX / errors"
            if time_c is not None and section == time_c:
                return (
                    "Click to switch to absolute Time (s)"
                    if self._time_delta
                    else "Click to switch to Δt (ms) vs previous frame"
                )
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if not index.isValid():
            return None
        row = index.row()
        col = index.column()
        if not (0 <= row < len(self._disp)):
            return None
        disp = self._disp[row]
        fr = disp.frame
        name_c = self.name_column()
        data_c = self.data_column()

        if disp.is_signal:
            sig = disp.signal
            if sig is None:
                return None
            if role == Qt.ItemDataRole.DisplayRole:
                if col == 0:
                    return ""
                if col == self.type_column():
                    return sig.format_raw()
                if col == data_c:
                    return sig.format_value()
                if col == name_c:
                    return f"    {sig.name}"
                return ""
            if role == Qt.ItemDataRole.ToolTipRole:
                tip = sig.format_value()
                if sig.comment:
                    tip = f"{tip}\n{sig.comment}" if tip else sig.comment
                return tip or None
            if role == Qt.ItemDataRole.TextAlignmentRole:
                if col in (data_c, name_c):
                    return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                return int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
            return None

        # Frame row
        if role == Qt.ItemDataRole.DisplayRole:
            if self._by_id:
                if col == 0:
                    key = disp.expand_key
                    if isinstance(key, tuple):
                        idx = self._collapsed_map.get(key)
                        return "" if idx is None else idx + 1
                    return ""
                if col == 1:
                    return fr.id_hex()
                if col == 2:
                    return self._frame_name_cell(disp)
                if col == 3:
                    return "RX" if fr.is_rx else "TX"
                if col == 4:
                    return self._type_display(fr)
                if col == 5:
                    return fr.dlc
                if col == 6:
                    return fr.data_hex()
                if col == 7:
                    return "" if disp.cycle_ms is None else f"{disp.cycle_ms:.1f}"
                if col == 8:
                    return disp.count
            else:
                if col == 0:
                    return fr.index + 1
                if col == 1:
                    if self._time_delta:
                        dt = self.delta_ms_at(row)
                        return "" if dt is None else f"{dt:.3f}"
                    return f"{fr.timestamp:.6f}"
                if col == 2:
                    return fr.id_hex()
                if col == 3:
                    return self._frame_name_cell(disp)
                if col == 4:
                    return "RX" if fr.is_rx else "TX"
                if col == 5:
                    return self._type_display(fr)
                if col == 6:
                    return fr.dlc
                if col == 7:
                    return fr.data_hex()
            return None
        if role == Qt.ItemDataRole.ToolTipRole and col == name_c:
            if self.can_expand(row):
                return "Click [+]/[-] to expand/collapse DBC signals"
            return self.display_name(fr) or None
        if role == Qt.ItemDataRole.TextAlignmentRole:
            if col in (data_c, name_c):
                return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            return int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
        return None

    def _frame_name_cell(self, disp: _DispRow) -> str:
        name = self.display_name(disp.frame)
        if self._dbc is not None and self._can_decode(disp.frame):
            mark = "[-]" if disp.expanded else "[+]"
            return f"{mark} {name}" if name else mark
        return name
