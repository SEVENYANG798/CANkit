"""MainWindow mixin: symbol filter, watch lists, poll/DAQ/write, charts."""

from __future__ import annotations

import logging
import time
from pathlib import Path

from PySide6.QtCore import Slot
from PySide6.QtWidgets import QFileDialog, QMessageBox

from xcp_pcan.symbols.symbol_lists import (
    build_norm_index,
    load_symbol_list_dir,
    resolve_names,
)
from xcp_pcan.symbols.types import (
    decode_raw,
    encode_raw,
    physical_to_raw,
    physical_value,
)
from xcp_pcan.ui.app_log import LogCategory
from xcp_pcan.ui.chart_window import CurveChartDialog
from xcp_pcan.ui.connection_panel import parse_can_id
from xcp_pcan.ui.models import WatchTableModel
from xcp_pcan.ui.window_util import raise_window
from xcp_pcan.ui.write_dialog import WriteValueDialog
from xcp_pcan.xcp.poller import PollSample
from xcp_pcan.xcp.write_diag import classify_verify_mismatch, classify_xcp_error

logger = logging.getLogger(__name__)


class MeasureMixin:
    # --- Symbols / watch -------------------------------------------------------

    def _filter_symbols(self) -> None:
        q = self.symbols.filter_text()
        # Cap rows so huge A2L/ELF dumps do not freeze QTableView; still show
        # a browsable prefix so A2L and ELF behave the same with an empty filter.
        max_rows = 4000
        hits = self._store.search(q)
        missing = self._store.missing_names(q)
        shown = hits[:max_rows]
        self._symbol_model.set_variables(shown)
        if missing:
            preview = ", ".join(missing[:8])
            more = f" (+{len(missing) - 8} more)" if len(missing) > 8 else ""
            self.symbols.set_filter_status(
                f"Matched {len(hits)}; missing {len(missing)}: {preview}{more}",
                error=True,
            )
        elif len(hits) > max_rows:
            self.symbols.set_filter_status(
                f"Showing {max_rows} of {len(hits)} — refine the filter to see more"
            )
        elif not q.strip():
            self.symbols.set_filter_status(f"{len(hits)} symbol(s)")
        else:
            self.symbols.set_filter_status(f"Matched {len(hits)} symbol(s)")

    def _set_list_status(self, matched: int, missing: list[str]) -> None:
        lists = len(self._symbol_groups)
        if not self._store.variables:
            self.symbols.set_filter_status(f"{lists} list(s); load an A2L or ELF to resolve addresses")
        else:
            self.symbols.set_filter_status(f"{lists} list(s); matched {matched} symbol(s)")
        if missing:
            self._append_log(
                f"Unmatched symbol names ({len(missing)}):",
                category=LogCategory.ERROR,
                level=logging.ERROR,
            )
            for name in missing:
                self._append_log(name, category=LogCategory.ERROR, level=logging.ERROR)

    @Slot()
    def _load_symbol_lists(self) -> None:
        ui = self._dialog_parent()
        start = str(self._settings.value("ui_symbol_list_dir", "") or "")
        folder = QFileDialog.getExistingDirectory(ui, "Symbol list folder", start)
        if ui is not self:
            raise_window(ui)
        if not folder:
            return
        groups = load_symbol_list_dir(Path(folder))
        if not groups:
            QMessageBox.information(
                ui, "No lists", "That folder has no .txt files with symbol names."
            )
            return
        self._symbol_groups = groups
        self._settings.setValue("ui_symbol_list_dir", folder)
        names = sum(len(g.names) for g in groups)
        self._append_log(f"Loaded {len(groups)} symbol list(s), {names} name(s) from {folder}")
        if not self._store.variables:
            self._set_list_status(0, [n for g in groups for n in g.names])
            return
        matched, missing = self._add_symbol_groups_to_watch()
        self._set_list_status(matched, missing)

    def _symbol_tag_map(self) -> dict[str, str]:
        if not self._symbol_groups or not self._store.variables:
            return {}
        by_lower = {v.name.lower(): v for v in self._store.variables}
        by_norm = build_norm_index(by_lower)
        tags: dict[str, str] = {}
        for group in self._symbol_groups:
            found, _absent = resolve_names(group.names, by_lower, by_norm=by_norm)
            for _requested, var in found:
                tags.setdefault(var.name, group.name)
        return tags

    def _list_watch_items(self) -> tuple[list[tuple], list[str]]:
        """Resolve all txt-list symbols to (variable, tag) pairs."""
        by_lower = {v.name.lower(): v for v in self._store.variables}
        by_norm = build_norm_index(by_lower)
        items: list[tuple] = []
        missing: list[str] = []
        seen: set[str] = set()
        for group in self._symbol_groups:
            found, absent = resolve_names(group.names, by_lower, by_norm=by_norm)
            missing.extend(absent)
            for _requested, var in found:
                if var.name in seen:
                    continue
                seen.add(var.name)
                items.append((var, group.name))
        return items, missing

    def _watch_items_from_lists(
        self,
        *,
        poll_names: list[str] | None = None,
        daq_names: list[str] | None = None,
    ) -> tuple[list[tuple], list[tuple], list[str]]:
        """Build tagged poll/daq watches from lists.

        If the project already saved poll/daq names, keep only those that still
        appear in a list (so tags stay). Otherwise put every matched list
        symbol onto the Polling watch.
        """
        items, missing = self._list_watch_items()
        by_name = {var.name: (var, tag) for var, tag in items}
        poll_set = set(poll_names or ())
        daq_set = set(daq_names or ())
        if poll_set or daq_set:
            poll_items = [by_name[n] for n in (poll_names or ()) if n in by_name]
            daq_items = [by_name[n] for n in (daq_names or ()) if n in by_name]
            # Lists don't cover the saved watches — restore from the symbol store
            # (untagged) instead of dumping every list match into Polling.
            if not poll_items and not daq_items:
                store = self._store.by_name()
                for n in poll_names or ():
                    var = store.get(n)
                    if var is not None:
                        poll_items.append((var, ""))
                    elif n not in missing:
                        missing.append(n)
                for n in daq_names or ():
                    var = store.get(n)
                    if var is not None:
                        daq_items.append((var, ""))
                    elif n not in missing:
                        missing.append(n)
                self._append_log(
                    "Symbol lists did not match project watches — "
                    "restored Poll/DAQ names from A2L/ELF without list tags"
                )
            return poll_items, daq_items, missing
        return items, [], missing

    def _add_symbol_groups_to_watch(self) -> tuple[int, list[str]]:
        """Replace the active watch with txt-list symbols, grouped by file name."""
        items, missing = self._list_watch_items()
        model = self._active_watch_model()
        # Replace — keeping old untagged rows would bury the group headers.
        model.clear()
        model.add_variables(items)
        # Collapse by default: only expanded groups are acquired on Start.
        self.watch.fold_active_watch(True)
        self._sync_poller_vars()
        tab = "DAQ" if model is self._daq_watch_model else "Polling"
        self._append_log(
            f"Watch {tab}: {len(items)} symbol(s) in {len(self._symbol_groups)} tag(s) "
            "(collapsed — expand a group to acquire it)"
        )
        return len(items), missing

    def _active_watch_model(self) -> WatchTableModel:
        return self._daq_watch_model if self.watch.active_is_daq() else self._poll_watch_model

    def _add_variables_to_watch(self, variables: list) -> None:
        model = self._active_watch_model()
        if model is self._daq_watch_model and self._daq.is_running:
            self._stop_daq()
            self._append_log("DAQ stopped — watch list changed; Start DAQ again.")
        items: list[tuple] = []
        for entry in variables:
            if isinstance(entry, tuple):
                var, tag = entry
            else:
                var, tag = entry, ""
            if var.address == 0:
                self._append_log(
                    f"Warning: {var.name} has address 0 — check A2L ECU_ADDRESS / ELF"
                )
            items.append((var, tag))
        added = model.add_variables(items)
        self._sync_poller_vars()
        tab = "DAQ" if model is self._daq_watch_model else "Polling"
        self._append_log(f"Added {added} variable(s) to {tab} watch list")

    @Slot()
    def _add_selected_to_watch(self) -> None:
        vars_ = self.symbols.selected_variables()
        if not vars_:
            QMessageBox.information(self._dialog_parent(), "No selection", "Select rows in the symbol list.")
            return
        self._add_variables_to_watch(vars_)

    @Slot()
    def _add_all_filtered_to_watch(self) -> None:
        vars_ = self.symbols.visible_variables()
        if not vars_:
            QMessageBox.information(self._dialog_parent(), "Empty filter", "No symbols in the filtered list.")
            return
        self._add_variables_to_watch(vars_)

    def _remove_watch(self, model: WatchTableModel, table) -> None:
        picked = []
        seen: set[str] = set()
        for index in table.selectionModel().selectedRows():
            for var in model.variables_under(index):
                if var.name not in seen:
                    seen.add(var.name)
                    picked.append(var)
        if not picked:
            return
        if model is self._daq_watch_model and self._daq.is_running:
            self._stop_daq()
            self._append_log("DAQ stopped — watch list changed; Start DAQ again.")
        model.remove_variables(picked)
        if model is self._poll_watch_model:
            self._sync_poller_vars()

    def _clear_poll_watch(self) -> None:
        if self._poller.is_running:
            self._stop_poll()
        self._poll_watch_model.clear()
        self._poll_traces.clear()
        self._sync_poller_vars()

    def _clear_daq_watch(self) -> None:
        if self._daq.is_running:
            self._stop_daq()
        self._daq_watch_model.clear()
        self._daq_traces.clear()

    def _sync_poller_vars(self) -> None:
        # While polling, only expanded groups (+ untagged rows) are read.
        self._poller.set_variables(self.watch.acquire_variables(daq=False))

    def _rebind_watches_from_store(self) -> tuple[int, int]:
        """Refresh Poll/DAQ watch addresses after A2L/ELF reload."""
        u1, m1 = self._poll_watch_model.rebind_from_store(self._store)
        u2, m2 = self._daq_watch_model.rebind_from_store(self._store)
        updated, missing = u1 + u2, m1 + m2
        self._sync_poller_vars()
        # DAQ list was programmed with old addresses — force a clean stop.
        if updated and self._daq.is_running:
            self._stop_daq()
            self._append_log("DAQ stopped — watch addresses changed; Start DAQ again.")
        if updated or missing:
            self._append_log(
                f"Watch rebind: {updated} updated from new symbols"
                + (f", {missing} not found" if missing else "")
            )
        return updated, missing

    def _selected_plot_names(self, model: WatchTableModel, table) -> list[str]:
        """Variable names under the current watch selection (signals or list groups)."""
        picked: list[str] = []
        seen: set[str] = set()
        sm = table.selectionModel()
        if sm is None:
            return picked
        for index in sm.selectedRows():
            for var in model.variables_under(index):
                if var.name not in seen:
                    seen.add(var.name)
                    picked.append(var.name)
        return picked

    def _open_poll_chart(self) -> None:
        self._open_watch_graphic(daq=False)

    def _open_daq_chart(self) -> None:
        self._open_watch_graphic(daq=True)

    def _open_watch_graphic(self, *, daq: bool) -> None:
        """Add selected signals to the single shared Graphic window (no new window)."""
        model = self._daq_watch_model if daq else self._poll_watch_model
        table = self.watch.tbl_daq if daq else self.watch.tbl_poll
        names = self._selected_plot_names(model, table)
        if not names:
            QMessageBox.information(
                self._dialog_parent(),
                "No selection",
                "Select one or more signals (or a list group), then right-click → Graphic.",
            )
            return
        if daq:
            before = set(self._daq_plot_names)
            self._daq_plot_names |= set(names)
            self._daq_plot_snapshot = frozenset(self._daq_plot_names)
            self._daq_record = True
            chart = self._daq_chart
            if chart is None:
                chart = CurveChartDialog(
                    self._daq_traces,
                    title="Graphic",
                    parent=self._dialog_parent(),
                )
                self._daq_chart = chart
            chart.set_monitoring(self._daq.is_running)
            kind = "DAQ"
            added = sorted(set(names) - before)
            total = len(self._daq_plot_names)
        else:
            before = set(self._poll_plot_names)
            self._poll_plot_names |= set(names)
            self._poll_plot_snapshot = frozenset(self._poll_plot_names)
            self._poll_record = True
            chart = self._poll_chart
            if chart is None:
                chart = CurveChartDialog(
                    self._poll_traces,
                    title="Graphic",
                    parent=self._dialog_parent(),
                )
                self._poll_chart = chart
            chart.set_monitoring(self._poller.is_running)
            kind = "Polling"
            added = sorted(set(names) - before)
            total = len(self._poll_plot_names)
        chart.setWindowTitle("Graphic")
        chart.sync_series_list()
        raise_window(chart)
        if added:
            self._append_log(
                f"Graphic: added {len(added)} {kind} signal(s) "
                f"({', '.join(added[:5])}{'…' if len(added) > 5 else ''}); "
                f"now {total} series"
            )
        else:
            self._append_log(f"Graphic: {kind} selection already plotted ({total} series)")

    @Slot(int)
    def _on_tab_changed(self, index: int) -> None:
        _ = index
        label = "DAQ" if self.watch.active_is_daq() else "Polling"
        self.statusBar().showMessage(f"Active tab: {label}", 2000)

    # --- Poll / DAQ / write ----------------------------------------------------

    @Slot()
    def _start_poll(self) -> None:
        if self._daq.is_running:
            QMessageBox.information(self._dialog_parent(), "DAQ running", "Stop DAQ before starting polling (same XCP session)."
            )
            return
        if not self._poll_watch_model.variables():
            QMessageBox.information(self._dialog_parent(), "Empty watch", "Add variables on the Polling tab.")
            return
        if not self.watch.acquire_variables(daq=False):
            QMessageBox.information(
                self._dialog_parent(),
                "Nothing to poll",
                "Expand at least one list group (right-click → Expand all, or click a group).\n"
                "Collapsed groups are not acquired and do not use the bus.",
            )
            return
        self._ensure_xcp_then(self._start_poll_impl)

    def _handle_zero_address_watch(
        self,
        model: WatchTableModel,
        *,
        kind: str,
        variables: list | None = None,
    ) -> bool:
        """Offer remove / resolve-from-ELF / cancel. Return True if start must abort."""
        check = list(variables) if variables is not None else model.variables()
        bad = [v for v in check if getattr(v, "address", 0) == 0]
        if not bad:
            return False
        names = [v.name for v in bad]
        preview = "\n".join(names[:12])
        more = f"\n… and {len(names) - 12} more" if len(names) > 12 else ""
        box = QMessageBox(self._dialog_parent())
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(f"Cannot start {kind}")
        box.setText(
            f"{len(bad)} symbol(s) have address 0.\n\n{preview}{more}"
        )
        box.setInformativeText(
            "Remove them from the watch and continue, resolve addresses from an ELF, "
            "or cancel."
        )
        btn_remove = box.addButton(
            "Remove from watch", QMessageBox.ButtonRole.AcceptRole
        )
        btn_resolve = box.addButton(
            "Resolve from ELF", QMessageBox.ButtonRole.ActionRole
        )
        btn_cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked is btn_remove:
            model.remove_variables(bad)
            if model is self._poll_watch_model:
                self._sync_poller_vars()
            self._append_log(
                f"Removed {len(bad)} zero-address symbol(s) from {kind} watch"
            )
            if not model.variables():
                QMessageBox.information(
                    self._dialog_parent(),
                    f"Cannot start {kind}",
                    "Watch is empty after removing address-0 symbols.",
                )
                return True
            return False
        if clicked is btn_resolve:
            self._append_log(
                f"{kind} start deferred — resolve address-0 symbols from ELF, then Start again"
            )
            self._resolve_from_elf()
            return True
        return True

    def _start_poll_impl(self) -> None:
        vars_ = self.watch.acquire_variables(daq=False)
        if self._handle_zero_address_watch(
            self._poll_watch_model, kind="Polling", variables=vars_
        ):
            return
        vars_ = self.watch.acquire_variables(daq=False)
        if not vars_:
            QMessageBox.information(
                self._dialog_parent(),
                "Nothing to poll",
                "No expanded symbols left to poll.",
            )
            return
        self._poller.set_interval_ms(self.watch.spn_poll.value())
        self._poller.set_variables(vars_)
        try:
            self._poller.start()
            self._refresh_link_ui()
            if self._poll_chart is not None:
                self._poll_chart.set_monitoring(True)
            self._append_log(
                f"Poll started @ {self.watch.spn_poll.value()} ms "
                f"({len(vars_)} symbol(s); collapsed groups skipped)"
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self._dialog_parent(), "Poll failed", str(exc))

    @Slot()
    def _stop_poll(self) -> None:
        was = self._poller.is_running
        self._poller.stop()
        self._refresh_link_ui()
        if self._poll_chart is not None:
            self._poll_chart.set_monitoring(False)
        if was:
            self._append_log("Poll stopped")

    @Slot()
    def _start_daq(self) -> None:
        if self._poller.is_running:
            QMessageBox.information(self._dialog_parent(), "Polling running", "Stop polling before starting DAQ (same XCP session)."
            )
            return
        if not self._daq_watch_model.variables():
            QMessageBox.information(self._dialog_parent(), "Empty watch", "Add variables on the DAQ tab.")
            return
        if not self.watch.acquire_variables(daq=True):
            QMessageBox.information(
                self._dialog_parent(),
                "Nothing to acquire",
                "Expand at least one list group (right-click → Expand all, or click a group).\n"
                "Collapsed groups are not acquired and do not use the bus.",
            )
            return
        if self._diag_uds_rx_overlaps_xcp_slave():
            QMessageBox.warning(self._dialog_parent(),
                "CAN ID overlap",
                "Diagnostic Console Resp ID matches XCP Slave RX ID.\n"
                "Stop Diagnostic Console traffic or change Resp ID before DAQ — "
                "UDS frames would be parsed as DTO.",
            )
            return
        self._ensure_xcp_then(self._start_daq_impl)

    def _diag_uds_rx_overlaps_xcp_slave(self) -> bool:
        """True when Diag Resp ID == XCP slave ID (shared RX corrupts DAQ/UDS)."""
        diag = getattr(self, "_diag_console", None)
        if diag is None:
            return False
        # Visible OR mid-request — hidden-but-busy still shares the RX ID.
        busy = bool(getattr(diag, "_busy", False))
        if not diag.isVisible() and not busy:
            return False
        try:
            xcp_rx = parse_can_id(self.connection.collect_connection().slave_can_id)
            diag_rx = parse_can_id(diag.edt_rx.text())
        except (TypeError, ValueError, AttributeError):
            return False
        return xcp_rx == diag_rx

    def _start_daq_impl(self, *, _retried: bool = False) -> None:
        vars_ = self.watch.acquire_variables(daq=True)
        if self._handle_zero_address_watch(
            self._daq_watch_model, kind="DAQ", variables=vars_
        ):
            return
        vars_ = self.watch.acquire_variables(daq=True)
        if not vars_:
            QMessageBox.information(
                self._dialog_parent(),
                "Nothing to acquire",
                "No expanded symbols left for DAQ.",
            )
            return
        self._apply_daq_timeout_from_ui()
        try:
            layout = self._daq.configure_and_start(
                vars_,
                event_channel=self.watch.spn_event.value(),
                prescaler=self.watch.spn_prescaler.value(),
                timestamp=self.watch.chk_daq_timestamp.isChecked(),
            )
            self._refresh_link_ui()
            if self._daq_chart is not None:
                self._daq_chart.set_monitoring(True)
            ts_note = (
                f", ts={layout.timestamp_size}B"
                if layout.timestamp_size
                else (", ts=off" if self.watch.chk_daq_timestamp.isChecked() else "")
            )
            res = self.connection.collect_resilience()
            self._append_log(
                f"DAQ started — {len(vars_)} symbol(s), {len(layout.odts)} ODT(s), "
                f"event={self.watch.spn_event.value()}, "
                f"id_type={layout.identification_field_type}{ts_note}, "
                f"dto_silence={res.daq_dto_timeout_ms}ms "
                "(collapsed groups skipped)"
            )
        except TimeoutError as exc:
            logger.exception("DAQ start failed")
            try:
                self._daq.stop()
            except Exception:  # noqa: BLE001
                logger.debug("DAQ stop after start failure failed", exc_info=True)
            self._master.mark_session_lost()
            self._refresh_link_ui()
            if not _retried and self._transport.is_open:
                self._append_log(
                    "XCP session dead during DAQ setup — CONNECT again and retry…"
                )
                self._ensure_xcp_then(
                    lambda: self._start_daq_impl(_retried=True)
                )
                return
            QMessageBox.critical(self._dialog_parent(), "DAQ failed", str(exc))
            self._append_log(f"DAQ ERROR: {exc}")
        except Exception as exc:  # noqa: BLE001
            logger.exception("DAQ start failed")
            QMessageBox.critical(self._dialog_parent(), "DAQ failed", str(exc))
            self._append_log(f"DAQ ERROR: {exc}")
            try:
                self._daq.stop()
            except Exception:  # noqa: BLE001
                logger.debug("DAQ stop after start failure failed", exc_info=True)
            self._master.mark_session_lost()
            self._refresh_link_ui()

    @Slot()
    def _stop_daq(self) -> None:
        was = self._daq.is_running
        self._daq.stop()
        self._refresh_link_ui()
        if self._daq_chart is not None:
            self._daq_chart.set_monitoring(False)
        if was:
            self._append_log("DAQ stopped")

    def _write_selected(self, model: WatchTableModel, table) -> None:
        if self._daq.is_running:
            QMessageBox.information(self._dialog_parent(),
                "DAQ running",
                "Stop DAQ before writing. Downloads share the same CTO path as DAQ setup.",
            )
            return
        rows = table.selectionModel().selectedRows()
        if not rows:
            QMessageBox.information(self._dialog_parent(), "No selection", "Select one variable in the watch list.")
            return
        var = model.variable_at(rows[0])
        if var is None:
            QMessageBox.information(self._dialog_parent(), "No selection", "Select one variable, not the group label.")
            return
        if not var.writable:
            kind = var.characteristic_type or var.kind.value
            QMessageBox.warning(self._dialog_parent(),
                "Not writable",
                f"«{var.name}» is not a scalar VALUE characteristic ({kind}).\n"
                "CURVE / MAP / VAL_BLK and MEASUREMENT rows are read-only here "
                "to avoid corrupting calibration blocks.",
            )
            return
        if var.address == 0:
            QMessageBox.warning(self._dialog_parent(), "No address", f"«{var.name}» has address 0.")
            return

        dlg = WriteValueDialog(var, parent=self._dialog_parent())
        if dlg.exec() != WriteValueDialog.DialogCode.Accepted:
            return
        phys = dlg.physical_value()
        self._ensure_xcp_then(lambda m=model, v=var, p=phys: self._write_selected_do(m, v, p))

    def _write_selected_do(self, model: WatchTableModel, var, phys: float) -> None:
        poll_paused = False
        if self._poller.is_running and not self._poller.is_paused:
            self._poller.pause()
            poll_paused = True
            self._append_log("Poll paused for write")
        try:
            raw_num = physical_to_raw(phys, var.conversion)
            if var.datatype.value in {
                "UBYTE", "SBYTE", "UWORD", "SWORD", "ULONG", "SLONG",
                "A_UINT64", "A_INT64", "UNKNOWN",
            }:
                raw_num = int(round(raw_num))
            payload = encode_raw(raw_num, var.datatype, var.size, self._master.little_endian)
            with self._master.exclusive():
                self._master.write_memory(var.address, payload, addr_ext=var.addr_ext)
                back = self._master.read_memory(var.address, var.size, addr_ext=var.addr_ext)
            back_raw = decode_raw(back, var.datatype, self._master.little_endian)
            back_phys = physical_value(back_raw, var.conversion)
            sample = PollSample(
                name=var.name,
                address=var.address,
                raw=back,
                raw_int=back_raw if isinstance(back_raw, (int, float)) else None,
                physical=back_phys,
                unit=var.unit,
                timestamp=time.time(),
            )
            model.update_sample(sample)
            if back != payload:
                info = classify_verify_mismatch(
                    name=var.name,
                    written=payload,
                    readback=back,
                    written_phys=phys,
                    readback_phys=back_phys,
                )
                self._append_log(
                    f"WRITE VERIFY {var.name}: {info.kind.value} — {info.detail}",
                    category=LogCategory.ERROR,
                    level=logging.ERROR,
                )
                QMessageBox.warning(self._dialog_parent(), info.title, info.message())
            else:
                self._append_log(
                    f"WRITE {var.name} phys={phys} → raw={raw_num} "
                    f"bytes={payload.hex()} readback={back_phys}"
                )
                QMessageBox.information(self._dialog_parent(),
                    "Write OK",
                    f"Wrote {var.name}\nPhysical: {phys}\nReadback: {back_phys}",
                )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Write failed")
            info = classify_xcp_error(exc)
            self._append_log(
                f"WRITE ERROR {var.name} [{info.kind.value}]: {exc}",
                category=LogCategory.ERROR,
                level=logging.ERROR,
            )
            QMessageBox.critical(self._dialog_parent(), info.title, info.message())
        finally:
            if poll_paused:
                self._poller.resume()
                self._append_log("Poll resumed after write")

    # --- Samples / log ---------------------------------------------------------

    def _queue_poll_sample(self, sample: object) -> None:
        """Poll thread: keep the latest value; record a curve point if Graphic is open."""
        self._queue_measure_sample(sample, daq=False)

    def _queue_daq_sample(self, sample: object) -> None:
        """DAQ/RX thread: same as poll — do not post one Qt event per signal."""
        self._queue_measure_sample(sample, daq=True)

    def _queue_measure_sample(self, sample: object, *, daq: bool) -> None:
        if not isinstance(sample, PollSample):
            return
        record = self._daq_record if daq else self._poll_record
        names = self._daq_plot_snapshot if daq else self._poll_plot_snapshot
        if (
            record
            and sample.name in names
            and not sample.error
            and isinstance(sample.physical, (int, float))
        ):
            buf = self._daq_traces if daq else self._poll_traces
            buf.append(
                sample.name,
                sample.timestamp,
                float(sample.physical),
                unit=sample.unit or "",
            )
        latest = self._daq_latest if daq else self._poll_latest
        with self._meas_lock:
            latest[sample.name] = sample
            pending = len(self._poll_latest) + len(self._daq_latest)
        # First sample of a burst starts the GUI flush; later ones only overwrite.
        if pending == 1:
            self._bridge.kick_measure.emit()

    @Slot()
    def _ensure_meas_flush(self) -> None:
        if not self._meas_flush.isActive():
            self._meas_flush.start()

    def _sync_plot_record_flags(self) -> None:
        poll_open = (
            self._poll_chart is not None
            and self._poll_chart.isVisible()
            and bool(self._poll_plot_names)
        )
        daq_open = (
            self._daq_chart is not None
            and self._daq_chart.isVisible()
            and bool(self._daq_plot_names)
        )
        self._poll_record = poll_open
        self._daq_record = daq_open

    @Slot()
    def _flush_measure_samples(self) -> None:
        """GUI thread: paint each watched name at most once per tick."""
        self._sync_plot_record_flags()
        with self._meas_lock:
            poll = self._poll_latest
            daq = self._daq_latest
            self._poll_latest = {}
            self._daq_latest = {}
        if not poll and not daq:
            with self._meas_lock:
                idle = not self._poll_latest and not self._daq_latest
            if idle:
                self._meas_flush.stop()
            return
        for sample in poll.values():
            if isinstance(sample, PollSample):
                self._poll_watch_model.update_sample(sample)
        for sample in daq.values():
            if isinstance(sample, PollSample):
                self._daq_watch_model.update_sample(sample)

    @Slot(object)
    def _on_poll_sample(self, sample: object) -> None:
        # Kept for the bridge; live traffic goes through _queue_poll_sample.
        if isinstance(sample, PollSample):
            self._poll_watch_model.update_sample(sample)

    @Slot(object)
    def _on_daq_sample(self, sample: object) -> None:
        if isinstance(sample, PollSample):
            self._daq_watch_model.update_sample(sample)

    @Slot(str)
    def _on_error(self, message: str) -> None:
        lower = message.lower()
        if "reconnect" in lower or "link lost" in lower or "cto" in lower or "daq rebuild" in lower:
            cat = LogCategory.XCP
            level = logging.WARNING
        elif "error" in lower or "fail" in lower:
            cat = LogCategory.ERROR
            level = logging.ERROR
        else:
            cat = LogCategory.XCP
            level = logging.WARNING
        self._append_log(message, category=cat, level=level)
        if "reconnect" in lower or "link lost" in lower or "daq rebuild" in lower:
            self.statusBar().showMessage(message, 5000)
