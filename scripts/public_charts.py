#!/usr/bin/env python3
"""Aggregate charts for the public README (stdlib only, hand-built SVG, light + dark).

Usage: python3 scripts/public_charts.py <public_repo_dir>
Reads data/work/public_full.csv (the published rows, all columns) + data/ref/{institutions,bd_institutions}.csv,
writes <dir>/charts/<name>-{light,dark}.svg and <dir>/charts/aggregates.json (table view).
Palette: dataviz reference palette (validated: 5 adjacent slots pass in light and dark; light
contrast WARN relieved by legends that carry every name + figure).
"""
import csv, json, math, sys
from collections import Counter
from html import escape
from pathlib import Path

HOME = Path(__file__).resolve().parent.parent
FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"
THEME = {
    "light": {"surface": "#fcfcfb", "text": "#0b0b0b", "text2": "#52514e", "axis": "#d6d5d0",
              "bar": "#2a78d6", "series": ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4"]},
    "dark": {"surface": "#1a1a19", "text": "#f0efec", "text2": "#c3c2b7", "axis": "#3a3a38",
             "bar": "#3987e5", "series": ["#3987e5", "#d95926", "#199e70", "#c98500", "#d55181"]},
}
STATES = dict(AL="Alabama", AK="Alaska", AZ="Arizona", AR="Arkansas", CA="California", CO="Colorado", CT="Connecticut",
              DE="Delaware", DC="District of Columbia", FL="Florida", GA="Georgia", HI="Hawaii", ID="Idaho", IL="Illinois",
              IN="Indiana", IA="Iowa", KS="Kansas", KY="Kentucky", LA="Louisiana", ME="Maine", MD="Maryland",
              MA="Massachusetts", MI="Michigan", MN="Minnesota", MS="Mississippi", MO="Missouri", MT="Montana",
              NE="Nebraska", NV="Nevada", NH="New Hampshire", NJ="New Jersey", NM="New Mexico", NY="New York",
              NC="North Carolina", ND="North Dakota", OH="Ohio", OK="Oklahoma", OR="Oregon", PA="Pennsylvania",
              RI="Rhode Island", SC="South Carolina", SD="South Dakota", TN="Tennessee", TX="Texas", UT="Utah",
              VT="Vermont", VA="Virginia", WA="Washington", WV="West Virginia", WI="Wisconsin", WY="Wyoming",
              PR="Puerto Rico", GU="Guam", ON="Ontario", QC="Quebec", BC="British Columbia", AB="Alberta",
              MB="Manitoba", SK="Saskatchewan", NS="Nova Scotia", NB="New Brunswick", NL="Newfoundland and Labrador",
              PE="Prince Edward Island")


def svg_open(w, h, t, title, subtitle):
    return [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" '
            f'font-family="{FONT}" role="img" aria-label="{escape(title)}">',
            f'<rect width="{w}" height="{h}" rx="8" fill="{t["surface"]}"/>',
            f'<text x="24" y="34" font-size="17" font-weight="600" fill="{t["text"]}">{escape(title)}</text>',
            f'<text x="24" y="54" font-size="12.5" fill="{t["text2"]}">{escape(subtitle)}</text>']


def hbar(items, title, subtitle, mode):
    t = THEME[mode]
    w, label_w, top, row, bar_h = 760, 330, 78, 30, 18
    h = top + row * len(items) + 18
    x0, max_w = 24 + label_w + 12, w - (24 + label_w + 12) - 70
    vmax = max(v for _, v in items)
    out = svg_open(w, h, t, title, subtitle)
    out.append(f'<line x1="{x0}" y1="{top - 6}" x2="{x0}" y2="{top + row * len(items) - 6}" stroke="{t["axis"]}" stroke-width="1"/>')
    for i, (name, v) in enumerate(items):
        y = top + i * row
        bw = max(2.0, max_w * v / vmax)
        r = min(4, bw / 2)
        # flat at the baseline, 4px rounded data end
        out.append(f'<path d="M{x0},{y} h{bw - r:.1f} a{r},{r} 0 0 1 {r},{r} v{bar_h - 2 * r} a{r},{r} 0 0 1 -{r},{r} '
                   f'h-{bw - r:.1f} z" fill="{t["bar"]}"><title>{escape(name)}: {v}</title></path>')
        out.append(f'<text x="{x0 - 10}" y="{y + 13.5}" font-size="13" text-anchor="end" fill="{t["text"]}">{escape(name)}</text>')
        out.append(f'<text x="{x0 + bw + 8:.1f}" y="{y + 13.5}" font-size="13" fill="{t["text2"]}">{v:,}</text>')
    out.append("</svg>")
    return "\n".join(out)


def pie(items, title, subtitle, mode):
    t = THEME[mode]
    w, h = 760, 330
    cx, cy, r = 190, 195, 115
    total = sum(v for _, v in items)
    out = svg_open(w, h, t, title, subtitle)
    a0 = -math.pi / 2
    for i, (name, v) in enumerate(items):
        a1 = a0 + 2 * math.pi * v / total
        large = 1 if a1 - a0 > math.pi else 0
        x0, y0 = cx + r * math.cos(a0), cy + r * math.sin(a0)
        x1, y1 = cx + r * math.cos(a1), cy + r * math.sin(a1)
        out.append(f'<path d="M{cx},{cy} L{x0:.2f},{y0:.2f} A{r},{r} 0 {large} 1 {x1:.2f},{y1:.2f} Z" '
                   f'fill="{t["series"][i]}" stroke="{t["surface"]}" stroke-width="2" stroke-linejoin="round">'
                   f'<title>{escape(name)}: {v} ({100 * v / total:.0f}%)</title></path>')
        a0 = a1
    lx, ly = 360, 120
    for i, (name, v) in enumerate(items):
        y = ly + i * 34
        out.append(f'<rect x="{lx}" y="{y - 11}" width="14" height="14" rx="3" fill="{t["series"][i]}"/>')
        out.append(f'<text x="{lx + 24}" y="{y + 1}" font-size="14" fill="{t["text"]}">{escape(name)}</text>')
        out.append(f'<text x="{w - 28}" y="{y + 1}" font-size="14" text-anchor="end" fill="{t["text2"]}">'
                   f'{v:,} · {100 * v / total:.0f}%</text>')
    out.append("</svg>")
    return "\n".join(out)


def rank_of(title, role_type):
    s = title.lower()
    if role_type == "research/clinical/teaching":
        return "Research / clinical / teaching professor"
    if "assistant prof" in s or "professeur adjoint" in s or "professeure adjointe" in s:
        return "Assistant Professor"
    if "associate prof" in s or "professeur agrégé" in s or "professeure agrégée" in s:
        return "Associate Professor"
    return "Full Professor (incl. chairs, distinguished)"


def inst_by_display_name() -> dict:
    """institutions.csv rows by the name the export shows. Same-name schools are shown with their state or province,
    e.g. 'Lincoln University (MO)', 'York University (ON)': those keys point at the row with that state_prov."""
    refs = list(csv.DictReader(open(HOME / "data/ref/institutions.csv", encoding="utf-8")))
    out = {r["name"]: r for r in refs}
    for r in refs:
        out.setdefault(f'{r["name"]} ({r["state_prov"]})', r)
        out[f'{r["name"]} ({r["state_prov"]})'] = r
    return out


def main(pub: Path) -> int:
    # full-column copy of exactly the published rows, written by build_public.py
    rows = list(csv.DictReader(open(HOME / "data/work/public_full.csv", newline="", encoding="utf-8")))
    inst = inst_by_display_name()
    bdtype = {r["canonical_name"]: r["type"] for r in csv.DictReader(open(HOME / "data/ref/bd_institutions.csv", encoding="utf-8"))}
    bdtype["Bangladesh Institute of Technology"] = "public_university"  # pre-2003 name of KUET/CUET/RUET/DUET
    n = len(rows)
    sub = f"{n:,} Bangladeshi-origin faculty in the US and Canada"

    ug = [r["undergrad_institution"] for r in rows if r["undergrad_institution"] in bdtype]
    ug_all = Counter(ug).most_common(10)
    ug_pub = Counter(u for u in ug if bdtype[u] in ("public_university", "engineering_college")).most_common(10)
    # "Bangladesh University" is left out: in catalog text it is often a truncated "Bangladesh University of
    # Engineering and Technology", so the count can't be trusted
    ug_pri = Counter(u for u in ug if bdtype[u] == "private_university" and u != "Bangladesh University").most_common(10)
    ug_med = Counter(u for u in ug if bdtype[u] in ("medical_college", "dental_college")).most_common(10)
    tier_name = {"R1": "US R1 (very high research)", "R2": "US R2 (high research)", "US-other": "Other US universities",
                 "U15": "Canada U15 (research-intensive)", "CA-other": "Other Canadian universities"}
    tc = Counter(inst[r["institution"]]["tier"] for r in rows if r["institution"] in inst)
    tiers = [(tier_name[k], tc[k]) for k in ("R1", "R2", "US-other", "U15", "CA-other")]
    rk = Counter(rank_of(r["title"], r["role_type"]) for r in rows)
    ranks = [(k, rk[k]) for k in ("Assistant Professor", "Associate Professor", "Full Professor (incl. chairs, distinguished)",
                                   "Research / clinical / teaching professor")]
    fc = Counter(r["field"] for r in rows)
    fields = [(k, v) for k, v in fc.most_common() if k not in ("Other", "Education", "Law")]
    fields.append(("Other (incl. education, law)", fc["Other"] + fc["Education"] + fc["Law"]))
    st = Counter(STATES.get(inst[r["institution"]]["state_prov"], inst[r["institution"]]["state_prov"])
                 for r in rows if r["institution"] in inst).most_common(10)

    charts = {
        "undergrad-top10": ("hbar", ug_all, "Top 10 Bangladeshi universities for their undergraduate degree", sub + " · degree stated"),
        "university-type": ("pie", tiers, "Where they teach, by type of university", sub + " · US Carnegie 2025 / Canada U15"),
        "rank": ("pie", ranks, "Academic rank", sub),
        "field": ("hbar", fields, "Field", sub),
        "states-top10": ("hbar", st, "Top 10 states and provinces", sub),
        "undergrad-public-top10": ("hbar", ug_pub, "Top 10 Bangladeshi public universities (undergraduate)", sub + " · degree stated"),
        "undergrad-private-top10": ("hbar", ug_pri, "Top 10 Bangladeshi private universities (undergraduate)", sub + " · degree stated"),
        "undergrad-medical-top10": ("hbar", ug_med, "Top 10 Bangladeshi medical and dental colleges (MBBS / BDS)", sub + " · degree stated"),
    }
    cdir = pub / "charts"
    cdir.mkdir(exist_ok=True)
    for name, (kind, items, title, subtitle) in charts.items():
        for mode in ("light", "dark"):
            svg = (hbar if kind == "hbar" else pie)(items, title, subtitle, mode)
            (cdir / f"{name}-{mode}.svg").write_text(svg, encoding="utf-8")
    (cdir / "aggregates.json").write_text(json.dumps({k: v[1] for k, v in charts.items()}, indent=1), encoding="utf-8")
    print(json.dumps({k: v[1][:3] for k, v in charts.items()}, indent=0)[:1500])
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
