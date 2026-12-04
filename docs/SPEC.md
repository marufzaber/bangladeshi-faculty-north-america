# SPEC: Bangladeshi-origin faculty in the US and Canada (data collection, v1)

Status: draft for Owner's approval · 2026-11-30

## 1. Goal

Produce a one-time, evidence-backed list of professors at US and Canadian universities who are of Bangladeshi origin, with their alma mater, grad schools, current position and joining year. The list is the foundation for visualizations to be built later. Every person on it must have a checkable source.

## 2. Users and their main tasks

| User | Main tasks |
|---|---|
| Owner (only user in v1) | Supply a seed list of known faculty for the recall test; approve the pilot; read and hand-correct the final CSV; later, build charts from it and possibly share it (option B or C, which is not part of v1). |

## 3. Scope

### Definitions
- **Bangladeshi origin:** either (A) an undergraduate degree from a Bangladeshi institution, or (B) public evidence of being born or raised in Bangladesh, whatever their undergrad. MBBS and BDS count as undergraduate degrees. Pre-1971 East Pakistan institutions (e.g. "East Pakistan University of Engineering and Technology", "Ahsanullah Engineering College") count as Bangladeshi.
- **Faculty counted:** any title containing "Professor".
  - `tenure-track/tenured`: Assistant, Associate and Full Professor, Distinguished Professor, endowed or named chairs.
  - `research/clinical/teaching`: Research, Clinical, Teaching Professor, Professor of Practice, and their Assistant and Associate variants.
  - Also `research/clinical/teaching` (Owner, 2026-12-01): titles that say **Research Faculty** or **Teaching Faculty** (e.g. "Research Faculty", "Teaching Faculty", "Senior Research Faculty").
  - Also `research/clinical/teaching` (Owner, 2026-12-01): full-time **Lecturer** titles: "Lecturer", "Senior Lecturer", "Principal Lecturer", "Teaching/Continuing Lecturer", "Lecturer in <field>", "Lecturer with Security of Employment". Not counted: adjunct, visiting, part-time, sessional, guest or affiliate lecturers. Instructors stay excluded.
- **Bangladesh first (Owner, 2026-12-01):** evidence of Bangladesh (degree, institution, birthplace) is looked for first on every page and record. Name patterns only order or prioritize work; they never exclude, skip or stop a person from being checked.
- **Not counted:** emeritus, instructors, adjuncts, visiting faculty, part-time/sessional/guest lecturers, postdocs.

