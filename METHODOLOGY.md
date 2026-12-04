# How the list was built

The list was compiled between 30 November and 4 December 2026 by an automated pipeline, with human review of edge cases.

## 1. Universities

The starting set was every degree-granting university and four-year college in the US (from the federal IPEDS directory) and in Canada: about 2,480 institutions. Community colleges, Canadian colleges and CEGEPs, and for-profit institutions were left out.

## 2. Finding candidates

Candidates came from several sources:

- **University faculty directories and profile pages.** These were crawled politely: the crawler followed each site's robots.txt, kept to a low request rate, and never bypassed logins, bot challenges or blocks. Profile pages were scanned for mentions of Bangladeshi universities, cities and related terms.
- **Open scholarly databases:** OpenAlex, ORCID, Wikidata and DBLP. These list people with a Bangladeshi affiliation or degree who now work at a US or Canadian university.
- **Web searches** for each university ("<university> Bangladeshi faculty"), Bangladeshi student association pages that list faculty, and a search for the faculty page of each scholarly-database candidate.

No LinkedIn, Facebook, X or Google Scholar data was used.

## 3. Verification

Each candidate was checked against the text of public pages:

- **Origin:** the page had to state a Bangladeshi undergraduate or master's degree, or that the person was born or raised in Bangladesh. An AI model read the page and proposed a verdict with a supporting quote. The quote was then checked word for word against the saved page text, and a row whose quote could not be found was not published.
- **Role:** the title had to contain "Professor", or be a full-time Lecturer or Research/Teaching Faculty title. Emeriti, adjuncts, part-time instructors, visiting faculty, postdocs and students were excluded.
- **Identity:** records for the same person from different sources were merged. Different people with the same name were kept apart (different ORCIDs, different given names). A Bangladeshi affiliation that belonged to a namesake at another institution was rejected.
- **Role search for verified people:** about 2,500 people had public evidence of Bangladeshi origin but no confirmed faculty role. An AI model (Claude Opus) was asked, for each name and last-known university, whether the person is currently faculty in the US or Canada. Those it said yes to, plus those a web search found a faculty page for, had their current faculty page fetched by the crawler. A person was added only if that fetched page showed a counted faculty title.
- **Duplicates:** pairs of rows that might be one person (the same name at two universities, two spellings at one university, or the same profile page) were reviewed against public pages. Rows were merged only on clear evidence, such as the same profile, CV or ORCID, or a page showing a move. The merged person is listed at their current university.

Each verified person gets a confidence level. **High** means explicit origin evidence (a Bangladeshi degree, or born or raised in Bangladesh) on a public page. **Medium** means indirect evidence only. The public list includes both. Fields that no public page states (department, undergraduate institution) are left blank.

## 4. Quality checks

- **Precision:** a random sample of High-confidence rows was re-checked against the cited pages by a separate review step several times during the build. No sampled High row was found to be wrong. In Medium samples, no row was shown to be wrong either, but most could not be confirmed or ruled out from public pages, which is why they are labelled Medium.
- **Recall:** two lists of known Bangladeshi-origin professors were held out as checks. The pipeline found about 94% of one and about 75% of the other. Most misses are at universities that block automated access.

## Known gaps

- About 800 institutions could not be crawled: sites that failed, had no findable faculty directory, or blocked automated access. About 160 more were only partly covered, including some large research universities. People there were found only through scholarly databases and web searches.
- People whose pages don't state their education or origin can't be included, even if they are Bangladeshi-origin.
