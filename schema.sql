-- bd-faculty-census shared database schema (SQLite, WAL mode).
-- Owner of this file: Connsier. Propose changes by message; do not edit in a module branch.
-- Every table is append/update-safe for many concurrent processes (busy_timeout set in bdfc/db.py).

PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------- Agent 2
CREATE TABLE IF NOT EXISTS institutions (
  inst_id        TEXT PRIMARY KEY,          -- 'US-<IPEDS unitid>' or 'CA-<slug>'
  name           TEXT NOT NULL,
  country        TEXT NOT NULL CHECK (country IN ('US','CA')),
  state_prov     TEXT,
  city           TEXT,
  tier           TEXT NOT NULL,             -- 'R1','R2','U15','CA-other','US-other'
  carnegie       TEXT,                      -- raw Carnegie basic classification label
  has_med_school INTEGER NOT NULL DEFAULT 0,
  primary_domain TEXT NOT NULL,             -- e.g. 'utexas.edu' (no scheme, no www)
  homepage_url   TEXT,                      -- as given by IPEDS/univcan, keeps paths (branch campuses: kent.edu/stark). Directory discovery starts here.
  ror            TEXT,                      -- ROR id (https://ror.org/...), for OpenAlex/ORCID matching
  source         TEXT,                      -- provenance, e.g. 'IPEDS HD2024+C2024_A; Carnegie 2025'
  extra_domains  TEXT NOT NULL DEFAULT '[]',-- JSON list, e.g. med-school domains
  est_faculty    INTEGER,                   -- IPEDS instructional staff count if known (for shard balancing)
  shard          INTEGER,                   -- 2..7 = owning agent number in phase 3
  crawl_status   TEXT NOT NULL DEFAULT 'pending'
                 CHECK (crawl_status IN ('pending','in_progress','done','no_directory_found','blocked','failed')),
  status_reason  TEXT,
  updated_at     TEXT
);

-- ---------------------------------------------------------------- Agent 5 (crawler core)
CREATE TABLE IF NOT EXISTS pages (
  url          TEXT PRIMARY KEY,            -- normalized absolute URL (as requested)
  final_url    TEXT,                        -- URL after redirects; NULL = same as url
  domain       TEXT NOT NULL,
  page_type    TEXT NOT NULL CHECK (page_type IN ('directory','profile','cv','homepage','news')),
  inst_id      TEXT REFERENCES institutions(inst_id),
  status       TEXT NOT NULL CHECK (status IN ('ok','robots_disallowed','failed','http_error','not_text')),
  http_status  INTEGER,
  content_type TEXT,
  fetched_at   TEXT NOT NULL,
  text_path    TEXT,                        -- path under cache/ to zstd/gzip-compressed extracted text
  links_path   TEXT,                        -- path under cache/ to JSON list of {href,text} (needed for directory/profile pages)
  error        TEXT
);
CREATE INDEX IF NOT EXISTS pages_inst ON pages(inst_id, page_type);

-- ---------------------------------------------------------------- Agent 6 (directories)
CREATE TABLE IF NOT EXISTS directories (
  dir_url       TEXT PRIMARY KEY,
  inst_id       TEXT NOT NULL REFERENCES institutions(inst_id),
  unit          TEXT,                       -- department / school name if known
  is_med        INTEGER NOT NULL DEFAULT 0,
  discovered_by TEXT NOT NULL,              -- 'sitemap','url_pattern','dept_index','adapter','manual'
  status        TEXT NOT NULL DEFAULT 'pending'  -- 'pending','done','empty','failed','robots_disallowed'
);

-- One row per (person, directory) sighting. Every in-scope faculty member must end up here.
CREATE TABLE IF NOT EXISTS listings (
  listing_id   INTEGER PRIMARY KEY,
  inst_id      TEXT NOT NULL REFERENCES institutions(inst_id),
  name         TEXT NOT NULL,
  title        TEXT,                        -- raw title text
  department   TEXT,
  profile_url  TEXT,
  dir_url      TEXT REFERENCES directories(dir_url),
  title_class  TEXT NOT NULL CHECK (title_class IN ('tenure','rct','excluded','unknown')),
                                            -- tenure = tenure-track/tenured; rct = research/clinical/teaching professor
  profile_fetched INTEGER NOT NULL DEFAULT 0,
  has_degree_info INTEGER,                  -- NULL unknown, 0/1 after profile fetched (set by Agent 6 using Agent 3 helper)
  UNIQUE (inst_id, name, profile_url)
);

-- ---------------------------------------------------------------- Agent 3 (keyword scan)
CREATE TABLE IF NOT EXISTS keyword_hits (
  hit_id     INTEGER PRIMARY KEY,
  url        TEXT NOT NULL REFERENCES pages(url),
  kw_group   TEXT NOT NULL CHECK (kw_group IN ('country','place','institution','school','exam')),
  strength   TEXT NOT NULL CHECK (strength IN ('strong','weak')),
  term       TEXT NOT NULL,                 -- canonical term, e.g. 'Bangladesh University of Engineering and Technology'
  matched    TEXT NOT NULL,                 -- exact text matched on the page
  snippet    TEXT NOT NULL                  -- ~200 chars around the match
);
CREATE INDEX IF NOT EXISTS hits_url ON keyword_hits(url);
CREATE TABLE IF NOT EXISTS scanned (        -- marks a page as scanned even if it had zero hits
  url        TEXT PRIMARY KEY REFERENCES pages(url),
  scanned_at TEXT NOT NULL,
  n_hits     INTEGER NOT NULL
);

-- ---------------------------------------------------------------- candidates (Agents 4, 6 write; Agent 7 reads)
CREATE TABLE IF NOT EXISTS candidates (
  cand_id      INTEGER PRIMARY KEY,
  source       TEXT NOT NULL CHECK (source IN ('keyword','openalex','orcid','wikidata','dblp','openalex_name','owner_seed')),
  listing_id   INTEGER REFERENCES listings(listing_id),
  name         TEXT NOT NULL,
  inst_id      TEXT REFERENCES institutions(inst_id),
  openalex_id  TEXT,
  orcid        TEXT,
  source_note  TEXT,                        -- e.g. 'OpenAlex: BUET affiliation 2006-2009' (JSON ok)
  urls         TEXT NOT NULL DEFAULT '[]',  -- JSON list of page URLs to give the verifier
  status       TEXT NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending','in_progress','verified','error')),
  created_at   TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS cand_listing_src ON candidates(source, listing_id) WHERE listing_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS cand_openalex ON candidates(openalex_id) WHERE openalex_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS cand_orcid ON candidates(orcid) WHERE orcid IS NOT NULL;

-- ---------------------------------------------------------------- Agent 7 (AI verification)
CREATE TABLE IF NOT EXISTS verifications (
  cand_id              INTEGER PRIMARY KEY REFERENCES candidates(cand_id),
  verdict              TEXT NOT NULL CHECK (verdict IN ('bd_origin','not_bd','topic_only','insufficient')),
  confidence           TEXT CHECK (confidence IN ('High','Medium','Low')),
  origin_basis         TEXT CHECK (origin_basis IN ('bd_undergrad','bd_masters','born_raised_bd','both','indirect')),  -- 'bd_masters' = High via a BD master's only; 'indirect' = Medium: early BD affiliation / BD faculty post / other indirect
  name                 TEXT,
  title                TEXT,
  role_type            TEXT CHECK (role_type IN ('tenure-track/tenured','research/clinical/teaching','excluded')),
  department           TEXT,
  field                TEXT,
  undergrad_institution TEXT,               -- canonical BD institution name when Bangladeshi
  undergrad_country    TEXT,
  undergrad_degree     TEXT,
  undergrad_year       INTEGER,
  ms_institution       TEXT,
  phd_institution      TEXT,
  phd_year             INTEGER,
  joining_year         INTEGER,
  joining_year_source  TEXT CHECK (joining_year_source IN ('stated','estimated')),
  homepage_url         TEXT,
  linkedin_url         TEXT,
  evidence_url         TEXT,
  evidence_quote       TEXT,
  quote_verified       INTEGER NOT NULL DEFAULT 0,  -- 1 iff quote found verbatim in cached text of evidence_url
  model                TEXT NOT NULL,
  raw_json             TEXT NOT NULL,
  created_at           TEXT NOT NULL
);

-- Shared usage throttle log (Agent 7)
CREATE TABLE IF NOT EXISTS throttle_log (
  ts           TEXT NOT NULL,
  event        TEXT NOT NULL CHECK (event IN ('pause','resume','sample')),
  window_label TEXT,
  used_percent INTEGER
);

-- ---------------------------------------------------------------- Connsier (merge/export)
CREATE TABLE IF NOT EXISTS persons (
  person_id          INTEGER PRIMARY KEY,
  primary_cand_id    INTEGER NOT NULL REFERENCES candidates(cand_id),
  member_cand_ids    TEXT NOT NULL,         -- JSON list
  other_appointments TEXT NOT NULL DEFAULT '[]'
);
