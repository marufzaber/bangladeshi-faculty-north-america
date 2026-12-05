#!/usr/bin/env python3
"""Per-department pages of the public list: departments/README.md (index of fields) and one page per field
(departments/<slug>.md), each grouped by department. Reads the full-column copy of the published rows
(data/work/public_full.csv, written by build_public.py). Usage: public_departments.py <public repo dir>"""
import csv, re, sys
from collections import Counter, defaultdict
from pathlib import Path

HOME = Path(__file__).resolve().parent.parent
FIELDS = [  # (field values, page title, slug)
    (("Engineering",), "Engineering", "engineering"),
    (("Computer Science",), "Computer Science", "computer-science"),
    (("Medicine & Health",), "Medicine and Health Sciences", "medicine-and-health"),
    (("Natural Sciences",), "Natural Sciences (Physics, Chemistry, Biology, Mathematics, ...)", "natural-sciences"),
    (("Business",), "Business, Economics and Finance", "business"),
    (("Social Sciences",), "Social Sciences", "social-sciences"),
    (("Humanities",), "Humanities", "humanities"),
    (("Education", "Law"), "Education and Law", "education-and-law"),
    (("Other", ""), "Other Fields", "other-fields"),
]
MIN_GROUP = 3   # departments with fewer people go under "Other departments"


def norm_dept(d: str) -> str:
    d = " ".join((d or "").split())
    d = re.sub(r"(?i)^(the\s+)?(department|dept\.?|school|division|program|faculty)\s+(of|in)\s+", "", d)
    d = d.replace("&", "and").strip(" ,;-")
    return d[:1].upper() + d[1:] if d else ""


def cell(s: str) -> str:
    return " ".join((s or "").split()).replace("|", "\\|")


def table(rows) -> str:
    out = ["| Name | University | Department | Title | Bangladeshi undergraduate |", "|---|---|---|---|---|"]
    for r in rows:
        url = r["profile_url"] or r["homepage_url"] or r["evidence_url"]
        name = f"[{cell(r['name'])}]({url})" if url else cell(r["name"])
        out.append(f"| {name} | {cell(r['institution'])} | {cell(r['department'])} | {cell(r['title'])} | "
                   f"{cell(r['undergrad_institution'])} |")
    return "\n".join(out)


def anchor(s: str) -> str:
    return re.sub(r"[^a-z0-9 -]", "", s.lower()).strip().replace(" ", "-")


def main(pub: Path) -> int:
    rows = list(csv.DictReader(open(HOME / "data/work/public_full.csv", newline="", encoding="utf-8")))
    total = len(rows)
    out_dir = pub / "departments"
    out_dir.mkdir(exist_ok=True)
    for old in out_dir.glob("*.md"):
        old.unlink()
    index = []
    for values, title, slug in FIELDS:
        sel = [r for r in rows if (r["field"] or "") in values]
        if not sel:
            continue
        groups = defaultdict(list)
        for r in sel:
            groups[norm_dept(r["department"]).casefold()].append(r)
        named = sorted(((k, v) for k, v in groups.items() if k and len(v) >= MIN_GROUP), key=lambda kv: (-len(kv[1]), kv[0]))
        rest = [r for k, v in groups.items() if not k or len(v) < MIN_GROUP for r in v]
        key = lambda r: (r["institution"].casefold(), r["name"].casefold())  # noqa: E731
        us, ca = sum(r["country"] == "US" for r in sel), sum(r["country"] == "CA" for r in sel)
        top_inst = ", ".join(f"{k} ({v})" for k, v in Counter(r["institution"] for r in sel).most_common(3))
        parts = [f"# Bangladeshi-Origin {title} Professors in the US and Canada\n",
                 f"**{len(sel):,} faculty of Bangladeshi origin** in {title.split(' (')[0].lower()} at US and Canadian "
                 f"universities ({us:,} in the US, {ca:,} in Canada), part of the "
                 f"[list of {total:,} Bangladeshi-origin professors](../README.md). Most represented: {top_inst}.\n",
                 "Each name links to the person's official profile page where one is known. "
                 "[All departments](README.md) · [Download the full CSV](../data/faculty.csv) · "
                 "[Request a correction or removal](../CORRECTIONS.md)\n",
                 "## Departments\n"]
        heads = [(norm_dept(v[0]["department"]), v) for _, v in named]
        if rest:
            heads.append(("Other departments" if named else "All departments", rest))
        parts.append("\n".join(f"- [{h}](#{anchor(h)}) ({len(v)})" for h, v in heads) + "\n")
        for h, v in heads:
            parts.append(f"## {h}\n\n{table(sorted(v, key=key))}\n")
        (out_dir / f"{slug}.md").write_text("\n".join(parts), encoding="utf-8")
        index.append((title, slug, len(sel), [h for h, _ in heads[:4] if h != "Other departments"]))
    idx = ["# Bangladeshi-Origin Professors by Department\n",
           f"The {total:,} Bangladeshi-origin faculty in the [main list](../README.md), grouped by field and department. "
           "Each page lists name, university, department, title and Bangladeshi undergraduate institution.\n",
           "| Field | Faculty | Largest departments |", "|---|---:|---|"]
    idx += [f"| [{t}]({s}.md) | {n:,} | {', '.join(d)} |" for t, s, n, d in index]
    (out_dir / "README.md").write_text("\n".join(idx) + "\n", encoding="utf-8")
    print(f"departments: {len(index)} field pages, {total} faculty")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
