"""Intel HEX load / sparse memory image / save."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class MemoryImage:
    """Sparse byte map keyed by absolute linear address."""

    bytes_map: dict[int, int] = field(default_factory=dict)
    source_path: str = ""

    def read(self, addr: int, size: int) -> bytes | None:
        if size <= 0:
            return b""
        out = bytearray(size)
        for i in range(size):
            b = self.bytes_map.get(addr + i)
            if b is None:
                return None
            out[i] = b
        return bytes(out)

    def write(self, addr: int, data: bytes) -> None:
        for i, b in enumerate(data):
            self.bytes_map[addr + i] = int(b) & 0xFF

    def has_range(self, addr: int, size: int) -> bool:
        return all((addr + i) in self.bytes_map for i in range(max(0, size)))

    def clone(self) -> MemoryImage:
        return MemoryImage(bytes_map=dict(self.bytes_map), source_path=self.source_path)


def _checksum(payload: bytes) -> int:
    return ((sum(payload) ^ 0xFF) + 1) & 0xFF


def load_intel_hex(path: str | Path) -> MemoryImage:
    path = Path(path)
    image = MemoryImage(source_path=str(path))
    upper = 0  # bits 31..16 from type 04, or bits 19..4 from type 02 << 4
    base02 = 0
    for lineno, raw in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if not line.startswith(":"):
            raise ValueError(f"{path.name}:{lineno}: not an Intel HEX record")
        try:
            body = bytes.fromhex(line[1:])
        except ValueError as exc:
            raise ValueError(f"{path.name}:{lineno}: invalid hex") from exc
        if len(body) < 5:
            raise ValueError(f"{path.name}:{lineno}: record too short")
        count = body[0]
        if len(body) != 5 + count:
            raise ValueError(f"{path.name}:{lineno}: length mismatch")
        if _checksum(body[:-1]) != body[-1]:
            raise ValueError(f"{path.name}:{lineno}: checksum error")
        offset = (body[1] << 8) | body[2]
        rtype = body[3]
        data = body[4 : 4 + count]
        if rtype == 0x00:  # data
            addr = (upper << 16) | (base02 + offset)
            for i, b in enumerate(data):
                image.bytes_map[addr + i] = b
        elif rtype == 0x01:  # EOF
            break
        elif rtype == 0x02:  # extended segment address
            if count != 2:
                raise ValueError(f"{path.name}:{lineno}: bad ESA length")
            base02 = ((data[0] << 8) | data[1]) << 4
            upper = 0
        elif rtype == 0x04:  # extended linear address
            if count != 2:
                raise ValueError(f"{path.name}:{lineno}: bad ELA length")
            upper = (data[0] << 8) | data[1]
            base02 = 0
        elif rtype in (0x03, 0x05):
            continue
        else:
            raise ValueError(f"{path.name}:{lineno}: unsupported record type {rtype:#x}")
    return image


def save_intel_hex(path: str | Path, image: MemoryImage, *, record_size: int = 16) -> None:
    """Write sparse image as Intel HEX (type 04 + data + EOF)."""
    path = Path(path)
    record_size = max(1, min(32, int(record_size)))
    addrs = sorted(image.bytes_map)
    lines: list[str] = []
    current_upper = None

    def emit(count: int, offset: int, rtype: int, data: bytes) -> None:
        payload = bytes((count, (offset >> 8) & 0xFF, offset & 0xFF, rtype)) + data
        lines.append(":" + payload.hex().upper() + f"{_checksum(payload):02X}")

    i = 0
    n = len(addrs)
    while i < n:
        start = addrs[i]
        upper = (start >> 16) & 0xFFFF
        if upper != current_upper:
            emit(2, 0, 0x04, bytes(((upper >> 8) & 0xFF, upper & 0xFF)))
            current_upper = upper
        # Pack consecutive bytes in the same 64K page, up to record_size.
        chunk = bytearray()
        base = start
        while i < n and len(chunk) < record_size:
            addr = addrs[i]
            if (addr >> 16) != upper:
                break
            if chunk and addr != base + len(chunk):
                break
            if not chunk:
                base = addr
            chunk.append(image.bytes_map[addr])
            i += 1
        emit(len(chunk), base & 0xFFFF, 0x00, bytes(chunk))

    emit(0, 0, 0x01, b"")
    path.write_text("\n".join(lines) + "\n", encoding="ascii")
