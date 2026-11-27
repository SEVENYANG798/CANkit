"""Calibration compare / merge by characteristic name."""

from __future__ import annotations

from pathlib import Path

from xcp_pcan.calib.compare import (
    CompareStatus,
    apply_item_edit,
    compare_datasets,
    copy_rows,
    edit_row_value,
    merge_selected,
)
from xcp_pcan.calib.extract import empty_calib_set, extract_calib_set
from xcp_pcan.calib.intel_hex import MemoryImage, save_intel_hex

_A2L_A = """\
ASAP2_VERSION 1 60
/begin PROJECT P ""
  /begin MODULE M ""
    /begin COMPU_METHOD CmIdentity "" IDENTICAL "%3.0" ""
    /end COMPU_METHOD
    /begin CHARACTERISTIC abc1 "demo" VALUE CmIdentity 0 10000
      ECU_ADDRESS 0x20001000
      UWORD
    /end CHARACTERISTIC
    /begin CHARACTERISTIC onlyA "a-only" VALUE CmIdentity 0 100
      ECU_ADDRESS 0x20001010
      UWORD
    /end CHARACTERISTIC
  /end MODULE
/end PROJECT
"""

_A2L_B = """\
ASAP2_VERSION 1 60
/begin PROJECT P ""
  /begin MODULE M ""
    /begin COMPU_METHOD CmIdentity "" IDENTICAL "%3.0" ""
    /end COMPU_METHOD
    /begin CHARACTERISTIC abc1 "demo" VALUE CmIdentity 0 10000
      ECU_ADDRESS 0x30002000
      UWORD
    /end CHARACTERISTIC
    /begin CHARACTERISTIC _abc1 "alias unused" VALUE CmIdentity 0 10000
      ECU_ADDRESS 0x30002020
      UWORD
    /end CHARACTERISTIC
    /begin CHARACTERISTIC onlyB "b-only" VALUE CmIdentity 0 100
      ECU_ADDRESS 0x30002030
      UWORD
    /end CHARACTERISTIC
  /end MODULE
/end PROJECT
"""


def _write_pair(
    folder: Path,
    *,
    a2l: str,
    name: str,
    patches: dict[int, bytes],
) -> tuple[Path, Path]:
    a2l_path = folder / f"{name}.a2l"
    hex_path = folder / f"{name}.hex"
    a2l_path.write_text(a2l, encoding="utf-8")
    img = MemoryImage()
    for addr, data in patches.items():
        img.write(addr, data)
    save_intel_hex(hex_path, img)
    return a2l_path, hex_path


def test_compare_same_name_different_address_and_merge(tmp_path: Path) -> None:
    # A: abc1=300 @ 0x20001000; B: abc1=600 @ 0x30002000
    a2l_a, hex_a = _write_pair(
        tmp_path,
        a2l=_A2L_A,
        name="proj_a",
        patches={
            0x20001000: (300).to_bytes(2, "little"),
            0x20001010: (1).to_bytes(2, "little"),
        },
    )
    a2l_b, hex_b = _write_pair(
        tmp_path,
        a2l=_A2L_B,
        name="proj_b",
        patches={
            0x30002000: (600).to_bytes(2, "little"),
            0x30002020: (999).to_bytes(2, "little"),
            0x30002030: (7).to_bytes(2, "little"),
        },
    )
    set_a = extract_calib_set(a2l_a, hex_a, little_endian=True, use_a2l_cache=False)
    set_b = extract_calib_set(a2l_b, hex_b, little_endian=True, use_a2l_cache=False)
    rows = compare_datasets(set_a, set_b)
    by_name = {r.name: r for r in rows}

    abc = by_name["abc1"]
    assert abc.status == CompareStatus.DIFFERENT
    assert abc.mergeable is True
    assert abc.a_addr == 0x20001000
    assert abc.b_addr == 0x30002000
    assert abc.a is not None and abc.a.physical == 300
    assert abc.b is not None and abc.b.physical == 600

    assert by_name["onlyA"].status == CompareStatus.A_ONLY
    assert by_name["onlyA"].mergeable is False
    assert by_name["onlyB"].status == CompareStatus.B_ONLY

    image = set_a.image.clone()
    result = merge_selected(
        rows,
        image,
        little_endian_a=True,
        selected_names={"abc1"},
    )
    assert result.written == 1
    assert result.failed == []
    assert image.read(0x20001000, 2) == (600).to_bytes(2, "little")
    # Untouched A-only value
    assert image.read(0x20001010, 2) == (1).to_bytes(2, "little")


