"""Offline calibration compare / copy (A2L + Intel HEX)."""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import (
    QByteArray,
    QPoint,
    QSettings,
    QStringListModel,
    Qt,
    QThread,
    Signal,
    Slot,
)
from PySide6.QtGui import QBrush, QColor, QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QCompleter,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from xcp_pcan.calib.compare import (
    CompareRow,
    CompareStatus,
    apply_item_edit,
    compare_datasets,
    copy_rows,
    edit_row_value,
    format_row_value,
    refresh_row_status,
)
from xcp_pcan.calib.extract import (
    CalibItem,
    CalibSet,
    empty_calib_set,
    extract_calib_set,
)
from xcp_pcan.calib.intel_hex import MemoryImage, save_intel_hex
from xcp_pcan.ui.column_layout import PersistedColumnWidths
from xcp_pcan.ui.window_util import (
    bind_copy_shortcut,
    configure_tool_window,
    copy_selected_rows,
    dialog_parent,
)
from xcp_pcan.ui.worker_util import close_progress, make_progress_dialog

logger = logging.getLogger(__name__)

_COLS = ("Name", "Type", "Left value", "Right value")
_COL_NAME = 0
_COL_LEFT = 2
_COL_RIGHT = 3
# Left/Right value share leftover width (Stretch).
_COL_WIDTH_DEFAULTS = (260, 72, 220, 220)
_FILTER_ALL = "All"
_FILTER_DIFF = "Different"
_FILTER_EQUAL = "Equal"
_FILTER_A = "Left only"
_FILTER_B = "Right only"
_FILTER_INCOMPAT = "Incompatible"

_STATUS_BG = {
    CompareStatus.EQUAL: QColor(0xC6, 0xEF, 0xCE),
    CompareStatus.DIFFERENT: QColor(0xFF, 0xEB, 0x9C),
    CompareStatus.A_ONLY: QColor(0xFF, 0xC7, 0xCE),
    CompareStatus.B_ONLY: QColor(0xFF, 0xC7, 0xCE),
    CompareStatus.INCOMPATIBLE: QColor(0xF4, 0xB1, 0x83),
}


class _DropSide(QWidget):
    """Drop zone + browse buttons for one A2L+HEX pair."""

    changed = Signal()
    save_requested = Signal()

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.a2l_path = ""
        self.hex_path = ""
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        self.lbl_title = QLabel(title)
        self.lbl_title.setStyleSheet("font-weight: bold;")
        self.lbl_a2l = QLabel("A2L: (none)")
        self.lbl_hex = QLabel("HEX: (none)")
        for lbl in (self.lbl_a2l, self.lbl_hex):
            lbl.setWordWrap(True)
            lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row = QHBoxLayout()
        btn_a2l = QPushButton("Browse A2L…")
        btn_hex = QPushButton("Browse HEX…")
        btn_a2l.clicked.connect(self._browse_a2l)
        btn_hex.clicked.connect(self._browse_hex)
        self.btn_save = QPushButton("Save HEX…")
        self.btn_save.setToolTip(
            "Save this side's Intel HEX (calibration values). "
            "A2L only describes addresses/layout — use Update A2L from ELF for addresses."
        )
        self.btn_save.setEnabled(False)
        self.btn_save.clicked.connect(self.save_requested.emit)
        row.addWidget(btn_a2l)
        row.addWidget(btn_hex)
        row.addWidget(self.btn_save)
        root.addWidget(self.lbl_title)
        root.addWidget(self.lbl_a2l)
        root.addWidget(self.lbl_hex)
        root.addLayout(row)
        root.addWidget(QLabel("Drop .a2l / .hex here"))
        self.setStyleSheet(
            "QWidget#_drop { border: 1px dashed #888; border-radius: 4px; }"
        )
        self.setObjectName("_drop")

    def set_save_enabled(self, enabled: bool) -> None:
        self.btn_save.setEnabled(enabled)

    def _browse_a2l(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            dialog_parent(self),
            "Select A2L",
            str(Path(self.a2l_path).parent) if self.a2l_path else "",
            "A2L (*.a2l);;All (*.*)",
        )
        if path:
            self.a2l_path = path
            self._refresh()
            self.changed.emit()

    def _browse_hex(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            dialog_parent(self),
            "Select Intel HEX",
            str(Path(self.hex_path).parent) if self.hex_path else "",
            "Intel HEX (*.hex);;All (*.*)",
        )
        if path:
            self.hex_path = path
            self._refresh()
            self.changed.emit()

    def _refresh(self) -> None:
        self.lbl_a2l.setText(
            f"A2L: {Path(self.a2l_path).name}" if self.a2l_path else "A2L: (none)"
        )
        self.lbl_a2l.setToolTip(self.a2l_path)
        self.lbl_hex.setText(
            f"HEX: {Path(self.hex_path).name}" if self.hex_path else "HEX: (none)"
        )
        self.lbl_hex.setToolTip(self.hex_path)

    def ready(self) -> bool:
        return bool(self.a2l_path and self.hex_path)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        for url in event.mimeData().urls():
            path = url.toLocalFile()
            if not path:
                continue
            low = path.lower()
            if low.endswith(".a2l"):
                self.a2l_path = path
            elif low.endswith(".hex"):
                self.hex_path = path
        self._refresh()
        self.changed.emit()
        event.acceptProposedAction()


