"""Trace model DBC signal expand (flattened child rows)."""

from __future__ import annotations

from pathlib import Path

import pytest

from xcp_pcan.trace_log.dbc_decode import DbcDatabase, DecodedSignal
from xcp_pcan.trace_log.types import TraceFrame
from xcp_pcan.ui.trace_viewer_model import TraceViewerModel

_DBC = """\
VERSION ""
NS_ :
BS_:
BU_:
BO_ 274 DemoMsg: 8 Vector__XXX
 SG_ Flag : 0|1@1+ (1,0) [0|1] "" Vector__XXX
 SG_ Temp : 8|8@1+ (1,-40) [0|215] "degC" Vector__XXX
"""


def _frame(idx: int, arb: int, data: bytes) -> TraceFrame:
    return TraceFrame(
        index=idx,
        timestamp=float(idx) * 0.01,
        arbitration_id=arb,
        data=data,
        is_rx=True,
        is_fd=False,
        is_extended=False,
        is_error=False,
        channel="1",
        name="",
    )


@pytest.fixture()
def demo_dbc(tmp_path: Path) -> DbcDatabase:
    path = tmp_path / "demo.dbc"
    path.write_text(_DBC, encoding="utf-8")
    return DbcDatabase(path)


def test_expand_inserts_signal_rows(demo_dbc: DbcDatabase) -> None:
    model = TraceViewerModel()
    frames = [_frame(0, 274, bytes([0x01, 0x50, 0, 0, 0, 0, 0, 0]))]
    model.set_frames(frames)
    model.set_dbc(demo_dbc)
    assert model.rowCount() == 1
    assert model.can_expand(0)
    assert "[+]" in str(model.data(model.index(0, model.name_column())))

    assert model.toggle_expand(0) is True
    assert model.rowCount() == 3  # frame + 2 signals
    assert model.is_signal_row(1)
    assert model.is_signal_row(2)
    assert model.signal_key_at(1) == (274, "Flag")
    assert model.signal_key_at(0) is None
    name1 = model.data(model.index(1, model.name_column()))
    assert isinstance(name1, str) and "Flag" in name1
    assert "[-]" in str(model.data(model.index(0, model.name_column())))

    assert model.toggle_expand(0) is False
    assert model.rowCount() == 1


def test_collapsed_trim_keeps_first_seen_order() -> None:
    model = TraceViewerModel(live_maxlen=5)
    model.set_collapsed(True)

    def fr(idx: int, arb: int) -> TraceFrame:
        return _frame(idx, arb, b"\x11")

    model.append_live_batch([fr(0, 0x454), fr(1, 0x127), fr(2, 0x1B1)])
    assert [model.frame_at(r).arbitration_id for r in range(model.rowCount())] == [
        0x454,
        0x127,
        0x1B1,
    ]
    model.append_live_batch(
        [fr(3, 0x127), fr(4, 0x127), fr(5, 0x127), fr(6, 0x1B1)]
    )
    assert [model.frame_at(r).arbitration_id for r in range(model.rowCount())] == [
        0x454,
        0x127,
        0x1B1,
    ]
    # Lifetime count, not "how many copies remain in the ring".
    assert model.data(model.index(1, 8)) == 4


def test_filter_clears_expand(demo_dbc: DbcDatabase) -> None:
    model = TraceViewerModel()
    model.set_frames([_frame(0, 274, bytes(8))])
    model.set_dbc(demo_dbc)
    model.toggle_expand(0)
    assert model.rowCount() > 1
    model.set_text_filter("nomatch")
    assert model.rowCount() == 0
    model.set_text_filter("")
    assert model.rowCount() == 1
    assert not model.is_expanded(0)


def test_decoded_signal_has_raw_and_comment(demo_dbc: DbcDatabase) -> None:
    fr = _frame(0, 274, bytes([0x01, 0x50, 0, 0, 0, 0, 0, 0]))
    decoded = demo_dbc.decode(fr)
    assert decoded is not None
    assert decoded.signals
    assert all(isinstance(s, DecodedSignal) for s in decoded.signals)
    flag = next(s for s in decoded.signals if s.name == "Flag")
    assert flag.raw is not None
