#!/usr/bin/env python3
"""US universities ranked by number of Bangladeshi-origin faculty in the published list (data/us_universities.csv:
rank, institution, state, type, faculty), most first; equal counts share a rank. Reads the full-column copy of the
published rows (data/work/public_full.csv, written by build_public.py). Usage: public_rankings.py <public repo dir>"""
import csv, io, sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from public_charts import HOME, STATES, inst_by_display_name  # noqa: E402

TYPE = {"R1": "R1", "R2": "R2", "US-other": "Other"}


def main(pub: Path) -> int:
    rows = list(csv.DictReader(open(HOME / "data/work/public_full.csv", newline="", encoding="utf-8")))
    inst = inst_by_display_name()
    n = Counter(r["institution"] for r in rows if r["country"] == "US")
    order = sorted(n.items(), key=lambda kv: (-kv[1], kv[0].casefold()))
    out, rank, prev = [], 0, None
    for i, (name, k) in enumerate(order, 1):
        if k != prev:
            rank, prev = i, k
        ref = inst.get(name, {})
        out.append([rank, name, STATES.get(ref.get("state_prov", ""), ref.get("state_prov", "")),
                    TYPE.get(ref.get("tier", ""), ""), k])
    b = io.StringIO()
    csv.writer(b, lineterminator="\n").writerows([["rank", "institution", "state", "type", "faculty"]] + out)
    (pub / "data").mkdir(parents=True, exist_ok=True)
    (pub / "data/us_universities.csv").write_text(b.getvalue(), encoding="utf-8")
    print(f"us_universities.csv: {len(out)} universities, {sum(n.values())} faculty; top: {order[:3]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
