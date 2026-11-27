"""Extract CHARACTERISTIC values from an A2L + Intel HEX pair."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from xcp_pcan.calib.intel_hex import MemoryImage, load_intel_hex
from xcp_pcan.symbols.a2l_loader import load_a2l
from xcp_pcan.symbols.elf_addr_map import normalize_symbol_name
from xcp_pcan.symbols.types import (
    DataType,
    SymbolKind,
    Variable,
    datatype_size,
    decode_raw,
    physical_value,
)


def detect_a2l_little_endian(a2l_path: str | Path) -> bool | None:
    """Return True/False if BYTE_ORDER found, else None (caller picks default).

    ASAP2: MSB_LAST = Intel (little), MSB_FIRST = Motorola (big).
    Prefer ``MOD_COMMON`` / bare ``BYTE_ORDER MSB_*`` — ignore enum labels like
    ``\"BYTE_ORDER_MSB_FIRST\"`` that appear earlier in IF_DATA dictionaries.
    """
    import re

    text = Path(a2l_path).read_text(encoding="utf-8", errors="replace")
    # Real ASAP2 attribute: BYTE_ORDER MSB_LAST|MSB_FIRST (not inside quotes).
    matches = re.findall(
        r'(?i)(?<![\"\w])BYTE_ORDER\s+(MSB_LAST|MSB_FIRST)\b',
        text,
    )
    if matches:
        return matches[0].upper() == "MSB_LAST"
    return None


@dataclass
class CalibItem:
    name: str
    variable: Variable
    raw: bytes | None
    physical: float | int | None
    values: list[float | int] | None = None  # decoded table (flat)
    size_unknown: bool = False
    read_ok: bool = False

    @property
    def char_type(self) -> str:
        return (self.variable.characteristic_type or "").upper() or "?"

    @property
    def address(self) -> int:
        return int(self.variable.address)

    @property
    def size(self) -> int:
        return int(self.variable.size)

    @property
    def dims(self) -> tuple[int, ...]:
        return tuple(self.variable.dims)


def _size_unknown(var: Variable) -> bool:
    ct = (var.characteristic_type or "").upper()
    if ct in {"CURVE", "MAP", "CUBOID", "CUBE_4", "CUBE_5"}:
        if var.dims and var.size == _product(var.dims) * datatype_size(var.datatype):
            return False
        # No axis lengths → cannot trust single-element default size.
        return var.size <= datatype_size(var.datatype)
    return False


def _product(dims: tuple[int, ...] | list[int]) -> int:
    p = 1
    for d in dims:
        p *= max(1, int(d))
    return p


def decode_value_table(
    raw: bytes,
    datatype: DataType,
    conversion,
    *,
    little_endian: bool,
) -> list[float | int]:
    """Decode consecutive elements from a CURVE/MAP/VAL_BLK payload."""
    es = datatype_size(datatype)
    if es <= 0 or not raw:
        return []
    out: list[float | int] = []
    for off in range(0, len(raw) - es + 1, es):
        chunk = raw[off : off + es]
        decoded = decode_raw(chunk, datatype, little_endian=little_endian)
        phys = physical_value(decoded, conversion)
        if phys is None:
            continue
        out.append(phys)
    return out


@dataclass
class CalibSet:
    a2l_path: str
    hex_path: str
    little_endian: bool
    image: MemoryImage
    items: dict[str, CalibItem] = field(default_factory=dict)  # original name → item
    by_norm: dict[str, str] = field(default_factory=dict)  # normalized lower → name


def empty_calib_set(*, little_endian: bool = True) -> CalibSet:
    """Placeholder set for single-side view / compare against nothing."""
    return CalibSet(
        a2l_path="",
        hex_path="",
        little_endian=little_endian,
        image=MemoryImage(),
        items={},
        by_norm={},
    )


def extract_calib_set(
    a2l_path: str | Path,
    hex_path: str | Path,
    *,
    little_endian: bool | None = None,
    use_a2l_cache: bool = True,
) -> CalibSet:
    a2l_path = Path(a2l_path)
    hex_path = Path(hex_path)
    detected = detect_a2l_little_endian(a2l_path)
    le = bool(little_endian) if little_endian is not None else (
        True if detected is None else detected
    )
    store = load_a2l(a2l_path, use_cache=use_a2l_cache)
    image = load_intel_hex(hex_path)
    items: dict[str, CalibItem] = {}
    by_norm: dict[str, str] = {}
    for var in store.variables:
        if var.kind != SymbolKind.CHARACTERISTIC:
            continue
        unknown = _size_unknown(var)
        raw: bytes | None = None
        phys: float | int | None = None
        values: list[float | int] | None = None
        read_ok = False
        if var.address > 0 and var.size > 0 and not unknown:
            raw = image.read(var.address, var.size)
            if raw is not None:
                read_ok = True
                ct = (var.characteristic_type or "").upper()
                if ct == "VALUE":
                    decoded = decode_raw(raw, var.datatype, little_endian=le)
                    phys = physical_value(decoded, var.conversion)
                    if phys is not None:
                        values = [phys]
                else:
                    values = decode_value_table(
                        raw, var.datatype, var.conversion, little_endian=le
                    )
                    if len(values) == 1:
                        phys = values[0]
        item = CalibItem(
            name=var.name,
            variable=var,
            raw=raw,
            physical=phys,
            values=values,
            size_unknown=unknown,
            read_ok=read_ok,
        )
        items[var.name] = item
        key = normalize_symbol_name(var.name).lower()
        # First wins; later aliases still resolve via lookup helper.
        by_norm.setdefault(key, var.name)
    return CalibSet(
        a2l_path=str(a2l_path),
        hex_path=str(hex_path),
        little_endian=le,
        image=image,
        items=items,
        by_norm=by_norm,
    )


def lookup_item(calib: CalibSet, name: str) -> CalibItem | None:
    if name in calib.items:
        return calib.items[name]
    key = normalize_symbol_name(name).lower()
    orig = calib.by_norm.get(key)
    if orig is None:
        return None
    return calib.items.get(orig)


def format_array_values(
    values: list[float | int],
    dims: tuple[int, ...],
    *,
    max_elems: int = 24,
) -> str:
    """Format flat values as ``[…]`` or ``[[…]…]`` with truncation."""

    def _fmt_num(x: float | int) -> str:
        if isinstance(x, float):
            if x.is_integer() and abs(x) < 1e12:
                return str(int(x))
            return f"{x:.6g}"
        return str(x)

    if not values:
        return "[]"
    if len(dims) >= 2 and _product(dims) == len(values):
        rows, cols = int(dims[0]), int(dims[1])
        # ASAP2 MAP often X then Y; store row-major as axis0 × axis1.
        matrix: list[list[str]] = []
        for r in range(rows):
            row_vals = values[r * cols : (r + 1) * cols]
            matrix.append([_fmt_num(v) for v in row_vals])
        flat_n = len(values)
        if flat_n > max_elems:
            # Show first few rows only.
            keep_rows = max(1, max_elems // max(cols, 1))
            shown = matrix[:keep_rows]
            body = ", ".join("[" + ", ".join(r) + "]" for r in shown)
            return f"[{body}, …] ({rows}x{cols})"
        body = ", ".join("[" + ", ".join(r) + "]" for r in matrix)
        return f"[{body}]"
    # 1D / flat
    if len(values) > max_elems:
        head = ", ".join(_fmt_num(v) for v in values[: max_elems // 2])
        return f"[{head}, …] ({len(values)})"
    return "[" + ", ".join(_fmt_num(v) for v in values) + "]"
