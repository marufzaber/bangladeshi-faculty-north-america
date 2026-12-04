"""Per-site overrides. A module `bdfc/directories/adapters/<inst_id>.py` (with '-' -> '_', e.g.
`US_145637.py`, `CA_waterloo.py`) may define any of:

    REPLACE_DISCOVER = True            # skip generic discovery (default: adapter adds to it)
    def discover(con, inst) -> list[dict]          # [{dir_url, unit?, is_med?}]
    def parse(html, url) -> list[parse.Entry]      # replaces generic parse_listing for this site
    def more_pages(html, url) -> list[str]         # replaces generic pagination detection
    RENDER = True                      # fetch this site's directory pages with headless Chrome
"""
from __future__ import annotations

import importlib
import re
from types import ModuleType

_cache: dict[str, ModuleType | None] = {}


def module_name(inst_id: str) -> str:
    return re.sub(r"\W", "_", inst_id)


def get(inst_id: str) -> ModuleType | None:
    if inst_id not in _cache:
        try:
            _cache[inst_id] = importlib.import_module(f"{__name__}.{module_name(inst_id)}")
        except ModuleNotFoundError as e:
            if e.name != f"{__name__}.{module_name(inst_id)}":
                raise
            _cache[inst_id] = None
    return _cache[inst_id]