### In scope
- US: all accredited degree-granting four-year institutions, public and private nonprofit (about 2,300, from IPEDS).
- Canada: all Universities Canada member universities (about 97).
- All fields and schools, including medical, dental, nursing, public health, law and business.
- Output fields per person: name, country, institution, department, field, title, role type, profile/website link, LinkedIn link (only when it's already linked from a public page), joining year, undergrad institution and year, MS institution, PhD institution and year, origin basis, confidence, evidence URL and quote, other appointments.
- Recall test against two seed lists: Owner's, and one built from public alumni and diaspora pages.
- Code and data in a private GitHub repo.

### Out of scope (v1)
- Charts and visualizations of any kind (deferred to a later phase).
- Faculty photos and images.
- A website, a hosted app, or public release of the named list.
- An opt-out or corrections process (**required before any shared or public release**).
- Scheduled or automatic refresh. This is a one-time snapshot.
- Community colleges, Canadian colleges and CEGEPs, and for-profit institutions.
- Excluded roles: emeritus, instructors, adjuncts, visiting faculty, part-time/sessional/guest lecturers, postdocs.
- Logging into or scraping LinkedIn, Facebook, X or Google Scholar.
- Paid APIs or services of any kind.
- A nationality check for foreign students who graduated from Bangladeshi institutions (they are counted).
- Storing religion, ethnicity guesses, or name-likelihood scores.

## 4. Acceptance criteria

**Coverage**
1. `institutions.csv` lists every IPEDS institution matching the in-scope filter and every Universities Canada member, each with a crawl status: `done`, `no_directory_found`, `blocked`, or `failed` (with reason).
2. At least 90% of R1 and R2 institutions and at least 90% of the 15 U15 Canadian research universities have status `done`. The overall `done` rate is reported for every other group.
3. Medical-school directories are crawled for every in-scope institution that has a medical school; their status is reported separately.

**Correctness of each row**

4. Every row in `faculty.csv` has `confidence` = `High` or `Medium`, a non-empty `evidence_url`, and an `evidence_quote` that appears word for word in the cached copy of that page. For OpenAlex/ORCID evidence, the cached copy is the stored API record summary (`candidates.source_note`), and `evidence_url` is the person's openalex.org / orcid.org URL.
5. `High` means a CV, bio, ORCID record or other page explicitly names a Bangladeshi undergraduate institution, or a bachelor's or master's degree from a Bangladeshi institution (Owner decision 2026-12-01; origin_basis `bd_masters` when only the master's is Bangladeshi), or says the person was born or raised in Bangladesh. When the person's own text names such a degree next to a strong Bangladeshi institution match, the row is decided by rule without an AI call. `Medium` means indirect evidence: a Bangladeshi affiliation at a Bangladeshi (not international) institution that falls before the PhD / first non-BD position and spans 2+ years; or a faculty post (Lecturer to Professor) at a Bangladeshi university spanning 3+ years. A single-year or single-paper affiliation, employment only at an international body in Bangladesh (icddr,b, Asian University for Women, UN agencies, World Bank, …), or a BD job with no dates is not enough. An unlabelled BD education entry counts as an undergrad degree only if it spans 4+ years (5+ at a medical/dental college). A row that doesn't meet one of these tiers goes to `candidates_unconfirmed.csv`, not `faculty.csv`.
6. No row in `faculty.csv` has an excluded title (emeritus, instructor, adjunct, visiting, part-time/sessional/guest lecturer, postdoc).
7. Every row has `role_type` ∈ {`tenure-track/tenured`, `research/clinical/teaching`} and `origin_basis` ∈ {`bd_undergrad`, `bd_masters`, `born_raised_bd`, `both`, `indirect`}, where `indirect` is used only for Medium rows whose evidence is indirect (e.g. an early Bangladeshi affiliation with no Bangladeshi degree found).
8. `joining_year` is either blank or paired with `joining_year_source` ∈ {`stated`, `estimated`}.
9. Each person appears once. Records found by different methods (ORCID, OpenAlex, directory) are merged, and any extra appointments go in `other_appointments`.
10. No output file contains a religion field, an ethnicity guess, or a name-likelihood score.
11. `linkedin_url` is filled only when the link is found on a public page that doesn't require a login. The run log shows zero requests to linkedin.com, facebook.com, x.com or scholar.google.com.

**Quality checks**

12. **Recall on Owner's seed list ≥ 80%.** `recall_report.md` names every missed person and says why they were missed (institution not crawled, name filter missed them, no evidence found, etc.).
13. Recall on the self-built seed list is reported separately and is not used as the pass bar.
14. A random sample of 50 High and 50 Medium rows is re-checked against their evidence. Precision is ≥ 95% for High and ≥ 75% for Medium, and the results are in `recall_report.md`.
15. **Pilot gate:** before the full run, a pilot (about 20 institutions of mixed types, plus the Owner's seed list) is run and scored. The full run starts only after the Owner says OK.

**Operations**

16. Total money spent is $0: no paid API keys are configured anywhere in the project.
17. **Usage cap (Owner, updated 2026-12-01):** no new AI calls start while the 5-hour plan window is at or above 90% or the Weekly window is at or above 70% (caps in `data/ref/throttle.json`). Every pause and resume is logged with a timestamp and the cap in force.
18. Killing the run and restarting it refetches no cached page and redoes no decision already made.
19. **robots.txt is respected on every domain, including personal-homepage and CV hosts.** Before fetching from a domain, the crawler reads its robots.txt and skips any `Disallow`ed path for its user agent or `*`. If robots.txt asks for a `Crawl-delay` longer than 1 second, the crawler uses that delay; otherwise it waits at least 1 second between requests to the same domain. A page blocked by robots.txt is logged as `robots_disallowed` and never fetched any other way (no cached or archived copies, no mirror sites, no changing the user agent). An institution whose directory is fully disallowed gets the status `blocked`, and the crawler moves on. The crawler sends a fixed, honest user agent naming the project.
19a. Every fetched page is labelled in the log as `directory`, `profile`, `cv` or `homepage`; no other page types are fetched. Every in-scope faculty member's profile is fetched (or logged as `robots_disallowed` or `failed`). CVs and homepages are fetched only for profiles with no degree information whose name matches the lexicon, or for people flagged by OpenAlex or ORCID. `summary.md` reports profiles fetched per institution and the overall total.
19b. Every fetched profile, CV and homepage is keyword-scanned. A test set of pages containing each keyword group (country, a district, a university, a school, SSC/HSC) is all detected, and a page mentioning only "Dhaka" in a research-topic sentence is still passed to AI (not silently confirmed or dropped).
19c. AI is called only for pages with a keyword hit, or for OpenAlex/ORCID candidates. The log shows the number of AI calls next to the number of profiles scanned.
20. `summary.md` reports totals by role type, by country, and High vs Medium, with the snapshot date.
21. Code and data are pushed to a **private** GitHub repo (visibility checked with `gh repo view`), and the README warns that the data contains named personal information.

## 5. Technical decisions

| Decision | Why |
|---|---|
| US institution list from IPEDS (US Dept. of Education), filtered to accredited, degree-granting, four-year, nonprofit; Carnegie class kept as a column | It's the free, authoritative list, and the Carnegie class allows R1/R2 reporting. |
| Canadian list from the Universities Canada member directory | It's the standard definition of "university" in Canada. |
| **Main path: crawl every faculty profile.** For each institution: (1) find the faculty-directory pages through the sitemap, common URL patterns (`/faculty`, `/people`, `/directory`) and department index pages; (2) read the listings to get every faculty member's name, title and profile URL; (3) fetch **every** in-scope faculty member's full profile page. Links to news, events, courses, admissions and other non-faculty pages are never followed. Only compressed page text is stored, not raw HTML, except directory pages and sitemaps, whose raw HTML/XML is kept so listings can be re-parsed without refetching. | Owner's choice. Checks everyone, so it doesn't depend on names or on publishing. About 1M+ profile pages, which is feasible in weeks at polite crawl rates when many universities are crawled at once. |
| **Keyword scan of every profile (no AI).** A plain text search runs over every profile page and every fetched CV or homepage, with these keyword groups: (a) country: Bangladesh, Bangladeshi, Bangla, East Pakistan, and বাংলাদেশ in Bengali script; (b) all 8 divisions and all 64 districts with their spelling variants (Chittagong/Chattogram, Comilla/Cumilla, Barisal/Barishal, Jessore/Jashore, Bogra/Bogura, …); (c) every Bangladeshi university and medical, dental and engineering college, with full names, old names and distinctive abbreviations (BUET, KUET, CUET, RUET, SUST, IUT, NSU, BRAC University, …); (d) well-known Bangladeshi secondary schools and colleges (Notre Dame College, Dhaka College, the cadet colleges, Holy Cross, Viqarunnisa, …) plus the terms SSC and HSC. Ambiguous short forms ("DU", "CU", "RU") match only as full names. Each hit is tagged strong (country, university, school) or weak (a district name that also exists in India, "Bengali"). | Cheap and runs fast, so every profile gets checked without spending AI usage. |
| **AI reads only keyword hits.** Every profile with a hit (plus any linked CV) goes to AI, which decides whether the Bangladesh mention is about the person's origin or education, or merely about their research topic or collaborators, and extracts degrees, title, joining year, an evidence quote and a confidence tier. | Keeps AI work to thousands of pages, not millions, which fits under the 60% plan cap. |
| **CV/homepage follow-up for thin profiles.** When a profile lists no degrees at all, the CV or personal homepage linked from it is fetched only if the person's name looks Bengali (name lexicon), and is then keyword-scanned the same way. | Fetching a million CVs is not affordable; the name check limits the follow-up to likely candidates. |
| **Second source: OpenAlex + ORCID.** OpenAlex authors with any Bangladeshi affiliation whose latest affiliation is an in-scope institution, and ORCID records with a Bangladeshi education entry and US/CA employment. These are matched to crawled profiles, or added as new candidates when the crawl missed them. | Free, structured, catches people whose university profile is thin or whose directory is `blocked`, and cross-checks the crawl. |
| The name lexicon covers Muslim, Hindu, Buddhist and Christian Bangladeshi names (e.g. Barua, Chakma, Gomes, D'Costa, Rozario), not just Muslim and Hindu | The narrower heuristic would systematically miss Bangladeshi minorities. |
| Names are used only to decide whose CV or homepage to fetch, and are never stored or used as evidence | Accuracy, and a safer dataset if it's shared later. |
| Bangladeshi institution list = all UGC-recognized public and private universities, plus medical, dental and engineering colleges, plus historical names and common spelling variants | So that alma-mater matching and keyword scanning don't miss renamed or abbreviated schools. |
| AI extraction (degrees, title, joining year, evidence quote) runs through Claude Code in headless mode on the Owner's plan, with a cheap, fast model wherever it's accurate enough | This keeps the money budget at $0. |
| Usage throttle reads the office usage route before each batch; if that route doesn't expose window percentage, fall back to a fixed per-window call budget tuned in the pilot | Implements the 60% cap. |
| SQLite database + a cache of fetched pages on disk; every stage resumes after a crash | A weeks-long run on a free budget must survive interruptions. |
| One-time run; no refresh feature | Owner's choice. |
| Python; outputs are UTF-8 CSV plus Markdown reports | Simple, and easy to chart later. |
| Private GitHub repo `bd-faculty-census` holding code and data | Owner's choice; versioned and backed up. |

## 6. Risks and open questions

**Risks**
- **Second-generation Bangladeshi-Americans and Bangladeshi-Canadians will be badly undercounted.** They have no Bangladeshi degree, and few bios mention where someone grew up. The B-type count should be read as a lower bound.
- **Many profiles list no education at all.** For those people we depend on the name filter (to fetch a CV) and on OpenAlex/ORCID. Bangladeshi-origin faculty with thin profiles and unusual names can still be missed. The recall test measures this.
- **Research-topic false positives.** Public-health, economics and climate faculty often mention Bangladesh in their research. AI has to tell "studies Bangladesh" from "is from Bangladesh"; the precision check (criterion 14) measures how well it does.
- **Crawl scale.** About 1M+ profile pages. Storage is fine (58 GB free; only compressed text is kept), but crawl time is weeks, and big medical-school directories may hit rate limits.
- **Respecting robots.txt will cost some coverage.** Some universities block crawlers from their directories. Those are reported as `blocked`, not worked around.
- **Directories are messy.** Some are JavaScript-heavy, paginated, or block crawlers. Medical schools have huge rosters, and their titles are inconsistent. Coverage at small colleges will be weaker.
- **Throttled to 60% of the plan, the run may take weeks to a few months.** The pilot will give a real estimate.
- OpenAlex sometimes attaches the wrong affiliation to an author or merges two authors. That's why those records are Medium unless confirmed.
- An estimated joining year (from the first paper at that institution) can be off by a year or two.
- Foreign nationals with Bangladeshi degrees (e.g. Nepali MBBS graduates) are counted as Bangladeshi origin. Owner judged this rare.
- The data names identifiable people next to an inferred origin. Sharing it later needs an opt-out and corrections process first.
- The snapshot goes stale as people move. There is no refresh by design.

**Open questions**
1. Owner's seed list of 20–50 known Bangladeshi-origin faculty (name + institution), mixed across fields, college types and medicine. **Needed before the pilot.**
2. The GitHub CLI must be signed in on this server to create the private repo. This will be checked at build start.
3. Whether the office usage route exposes the plan's window percentage. This will be checked at build start; the fallback is defined above.

## 7. Work split across the room's agents

All 8 agents in the Misc room run on the Owner's Claude plan, so they share **one** 60% usage cap. More agents finish sooner only while there is room under that cap. The throttle is shared: one usage check gates every agent and worker.

**Phase 1: build (in parallel, after spec approval).** Connsier coordinates. Before anyone starts, Connsier writes the shared database schema and the interfaces between modules (`schema.sql`, `INTERFACES.md`). Each agent then owns one module in the shared repo, with its own tests:

| Agent | Module |
|---|---|
| Connsier | Schema and interfaces, merge/dedupe, final CSV export, integration, code review |
| Agent 2 | Institution list: IPEDS + Universities Canada → `institutions.csv` (with Carnegie class, medical school yes/no, domains) |
| Agent 3 | Bangladesh keyword lists (country terms, divisions and 64 districts with variants, all universities and colleges with old names and abbreviations, notable schools, SSC/HSC) + the keyword scanner + the name lexicon |
| Agent 4 | Second source: OpenAlex + ORCID harvest of people with a Bangladeshi affiliation or education who are now at an in-scope institution |
| Agent 5 | Crawler core: robots.txt, per-domain rate limit, page cache, page-type labels, crash resume |
| Agent 6 | Directory discovery + listing extraction (names, titles, profile URLs) + profile fetching for every faculty member |
| Agent 7 | AI verification of keyword hits: origin vs research-topic mention, degrees, title, joining year, evidence quote, confidence tier; plus the shared usage throttle |
| Agent 8 | Self-built seed list + recall/precision evaluation (`recall_report.md`) |

**Phase 2: pilot.** Run about 20 institutions end to end and score against both seed lists. Check the pilot gate (criterion 15).

**Phase 3: full run.** The crawl and keyword scan run as plain Python processes (no AI cost), many universities at once, never two requests to the same site at once. Agents 2–7 each own a shard (about 1/6 of institutions, balanced by faculty count, every shard mixing tiers). They watch their shard's failures and write per-site adapters for directories that can't be read automatically. Agent 7 also watches the AI queue and the throttle. Agent 8 re-scores recall and spot-checks evidence as data arrives. Connsier merges, tracks progress against this spec, and schedules check-ins every few hours to restart stalled work.

Acceptance criterion for this section:
22. No two workers fetch from the same domain at the same time, and the shared throttle pauses **all** workers once plan usage reaches 60%.

## Crawl heuristics (Owner decisions, 2026-12-01)
- Rejected: fetch profiles only for BD-lexicon names. Every faculty profile is fetched.
- Approved: per-host circuit breaker (~10 consecutive failures → stop that host for the institution's run, one retry at the end). Every tripped host is kept in `data/out/failed_sites.csv` for an Owner workaround later; 403/WAF hosts are listed separately and never bypassed.
- Approved: department priority order within each institution (engineering/CS → medicine/health → sciences → business/econ → the rest); nothing is skipped.
- Queue order (Owner): biggest institutions first (est_faculty desc; in_progress resume first; waiting candidates only break ties).
- Approved: course-catalog faculty rosters for every institution (biggest first); a BD degree in a roster is rule-decided; it counts as faculty only if a current directory listing or ORCID corroborates it, else unconfirmed `catalog_only`.
- Approved: co-author expansion (OpenAlex co-authors of ≥2 verified people, BD-lexicon name, current US/CA), checked rule-first like other candidates.
- Approved: new-faculty announcements 2024-2026 (news/spotlight pages, ≤30 pages per institution); counts only with directory/ORCID corroboration, else unconfirmed `news_only`.
- Approved: diaspora/alumni pass (alumni associations, BD academic networks, BD news on professors abroad); leads need a current faculty title; also a recall benchmark (`data/seed/diaspora.csv`).
- Approved: web-search leads for walled institutions (≤3 queries per institution, built-in WebSearch, $0); snippets are leads only, evidence must come from a fetchable page; no LinkedIn/Facebook/X.
- Owner-named people (`owner_seed`) are included even when their title would otherwise be excluded (e.g. visiting), marked `owner_include`.
- Approved: lab/personal/CV pages are standard evidence (one hop from profiles and candidate homepages).
- In progress: name-based OpenAlex discovery (`openalex_name`), narrow set first; Owner-named people enter via `owner_seed` (rule, no AI).
- Approved (Owner, 2026-12-02, "yes retry"): robots.txt that cannot be fetched: a 4xx (not 429) or an error meaning no server to ask (DNS, TLS, connection refused/timeout, proxy could not connect, redirect loop) counts as no robots.txt, so allow (re-checked after 30 min). 5xx, 429, read timeouts, resets and pool timeouts stay "disallow for now" and are retried. 403/401/bot-challenge walls are never bypassed. The ~1,450 own-domain hosts that failed as `robots_unavailable` are re-queued.
- Approved (Owner, 2026-12-02): hosts that answered 429 get a per-host delay from `data/ref/slow_hosts.txt` (4 s; `Retry-After` is always honoured on top). University of Washington's 429 hosts are retried one request at a time (global rate 0.25 pages/s).
