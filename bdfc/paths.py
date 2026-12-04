"""Shared filesystem locations.

HOME / DB_PATH / CACHE_DIR are resolved at *access* time from env (BDFC_HOME, BDFC_DB), so tests
that set BDFC_HOME after import still get a tmp dir. Use `paths.CACHE_DIR`, not `from .paths import CACHE_DIR`.
"""
import os
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
REF_DIR = REPO / "data" / "ref"     # reference lists, committed
SEED_DIR = REPO / "data" / "seed"   # seed lists for recall testing, committed
OUT_DIR = REPO / "data" / "out"     # final outputs, committed (private repo)
SCHEMA = REPO / "schema.sql"


def _home() -> Path:
    return Path(os.environ.get("BDFC_HOME", REPO))


def __getattr__(name: str):
    if name == "HOME":
        return _home()
    if name == "DB_PATH":
        return Path(os.environ.get("BDFC_DB", _home() / "data" / "census.db"))
    if name == "CACHE_DIR":
        return _home() / "cache"        # compressed page text + links (gitignored)
    raise AttributeError(name)
