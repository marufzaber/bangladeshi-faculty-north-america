# Bangladeshi Professors in the USA and Canada: 1,420 Bangladeshi-Origin Faculty

A public, evidence-backed list of **1,420 Bangladeshi-origin professors and faculty** at **554 universities** in the United States and Canada (1,298 in the US, 122 in Canada), compiled from public university web pages in November–December 2026. It covers Bangladeshi-American and Bangladeshi-Canadian academics in engineering, computer science, medicine, the sciences, business and the social sciences, including alumni of BUET, the University of Dhaka and other Bangladeshi universities.

**→ [Browse by department](departments/README.md) · [Browse the full list](data/browse/) · [Download faculty.csv](data/faculty.csv) · [US universities ranked](data/us_universities.csv) · [How it was built](METHODOLOGY.md) · [Request a correction or removal](CORRECTIONS.md)**

Every row links to the public page (`evidence_url`) that supports it, so anyone can check it.

## Browse by department

- [Engineering](departments/engineering.md) (406)
- [Computer Science](departments/computer-science.md) (326)
- [Medicine and Health Sciences](departments/medicine-and-health.md) (193)
- [Natural Sciences (Physics, Chemistry, Biology, Mathematics, ...)](departments/natural-sciences.md) (176)
- [Business, Economics and Finance](departments/business.md) (124)
- [Social Sciences](departments/social-sciences.md) (95)
- [Humanities](departments/humanities.md) (27)
- [Education and Law](departments/education-and-law.md) (9)
- [Other Fields](departments/other-fields.md) (64)

## At a glance

| | |
|---|---|
| Faculty | **1,420** (1,298 in the US, 122 in Canada) |
| Universities | 554 |
| Tenure-track / tenured professors | 1,226 |
| Research, clinical or teaching professors and full-time lecturers | 194 |

## US universities with the most Bangladeshi-origin faculty

| Rank | University | State | Faculty |
|---:|---|---|---:|
| 1 | The University of Texas at Arlington | Texas | 15 |
| 2 | University of New Mexico-Main Campus | New Mexico | 13 |
| 3 | Pennsylvania State University-Main Campus | Pennsylvania | 12 |
| 3 | University of South Carolina-Columbia | South Carolina | 12 |
| 5 | Kennesaw State University | Georgia | 11 |
| 5 | Texas A&M University-College Station | Texas | 11 |
| 5 | Texas State University | Texas | 11 |
| 5 | The University of Texas at El Paso | Texas | 11 |
| 5 | University of Missouri-Columbia | Missouri | 11 |
| 10 | Florida International University | Florida | 10 |
| 10 | University of North Carolina at Charlotte | North Carolina | 10 |
| 12 | Auburn University | Alabama | 9 |
| 12 | George Mason University | Virginia | 9 |
| 12 | Lamar University | Texas | 9 |
| 12 | Louisiana State University and Agricultural & Mechanical College | Louisiana | 9 |
| 12 | The University of Texas at Dallas | Texas | 9 |
| 12 | University of Houston | Texas | 9 |
| 12 | University of Wisconsin-Green Bay | Wisconsin | 9 |
| 12 | Wayne State University | Michigan | 9 |
| 20 | North Carolina A & T State University | North Carolina | 8 |
| 20 | Tennessee State University | Tennessee | 8 |
| 20 | Texas A & M International University | Texas | 8 |
| 20 | Texas Tech University | Texas | 8 |
| 20 | The University of Alabama | Alabama | 8 |
| 20 | The University of Texas at Tyler | Texas | 8 |
| 20 | University of Alabama at Birmingham | Alabama | 8 |
| 20 | University of South Florida | Florida | 8 |

