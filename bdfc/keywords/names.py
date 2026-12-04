"""Name lexicon score: how much a name looks Bangladeshi. Used ONLY in memory to decide whose CV or
homepage to fetch for a thin profile (SPEC §5). Never store it, log it or use it as evidence
(SPEC criterion 10, INTERFACES ground rule 4).

The lexicon (data/ref/name_lexicon.csv: name, part, weight) covers Muslim, Hindu, Buddhist, Christian and
Indigenous Bangladeshi given names and surnames. `weight` is how Bangladesh-specific a token or spelling
is (Md, Hoque, Bhuiyan, Barua, Chakma ~0.95; Ahmed, Khan, Mohammad ~0.3). Unknown tokens get a weight
from Bangladeshi name endings (-ul, -ur, -uzzaman, -unnesa). Scores combine as 1 - prod(1 - w).
"""
from __future__ import annotations

import csv
import re
from functools import lru_cache
from pathlib import Path

from .. import paths
from .ref import normalize

NAME_THRESHOLD = 0.3   # compare with >=. Calibrated on the pilot: 100% of data/seed/self.csv names pass,
                       # 3.0% of 21,987 pilot listings pass (a pass only costs a CV/homepage fetch).

_TITLES = {"dr", "prof", "professor", "mr", "mrs", "ms", "miss", "sir", "jr", "sr", "ii", "iii", "iv"}
_CREDENTIALS = {"phd", "md", "mph", "mba", "msc", "ms", "ma", "mbbs", "dds", "dmd", "dvm", "rn", "facs", "facp",
                "frcp", "frcs", "frcpc", "faap", "pe", "edd", "jd", "drph", "pharmd", "fache", "dphil", "bsc",
                "fha", "fasn", "fccp", "ieee", "fellow", "do", "bds", "fcps", "mrcp", "mpp"}
_SUFFIX_STOP = {"paul", "raoul", "saul", "abdul", "rasul", "rasool", "arthur", "timur", "mansur", "bahadur",
                "manzur", "nur", "noor", "amadour", "fleur", "salvadur", "babur", "jasur", "anwar"}
_TOKEN = re.compile(r"[A-Za-z']+")


@lru_cache(maxsize=1)
def lexicon() -> dict[str, float]:
    w: dict[str, float] = {}
    with open(Path(paths.REF_DIR) / "name_lexicon.csv", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            k = r["name"].lower()
            w[k] = max(w.get(k, 0.0), float(r["weight"]))
            if "'" in k:
                w[k.replace("'", "")] = max(w.get(k.replace("'", ""), 0.0), float(r["weight"]))
    return w


def _suffix_weight(t: str) -> float:
    if t in _SUFFIX_STOP or len(t) < 5:
        return 0.0
    if re.search(r"(uzzaman|ujjaman|uzzoha|ujjoha|uzzama|ujjama)$", t):
        return 0.9
    if re.search(r"(unnesa|unnessa|unnisa|unnahar|unnaher|unnecha)$", t):
        return 0.85
    if len(t) >= 6 and t.endswith("ul") and t[-3] not in "aeou":
        return 0.75   # Shafiqul, Kamrul, Ashraful, Waliul, Rafiul
    if len(t) >= 6 and t.endswith("ur") and t[-3] not in "aeo":
        return 0.7    # Mizanur, Habibur, Lutfur
    if t.endswith("uddin"):
        return 0.5
    if t.endswith("ullah") and len(t) >= 7:
        return 0.35   # Saifullah, Habibullah (also Pakistani/Afghan)
    if re.search(r"(dipta|ashis|ashish|(?<!n)tosh|endu|anshu|angshu|jit|moy|moyee)$", t):
        return 0.4    # Bengali (BD and West Bengal) given-name endings
    return 0.0


def name_score(name: str | None) -> float:
    """Score in [0, 1]; compare with NAME_THRESHOLD. In memory only, never persist."""
    if not name:
        return 0.0
    name = normalize(name)
    lex = lexicon()
    seen: set[str] = set()
    miss = 1.0
    raw_tokens = _TOKEN.findall(name.replace(".", " "))
    for pos, tok in enumerate(raw_tokens):
        t = tok.strip("'").lower()
        if len(t) < 2 or t in seen or t in _TITLES:
            continue
        # "MD", "PhD" after the name are credentials; "Md" (Mohammad) as a given name is kept.
        if t in _CREDENTIALS and not (t == "md" and (tok == "Md" or pos == 0)):
            continue
        seen.add(t)
        w = lex.get(t)
        if w is None:
            w = _suffix_weight(t)
        miss *= 1.0 - min(w, 0.99)
    return round(1.0 - miss, 4)
