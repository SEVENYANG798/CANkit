"""Name-keyed calibration compare and B→A merge."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from enum import Enum

from xcp_pcan.calib.extract import (
    CalibItem,
    CalibSet,
    format_array_values,
    lookup_item,
)
from xcp_pcan.calib.intel_hex import MemoryImage
from xcp_pcan.symbols.elf_addr_map import normalize_symbol_name
from xcp_pcan.symbols.types import datatype_size, encode_raw, physical_to_raw


class CompareStatus(str, Enum):
    EQUAL = "equal"
    DIFFERENT = "different"
    A_ONLY = "a_only"
    B_ONLY = "b_only"
    INCOMPATIBLE = "incompatible"


@dataclass
class CompareRow:
    name: str
    char_type: str
    status: CompareStatus
    a: CalibItem | None
    b: CalibItem | None
    mergeable: bool

    @property
    def a_addr(self) -> int | None:
        return None if self.a is None else self.a.address

    @property
    def b_addr(self) -> int | None:
        return None if self.b is None else self.b.address


def _phys_close(a: float | int | None, b: float | int | None) -> bool:
    if a is None or b is None:
        return False
    try:
        fa = float(a)
        fb = float(b)
    except (TypeError, ValueError):
        return a == b
    if fa == fb:
        return True
    diff = abs(fa - fb)
    scale = max(abs(fa), abs(fb), 1.0)
    return diff <= 1e-9 * scale or diff <= 1e-12


def _display_value(item: CalibItem | None) -> str:
    if item is None:
        return ""
    if item.size_unknown:
        return "(size unknown)"
    if not item.read_ok or item.raw is None:
        if item.address <= 0:
            return "(no address)"
        return "(not in HEX)"
    if item.char_type == "VALUE" and item.physical is not None:
        unit = item.variable.unit
        text = f"{item.physical}"
        if unit:
            text = f"{text} {unit}"
        return text
    if item.values is not None:
        return format_array_values(item.values, item.dims)
    return item.raw.hex(" ").upper()


def format_row_value(item: CalibItem | None) -> str:
    return _display_value(item)


def edit_row_value(item: CalibItem | None) -> str:
    """Text shown in the cell editor (no unit; full arrays, no truncation)."""
    if item is None:
        return ""
    if item.size_unknown or not item.read_ok or item.raw is None:
        return ""
    if item.char_type == "VALUE" and item.physical is not None:
        return f"{item.physical}"
    if item.values is not None:
        return format_array_values(item.values, item.dims, max_elems=10**9)
    return item.raw.hex(" ").upper()


def _parse_scalar_edit(text: str) -> float:
    token = text.strip().split()[0] if text.strip() else ""
    if not token:
        raise ValueError("empty value")
    return float(token.replace(",", ""))


def _parse_array_edit(text: str) -> list[float | int]:
    raw = text.strip()
    if not raw:
        raise ValueError("empty array")
    if "…" in raw or "..." in raw:
        raise ValueError("truncated array cannot be edited; re-Compare first")
    if not (raw.startswith("[") and raw.endswith("]")):
        raise ValueError("array must look like [1, 2, …]")
    data = ast.literal_eval(raw)

    def _flat(node: object) -> list[float | int]:
        if isinstance(node, (list, tuple)):
            out: list[float | int] = []
            for child in node:
                out.extend(_flat(child))
            return out
        if isinstance(node, bool):
            raise ValueError("invalid number")
        if isinstance(node, (int, float)):
            return [node]
        raise ValueError(f"invalid element: {node!r}")

    return _flat(data)


def _commit_payload(
    item: CalibItem,
    payload: bytes,
    image: MemoryImage,
    *,
    little_endian: bool,
) -> None:
    image.write(item.address, payload)
    item.raw = payload
    item.read_ok = True
    if item.char_type == "VALUE":
        from xcp_pcan.symbols.types import decode_raw, physical_value

        decoded = decode_raw(payload, item.variable.datatype, little_endian=little_endian)
        item.physical = physical_value(decoded, item.variable.conversion)
        item.values = None if item.physical is None else [item.physical]
    else:
        from xcp_pcan.calib.extract import decode_value_table

        item.values = decode_value_table(
            payload,
            item.variable.datatype,
            item.variable.conversion,
            little_endian=little_endian,
        )
        item.physical = item.values[0] if len(item.values) == 1 else None


def apply_item_edit(
    item: CalibItem,
    text: str,
    image: MemoryImage,
    *,
    little_endian: bool,
) -> str | None:
    """Parse edited cell text and write into ``item`` / HEX. None on success."""
    if item.address <= 0 or item.size <= 0 or item.size_unknown:
        return f"{item.name}: not writable"
    try:
        if item.char_type == "VALUE":
            phys = _parse_scalar_edit(text)
            raw_num = physical_to_raw(phys, item.variable.conversion)
            payload = encode_raw(
                raw_num,
                item.variable.datatype,
                item.size,
                little_endian=little_endian,
            )
        else:
            values = _parse_array_edit(text)
            es = datatype_size(item.variable.datatype)
            expected = item.size // es if es > 0 else 0
            if expected <= 0 or len(values) != expected:
                return (
                    f"{item.name}: need {expected} elements, got {len(values)}"
                )
            chunks: list[bytes] = []
            for phys in values:
                raw_num = physical_to_raw(phys, item.variable.conversion)
                chunks.append(
                    encode_raw(
                        raw_num,
                        item.variable.datatype,
                        es,
                        little_endian=little_endian,
                    )
                )
            payload = b"".join(chunks)
            if len(payload) != item.size:
                return f"{item.name}: encoded size mismatch"
    except Exception as exc:  # noqa: BLE001
        return f"{item.name}: {exc}"
    _commit_payload(item, payload, image, little_endian=little_endian)
    return None


def refresh_row_status(row: CompareRow) -> None:
    status, mergeable = _row_status(row.a, row.b)
    row.status = status
    row.mergeable = mergeable


def _values_close(
    a: list[float | int] | None, b: list[float | int] | None
) -> bool:
    if a is None or b is None or len(a) != len(b):
        return False
    return all(_phys_close(x, y) for x, y in zip(a, b, strict=True))


def _row_status(a: CalibItem | None, b: CalibItem | None) -> tuple[CompareStatus, bool]:
    if a is None and b is None:
        return CompareStatus.INCOMPATIBLE, False
    if a is None:
        return CompareStatus.B_ONLY, False
    if b is None:
        return CompareStatus.A_ONLY, False
    if a.size_unknown or b.size_unknown:
        return CompareStatus.INCOMPATIBLE, False
    if not a.read_ok or not b.read_ok or a.raw is None or b.raw is None:
        return CompareStatus.INCOMPATIBLE, False

    a_type = a.char_type
    b_type = b.char_type
    if a_type == "VALUE" and b_type == "VALUE":
        mergeable = a.address > 0 and a.size > 0 and b.physical is not None
        if _phys_close(a.physical, b.physical):
            return CompareStatus.EQUAL, mergeable
        if a.raw == b.raw and a.physical is None and b.physical is None:
            return CompareStatus.EQUAL, mergeable
        return CompareStatus.DIFFERENT, mergeable

    # CURVE / MAP / VAL_BLK: compare decoded arrays when possible, else raw.
    if len(a.raw) != len(b.raw) or a.size != b.size:
        return CompareStatus.INCOMPATIBLE, False
    mergeable = a.address > 0 and a.size == len(b.raw)
    if a.values is not None and b.values is not None:
        if _values_close(a.values, b.values):
            return CompareStatus.EQUAL, mergeable
        return CompareStatus.DIFFERENT, mergeable
    if a.raw == b.raw:
        return CompareStatus.EQUAL, mergeable
    return CompareStatus.DIFFERENT, mergeable


def compare_datasets(set_a: CalibSet, set_b: CalibSet) -> list[CompareRow]:
    names: dict[str, str] = {}  # norm → display name (prefer A's spelling)
    for name in set_a.items:
        names.setdefault(normalize_symbol_name(name).lower(), name)
    for name in set_b.items:
        names.setdefault(normalize_symbol_name(name).lower(), name)

    rows: list[CompareRow] = []
    for norm in sorted(names, key=lambda k: names[k].lower()):
        display = names[norm]
        a = lookup_item(set_a, display)
        b = lookup_item(set_b, display)
        # Prefer A's original name when present.
        if a is not None:
            display = a.name
        elif b is not None:
            display = b.name
        status, mergeable = _row_status(a, b)
        char_type = (
            a.char_type if a is not None else (b.char_type if b is not None else "?")
        )
        rows.append(
            CompareRow(
                name=display,
                char_type=char_type,
                status=status,
                a=a,
                b=b,
                mergeable=mergeable,
            )
        )
    return rows


@dataclass
class MergeResult:
    written: int
    failed: list[str]


def copy_item_value(
    src: CalibItem,
    dst: CalibItem,
    image_dst: MemoryImage,
    *,
    little_endian_dst: bool,
) -> str | None:
    """Copy src's calibration value into dst's HEX image at dst.address.

    VALUE: re-encode using dst datatype/conversion/endian.
    CURVE/MAP/VAL_BLK: require equal byte size, then raw copy.
    On success, updates ``dst`` in-memory fields for UI refresh.
    """
    if dst.address <= 0 or dst.size <= 0 or dst.size_unknown:
        return f"{dst.name}: destination not writable"
    if src.size_unknown or not src.read_ok:
        return f"{src.name}: source has no value"

    payload: bytes | None = None
    if src.char_type == "VALUE" and dst.char_type == "VALUE":
        if src.physical is None:
            return f"{src.name}: no physical value"
        try:
            raw_num = physical_to_raw(src.physical, dst.variable.conversion)
            payload = encode_raw(
                raw_num,
                dst.variable.datatype,
                dst.size,
                little_endian=little_endian_dst,
            )
        except Exception as exc:  # noqa: BLE001
            return f"{dst.name}: encode failed ({exc})"
    else:
        if src.raw is None or len(src.raw) != dst.size:
            return f"{dst.name}: size mismatch ({0 if src.raw is None else len(src.raw)} vs {dst.size})"
        payload = src.raw

    _commit_payload(dst, payload, image_dst, little_endian=little_endian_dst)
    return None


def copy_rows(
    rows: list[CompareRow],
    *,
    to_left: bool,
    image_left: MemoryImage,
    image_right: MemoryImage,
    little_endian_left: bool,
    little_endian_right: bool,
) -> MergeResult:
    """Copy selected compare rows toward left (A) or right (B)."""
    written = 0
    failed: list[str] = []
    for row in rows:
        src = row.b if to_left else row.a
        dst = row.a if to_left else row.b
        if src is None or dst is None:
            direction = "right→left" if to_left else "left→right"
            failed.append(f"{row.name}: cannot copy ({direction}; one side missing)")
            continue
        image = image_left if to_left else image_right
        le = little_endian_left if to_left else little_endian_right
        err = copy_item_value(src, dst, image, little_endian_dst=le)
        if err:
            failed.append(err)
        else:
            refresh_row_status(row)
            written += 1
    return MergeResult(written=written, failed=failed)


def merge_one(row: CompareRow, image_a: MemoryImage, *, little_endian_a: bool) -> str | None:
    """Apply B→A for one row (compat)."""
    if row.a is None or row.b is None:
        return f"{row.name}: not mergeable"
    return copy_item_value(row.b, row.a, image_a, little_endian_dst=little_endian_a)


def merge_selected(
    rows: list[CompareRow],
    image_a: MemoryImage,
    *,
    little_endian_a: bool,
    selected_names: set[str],
) -> MergeResult:
    chosen = [r for r in rows if r.name in selected_names]
    written = 0
    failed: list[str] = []
    for row in chosen:
        err = merge_one(row, image_a, little_endian_a=little_endian_a)
        if err:
            failed.append(err)
        else:
            refresh_row_status(row)
            written += 1
    return MergeResult(written=written, failed=failed)
