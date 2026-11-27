"""Disk cache for parsed A2L/ELF SymbolStore (skip re-parse when file unchanged)."""

from __future__ import annotations

import hashlib
import logging
import pickle
from pathlib import Path

from xcp_pcan.symbols.types import SymbolStore

logger = logging.getLogger(__name__)

_CACHE_ROOT = Path.home() / ".xcp_pcan"
# Bump a kind's version when its loader output shape changes.
_KIND_VERSION = {
    "elf": 2,  # load_elf skips full DWARF size walk by default
    "a2l": 4,  # AXIS_DESCR dims for CURVE/MAP value tables
}


def _cache_dir(kind: str) -> Path:
    return _CACHE_ROOT / f"{kind}_cache"


def _file_fingerprint(path: Path) -> tuple[str, int, int]:
    st = path.stat()
    resolved = str(path.resolve())
    mtime_ns = getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))
    return resolved, int(mtime_ns), int(st.st_size)


def cache_key(path: Path, *, kind: str = "elf") -> str:
    version = _KIND_VERSION.get(kind, 1)
    resolved, mtime_ns, size = _file_fingerprint(path)
    raw = f"{kind}|v{version}|{resolved}|{mtime_ns}|{size}".encode()
    return hashlib.sha1(raw).hexdigest()


def cache_path_for(path: Path, *, kind: str = "elf") -> Path:
    return _cache_dir(kind) / f"{cache_key(path, kind=kind)}.pkl"


def try_load(path: Path, *, kind: str = "elf") -> SymbolStore | None:
    """Return cached store if fingerprint still matches; else None."""
    try:
        if not path.is_file():
            return None
        if kind not in _KIND_VERSION:
            return None
        cpath = cache_path_for(path, kind=kind)
        if not cpath.is_file():
            return None
        with cpath.open("rb") as fh:
            payload = pickle.load(fh)
        if not isinstance(payload, dict):
            return None
        if payload.get("kind", kind) != kind:
            return None
        if payload.get("version") != _KIND_VERSION[kind]:
            return None
        fp = _file_fingerprint(path)
        if payload.get("fingerprint") != fp:
            return None
        store = payload.get("store")
        if not isinstance(store, SymbolStore):
            return None
        return store
    except Exception:  # noqa: BLE001
        logger.debug("%s cache miss/read failed for %s", kind.upper(), path, exc_info=True)
        return None


def save(path: Path, store: SymbolStore, *, kind: str = "elf") -> None:
    """Write store to cache keyed by current file fingerprint."""
    try:
        if not path.is_file() or kind not in _KIND_VERSION:
            return
        directory = _cache_dir(kind)
        directory.mkdir(parents=True, exist_ok=True)
        cpath = cache_path_for(path, kind=kind)
        payload = {
            "kind": kind,
            "version": _KIND_VERSION[kind],
            "fingerprint": _file_fingerprint(path),
            "store": store,
        }
        tmp = cpath.with_suffix(".tmp")
        with tmp.open("wb") as fh:
            pickle.dump(payload, fh, protocol=pickle.HIGHEST_PROTOCOL)
        tmp.replace(cpath)
        logger.info(
            "%s cache saved: %s (%d symbols)", kind.upper(), path.name, len(store.variables)
        )
    except Exception:  # noqa: BLE001
        logger.warning("%s cache write failed for %s", kind.upper(), path, exc_info=True)