class _LoadWorker(QThread):
    finished_ok = Signal(object, object)  # CalibSet | None each side
    failed = Signal(str)

    def __init__(
        self,
        a2l_a: str,
        hex_a: str,
        a2l_b: str,
        hex_b: str,
        little_endian: bool | None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._a2l_a = a2l_a
        self._hex_a = hex_a
        self._a2l_b = a2l_b
        self._hex_b = hex_b
        self._le = little_endian

    def run(self) -> None:
        try:
            set_a: CalibSet | None = None
            set_b: CalibSet | None = None
            if self._a2l_a and self._hex_a:
                set_a = extract_calib_set(
                    self._a2l_a,
                    self._hex_a,
                    little_endian=self._le,
                    use_a2l_cache=True,
                )
            if self._a2l_b and self._hex_b:
                set_b = extract_calib_set(
                    self._a2l_b,
                    self._hex_b,
                    little_endian=self._le,
                    use_a2l_cache=True,
                )
            if set_a is None and set_b is None:
                self.failed.emit("Select A2L + HEX for at least one side.")
                return
            self.finished_ok.emit(set_a, set_b)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Cal compare load failed")
            self.failed.emit(str(exc))


class CalCompareDialog(QWidget):
    """Compare two calibration projects; copy values either direction; save HEX."""

    def __init__(self, settings: QSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Calibration Compare")
        self.resize(1100, 700)
        configure_tool_window(self)
        self._settings = settings
        self._set_a: CalibSet | None = None
        self._set_b: CalibSet | None = None
        self._image_a: MemoryImage | None = None
        self._image_b: MemoryImage | None = None
        self._dirty_a = False
        self._dirty_b = False
        self._rows: list[CompareRow] = []
        self._rows_by_name: dict[str, CompareRow] = {}
        self._worker: _LoadWorker | None = None
        self._progress = None
        self._pending_load = False
        self._load_show_progress = True

        root = QVBoxLayout(self)
        sides = QHBoxLayout()
        self.side_a = _DropSide("Left")
        self.side_b = _DropSide("Right")
        self.side_a.save_requested.connect(lambda: self._save_side(left=True))
        self.side_b.save_requested.connect(lambda: self._save_side(left=False))
        self.side_a.changed.connect(self._on_side_files_changed)
        self.side_b.changed.connect(self._on_side_files_changed)
        sides.addWidget(self.side_a)
        sides.addWidget(self.side_b)
        root.addLayout(sides)

        tools = QHBoxLayout()
        self.cmb_endian = QComboBox()
        self.cmb_endian.addItem("Endian: auto (A2L)", "auto")
        self.cmb_endian.addItem("Little-endian", "le")
        self.cmb_endian.addItem("Big-endian", "be")
        self.btn_compare = QPushButton("Compare")
        self.btn_compare.clicked.connect(self._start_compare)
        self.cmb_filter = QComboBox()
        for label in (
            _FILTER_ALL,
            _FILTER_DIFF,
            _FILTER_EQUAL,
            _FILTER_A,
            _FILTER_B,
            _FILTER_INCOMPAT,
        ):
            self.cmb_filter.addItem(label)
        self.cmb_filter.currentIndexChanged.connect(self._apply_filter)
        self.edt_search = QLineEdit()
        self.edt_search.setPlaceholderText("Search name (partial OK)…")
        self.edt_search.setClearButtonEnabled(True)
        self.edt_search.setMinimumWidth(220)
        self.edt_search.setToolTip(
            "Filter by name substring. Full name matches only that symbol. "
            "Dropdown lists hits; click one to jump to its row."
        )
        self._name_model = QStringListModel(self)
        self._name_lower: set[str] = set()
        self._completer = QCompleter(self._name_model, self)
        self._completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self._completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self._completer.setMaxVisibleItems(16)
        self.edt_search.setCompleter(self._completer)
        self.edt_search.textChanged.connect(self._on_search_text_changed)
        self.edt_search.returnPressed.connect(self._on_search_return)
        self._completer.activated.connect(self._jump_to_name)
        self.lbl_status = QLabel(
            "Drop A2L+HEX on one side to view, or both sides then Compare."
        )
        tools.addWidget(self.cmb_endian)
        tools.addWidget(self.btn_compare)
        tools.addWidget(QLabel("Filter:"))
        tools.addWidget(self.cmb_filter)
        tools.addWidget(QLabel("Search:"))
        tools.addWidget(self.edt_search, stretch=1)
        root.addLayout(tools)
        root.addWidget(self.lbl_status)

        self.table = QTableWidget(0, len(_COLS))
        self.table.setHorizontalHeaderLabels(list(_COLS))
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setAlternatingRowColors(False)
        self.table.setSortingEnabled(True)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
        )
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_table_menu)
        self.table.itemChanged.connect(self._on_item_changed)
        self._copy_shortcut = bind_copy_shortcut(self.table)
        hdr = self.table.horizontalHeader()
        hdr.setStretchLastSection(False)
        hdr.setMinimumSectionSize(48)
        hdr.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._col_widths = PersistedColumnWidths(
            settings,
            "cal_compare/column_widths_v2",
            _COL_WIDTH_DEFAULTS,
            stretch_cols=(_COL_LEFT, _COL_RIGHT),
            parent=self,
        )
        self._col_widths.attach(self.table)
        root.addWidget(self.table, stretch=1)

        restored = settings.value("cal_compare/geometry")
        if isinstance(restored, QByteArray) and not restored.isEmpty():
            self.restoreGeometry(restored)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._settings.setValue("cal_compare/geometry", self.saveGeometry())
        if self._worker is not None and self._worker.isRunning():
            self._worker.wait(2000)
        close_progress(self._progress)
        self._progress = None
        super().closeEvent(event)

    def _endian_arg(self) -> bool | None:
        data = self.cmb_endian.currentData()
        if data == "le":
            return True
        if data == "be":
            return False
        return None

    def _on_side_files_changed(self) -> None:
        """Auto-load when exactly one side has A2L+HEX (view only, no compare)."""
        left = self.side_a.ready()
        right = self.side_b.ready()
        if left and right:
            self.lbl_status.setText("Both sides ready — click Compare.")
            return
        if left or right:
            self._start_load(auto=True)

    def _start_compare(self) -> None:
        self._start_load(auto=False)

    def _start_load(self, *, auto: bool) -> None:
        left = self.side_a.ready()
        right = self.side_b.ready()
        if not left and not right:
            if not auto:
                QMessageBox.information(
                    self,
                    self.windowTitle(),
                    "Select A2L + HEX for Left and/or Right.",
                )
            return
        if self._worker is not None and self._worker.isRunning():
            self._pending_load = True
            return
        self._load_show_progress = not auto
        label = "Loading A2L + HEX…"
        if left and right:
            label = "Comparing A2L + HEX…"
        elif left:
            label = "Loading Left…"
        else:
            label = "Loading Right…"
        if self._load_show_progress:
            self._progress = make_progress_dialog(
                self,
                title=self.windowTitle(),
                label=label,
                maximum=0,
                tool_window=True,
            )
        self.btn_compare.setEnabled(False)
        self._worker = _LoadWorker(
            self.side_a.a2l_path if left else "",
            self.side_a.hex_path if left else "",
            self.side_b.a2l_path if right else "",
            self.side_b.hex_path if right else "",
            self._endian_arg(),
            self,
        )
        self._worker.finished_ok.connect(self._on_loaded)
        self._worker.failed.connect(self._on_load_failed)
        self._worker.finished.connect(self._on_worker_finished)
        self._worker.start()

    @Slot(object, object)
    def _on_loaded(self, set_a: object, set_b: object) -> None:
        left = set_a if isinstance(set_a, CalibSet) else None
        right = set_b if isinstance(set_b, CalibSet) else None
        if left is None and right is None:
            return
        self._set_a = left
        self._set_b = right
        self._image_a = None if left is None else left.image
        self._image_b = None if right is None else right.image
        self._dirty_a = False
        self._dirty_b = False
        self._sync_save_buttons()
        le = True
        if left is not None:
            le = left.little_endian
        elif right is not None:
            le = right.little_endian
        self._rows = compare_datasets(
            left if left is not None else empty_calib_set(little_endian=le),
            right if right is not None else empty_calib_set(little_endian=le),
        )
        self._rows_by_name = {r.name: r for r in self._rows}
        names = [r.name for r in self._rows]
        self._name_lower = {n.lower() for n in names}
        self._name_model.setStringList(sorted(names, key=str.lower))
        self._update_status_line()
        self._fill_table()

    def _update_status_line(self) -> None:
        n_left = 0 if self._set_a is None else len(self._set_a.items)
        n_right = 0 if self._set_b is None else len(self._set_b.items)
        if self._set_a is None and self._set_b is None:
            return
        diffs = sum(1 for r in self._rows if r.status == CompareStatus.DIFFERENT)
        dirty = []
        if self._dirty_a:
            dirty.append("Left HEX modified")
        if self._dirty_b:
            dirty.append("Right HEX modified")
        dirty_txt = ("  |  " + "; ".join(dirty)) if dirty else ""
        if self._set_a is not None and self._set_b is not None:
            mode = f"different={diffs}"
            endian = (
                f"endian L={'LE' if self._set_a.little_endian else 'BE'} "
                f"R={'LE' if self._set_b.little_endian else 'BE'}"
            )
        elif self._set_a is not None:
            mode = "left only (view)"
            endian = f"endian L={'LE' if self._set_a.little_endian else 'BE'}"
        else:
            assert self._set_b is not None
            mode = "right only (view)"
            endian = f"endian R={'LE' if self._set_b.little_endian else 'BE'}"
        self.lbl_status.setText(
            f"Left={n_left}  Right={n_right}  rows={len(self._rows)}  "
            f"{mode}  {endian}{dirty_txt}"
        )

    @Slot(str)
    def _on_load_failed(self, message: str) -> None:
        QMessageBox.critical(self, self.windowTitle(), f"Load failed:\n{message}")

    def _on_worker_finished(self) -> None:
        self.btn_compare.setEnabled(True)
        close_progress(self._progress)
        self._progress = None
        self._worker = None
        if not self._pending_load:
            return
        self._pending_load = False
        left = self.side_a.ready()
        right = self.side_b.ready()
        if left and right:
            self.lbl_status.setText("Both sides ready — click Compare.")
        elif left or right:
            self._start_load(auto=True)

    def _fill_table(self) -> None:
        filt = self.cmb_filter.currentText()
        query = self.edt_search.text()
        self.table.blockSignals(True)
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        for row in self._rows:
            if not self._row_visible(row, filt):
                continue
            if not self._name_matches(row.name, query):
                continue
            r = self.table.rowCount()
            self.table.insertRow(r)
            vals = [
                row.name,
                row.char_type,
                format_row_value(row.a),
                format_row_value(row.b),
            ]
            for c, text in enumerate(vals):
                item = QTableWidgetItem(text)
                editable = False
                if c == _COL_LEFT:
                    editable = self._value_editable(row.a)
                    item.setData(Qt.ItemDataRole.EditRole, edit_row_value(row.a))
                elif c == _COL_RIGHT:
                    editable = self._value_editable(row.b)
                    item.setData(Qt.ItemDataRole.EditRole, edit_row_value(row.b))
                flags = item.flags() | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled
                if editable:
                    item.setFlags(flags | Qt.ItemFlag.ItemIsEditable)
                else:
                    item.setFlags(flags & ~Qt.ItemFlag.ItemIsEditable)
                if c == _COL_NAME:
                    item.setData(Qt.ItemDataRole.UserRole, row.name)
                if c in (_COL_LEFT, _COL_RIGHT, _COL_NAME) and text:
                    item.setToolTip(text)
                self.table.setItem(r, c, item)
            self._paint_row(r, row.status)
        self.table.setSortingEnabled(True)
        self.table.blockSignals(False)

    @staticmethod
    def _value_editable(item: CalibItem | None) -> bool:
        """Writable if this side has A2L address/size — even when HEX has no bytes yet."""
        return (
            item is not None
            and not item.size_unknown
            and item.address > 0
            and item.size > 0
        )

    def _paint_row(self, table_row: int, status: CompareStatus) -> None:
        bg = _STATUS_BG.get(status)
        if bg is None:
            return
        brush = QBrush(bg)
        for c in range(self.table.columnCount()):
            cell = self.table.item(table_row, c)
            if cell is not None:
                cell.setBackground(brush)

    def _refresh_table_row(self, table_row: int, row: CompareRow) -> None:
        self.table.blockSignals(True)
        mapping = (
            (_COL_LEFT, row.a),
            (_COL_RIGHT, row.b),
        )
        for col, calib in mapping:
            cell = self.table.item(table_row, col)
            if cell is None:
                continue
            display = format_row_value(calib)
            cell.setData(Qt.ItemDataRole.DisplayRole, display)
            cell.setData(Qt.ItemDataRole.EditRole, edit_row_value(calib))
            cell.setToolTip(display)
            editable = self._value_editable(calib)
            flags = cell.flags() | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled
            cell.setFlags(
                flags | Qt.ItemFlag.ItemIsEditable
                if editable
                else flags & ~Qt.ItemFlag.ItemIsEditable
            )
        self._paint_row(table_row, row.status)
        self.table.blockSignals(False)

    @staticmethod
    def _row_visible(row: CompareRow, filt: str) -> bool:
        if filt == _FILTER_ALL:
            return True
        if filt == _FILTER_DIFF:
            return row.status == CompareStatus.DIFFERENT
        if filt == _FILTER_EQUAL:
            return row.status == CompareStatus.EQUAL
        if filt == _FILTER_A:
            return row.status == CompareStatus.A_ONLY
        if filt == _FILTER_B:
            return row.status == CompareStatus.B_ONLY
        if filt == _FILTER_INCOMPAT:
            return row.status == CompareStatus.INCOMPATIBLE
        return True

    def _name_matches(self, name: str, query: str) -> bool:
        q = query.strip()
        if not q:
            return True
        nl = name.lower()
        ql = q.lower()
        # Full typed name → exact only; partial → substring.
        if ql in self._name_lower:
            return nl == ql
        return ql in nl

    def _on_search_text_changed(self, _text: str) -> None:
        if self._rows:
            self._fill_table()

    def _on_search_return(self) -> None:
        q = self.edt_search.text().strip()
        if not q:
            return
        ql = q.lower()
        for name in self._rows_by_name:
            if name.lower() == ql:
                self._jump_to_name(name)
                return
        if self.table.rowCount() == 1:
            item = self.table.item(0, _COL_NAME)
            stored = None if item is None else item.data(Qt.ItemDataRole.UserRole)
            if isinstance(stored, str):
                self._jump_to_name(stored)

    def _jump_to_name(self, name: str) -> None:
        """Select completer hit: show that name and scroll to its row."""
        self.edt_search.blockSignals(True)
        self.edt_search.setText(name)
        self.edt_search.blockSignals(False)
        if self.cmb_filter.currentText() != _FILTER_ALL:
            self.cmb_filter.blockSignals(True)
            self.cmb_filter.setCurrentText(_FILTER_ALL)
            self.cmb_filter.blockSignals(False)
        self._fill_table()
        self._select_name_in_table(name)

    def _select_name_in_table(self, name: str) -> None:
        target = name.lower()
        for r in range(self.table.rowCount()):
            item = self.table.item(r, _COL_NAME)
            if item is None:
                continue
            stored = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(stored, str) and stored.lower() == target:
                self.table.selectRow(r)
                self.table.scrollToItem(
                    item, QAbstractItemView.ScrollHint.PositionAtCenter
                )
                self.table.setCurrentItem(item)
                return

    def _apply_filter(self) -> None:
        if self._rows:
            self._fill_table()

    def _sync_save_buttons(self) -> None:
        self.side_a.set_save_enabled(self._dirty_a)
        self.side_b.set_save_enabled(self._dirty_b)

    def _selected_rows(self) -> list[CompareRow]:
        names: list[str] = []
        seen: set[str] = set()
        for idx in self.table.selectionModel().selectedRows(_COL_NAME):
            item = self.table.item(idx.row(), _COL_NAME)
            if item is None:
                continue
            name = item.data(Qt.ItemDataRole.UserRole)
            if not isinstance(name, str) or name in seen:
                continue
            seen.add(name)
            names.append(name)
        return [self._rows_by_name[n] for n in names if n in self._rows_by_name]

    def _on_table_menu(self, pos: QPoint) -> None:
        rows = self._selected_rows()
        if not rows:
            index = self.table.indexAt(pos)
            if index.isValid():
                self.table.selectRow(index.row())
                rows = self._selected_rows()
        menu = QMenu(self)
        act_copy = menu.addAction("Copy")
        act_copy.setEnabled(bool(rows))
        menu.addSeparator()
        act_left = menu.addAction(f"Copy to left ({len(rows)})")
        act_right = menu.addAction(f"Copy to right ({len(rows)})")
        act_left.setEnabled(bool(rows))
        act_right.setEnabled(bool(rows))
        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if chosen is act_copy:
            copy_selected_rows(self.table)
        elif chosen is act_left and rows:
            self._copy_selection(to_left=True, rows=rows)
        elif chosen is act_right and rows:
            self._copy_selection(to_left=False, rows=rows)

    def _on_item_changed(self, cell: QTableWidgetItem) -> None:
        col = cell.column()
        if col not in (_COL_LEFT, _COL_RIGHT):
            return
        name_item = self.table.item(cell.row(), _COL_NAME)
        if name_item is None:
            return
        name = name_item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(name, str):
            return
        row = self._rows_by_name.get(name)
        if row is None:
            return
        to_left = col == _COL_LEFT
        calib = row.a if to_left else row.b
        image = self._image_a if to_left else self._image_b
        le_set = self._set_a if to_left else self._set_b
        if calib is None or image is None or le_set is None:
            self._refresh_table_row(cell.row(), row)
            return
        text = cell.text()
        # Empty commit on a never-filled cell → ignore (keep placeholder).
        if not text.strip() and not calib.read_ok:
            self._refresh_table_row(cell.row(), row)
            return
        err = apply_item_edit(
            calib, text, image, little_endian=le_set.little_endian
        )
        if err:
            QMessageBox.warning(self, self.windowTitle(), err)
            self._refresh_table_row(cell.row(), row)
            return
        refresh_row_status(row)
        if to_left:
            self._dirty_a = True
        else:
            self._dirty_b = True
        self._sync_save_buttons()
        self._refresh_table_row(cell.row(), row)
        self._update_status_line()

    def _copy_selection(self, *, to_left: bool, rows: list[CompareRow]) -> None:
        if (
            self._set_a is None
            or self._set_b is None
            or self._image_a is None
            or self._image_b is None
        ):
            QMessageBox.information(self, self.windowTitle(), "Run Compare first.")
            return
        result = copy_rows(
            rows,
            to_left=to_left,
            image_left=self._image_a,
            image_right=self._image_b,
            little_endian_left=self._set_a.little_endian,
            little_endian_right=self._set_b.little_endian,
        )
        if result.written:
            if to_left:
                self._dirty_a = True
            else:
                self._dirty_b = True
            self._sync_save_buttons()
            self._update_status_line()
            self._fill_table()
        if result.failed:
            QMessageBox.warning(
                self,
                self.windowTitle(),
                f"Copied {result.written}.\n\nSkipped:\n"
                + "\n".join(result.failed[:20]),
            )
        elif result.written:
            side = "left" if to_left else "right"
            self.lbl_status.setText(
                self.lbl_status.text() + f"  |  copied {result.written} → {side}"
            )

    def _save_side(self, *, left: bool) -> None:
        """Save one side's HEX (standard place for calibration values)."""
        dirty = self._dirty_a if left else self._dirty_b
        image = self._image_a if left else self._image_b
        calib = self._set_a if left else self._set_b
        side = self.side_a if left else self.side_b
        label = "Left" if left else "Right"
        if not dirty or image is None or calib is None:
            QMessageBox.information(
                self, self.windowTitle(), f"No {label} changes to save."
            )
            return
        path = self._prompt_save_hex(
            title=f"Save {label} HEX",
            default=calib.hex_path,
        )
        if not path:
            return
        try:
            save_intel_hex(path, image)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(
                self, self.windowTitle(), f"Save {label} failed:\n{exc}"
            )
            return
        if left:
            self._dirty_a = False
        else:
            self._dirty_b = False
        side.hex_path = path
        side._refresh()
        self._sync_save_buttons()
        self._update_status_line()
        QMessageBox.information(
            self,
            self.windowTitle(),
            f"Saved {label} HEX:\n{path}",
        )

    def _prompt_save_hex(self, *, title: str, default: str) -> str:
        path, _ = QFileDialog.getSaveFileName(
            dialog_parent(self),
            title,
            default,
            "Intel HEX (*.hex);;All (*.*)",
        )
        if not path:
            return ""
        if not path.lower().endswith(".hex"):
            path += ".hex"
        return path