The full ranking of all 511 US universities is in [`data/us_universities.csv`](data/us_universities.csv). Universities with equal counts share a rank. Counts are what public pages show: universities that block automated access are under-counted (see [Limits](#limits)).

## Charts

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/undergrad-top10-dark.svg">
  <img src="charts/undergrad-top10-light.svg" alt="Top 10 Bangladeshi universities for the undergraduate degree, led by Bangladesh University of Engineering and Technology (396), University of Dhaka (315), Khulna University of Engineering and Technology (61)" width="760">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/university-type-dark.svg">
  <img src="charts/university-type-light.svg" alt="Pie chart: US R1 (very high research) 41%, US R2 (high research) 19%, Other US universities 31%, Canada U15 (research-intensive) 3%, Other Canadian universities 5%" width="760">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/rank-dark.svg">
  <img src="charts/rank-light.svg" alt="Pie chart: Assistant Professor 49%, Associate Professor 16%, Full Professor (incl. chairs, distinguished) 22%, Research / clinical / teaching professor 14%" width="760">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/field-dark.svg">
  <img src="charts/field-light.svg" alt="Faculty by field, led by Engineering (406), Computer Science (326)" width="760">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/states-top10-dark.svg">
  <img src="charts/states-top10-light.svg" alt="Top 10 states and provinces, led by Texas (188), New York (65), California (58)" width="760">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/undergrad-public-top10-dark.svg">
  <img src="charts/undergrad-public-top10-light.svg" alt="Top 10 Bangladeshi public universities for the undergraduate degree, led by Bangladesh University of Engineering and Technology (396), University of Dhaka (315)" width="760">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/undergrad-private-top10-dark.svg">
  <img src="charts/undergrad-private-top10-light.svg" alt="Top 10 Bangladeshi private universities for the undergraduate degree, led by North South University (19), Ahsanullah University of Science and Technology (16), BRAC University (14)" width="760">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/undergrad-medical-top10-dark.svg">
  <img src="charts/undergrad-medical-top10-light.svg" alt="Top 10 Bangladeshi medical and dental colleges, led by Dhaka Medical College (23)" width="760">
</picture>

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

## Limits

- **It is incomplete.** Many universities block automated access to their faculty directories, so coverage is uneven. Some large universities are only partly covered. Checks against known names suggest the list holds roughly three quarters of the people it should.
- **It is a snapshot.** People move and retire; the list is not refreshed automatically.
- **Errors are possible.** Each row links to its evidence page, but pages can be outdated or misread. Please report anything wrong.

## Corrections and removal

If you are listed and want your entry corrected or removed, or you see an error, please see [CORRECTIONS.md](CORRECTIONS.md). Removal requests from the person listed are honoured without question. You can also email **marufhzaber@gmail.com** to be removed.

## The code

The pipeline that built the list is included, so the method can be inspected and re-run:

| Path | What it does |
|---|---|
| [`docs/SPEC.md`](docs/SPEC.md) | The project specification: scope, definitions, acceptance criteria and crawl rules, plus the internal build plan as written |
| [`bdfc/institutions/`](bdfc/institutions/) | Builds the list of ~2,480 US and Canadian institutions (IPEDS, Carnegie classification, ROR, Universities Canada) |
| [`bdfc/crawler/`](bdfc/crawler/) | Polite crawler core: robots.txt, per-host rate limits, page cache, TLS intermediate fetching |
| [`bdfc/directories/`](bdfc/directories/) | Finds faculty directories, extracts names, titles and profile links, fetches profiles |
| [`bdfc/keywords/`](bdfc/keywords/) | Scans pages for Bangladeshi institutions, places and degrees |
| [`bdfc/scholarly/`](bdfc/scholarly/) | OpenAlex, ORCID, Wikidata and DBLP sources |
| [`bdfc/verify/`](bdfc/verify/) | Origin and role verification with a supporting quote, checked word for word against the page |
| [`bdfc/merge/`](bdfc/merge/) | Deduplication, enrichment and export |
| [`bdfc/eval/`](bdfc/eval/), [`bdfc/qa/`](bdfc/qa/) | Recall/precision evaluation and data checks |
| [`data/ref/`](data/ref/) | Reference tables: institutions, Bangladeshi universities and colleges (with old names), places, field taxonomy |
| [`scripts/`](scripts/) | Build this public release and its charts |

Requirements: Python 3.12+ (`pip install -e .`, then `bdfc --help`). The verification step calls the [Claude Code](https://claude.com/claude-code) CLI (`claude -p`) and needs a Claude account. The crawl takes days and uses its own database (`schema.sql`); raw crawl data is not part of this repository.

## License

The data (`data/`, `charts/`) is released under [CC BY 4.0](DATA-LICENSE). Please credit this repository if you use it. The code is released under the [MIT License](LICENSE).
