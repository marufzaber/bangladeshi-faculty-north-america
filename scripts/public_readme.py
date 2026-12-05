#!/usr/bin/env python3
"""Regenerate the top of the public README (numbers, charts, inclusion rules, columns) from
data/stats.json + charts/aggregates.json; keeps everything from '## Limits' on. Usage: public_readme.py <dir>"""
import csv, json, re, sys
from pathlib import Path

pub = Path(sys.argv[1])
st = json.load(open(pub / "data/stats.json")); ag = json.load(open(pub / "charts/aggregates.json"))
n = st['total']; ni = st['institutions']; us = st['country'].get('US', 0); ca = st['country'].get('CA', 0)
tt = st['role_type'].get('tenure-track/tenured', 0); rct = st['role_type'].get('research/clinical/teaching', 0)
pct = lambda items: ", ".join(f"{k} {round(100 * v / sum(x for _, x in items))}%" for k, v in items)
lead = lambda items, k=3: ", ".join(f"{a} ({b})" for a, b in items[:k])
pic = lambda name, alt: (f'<picture>\n  <source media="(prefers-color-scheme: dark)" srcset="charts/{name}-dark.svg">\n'
                         f'  <img src="charts/{name}-light.svg" alt="{alt}" width="760">\n</picture>\n')
s = (pub / "README.md").read_text()
us_rank = list(csv.DictReader(open(pub / "data/us_universities.csv", encoding="utf-8")))
top = [r for r in us_rank if int(r["rank"]) <= 20]
top_us = "| Rank | University | State | Faculty |\n|---:|---|---|---:|\n" + "\n".join(
    f"| {r['rank']} | {r['institution']} | {r['state']} | {r['faculty']} |" for r in top)
n_us_inst = len(us_rank)
dept_index = [(m.group(1), m.group(2), int(m.group(3).replace(",", ""))) for m in re.finditer(
    r"^\| \[(.+?)\]\((.+?)\.md\) \| ([\d,]+) \|", (pub / "departments/README.md").read_text(encoding="utf-8"), re.M)]
head = f"""# Bangladeshi Professors in the USA and Canada: {n:,} Bangladeshi-Origin Faculty

A public, evidence-backed list of **{n:,} Bangladeshi-origin professors and faculty** at **{ni} universities** in the United States and Canada ({us:,} in the US, {ca:,} in Canada), compiled from public university web pages in November–December 2026. It covers Bangladeshi-American and Bangladeshi-Canadian academics in engineering, computer science, medicine, the sciences, business and the social sciences, including alumni of BUET, the University of Dhaka and other Bangladeshi universities.

**→ [Browse by department](departments/README.md) · [Browse the full list](data/browse/) · [Download faculty.csv](data/faculty.csv) · [US universities ranked](data/us_universities.csv) · [How it was built](METHODOLOGY.md) · [Request a correction or removal](CORRECTIONS.md)**

Every row links to the public page (`evidence_url`) that supports it, so anyone can check it.

## Browse by department

""" + "\n".join(f"- [{t}](departments/{sl}.md) ({c:,})" for t, sl, c in dept_index) + f"""

## At a glance

| | |
|---|---|
| Faculty | **{n:,}** ({us:,} in the US, {ca:,} in Canada) |
| Universities | {ni} |
| Tenure-track / tenured professors | {tt:,} |
| Research, clinical or teaching professors and full-time lecturers | {rct:,} |

## US universities with the most Bangladeshi-origin faculty

{top_us}

The full ranking of all {n_us_inst} US universities is in [`data/us_universities.csv`](data/us_universities.csv). Universities with equal counts share a rank. Counts are what public pages show: universities that block automated access are under-counted (see [Limits](#limits)).

## Charts

""" + "\n".join([
    pic("undergrad-top10", "Top 10 Bangladeshi universities for the undergraduate degree, led by " + lead(ag['undergrad-top10'])),
    pic("university-type", "Pie chart: " + pct(ag['university-type'])),
    pic("rank", "Pie chart: " + pct(ag['rank'])),
    pic("field", "Faculty by field, led by " + lead(ag['field'], 2)),
    pic("states-top10", "Top 10 states and provinces, led by " + lead(ag['states-top10'])),
    pic("undergrad-public-top10", "Top 10 Bangladeshi public universities for the undergraduate degree, led by " + lead(ag['undergrad-public-top10'], 2)),
    pic("undergrad-private-top10", "Top 10 Bangladeshi private universities for the undergraduate degree, led by " + lead(ag['undergrad-private-top10'])),
    pic("undergrad-medical-top10", "Top 10 Bangladeshi medical and dental colleges, led by " + lead(ag['undergrad-medical-top10'], 1)),
]) + """
Notes: the undergraduate charts count people whose Bangladeshi undergraduate institution is known. Public universities dominate, so the public top 10 matches the overall top 10. University types follow the US Carnegie 2025 research designations and Canada's U15 group. "Bangladesh University" is left out of the private chart, because in catalog text it is often a truncated "Bangladesh University of Engineering and Technology". The figures behind every chart are in [`charts/aggregates.json`](charts/aggregates.json).

## Who is included

A person is listed when **both** hold:

1. **They hold a faculty position** at a US or Canadian university or college: any title containing "Professor" (Assistant, Associate, Full, Distinguished, endowed chairs, and Research, Clinical or Teaching Professor), plus full-time Lecturer and Research or Teaching Faculty titles. Emeriti, adjuncts, part-time instructors, visiting faculty and postdocs are not included.
2. **A public page shows Bangladeshi origin**: usually an undergraduate (or master's) degree from a Bangladeshi institution; otherwise a statement that they were born or raised in Bangladesh, or, for a small number marked by weaker evidence, an earlier position at a Bangladeshi institution or a listing by a Bangladeshi community organization. Inferences from names alone are never used.

## The data

[`data/faculty.csv`](data/faculty.csv) has one row per person. GitHub can't display a CSV this large as a table, so the same rows are split into parts in [`data/browse/`](data/browse/) that GitHub shows as tables. They are sorted by country, university and name. A blank cell means the information wasn't found on a public page.

| Column | Meaning |
|---|---|
| `name` | Name as shown on the university's page |
| `country` | `US` or `CA` |
| `institution` | University or college |
| `department` | Department or school |
| `title` | Position, as shown on the university's page |
| `profile_url` | Official profile page; otherwise a personal homepage or LinkedIn page |
| `undergrad_institution`, `undergrad_degree` | Undergraduate institution and degree |
| `evidence_url` | The public page that shows the Bangladeshi degree or origin |

"""
(pub / "README.md").write_text(head + s[s.index('## Limits'):])
print("README updated:", n, ni)
