"""Intel HEX memory image tests."""

from pathlib import Path

from xcp_pcan.calib.intel_hex import MemoryImage, load_intel_hex, save_intel_hex


def test_hex_roundtrip(tmp_path: Path) -> None:
    img = MemoryImage()
    img.write(0x20001000, bytes([0x2C, 0x01]))  # 300 LE u16
    img.write(0x00010000, bytes([0xAA, 0xBB, 0xCC]))
    out = tmp_path / "t.hex"
    save_intel_hex(out, img)
    loaded = load_intel_hex(out)
    assert loaded.read(0x20001000, 2) == bytes([0x2C, 0x01])
    assert loaded.read(0x00010000, 3) == bytes([0xAA, 0xBB, 0xCC])
    assert loaded.read(0x20001000, 3) is None  # sparse hole


def test_hex_checksum_and_ela(tmp_path: Path) -> None:
    img = MemoryImage()
    img.write(0x02002000, bytes([0x2C, 0x01]))
    path = tmp_path / "ela.hex"
    save_intel_hex(path, img)
    loaded = load_intel_hex(path)
    assert loaded.read(0x02002000, 2) == b"\x2c\x01"