def test_copy_rows_either_direction(tmp_path: Path) -> None:
    a2l_a, hex_a = _write_pair(
        tmp_path,
        a2l=_A2L_A,
        name="copy_a",
        patches={
            0x20001000: (300).to_bytes(2, "little"),
            0x20001010: (1).to_bytes(2, "little"),
        },
    )
    a2l_b, hex_b = _write_pair(
        tmp_path,
        a2l=_A2L_B,
        name="copy_b",
        patches={
            0x30002000: (600).to_bytes(2, "little"),
            0x30002020: (999).to_bytes(2, "little"),
            0x30002030: (7).to_bytes(2, "little"),
        },
    )
    set_a = extract_calib_set(a2l_a, hex_a, little_endian=True, use_a2l_cache=False)
    set_b = extract_calib_set(a2l_b, hex_b, little_endian=True, use_a2l_cache=False)
    rows = compare_datasets(set_a, set_b)
    abc = next(r for r in rows if r.name == "abc1")

    left = set_a.image.clone()
    right = set_b.image.clone()
    to_left = copy_rows(
        [abc],
        to_left=True,
        image_left=left,
        image_right=right,
        little_endian_left=True,
        little_endian_right=True,
    )
    assert to_left.written == 1
    assert left.read(0x20001000, 2) == (600).to_bytes(2, "little")
    assert right.read(0x30002000, 2) == (600).to_bytes(2, "little")
    assert abc.status == CompareStatus.EQUAL

    # Reset B value then copy left → right
    set_a2 = extract_calib_set(a2l_a, hex_a, little_endian=True, use_a2l_cache=False)
    set_b2 = extract_calib_set(a2l_b, hex_b, little_endian=True, use_a2l_cache=False)
    rows2 = compare_datasets(set_a2, set_b2)
    abc2 = next(r for r in rows2 if r.name == "abc1")
    left2 = set_a2.image.clone()
    right2 = set_b2.image.clone()
    to_right = copy_rows(
        [abc2],
        to_left=False,
        image_left=left2,
        image_right=right2,
        little_endian_left=True,
        little_endian_right=True,
    )
    assert to_right.written == 1
    assert right2.read(0x30002000, 2) == (300).to_bytes(2, "little")
    assert abc2.status == CompareStatus.EQUAL


def test_apply_item_edit_value(tmp_path: Path) -> None:
    a2l_a, hex_a = _write_pair(
        tmp_path,
        a2l=_A2L_A,
        name="edit_a",
        patches={
            0x20001000: (300).to_bytes(2, "little"),
            0x20001010: (1).to_bytes(2, "little"),
        },
    )
    set_a = extract_calib_set(a2l_a, hex_a, little_endian=True, use_a2l_cache=False)
    item = set_a.items["abc1"]
    assert edit_row_value(item) == "300"
    err = apply_item_edit(item, "450", set_a.image, little_endian=True)
    assert err is None
    assert item.physical == 450
    assert set_a.image.read(0x20001000, 2) == (450).to_bytes(2, "little")
    # Unit suffix ignored
    err2 = apply_item_edit(item, "12 rpm", set_a.image, little_endian=True)
    assert err2 is None
    assert item.physical == 12


def test_single_side_view_rows(tmp_path: Path) -> None:
    a2l_a, hex_a = _write_pair(
        tmp_path,
        a2l=_A2L_A,
        name="solo",
        patches={
            0x20001000: (300).to_bytes(2, "little"),
            0x20001010: (1).to_bytes(2, "little"),
        },
    )
    set_a = extract_calib_set(a2l_a, hex_a, little_endian=True, use_a2l_cache=False)
    rows = compare_datasets(set_a, empty_calib_set())
    assert len(rows) == 2
    assert all(r.status == CompareStatus.A_ONLY for r in rows)
    assert {r.name for r in rows} == {"abc1", "onlyA"}

    rows_b = compare_datasets(empty_calib_set(), set_a)
    assert all(r.status == CompareStatus.B_ONLY for r in rows_b)


def test_apply_item_edit_when_not_in_hex(tmp_path: Path) -> None:
    """Allow writing a VALUE that was missing from the HEX image."""
    a2l_a, hex_a = _write_pair(
        tmp_path,
        a2l=_A2L_A,
        name="missing_hex",
        patches={
            # only onlyA present; abc1 @ 0x20001000 absent
            0x20001010: (1).to_bytes(2, "little"),
        },
    )
    set_a = extract_calib_set(a2l_a, hex_a, little_endian=True, use_a2l_cache=False)
    item = set_a.items["abc1"]
    assert item.read_ok is False
    assert item.raw is None
    err = apply_item_edit(item, "77", set_a.image, little_endian=True)
    assert err is None
    assert item.read_ok is True
    assert item.physical == 77
    assert set_a.image.read(0x20001000, 2) == (77).to_bytes(2, "little")


def test_underscore_name_match(tmp_path: Path) -> None:
    a2l_a = """\
ASAP2_VERSION 1 60
/begin PROJECT P ""
  /begin MODULE M ""
    /begin COMPU_METHOD CmIdentity "" IDENTICAL "%3.0" ""
    /end COMPU_METHOD
    /begin CHARACTERISTIC Foo "x" VALUE CmIdentity 0 100
      ECU_ADDRESS 0x1000
      UWORD
    /end CHARACTERISTIC
  /end MODULE
/end PROJECT
"""
    a2l_b = """\
ASAP2_VERSION 1 60
/begin PROJECT P ""
  /begin MODULE M ""
    /begin COMPU_METHOD CmIdentity "" IDENTICAL "%3.0" ""
    /end COMPU_METHOD
    /begin CHARACTERISTIC _Foo "x" VALUE CmIdentity 0 100
      ECU_ADDRESS 0x2000
      UWORD
    /end CHARACTERISTIC
  /end MODULE
/end PROJECT
"""
    pa, ha = _write_pair(
        tmp_path, a2l=a2l_a, name="ua", patches={0x1000: (10).to_bytes(2, "little")}
    )
    pb, hb = _write_pair(
        tmp_path, a2l=a2l_b, name="ub", patches={0x2000: (20).to_bytes(2, "little")}
    )
    rows = compare_datasets(
        extract_calib_set(pa, ha, little_endian=True, use_a2l_cache=False),
        extract_calib_set(pb, hb, little_endian=True, use_a2l_cache=False),
    )
    assert len(rows) == 1
    assert rows[0].status == CompareStatus.DIFFERENT
    assert rows[0].mergeable is True
