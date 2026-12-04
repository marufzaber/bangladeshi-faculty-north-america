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

**By field**

| Field | Professors |
|---|---|
| Engineering | 354 |
| Computer Science | 278 |
| Medicine & Health | 163 |
| Natural Sciences | 152 |
| Business | 111 |
| Social Sciences | 74 |
| Humanities | 25 |
| Other / Education / Law | 89 |

**Most common undergraduate universities** (High-confidence rows)

| Bangladeshi university | Professors |
|---|---|
| Bangladesh University of Engineering and Technology (BUET) | 331 |
| University of Dhaka | 271 |
| Khulna University of Engineering and Technology (KUET) | 59 |
| Jahangirnagar University | 36 |
| Shahjalal University of Science and Technology | 35 |
| Bangladesh Agricultural University | 28 |
| University of Rajshahi | 25 |
| Khulna University | 23 |
| Chittagong University of Engineering and Technology (CUET) | 23 |
| Rajshahi University of Engineering and Technology (RUET) | 22 |

## Who is included

A person is listed when **both** hold:

1. **They are a professor** at a US or Canadian university or college: any title containing "Professor" (Assistant, Associate, Full, Distinguished, endowed chairs, and Research, Clinical or Teaching Professor). Emeriti, adjuncts, instructors, lecturers, visiting faculty and postdocs are not included.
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

## License

The data is released under [CC BY 4.0](LICENSE). Please credit this repository if you use it.
