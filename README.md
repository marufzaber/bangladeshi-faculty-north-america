# Bangladeshi-Origin Professors in the US and Canada

A public, evidence-backed list of **1,246 professors of Bangladeshi origin** at **514 universities** in the United States and Canada, compiled from public university web pages in November–December 2026.

**→ [Browse the list](data/browse/) · [Download faculty.csv](data/faculty.csv) · [How it was built](METHODOLOGY.md) · [Request a correction or removal](CORRECTIONS.md)**

Every row links to the public page that supports it and quotes the line that does, so anyone can check it.

## At a glance

| | |
|---|---|
| Professors | **1,246** (1,142 in the US, 104 in Canada) |
| High confidence | 1,150 |
| Medium confidence | 96 |
| Universities | 514 |
| Tenure-track / tenured | 1,077 |
| Research, clinical or teaching professors | 169 |

## Charts

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/undergrad-top10-dark.svg">
  <img src="charts/undergrad-top10-light.svg" alt="Top 10 Bangladeshi universities for their undergraduate degree, led by BUET (334) and the University of Dhaka (271)" width="760">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/university-type-dark.svg">
  <img src="charts/university-type-light.svg" alt="Pie chart: US R1 41%, US R2 19%, other US 32%, Canada U15 3%, other Canada 5%" width="760">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/rank-dark.svg">
  <img src="charts/rank-light.svg" alt="Pie chart: Assistant Professor 51%, Associate 16%, Full 19%, research/clinical/teaching 14%" width="760">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/field-dark.svg">
  <img src="charts/field-light.svg" alt="Professors by field, led by Engineering (354) and Computer Science (278)" width="760">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/states-top10-dark.svg">
  <img src="charts/states-top10-light.svg" alt="Top 10 states and provinces, led by Texas (155), New York (58) and Florida (55)" width="760">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/undergrad-public-top10-dark.svg">
  <img src="charts/undergrad-public-top10-light.svg" alt="Top 10 Bangladeshi public universities for the undergraduate degree" width="760">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/undergrad-private-top10-dark.svg">
  <img src="charts/undergrad-private-top10-light.svg" alt="Top 10 Bangladeshi private universities for the undergraduate degree, led by Ahsanullah University (14), North South University (12) and BRAC University (12)" width="760">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/undergrad-medical-top10-dark.svg">
  <img src="charts/undergrad-medical-top10-light.svg" alt="Top 10 Bangladeshi medical and dental colleges, led by Dhaka Medical College (18)" width="760">
</picture>

Notes: public universities dominate, so the public top 10 matches the overall top 10. University types follow the US Carnegie 2025 research designations and Canada's U15 group. "Bangladesh University" is left out of the private chart, because in catalog text it is often a truncated "Bangladesh University of Engineering and Technology". The figures behind every chart are in [`charts/aggregates.json`](charts/aggregates.json).

## Who is included

A person is listed when **both** hold:

1. **They hold a faculty position** at a US or Canadian university or college: any title containing "Professor" (Assistant, Associate, Full, Distinguished, endowed chairs, and Research, Clinical or Teaching Professor), plus full-time Lecturer and Research or Teaching Faculty titles (49 people). Emeriti, adjuncts, part-time instructors, visiting faculty and postdocs are not included.
2. **A public page shows Bangladeshi origin**: an undergraduate degree (or a master's degree) from a Bangladeshi institution, or a statement that they were born or raised in Bangladesh.

Each row has a **confidence** level:

- **High (1,150):** a public page states the Bangladeshi degree or the Bangladeshi birth or upbringing explicitly, and the quoted text was checked against that page.
- **Medium (96):** the evidence is indirect, for example an earlier position or affiliation at a Bangladeshi institution, or a listing by a Bangladeshi community organization. Treat these as likely but not proven, and check the quoted evidence before relying on one.

Inferences from names alone are never used.

## The data

[`data/faculty.csv`](data/faculty.csv) has one row per person. GitHub can't display a CSV this large as a table, so the same rows are split into parts in [`data/browse/`](data/browse/) that GitHub shows as tables. They are sorted by country, university and name.

| Column | Meaning |
|---|---|
| `name`, `institution`, `country` | Who and where |
| `department`, `field`, `title`, `role_type` | Position, as shown on the university's page |
| `profile_url`, `homepage_url` | Official profile and personal page, when found |
| `undergrad_institution`, `undergrad_degree`, `undergrad_year`, `ms_institution`, `phd_institution`, `phd_year` | Education, when stated |
| `joining_year`, `joining_year_source` | Year they joined (`stated`, or `estimated` from the first publication at the institution) |
| `origin_basis` | `bd_undergrad`, `bd_masters`, `born_raised_bd`, `both`, or `indirect` (Medium rows) |
| `confidence` | `High` or `Medium` (see above) |
| `evidence_url`, `evidence_quote` | The public page and the exact text that supports the row |
| `retrieved_date` | When the page was read |

## Limits

- **It is incomplete.** Many universities block automated access to their faculty directories, so coverage is uneven. Some large universities are only partly covered. Checks against known names suggest the list holds roughly three quarters of the people it should.
- **It is a snapshot.** People move and retire; the list is not refreshed automatically.
- **Errors are possible.** Each row is backed by a quote, but pages can be outdated or misread. Please report anything wrong.

## Corrections and removal

If you are listed and want your entry corrected or removed, or you see an error, please see [CORRECTIONS.md](CORRECTIONS.md). Removal requests from the person listed are honoured without question.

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
