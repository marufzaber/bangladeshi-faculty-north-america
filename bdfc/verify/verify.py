"""AI verification of candidates (INTERFACES.md › verify).

Flow per candidate: gather cached page texts (+ OpenAlex/ORCID notes) → trim to the parts around
keyword hits and education/origin cues → `claude -p` with no tools, no MCP, no settings, in an empty
temp dir → validate the JSON strictly → apply SPEC criterion 5 tiers in Python → check the evidence
quote verbatim against the cached text → write `verifications`.

The model's output is data: it is schema-checked, URLs it returns must appear in the source text, and
the confidence tier is computed here from its `evidence_kind`, not taken from it.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Callable

from .. import db
from ..crawler import read_links, read_text      # Agent 5
from ..keywords import canonical_bd_institution   # Agent 3; a hard import so a broken path fails loudly
from ..util import now_iso
from . import prompt as P
from .throttle import Throttle

log = logging.getLogger("bdfc.verify")

DEFAULT_MODEL = os.environ.get("BDFC_VERIFY_MODEL", "claude-haiku-5-5")
CLAUDE_BIN = os.environ.get("BDFC_CLAUDE_BIN", "claude")
PAGE_FULL_LIMIT = 6000      # pages up to this many chars go in whole
PAGE_TRIM_LIMIT = 7000      # otherwise, excerpts capped at this
TOTAL_LIMIT = 24000         # all pages together
WINDOW = 600                # chars kept on each side of a cue
CALL_TIMEOUT_S = 240

# Cues that mark education / origin / appointment passages worth keeping when trimming.
CUE_RE = re.compile(
    r"(?i)\b(education|degrees?|b\.?\s?sc|b\.?\s?s\b|b\.?\s?a\b|b\.?\s?eng|bachelor|m\.?\s?sc|m\.?\s?s\b|master|"
    r"ph\.?\s?d|doctorate|mbbs|bds|m\.?\s?d\b|graduated|received (?:his|her|their)|alma mater|"
    r"born|raised|grew up|native of|hometown|ssc|hsc|cadet college|"
    r"joined|since \d{4}|appointed|bangladesh|east pakistan|dhaka|dacca|bangla|বাংলাদেশ|linkedin|"
    r"formation|baccalaur[ée]at|ma[îi]trise|doctorat|dipl[ôo]m[ée]|n[ée]e? (?:au|à|a)|a grandi|depuis \d{4}|"
    r"pakistan oriental)")


# ----------------------------------------------------------------------------- data gathering
@dataclass
class Bundle:
    cand_id: int | None
    person: dict
    pages: list[dict] = field(default_factory=list)   # {url, page_type, text, links, hits:[matched]}
    notes: list[tuple[str, str]] = field(default_factory=list)
    meta: dict = field(default_factory=dict)          # parsed source_note (OpenAlex/ORCID), if any


def _default_reader(url: str) -> str | None:
    return read_text(url)


def _default_links(url: str) -> list[dict] | None:
    return read_links(url)


def _notes_from_source(c: sqlite3.Row) -> list[tuple[str, str]]:
    note = c["source_note"]
    if not note:
        return []
    if c["orcid"]:
        src = f"https://orcid.org/{c['orcid']}"
    elif c["openalex_id"]:
        oid = c["openalex_id"]
        src = oid if oid.startswith("http") else f"https://openalex.org/{oid}"
    else:
        src = f"{c['source']}-note"
        try:   # wikidata / dblp notes carry their own record URL (e.g. https://www.wikidata.org/wiki/Q...)
            ev = json.loads(note).get("evidence_url")
            if isinstance(ev, str) and ev.startswith("https://"):
                src = ev
        except (ValueError, AttributeError):
            pass
    extra = []
    try:
        d = json.loads(note)
        if isinstance(d, dict):
            d.pop("name_alternatives", None)   # noisy OpenAlex alternative names: never evidence (Agent 4)
            otext = d.pop("orcid_record_text", None)   # ORCID enrichment of an OpenAlex candidate (Agent 4)
            if otext and d.get("orcid"):
                extra.append((orcid_url(d["orcid"]), otext))
        note = json.dumps(d, ensure_ascii=False, indent=1)
    except ValueError:
        pass
    return [(src, note)] + extra


def orcid_url(oid: str) -> str:
    return "https://orcid.org/" + str(oid).rstrip("/").rsplit("/", 1)[-1]


def gather(con: sqlite3.Connection, cand_id: int, *, reader=_default_reader, links_reader=_default_links) -> Bundle:
    c = con.execute("SELECT * FROM candidates WHERE cand_id=?", (cand_id,)).fetchone()
    if c is None:
        raise KeyError(cand_id)
    inst = con.execute("SELECT name FROM institutions WHERE inst_id=?", (c["inst_id"],)).fetchone() if c["inst_id"] else None
    lst = con.execute("SELECT * FROM listings WHERE listing_id=?", (c["listing_id"],)).fetchone() if c["listing_id"] else None
    person = {"name": c["name"], "source": c["source"], "institution": inst["name"] if inst else c["inst_id"],
              "listing_title": lst["title"] if lst else None, "department": lst["department"] if lst else None}
    urls = []
    if lst and lst["profile_url"]:
        urls.append(lst["profile_url"])
    for u in json.loads(c["urls"] or "[]"):
        if u not in urls:
            urls.append(u)
    try:
        meta = json.loads(c["source_note"] or "{}")
    except ValueError:
        meta = {}
    b = Bundle(cand_id, person, notes=_notes_from_source(c), meta=meta if isinstance(meta, dict) else {})
    for u in urls:
        pg = con.execute("SELECT page_type, status FROM pages WHERE url=?", (u,)).fetchone()
        if pg is not None and pg["status"] != "ok":
            continue
        text = reader(u)
        if not text:
            continue
        hits = [r["matched"] for r in con.execute("SELECT matched FROM keyword_hits WHERE url=?", (u,))]
        b.pages.append({"url": u, "page_type": pg["page_type"] if pg else "profile", "text": text,
                        "links": links_reader(u) or [], "hits": hits})
    _directory_block(b, c, reader, links_reader)
    return b


def _directory_block(b: Bundle, c, reader, links_reader) -> None:
    """Directory-block keyword candidates (Agent 6): show the verbatim block as the text of the cached
    directory/catalog page, cited by that page's URL, instead of a 'keyword-note'. Quotes are checked against
    the block and then against the full cached page."""
    m = b.meta
    page = m.get("page") if c["source"] == "keyword" else None
    block = m.get("block_text") or m.get("directory_block") or m.get("listing_line")
    if not page or not block:
        return
    b.notes = [n for n in b.notes if n[0] != "keyword-note"]
    existing = next((p for p in b.pages if p["url"] == page), None)
    full = existing["text"] if existing else reader(page)
    entry = {"url": page, "page_type": "directory", "text": block, "full_text": full or "",
             "links": (existing or {}).get("links") or links_reader(page) or [], "hits": []}
    if existing:
        b.pages[b.pages.index(existing)] = entry
    else:
        b.pages.insert(0, entry)


# ----------------------------------------------------------------------------- trimming
def _windows(text: str, terms: list[str]) -> list[tuple[int, int]]:
    spans = []
    low = text.lower()
    for t in {t.lower() for t in terms if t}:
        start = 0
        while (i := low.find(t, start)) >= 0:
            spans.append((i, i + len(t)))
            start = i + 1
    spans += [(m.start(), m.end()) for m in CUE_RE.finditer(text)]
    return spans


_TITLES = {"dr", "md", "mr", "mrs", "ms", "prof", "professor", "mohammad", "mohammed", "muhammad", "mohd", "sk", "sheikh"}


def name_spans(text: str, names: list[str]) -> list[tuple[int, int]]:
    """Where the candidate herself is on a long directory/catalog page: "First Last" and the surname-first
    "Last, First" of a catalog roster. Without these the excerpt windows go to other people's cues (Agent 7
    2026-12-03: Shah Akib Sarwar's catalog entry was cut from a 186k-char page)."""
    spans = []
    for nm in names:
        toks = [t.strip(".,") for t in re.split(r"[\s,]+", nm or "") if t.strip(".,")]
        if len(toks) < 2:
            continue
        last = re.escape(toks[-1])
        given = [re.escape(t) for t in toks[:-1] if len(t) > 2 and t.lower() not in _TITLES] or [re.escape(toks[0])]
        alt = "|".join(given)
        for pat in (rf"\b{last}\s*,\s*(?:{alt})\b", rf"\b(?:{alt})\b[\w.\s]{{0,25}}?\b{last}\b"):
            spans += [(m.start(), m.end()) for m in re.finditer(pat, text, flags=re.I)][:3]
    return spans


def trim(text: str, hits: list[str], limit: int = PAGE_TRIM_LIMIT, names: list[str] | None = None) -> str:
    """Whole page if short, else the head plus windows around the candidate's own name, keyword hits and
    education cues."""
    if len(text) <= PAGE_FULL_LIMIT:
        return text
    spans = [(0, 1200)]
    for a, b in name_spans(text, names or []):
        spans.append((max(0, a - 150), min(len(text), b + 700)))
    hit_spans = _windows(text, hits)
    # keyword hits first (they are why we are here), then cues, until the budget is spent
    hs = {s for s in hit_spans if any(text[s[0]:s[1]].lower() == h.lower() for h in hits)}
    ordered = sorted(hs) + sorted(set(hit_spans) - hs)
    for a, b in ordered:
        spans.append((max(0, a - WINDOW), min(len(text), b + WINDOW)))
        if sum(e - s for s, e in _merge(spans)) > limit:
            spans.pop()
    merged = _merge(spans)
    out = []
    for s, e in merged:
        while s > 0 and not text[s - 1].isspace():   # snap to a word start
            s -= 1
        out.append(text[s:e])
    return "\n[…]\n".join(out)


def _merge(spans):
    spans = sorted(spans)
    out = []
    for s, e in spans:
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def build_prompt(b: Bundle) -> str:
    pages, total = [], 0
    for p in b.pages:
        t = trim(p["text"], p["hits"], names=[b.person.get("name"), b.meta.get("lead_name")])
        if total + len(t) > TOTAL_LIMIT:
            t = t[: max(0, TOTAL_LIMIT - total)]
        if not t:
            continue
        total += len(t)
        links = [l.get("href", "") for l in p.get("links", []) if "linkedin.com/" in (l.get("href") or "")]
        if links:
            t += "\n[links on this page: " + " ".join(links[:3]) + "]"
        pages.append((p["url"], p["page_type"], t))
    return P.user_message(b.person, pages, b.notes)


# ----------------------------------------------------------------------------- model call
class ModelError(RuntimeError):
    def __init__(self, msg, retryable=False, limit_hit=False):
        super().__init__(msg)
        self.retryable = retryable
        self.limit_hit = limit_hit


LIMIT_RE = re.compile(r"(?i)usage limit|limit reached|hit your limit|rate.?limit|out of (extra )?usage|quota")


def _child_env() -> dict:
    env = {k: v for k, v in os.environ.items()
           if not (k.startswith("ISOMUX") or k.endswith("TOKEN") or k.endswith("SECRET") or k.endswith("API_KEY"))}
    env.pop("ANTHROPIC_API_KEY", None)   # never fall back to a paid API key: plan only (criterion 16)
    return env


def call_claude(user_msg: str, model: str = DEFAULT_MODEL, *, timeout: int = CALL_TIMEOUT_S,
                system: str = P.SYSTEM, schema: dict = P.SCHEMA) -> tuple[dict, dict]:
    """Run headless Claude with every capability off. Returns (structured_output, meta)."""
    cmd = [CLAUDE_BIN, "-p", "--model", model, "--output-format", "json",
           "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
           "--permission-mode", "dontAsk", "--setting-sources", "", "--disable-slash-commands",
           "--no-session-persistence", "--system-prompt", system,
           "--json-schema", json.dumps(schema)]
    with tempfile.TemporaryDirectory(prefix="bdfc-verify-") as d:
        try:
            r = subprocess.run(cmd, input=user_msg, capture_output=True, text=True, cwd=d,
                               env=_child_env(), timeout=timeout)
        except subprocess.TimeoutExpired:
            raise ModelError("timeout", retryable=True)
    try:
        out = json.loads(r.stdout)
    except ValueError:
        if LIMIT_RE.search(r.stdout[-500:] + r.stderr[-500:]):
            raise ModelError("usage limit (non-JSON output)", limit_hit=True)
        raise ModelError(f"non-JSON CLI output (exit {r.returncode}): {r.stderr[-300:]}", retryable=True)
    meta = {"cost_usd": out.get("total_cost_usd"), "usage": out.get("usage"), "duration_ms": out.get("duration_ms"),
            "num_turns": out.get("num_turns"), "permission_denials": out.get("permission_denials")}
    if out.get("is_error") or out.get("subtype") != "success":
        status, res = out.get("api_error_status"), str(out.get("result"))
        if status == 429 or LIMIT_RE.search(res):
            raise ModelError(f"usage limit: {res[:200]}", limit_hit=True)
        raise ModelError(f"CLI error {status}: {res[:300]}", retryable=status in (None, 500, 502, 503, 529))
    so = out.get("structured_output")
    if so is None:
        try:
            so = json.loads(out.get("result") or "")
        except ValueError:
            raise ModelError("no structured output", retryable=True)
    return so, meta


def call_claude_batch(user_msgs: list[str], model: str = DEFAULT_MODEL, *,
                      timeout: int = CALL_TIMEOUT_S * 2) -> tuple[dict[int, dict], dict]:
    """One CLI call for several candidates. Returns ({n: item}, meta) for items with a valid integer n.
    Items are validated by the caller; anything missing is re-run alone."""
    msg = P.batch_message(user_msgs)
    out, meta = call_claude(msg, model, timeout=timeout, system=P.BATCH_SYSTEM, schema=P.BATCH_SCHEMA)
    items = {}
    for it in (out.get("results") if isinstance(out, dict) else None) or []:
        if isinstance(it, dict) and isinstance(it.get("n"), int) and not isinstance(it.get("n"), bool) \
                and 1 <= it["n"] <= len(user_msgs) and it["n"] not in items:
            items[it["n"]] = {k: v for k, v in it.items() if k != "n"}
    return items, meta


# ----------------------------------------------------------------------------- validation
_TYPES = {"string": str, "integer": int, "boolean": bool, "null": type(None)}


def validate(obj, schema=P.SCHEMA) -> list[str]:
    """Strict check of the subset of JSON Schema we use. Returns a list of problems."""
    errs = []
    if not isinstance(obj, dict):
        return ["not an object"]
    props = schema["properties"]
    for k in schema["required"]:
        if k not in obj:
            errs.append(f"missing {k}")
    for k, v in obj.items():
        if k not in props:
            errs.append(f"unexpected {k}")
            continue
        s = props[k]
        if "enum" in s:
            if v not in s["enum"]:
                errs.append(f"{k}: {v!r} not in enum")
            continue
        types = s["type"] if isinstance(s["type"], list) else [s["type"]]
        if not any(isinstance(v, _TYPES[t]) and not (t == "integer" and isinstance(v, bool)) for t in types):
            errs.append(f"{k}: bad type {type(v).__name__}")
        if isinstance(v, str) and len(v) > 2000:
            errs.append(f"{k}: too long")
    return errs


# ----------------------------------------------------------------------------- post-processing
_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-",
                         " ": " ", "­": ""})


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", s).translate(_QUOTES)).strip()


def find_verbatim(quote: str, text: str) -> str | None:
    """Return the exact substring of `text` matching `quote` up to whitespace/typographic quote
    differences, or None. The returned string is what gets stored, so it is verbatim from the page."""
    if not quote or len(quote) < 15:
        return None
    if quote in text:
        return quote
    nq = _norm(quote)
    # normalize the text char by char, remembering each kept char's original offset
    chars, idx = [], []
    prev_space = True
    for i, ch in enumerate(text):
        ch = unicodedata.normalize("NFC", ch).translate(_QUOTES)
        if not ch:
            continue
        if ch.isspace():
            if prev_space:
                continue
            ch, prev_space = " ", True
        else:
            prev_space = False
        chars.append(ch)
        idx.append(i)
    j = "".join(chars).find(nq)
    if j < 0:
        return None
    return text[idx[j]: idx[j + len(nq) - 1] + 1]


EXCLUDED_TITLE = re.compile(r"(?i)\b(emerit\w*|[ée]m[ée]rite|instructor|adjunct|visiting|invit[ée]e?|"
                            r"post-?doc\w*|postdoctoral|charg[ée]e? de cours|professeure? associ[ée]e?|"
                            r"part-?\s?time|sessional|guest|affiliate|student)\b")   # SPEC 3 2026-12-01: lecturers count
RCT_TITLE = re.compile(r"(?i)\b(research|clinical|teaching)\s+(assistant\s+|associate\s+)?professor|professor of (the )?practice|"
                       r"\((research|clinical|teaching)\)|"     # Brown style: "Professor of Surgery (Research)"
                       r"professeure? (?:adjointe? |agr[ée]g[ée]e? |titulaire )?(?:de )?(?:recherche|clinique)|professeure? sous octroi")


REPAIR_MIN_CHARS = 40     # a repaired quote keeps at least this much and >= 60% of the model's quote
REPAIR_MAX_DROP = (6, 4)  # leading, trailing words the repair may drop


def repair_quote(quote: str, text: str) -> str | None:
    """A model quote from a listing/catalog line is often reworded at its edges ("Nur Yazdani Professor Professor
    PhD - ..." for the printed "Yazdani, Nur Professor PhD - ..."). Return the longest verbatim sub-span of the
    quote, made by dropping a few leading/trailing words, that keeps a Bangladesh keyword hit. Only for the
    person's trimmed source text, so a short fragment cannot land on somebody else's line of a long page."""
    from ..keywords import scan
    words = (quote or "").split()
    tries = [(i, j) for i in range(REPAIR_MAX_DROP[0] + 1) for j in range(REPAIR_MAX_DROP[1] + 1) if i + j]
    for i, j in sorted(tries, key=lambda t: (t[0] + t[1], t[1])):
        part = " ".join(words[i:len(words) - j])
        if len(part) < max(REPAIR_MIN_CHARS, 0.6 * len(quote)):
            continue
        if (exact := find_verbatim(part, text)) and scan(exact):
            return exact
    return None


RCT_FACULTY = re.compile(r"(?i)\b(research|teaching)\s+faculty\b|\blecturer\b|\bLSOE\b")   # SPEC 3 (2026-12-01)


def role_from_title(title: str | None) -> str | None:
    if not title:
        return None
    if EXCLUDED_TITLE.search(title):
        return "excluded"
    if RCT_FACULTY.search(title):       # SPEC 3 (Owner 2026-12-01): "(Senior) Research/Teaching Faculty", full-time Lecturer
        return "research/clinical/teaching"
    if not re.search(r"(?i)professor|professeur", title):
        return "excluded"
    if RCT_TITLE.search(title):
        return "research/clinical/teaching"
    return "tenure-track/tenured"


EXPLICIT = ("explicit_bd_undergrad", "explicit_born_raised", "explicit_both")
WD_CITIZEN = re.compile(r"(?i)country of citizenship:\s*bangladesh\b")
INTL_BODY_RE = re.compile(
    r"(?i)icddr\W?b|International Centre for Diarrho?eal|BRAC International|BRAC USA|World Bank|United Nations|"
    r"\bUN(?:ICEF|DP|FPA|HCR|OPS|ESCO|-?Women)\b|\bWHO\b|World Health Organi[sz]ation|\bFAO\b|\bILO\b|\bIOM\b|"
    r"\bWFP\b|World Food Programme|\bIRRI\b|International Rice Research|WorldFish|CIMMYT|IFPRI|"
    r"International Food Policy|USAID|Save the Children|CARE Bangladesh|Population Council|"
    r"Asian Development Bank|\bADB\b|\bJICA\b|\bGIZ\b|\bDFID\b|Oxfam|Helen Keller|Plan International|"
    r"Asian University for Women|"       # AUW: faculty largely foreign (Connsier 2026-11-30)
    # Bangladesh offices of foreign multinational companies are not Bangladeshi institutions (SPEC 5; Agent 8
    # 2026-12-01: "Chevorn Bangladesh | Field HES Specialist | 2010-2011" was wrongly Medium). "Chevorn" sic.
    r"Chev(?:ron|orn)|ExxonMobil|ConocoPhillips|Schlumberger|Halliburton|Baker Hughes|\bShell (?:Bangladesh|Oil)|"
    r"TotalEnergies|Tullow|Cairn Energy|Niko Resources|Santos (?:Ltd|Sangu)|Unilever|British American Tobacco|"
    r"Nestl[eé]|Standard Chartered|\bHSBC\b|Citi ?bank|Coca-?Cola|PepsiCo|Pfizer|GlaxoSmithKline|\bGSK\b|Novartis|"
    r"Sanofi|\bBayer\b|\bBASF\b|Syngenta|Reckitt|LafargeHolcim|Lafarge|Holcim|HeidelbergCement|Siemens|Ericsson|"
    r"Huawei|\bNokia\b|Samsung|\bZTE\b|Robi Axiata|Banglalink|Telenor|Japan Tobacco")


def _aff_names(meta: dict) -> list[str]:
    rows = (meta.get("bd_employment") or []) + (meta.get("bd_education") or []) + (meta.get("bd_affiliations") or [])
    out = []
    for r in rows:
        if isinstance(r, dict):
            out.append(str(r.get("org") or r.get("name") or r.get("display_name") or r.get("institution") or ""))
        else:
            out.append(str(r))
    return [x for x in out if x]


def intl_only_bd_affiliation(meta: dict) -> bool:
    """True when every Bangladeshi affiliation in an OpenAlex/ORCID note is an international body."""
    names = _aff_names(meta or {})
    return bool(names) and all(INTL_BODY_RE.search(n) for n in names)


_WD_EDU = re.compile(r"^Educated at: (.+?)(?: \(([^()]*)\))?(?:, (\?|\d{4})-(\?|\d{4}|present))?$")
_REC_LINE = re.compile(r"^(Education|Qualification|Employment|Affiliation): (.*)$")
_YEARS = re.compile(r"^(\?|\d{4})-(\?|\d{4}|present)$")
_PAPER_YEARS = re.compile(r"\(years with papers: ([\d, ]+)\)")
_DOCTORATE = re.compile(r"(?i)\b(ph\.?\s?d|d\.?\s?phil|doctor|doctorate|dr\.?\s?rer|sc\.?\s?d)\b")


def parse_record_text(text: str) -> list[dict]:
    """Rows of an ORCID/OpenAlex `record_text` (bdfc.scholarly): kind, org, country, role, start, end, years."""
    rows = []
    for line in (text or "").splitlines():
        line = line.strip()
        m = _REC_LINE.match(line)
        if not m:
            wd = _WD_EDU.match(line)    # Wikidata: "Educated at: <org> (<degree>), 1996-2002" (no country)
            if wd:
                org = wd.group(1).strip()
                ys = [int(y) if y.isdigit() else None for y in (wd.group(3), wd.group(4))] if wd.group(3) else [None, None]
                rows.append({"kind": "education", "org": org, "country": "BD" if recognizably_bd(org) else None,
                             "role": wd.group(2), "start": ys[0], "end": ys[1], "years": None, "line": line})
            continue
        kind, rest = m.group(1).lower(), m.group(2)
        if kind == "affiliation":   # OpenAlex: "Name (CC), 2009-2012 (years with papers: 2009, 2012)"
            mm = re.match(r"^(.*) \(([A-Z?]{1,2})\), (\d{4})-(\d{4})", rest)
            if not mm:
                continue
            py = _PAPER_YEARS.search(rest)
            years = sorted({int(y) for y in re.findall(r"\d{4}", py.group(1))}) if py else \
                list(range(int(mm.group(3)), int(mm.group(4)) + 1))
            rows.append({"kind": kind, "org": mm.group(1), "country": mm.group(2), "role": None,
                         "start": years[0], "end": years[-1], "years": years, "line": line})
            continue
        parts = rest.split(" | ")
        head = parts[0]
        mm = re.match(r"^(.*) \(([^()]*)\)$", head)
        org, where = (mm.group(1), mm.group(2)) if mm else (head, "")
        country = where.split(",")[-1].strip() if where else None
        start = end = None
        if len(parts) > 1 and (ym := _YEARS.match(parts[-1].strip())):
            start = int(ym.group(1)) if ym.group(1).isdigit() else None
            end = int(ym.group(2)) if ym.group(2).isdigit() else None
            parts = parts[:-1]
        role = " | ".join(parts[1:]) or None
        rows.append({"kind": kind, "org": org, "country": country, "role": role, "start": start, "end": end,
                     "years": None, "line": line})
    return rows


BD_PLACE = re.compile(r"(?i)\b(bangladesh|dhaka|dacca|chittagong|chattogram|sylhet|khulna|rajshahi|mymensingh|"
                      r"barisal|barishal|rangpur|comilla|cumilla|gazipur|savar|bogra|bogura|noakhali|jessore|jashore)\b")


def recognizably_bd(org: str) -> bool:
    """Guard for code upgrades: OpenAlex sometimes tags a non-BD institution (e.g. NIT Hamirpur) as BD."""
    return bool(canonical_bd_institution(org) or BD_PLACE.search(org or ""))


def record_texts(meta: dict) -> str:
    """All quotable record texts of a candidate: its own record, records of the same person split over other
    OpenAlex ids (duplicates), the ORCID record of an OpenAlex/DBLP author (orcid_record_text) and the OpenAlex
    record of a DBLP author (openalex_record_text)."""
    texts = [meta.get("record_text") or "", meta.get("orcid_record_text") or "",
             meta.get("openalex_record_text") or ""]        # DBLP candidates carry both (Agent 4)
    texts += [d.get("record_text") or "" for d in meta.get("duplicates") or [] if isinstance(d, dict)]
    return "\n".join(t for t in texts if t)


OA_MIN_GAP = 1   # OpenAlex paper-years: >= 2 distinct years at least this far apart, all before the cutoff


def early_bd_qualifies(meta: dict, this_year: int | None = None) -> tuple[bool, str]:
    ok, reason, _ = early_bd_match(meta, this_year)
    return ok, reason


def early_bd_match(meta: dict, this_year: int | None = None) -> tuple[bool, str, dict | None]:
    """Connsier's rule (2026-11-30) for indirect evidence from an OpenAlex/ORCID record: a BD affiliation counts
    only if it is at a Bangladeshi institution (not an international body), falls before the person's PhD /
    first non-BD position, and spans >= 2 distinct years. A BD degree in the record qualifies by itself."""
    if meta.get("bd_education"):
        return True, "BD education entry", None
    this_year = this_year or time.gmtime().tm_year
    rows = parse_record_text(record_texts(meta))
    if not rows:
        return False, "no record text", None
    oa = [r for r in rows if r["kind"] == "affiliation"]                    # OpenAlex rows
    rows = [r for r in rows if r["kind"] != "affiliation"]                  # ORCID rows (own or enrichment)
    for r in rows:
        if r["kind"] in ("education", "qualification") and r["country"] == "BD":
            return True, f"BD education entry {r['org']}", r
    oa_fail = None
    if oa:
        nonbd = [y for r in oa if r["country"] != "BD" for y in (r["years"] or [])]
        cutoff = min(nonbd) if nonbd else None
        for r in oa:
            if r["country"] != "BD" or INTL_BODY_RE.search(r["org"]):
                continue
            yrs = {y for y in r["years"] if cutoff is None or y < cutoff}     # strictly before the first non-BD year
            if len(yrs) >= 2 and max(yrs) - min(yrs) >= OA_MIN_GAP:
                return True, f"{r['org']} {sorted(yrs)} before first non-BD year {cutoff}", r
        oa_fail = f"no non-international BD affiliation with >= 2 paper years before {cutoff}"
        if not rows:
            return False, oa_fail, None
    phd_end = [r["end"] or r["start"] for r in rows if r["kind"] in ("education", "qualification")
               and r["country"] != "BD" and _DOCTORATE.search(r["role"] or "") and (r["end"] or r["start"])]
    first_emp = [r["start"] for r in rows if r["kind"] == "employment" and r["country"] != "BD" and r["start"]]
    cands = [y for y in (min(phd_end, default=None), min(first_emp, default=None)) if y]
    cutoff = min(cands) if cands else None
    for r in rows:
        if r["kind"] != "employment" or r["country"] != "BD" or INTL_BODY_RE.search(r["org"]) or not r["start"]:
            continue
        if cutoff is not None and r["start"] >= cutoff:
            continue
        if cutoff is None and r["end"] is None:
            continue        # ongoing BD job and no known later non-BD start: concurrent, not "before"
        end = r["end"] or min(cutoff or this_year, this_year)
        if end - r["start"] >= 1:
            return True, f"{r['org']} {r['start']}-{r['end'] or 'present'} before cutoff {cutoff}", r
    for r in rows:   # Connsier 2026-11-30 (a): a multi-year BD faculty post counts even after the PhD
        if bd_faculty_post(r, this_year):
            return True, f"BD faculty post {r['org']} {r['start']}-{r['end'] or 'present'} ({r['role']})", r
    fail = f"no non-international BD employment spanning >= 2 years before PhD/first non-BD job ({cutoff})"
    return False, (f"{oa_fail}; ORCID: {fail}" if oa_fail else fail), None


BD_FACULTY_ROLE = re.compile(r"(?i)\b(lecturer|professor)\b")
BD_UNIVERSITY = re.compile(r"(?i)universit|college|institute of (technology|science)|\b(BUET|KUET|CUET|RUET|SUST|IUT|NSU)\b")
FACULTY_POST_YEARS = 3


def bd_faculty_post(r: dict, this_year: int) -> bool:
    """A Lecturer/Professor appointment at a Bangladeshi university (not an international body) spanning
    3+ years; entries without a start year never count (too ambiguous)."""
    if r["kind"] != "employment" or r["country"] != "BD" or not r["start"] or INTL_BODY_RE.search(r["org"]):
        return False
    if not BD_FACULTY_ROLE.search(r["role"] or "") or not BD_UNIVERSITY.search(r["org"]):
        return False
    return (r["end"] or this_year) - r["start"] >= FACULTY_POST_YEARS


NO_ROLE_TITLE = "[ORCID: no role title]"


def orcid_title(meta: dict) -> str | None:
    """The ORCID current-employment role text, or a marked description when the record gives no role."""
    if (meta or {}).get("source") != "orcid" or not isinstance(meta.get("current"), dict):
        return None
    cur = meta["current"]
    if cur.get("role"):
        return cur["role"]
    bits = [b for b in (cur.get("org"), cur.get("department")) if b]
    if cur.get("start"):
        bits.append(f"{cur['start']}-{cur.get('end') or 'present'}")
    return f"{NO_ROLE_TITLE} " + "; ".join(bits) if bits else NO_ROLE_TITLE


UNDERGRAD_LABEL = re.compile(r"(?i)\b(b\.?\s?sc|b\.?\s?s\.?s|b\.?\s?a\b|b\.?\s?s\b|b\.?\s?eng|b\.?\s?tech|b\.?\s?pharm|"
                             r"b\.?\s?b\.?\s?a|bachelor|mbbs|m\.?b\.?b\.?s|bds|b\.?d\.?s|llb|ll\.b|hons|honours|undergrad|"
                             r"b\.?\s?arch|b\.?\s?urp|d\.?\s?v\.?\s?m|doctor of veterinary medicine)")
# DVM in Bangladesh is a 5-year undergraduate degree (Bangladesh Agricultural University, SAU, CVASU ...)
DEGREE_LABEL = re.compile(r"(?i)\b(m\.?\s?sc|m\.?\s?s\b|m\.?\s?a\b|master|mba|m\.?\s?phil|ph\.?\s?d|doctor|diploma|"
                          r"certificate|ssc|hsc|postdoc|fellow)")
MEDICAL_SCHOOL = re.compile(r"(?i)medical|dental")
MBA_RE = re.compile(r"(?i)\bm\.?\s?b\.?\s?a\b\.?")     # "M. B. A." must not read as "B. A."


def is_bachelor_label(role: str | None) -> bool:
    return bool(UNDERGRAD_LABEL.search(MBA_RE.sub(" ", role or "")))
MASTERS_LABEL = re.compile(r"(?i)\b(m\.?\s?sc|m\.?\s?s\b|m\.?\s?a\b|master|mba|m\.?\s?phil|mph|m\.?\s?pharm|m\.?\s?eng|"
                           r"m\.?\s?tech|fcps|m\.?\s?d\b|mss|m\.?\s?s\.?\s?s)")


def bd_masters_in_record(meta: dict) -> bool:
    """A BD education entry in the record labelled as a master's / BD postgraduate degree (Owner 2026-12-01)."""
    return any(r["kind"] in ("education", "qualification") and r["country"] == "BD"
               and MASTERS_LABEL.search(r["role"] or "") for r in parse_record_text(record_texts(meta)))


def bd_undergrad_in_record(meta: dict) -> tuple[bool, str]:
    """Code check for an explicit BD undergrad taken from an OpenAlex/ORCID record (Connsier 2026-11-30):
    a BD education entry labelled as a bachelor/MBBS/BDS, or an unlabelled one with a bachelor-length span
    (end - start >= 4 years; >= 5 at a medical/dental college). A shorter or unclear span is Medium."""
    rows = [r for r in parse_record_text(record_texts(meta))
            if r["kind"] in ("education", "qualification") and r["country"] == "BD"]
    for r in rows:
        if is_bachelor_label(r["role"]):
            return True, f"labelled undergrad: {r['org']} {r['role']}"
    for r in rows:
        if DEGREE_LABEL.search(r["role"] or ""):
            continue                       # labelled as something other than a bachelor's
        need = 5 if MEDICAL_SCHOOL.search(r["org"]) else 4
        if r["start"] and r["end"] and r["end"] - r["start"] >= need:
            return True, f"unlabelled {r['org']} {r['start']}-{r['end']} (>= {need} years)"
    return False, "no BD bachelor-labelled or bachelor-length education entry in the record"


INDIRECT_FROM_RECORD = ("early_bd_affiliation", "other_indirect")


TIER = {  # SPEC criterion 5
    "explicit_bd_undergrad": ("High", "bd_undergrad"),
    "explicit_born_raised": ("High", "born_raised_bd"),
    "explicit_both": ("High", "both"),
    "bd_ms_only": ("High", "bd_masters"),              # Owner 2026-12-01: a BD master's is High (SPEC 5)
    "early_bd_affiliation": ("Medium", "indirect"),
    "other_indirect": ("Medium", "indirect"),
    "none": ("Low", None),
}


def _quote_has_bd(q: str) -> bool:
    from ..keywords import scan
    return bool(canonical_bd_institution(q)) or any(h.strength == "strong" for h in scan(q))


def widen_quote(quote: str, text: str, institution: str | None = None, *, chain: bool = False) -> str | None:
    """A degree line whose Bangladeshi institution sits on the adjacent line ("BSc (Honors) ... | 2001" / "Jahangirnagar
    University, Bangladesh"): the line pair as one verbatim span, so the quote alone names the institution (Agent 9,
    criteria 4-5). The next line is tried before the previous one; a neighbour naming the row's institution wins."""
    i = text.find(quote)
    if i < 0:
        return None
    start = text.rfind("\n", 0, i) + 1
    end = text.find("\n", i + len(quote))
    end = len(text) if end < 0 else end
    cands = []
    if end < len(text):
        nxt = text.find("\n", end + 1)
        cands.append(text[start:len(text) if nxt < 0 else nxt])
    if start > 0:
        cands.append(text[text.rfind("\n", 0, start - 1) + 1:i + len(quote)])
    # a long neighbouring paragraph: only its last (previous line) / first (next line) sentence
    if start > 0:
        ps = text.rfind("\n", 0, start - 1) + 1
        k = max(text.rfind(". ", ps, start - 2), text.rfind(".” ", ps, start - 2), text.rfind(".\" ", ps, start - 2))
        if k > ps:
            cands.append(text[k + 2 + (1 if text[k + 1] in "”\"" else 0):i + len(quote)].lstrip())
    if end < len(text):
        nxt = text.find("\n", end + 1)
        nxt = len(text) if nxt < 0 else nxt
        k = text.find(". ", end + 1, nxt)
        if 0 <= k:
            cands.append(text[start:k + 1])
    # a card whose country label is the line above ("Dr. X\nBangladesh\nDr. X is an associate professor ...", Agent 9
    # 2026-12-03): the label and the name header above it, down to the end of the quote
    above = text[:start].rstrip("\n").split("\n")[-2:]
    hdr_cand = None
    for k in (1, 2):
        if len(above) >= k and above[-k].strip() and len(above[-k]) <= 60 and _quote_has_bd(above[-k]):
            hdr = above[-k - 1] if len(above) > k and 0 < len(above[-k - 1].strip()) <= 80 else None
            lines = ([hdr] if hdr else []) + above[-k:]
            hdr_cand = "\n".join(lines) + "\n" + text[start:i + len(quote)]
            break
    if hdr_cand and len(hdr_cand) <= 400 and _quote_has_bd(hdr_cand):
        return hdr_cand
    cands = [c for c in cands if _quote_has_bd(c) and len(c) <= 400 and c.strip()]
    if chain and not cands and start > 0:
        # Medium rows only: the nearest earlier sentence (this line or the line above) with a Bangladesh signal,
        # through the quote ("... taught at ... Jahangirnagar University ...\nDr. X got his PhD ..., and he ranked
        # first among 32,000 students in the Secondary School Certificate exam.", Agent 9 2026-12-04, Hasnat Dewan)
        ps = text.rfind("\n", 0, start - 1) + 1
        region = text[ps:i]
        marks = [0] + [m.end() for m in re.finditer(r"(?<=[.!?])\s+|\n", region)
                       if not re.search(r"\b(?:Dr|Mr|Mrs|Ms|Prof|St|Jr|Sr)\.$", region[:m.start()])]
        for st in reversed(marks):
            cand = text[ps + st:i + len(quote)]
            if len(cand) > 700:
                continue
            if _quote_has_bd(cand[:len(cand) - len(quote)]):
                return cand
    cands.sort(key=len)
    if institution:
        pref = [c for c in cands if canonical_bd_institution(c) == canonical_bd_institution(institution, assume_bd=True)]
        cands = pref or cands
    return cands[0] if cands else None


def closest_line(quote: str, text: str, min_ratio: float = 0.8) -> str | None:
    """Last resort for a quote the model reworded in its middle (an inserted 'Dhaka District', a composite of a
    listing line): the single line of the cited source most similar to it, returned verbatim, if it is >= min_ratio
    similar, is <= 400 chars and carries Bangladesh evidence itself."""
    import difflib
    q = " ".join((quote or "").lower().split())
    if len(q) < 25:
        return None
    best, best_r = None, min_ratio
    for line in text.split("\n"):
        l = " ".join(line.lower().split())
        if not 20 <= len(line) <= 400 or abs(len(l) - len(q)) > max(len(q), len(l)) * 0.5:
            continue
        sm = difflib.SequenceMatcher(None, q, l, autojunk=False)
        if sm.real_quick_ratio() < best_r or sm.quick_ratio() < best_r:
            continue
        if (r := sm.ratio()) >= best_r and _quote_has_bd(line):
            best, best_r = line.strip(), r
    if best is None:      # no similar whole line: the longest verbatim span the quote shares with one line
        qq = " ".join((quote or "").split())
        top = None
        for line in text.split("\n"):
            if not 30 <= len(line) <= 600:
                continue
            for m in difflib.SequenceMatcher(None, qq, line, autojunk=False).get_matching_blocks():
                span = line[m.b:m.b + m.size].strip()
                if m.size >= 40 and _quote_has_bd(span) and (top is None or len(span) > len(top)):
                    top = span
        best = top
    return best


def quote_ownership_problem(name: str | None, texts: list[str], quote: str) -> str | None:
    """Agent 9's roster-ownership check (qa.invariants._span_problems) for an AI verdict: the quote must sit in the
    person's own block, and its sentence must not be another person's. Several occurrences: fine if any one is
    clean. Returns the problem, else None. Only the two span checks (never name_not_on_page)."""
    from ..qa import invariants as I
    toks = set(I.name_tokens(name))
    nq = I.norm_text(quote or "")
    if not toks or not nq:
        return None
    pat = r"\s+".join(re.escape(w) for w in nq.split(" "))
    first = None
    for text in texts:
        lt = unicodedata.normalize("NFC", text).translate(I._QUOTES)
        spans = [(m.start(), m.end()) for m in re.finditer(pat, lt)]
        if not spans:
            continue
        blocks = I.roster_headings(lt)
        probs = [I._span_problems(lt, i, j, toks, blocks) for i, j in spans]
        if not all(probs):
            return None
        first = first or probs[0][0][2]
    return first


_PLACEHOLDER_INST = re.compile(
    r"not (?:named|specified|stated|listed|given|provided|disclosed|available)|unnamed|unspecified|undisclosed|"
    r"\bunknown\b|institution not|no institution|\bn/?a\b", re.I)
_BARE_COUNTRY = re.compile(r"^\W*(bangladesh|bd|india|pakistan|usa|us|uk|canada|china|iran|japan|germany|australia|none|-)\W*$", re.I)


def is_placeholder_institution(v: str) -> bool:
    """A model note in an *_institution column ("Bangladesh (institution not named in listing)", "Not named (Iran)",
    a bare country) is not an institution (Agent 9 2026-12-03)."""
    return bool(_PLACEHOLDER_INST.search(v) or _BARE_COUNTRY.match(v))


NON_PERSON_NAME = re.compile(r"(?i)\b(universit\w*|institut\w*|technolog\w*|bangladesh\w*|department|college|school|faculty|"
                             r"laborator\w*|hospital|engineering|cent(?:re|er)|academy|association|foundation|ministry|commission|recipients?|awards?)\b")


def postprocess(b: Bundle, out: dict) -> dict:
    """Turn validated model output into a `verifications` row (minus model/raw/created)."""
    row = {k: out.get(k) for k in ("verdict", "name", "title", "role_type", "department", "field",
                                    "undergrad_institution", "undergrad_country", "undergrad_degree", "undergrad_year",
                                    "ms_institution", "phd_institution", "phd_year", "joining_year",
                                    "joining_year_source", "homepage_url", "linkedin_url", "evidence_url",
                                    "evidence_quote")}
    sources = {p["url"]: p["text"] for p in b.pages}
    for src, t in b.notes:
        # a note whose source is also a fetched page (a web-lead's seed url) must not replace that page's text
        sources[src] = f"{sources[src]}\n{t}" if src in sources else t
        try:    # the stored record (OpenAlex/ORCID/Wikidata) as plain text: its lines, not a JSON string with \\n escapes
            rec = json.loads(t).get("record_text") if t.lstrip().startswith("{") else None
        except (ValueError, AttributeError):
            rec = None
        if isinstance(rec, str) and rec:
            sources[src] += "\n" + rec

    # evidence quote: must be verbatim in the cited source; otherwise look in the other sources
    row["quote_verified"] = 0
    q = row["evidence_quote"]
    order = [row["evidence_url"]] + [u for u in sources if u != row["evidence_url"]]
    full = {p["url"]: p["full_text"] for p in b.pages if p.get("full_text")}
    for u in order:
        if u in sources and (exact := find_verbatim(q or "", sources[u]) or find_verbatim(q or "", full.get(u, ""))):
            row.update(evidence_url=u, evidence_quote=exact, quote_verified=1)
            break
    else:
        for u in order:     # second chance: trim reworded edges (catalog lines; Agent 8 2026-12-01)
            if q and u in sources and (exact := repair_quote(q, sources[u])):
                row.update(evidence_url=u, evidence_quote=exact, quote_verified=1)
                break
        else:
            for u in order:     # third chance: the closest single line of a source (reworded middle of the quote)
                if q and u in sources and (exact := closest_line(q, sources[u])):
                    row.update(evidence_url=u, evidence_quote=exact, quote_verified=1)
                    break

    # confidence from evidence_kind (never from the model directly)
    kind = out.get("evidence_kind", "none")
    if row["verdict"] == "bd_origin" and kind in ("explicit_bd_undergrad", "explicit_both", "explicit_born_raised") and row["quote_verified"] \
            and row["evidence_quote"] and not _quote_has_bd(row["evidence_quote"]):
        # the degree line alone names no Bangladeshi institution (it is on the next/previous line): widen the quote
        # to the line pair, else it cannot be High
        text = sources.get(row["evidence_url"]) or ""
        wide = widen_quote(row["evidence_quote"], text, row.get("undergrad_institution")) if text else None
        if wide and find_verbatim(wide, text) == wide:
            row["evidence_quote"] = wide
        elif row["evidence_url"] in {p["url"] for p in b.pages}:
            kind = "other_indirect"
            row["rule_note"] = "quote names no Bangladeshi institution (not on an adjacent line): not High"
    from_note = row["evidence_url"] not in {p["url"] for p in b.pages}
    if row["verdict"] == "bd_origin" and kind not in EXPLICIT and row["quote_verified"] and not from_note \
            and row["evidence_quote"] and not _quote_has_bd(row["evidence_quote"]):
        # Medium/indirect rows on a page: the quote should show the Bangladesh evidence too (country label above)
        text = sources.get(row["evidence_url"]) or ""
        wide = widen_quote(row["evidence_quote"], text, chain=True) if text else None
        if wide and find_verbatim(wide, text) == wide:
            row["evidence_quote"] = wide
    if row["verdict"] == "bd_origin" and row["quote_verified"] and not from_note:
        # Agent 9 2026-12-02: Haiku credited graduate students' BD degrees (listed under other headings of a
        # directory page) to the faculty member. The page texts: the cited page, plus its full text.
        # full text wins: a directory "block" can begin at the wrong name (an advisor's) and hide the heading
        cited = [full[row["evidence_url"]]] if row["evidence_url"] in full else \
                [t for u, t in sources.items() if u == row["evidence_url"]]
        if (prob := quote_ownership_problem(row.get("name") or b.person.get("name"), cited, row["evidence_quote"])):
            row["verdict"], kind = "insufficient", "none"
            row["rule_note"] = f"quote belongs to another person on the page ({prob})"
    if row["verdict"] == "bd_origin" and NON_PERSON_NAME.search(b.person.get("name") or ""):
        # a listing-extraction fragment ("Bangladesh Technology" from a wrapped catalog line), not a person: the
        # evidence belongs to the real person named in the block (Connsier 2026-12-03, cand 27781)
        row["verdict"], kind = "insufficient", "none"
        row["rule_note"] = f"candidate name {b.person.get('name')!r} is not a person's name"
    if row["verdict"] == "bd_origin" and kind not in EXPLICIT and row["quote_verified"] and not from_note \
            and row["evidence_quote"] and not _quote_has_bd(row["evidence_quote"]):
        # Medium/indirect needs some Bangladesh signal: when neither the (widened) quote nor anywhere on the cited
        # page has one, the row is unconfirmed, not indirect evidence (Agent 9 2026-12-04, Hasnat Dewan: an SSC
        # quote on an alumni-awards page with no Bangladesh mention; SSC also exists in India/Pakistan)
        from ..keywords import scan
        page_text = "\n".join(filter(None, [sources.get(row["evidence_url"]), full.get(row["evidence_url"])]))
        if not any(h.strength == "strong" for h in scan(page_text)) and not canonical_bd_institution(page_text):   # SSC etc. are weak
            row["verdict"], kind = "insufficient", "none"
            row["rule_note"] = "no Bangladesh signal in the quote or on the cited page"
    if row["verdict"] == "bd_origin" and kind in EXPLICIT and b.meta.get("bd_basis") == "employment_only" \
            and not b.pages:
        kind = "early_bd_affiliation"   # an ORCID record with only BD jobs cannot show a BD degree
    if row["verdict"] == "bd_origin" and kind in ("explicit_bd_undergrad", "explicit_both") and from_note \
            and b.meta.get("record_text"):
        ok, reason = bd_undergrad_in_record(b.meta)
        if not ok:
            # no bachelor-level BD entry: a labelled BD master's is High/bd_masters; an entry too short or
            # unclear to be a degree is Medium/indirect
            if kind == "explicit_bd_undergrad":
                kind = "bd_ms_only" if bd_masters_in_record(b.meta) else "other_indirect"
            else:
                kind = "explicit_born_raised"
            row["rule_note"] = reason
    if row["verdict"] == "bd_origin" and kind not in EXPLICIT:
        # Connsier's rules: international bodies in BD are no evidence; an early BD affiliation from an
        # OpenAlex/ORCID record must be Bangladeshi, before the PhD / first non-BD job, and span >= 2 years.
        why = None
        if INTL_BODY_RE.search(row["evidence_quote"] or ""):
            why = "evidence names an international body"
        elif from_note and intl_only_bd_affiliation(b.meta):
            why = "all BD affiliations are international bodies"
        elif from_note and b.meta and kind in INDIRECT_FROM_RECORD:
            ok, reason = early_bd_qualifies(b.meta)
            if not ok:
                why = reason
        if why:
            row["verdict"], kind = "insufficient", "none"
            row["rule_note"] = why
    # Wikidata citizenship (Connsier 2026-12-01): "Country of citizenship: Bangladesh" alone is Medium/indirect,
    # never High and never dropped; a BD birthplace or degree stays explicit.
    if b.meta.get("source") == "wikidata" and row["verdict"] in ("bd_origin", "insufficient") \
            and not row.get("rule_note"):
        cit = next((l for l in (b.meta.get("record_text") or "").splitlines()
                    if WD_CITIZEN.match(l.strip())), None)
        quote_is_cit = bool(row["evidence_quote"]) and bool(WD_CITIZEN.search(row["evidence_quote"]))
        if row["verdict"] == "bd_origin" and kind in EXPLICIT and quote_is_cit:
            kind, row["rule_note"] = "other_indirect", "wikidata citizenship alone is Medium/indirect"
        elif cit and (row["verdict"] == "insufficient" or (row["verdict"] == "bd_origin" and kind == "none")):
            for src, text in b.notes:
                if (exact := find_verbatim(cit.strip(), text)):
                    row.update(verdict="bd_origin", evidence_url=src, evidence_quote=exact, quote_verified=1)
                    kind, row["rule_note"] = "other_indirect", "code: wikidata citizenship Bangladesh = Medium/indirect"
                    break
    # Deterministic upgrade (Connsier / SPEC 5): when an OpenAlex/ORCID record meets the early-affiliation or
    # faculty-post rule, it is Medium/indirect even if the model missed it. Never overrides not_bd, and
    # overrides topic_only only when there are no pages (no page context the model may have relied on).
    if b.meta.get("record_text") and not row.get("rule_note") and (
            row["verdict"] == "insufficient" or (row["verdict"] == "bd_origin" and kind == "none")
            or (row["verdict"] == "topic_only" and not b.pages)):
        ok, reason, r = early_bd_match(b.meta)
        if ok and r is not None and recognizably_bd(r["org"]):
            for src, text in b.notes:
                if exact := find_verbatim(r["line"], text):
                    row.update(verdict="bd_origin", evidence_url=src, evidence_quote=exact, quote_verified=1)
                    kind = "early_bd_affiliation"
                    row["rule_note"] = "code upgrade: " + reason
                    break
    if row["verdict"] == "bd_origin":
        conf, basis = TIER.get(kind, ("Low", None))
        row["confidence"], row["origin_basis"] = conf, basis
    else:
        row["confidence"], row["origin_basis"] = None, None

    # role: the stricter of model and title rules (an excluded word always excludes)
    rt = role_from_title(row["title"])
    if rt == "excluded" or row["role_type"] is None:
        row["role_type"] = rt or row["role_type"]
    elif row["role_type"] == "excluded" and RCT_FACULTY.search(row["title"] or ""):
        row["role_type"] = rt       # "Research/Teaching Faculty" (SPEC 3, 2026-12-01); older outputs said excluded
    if not row["title"] and (t := orcid_title(b.meta)):
        row["title"] = t            # for hand checks; set after role_type so it never changes the role
        if t.startswith(NO_ROLE_TITLE):
            row["role_type"] = None   # no title known: unknown, never 'excluded' (Agent 3 / Connsier)

    if row["joining_year"] is None:
        row["joining_year_source"] = None
    elif row["joining_year_source"] is None:
        row["joining_year"] = None
    for k in ("undergrad_year", "phd_year", "joining_year"):
        if row[k] is not None and not (1940 <= row[k] <= 2030):
            row[k] = None

    # URLs must literally appear in what we fetched (text or links); LinkedIn is recorded, never fetched
    hay = "\n".join(sources.values()) + "\n" + "\n".join(full.values()) + "\n" + "\n".join(
        l.get("href", "") for p in b.pages for l in p.get("links", []))
    for k in ("homepage_url", "linkedin_url"):
        u = row[k]
        if u and (u not in hay or not u.startswith(("http://", "https://"))):
            row[k] = None
    if row["linkedin_url"] and "linkedin.com/" not in row["linkedin_url"]:
        row["linkedin_url"] = None

    for k in ("undergrad_institution", "ms_institution", "phd_institution"):
        if row[k] and is_placeholder_institution(row[k]):
            row[k] = None       # a model note, not an institution (undergrad_country keeps the country)
    if row["undergrad_institution"]:
        in_bd = (row["undergrad_country"] or "").strip().lower() in ("bangladesh", "bd", "east pakistan")
        canon = canonical_bd_institution(row["undergrad_institution"], assume_bd=in_bd)
        if canon:
            row["undergrad_institution"] = canon
        # consistency (Connsier 2026-12-01): a BD bachelor's that is evidenced wins over the master's basis
        if row.get("origin_basis") == "bd_masters" and canon and in_bd:
            row["origin_basis"] = "bd_undergrad"
    return row


# ----------------------------------------------------------------------------- one candidate
COLS = ["cand_id", "verdict", "confidence", "origin_basis", "name", "title", "role_type", "department", "field",
        "undergrad_institution", "undergrad_country", "undergrad_degree", "undergrad_year", "ms_institution",
        "phd_institution", "phd_year", "joining_year", "joining_year_source", "homepage_url", "linkedin_url",
        "evidence_url", "evidence_quote", "quote_verified", "model", "raw_json", "created_at"]


def judge(b: Bundle, model: str = DEFAULT_MODEL, *, caller: Callable = call_claude, retries: int = 2) -> tuple[dict, dict, dict]:
    """Prompt → model → validated output → row. Returns (row, raw_output, meta)."""
    msg = build_prompt(b)
    last = None
    for attempt in range(retries + 1):
        try:
            out, meta = caller(msg, model)
        except ModelError as e:
            last = e
            if not e.retryable or e.limit_hit:
                raise
            time.sleep(min(60, 5 * 2 ** attempt))
            continue
        errs = validate(out)
        if not errs:
            return postprocess(b, out), out, meta
        last = ModelError(f"schema: {errs[:5]}", retryable=True)
    raise last


FASTPATH = True   # Owner 2026-12-01: decide conclusive BD bachelor's/master's evidence by rule, without the AI
BATCH_SIZE = 8         # candidates per CLI call (Connsier 2026-12-01: machine CPU pressure)
BATCH_CHARS = 90_000   # prompt budget per batch call


ABBREV_MODEL = "rule:abbrev_only"


def abbrev_only(b: Bundle) -> list[str] | None:
    """Connsier 2026-12-01: a keyword candidate with no BD keyword hit on its own pages, or whose hits are ALL weak
    institution abbreviations ('KU' =
    Kansas, not Khulna), with no strong hit and no BD place/exam/country term, has no Bangladesh evidence worth an
    AI call. Returns the matched abbreviations, else None. Never for candidates found through an outside BD list
    (source_note discovery/source_url), and never by name. Not an exclusion: other sources can re-open the person."""
    from ..keywords import scan
    from ..keywords.ref import is_abbrev
    if b.person.get("source") != "keyword" or not b.pages:
        return None
    if b.meta.get("discovery") or b.meta.get("source_url"):
        return None
    hits = [h for p in b.pages for h in scan(p["text"])]
    if not hits:
        return []          # zero hits on the person's own pages (Agent 3's rescan criterion)
    if not all(h.strength == "weak" and h.kw_group == "institution" and is_abbrev(h.matched)
                           for h in hits):
        return None
    return sorted({h.matched for h in hits})


def _abbrev_row(con, cand_id: int, abbrevs: list[str]) -> dict:
    row = {k: None for k in COLS}
    row.update(cand_id=cand_id, verdict="insufficient", quote_verified=0, model=ABBREV_MODEL, created_at=now_iso(),
               raw_json=json.dumps({"rule_note": f"abbrev_only: only weak abbreviation hits {abbrevs}",
                                    "reason": "abbrev_only", "note_sha": note_sha(con, cand_id)}, ensure_ascii=False))
    return row


def _prepare(con, cand_id, *, reader, links_reader, fastpath) -> tuple[Bundle | None, dict | None]:
    """(bundle, finished_row). finished_row is set when no AI is needed (rule fast path or no cached text)."""
    b = gather(con, cand_id, reader=reader, links_reader=links_reader)
    if (FASTPATH if fastpath is None else fastpath) and (b.pages or b.notes):
        from . import fastpath as F
        fp = F.decide(b, b.person["source"], b.person["name"])
        if fp is not None:
            return b, {**fp, "cand_id": cand_id, "created_at": now_iso(),
                       "raw_json": json.dumps({"rule_note": fp["rule_note"], "note_sha": note_sha(con, cand_id)},
                                              ensure_ascii=False)}
    if (ab := abbrev_only(b)) is not None:
        return b, _abbrev_row(con, cand_id, ab)
    if not b.pages and not b.notes:
        row = {k: None for k in COLS}
        row.update(cand_id=cand_id, verdict="insufficient", quote_verified=0, model="none",
                   raw_json=json.dumps({"reason": "no cached text"}), created_at=now_iso())
        return b, row
    return b, None


def _model_row(con, cand_id, r: dict, raw: dict, meta: dict, model: str, cost_share: float = 1.0, **extra) -> dict:
    cost = meta.get("cost_usd")
    return {**r, "cand_id": cand_id, "model": model, "created_at": now_iso(),
            "raw_json": json.dumps({"output": raw, "rule_note": r.get("rule_note"), "note_sha": note_sha(con, cand_id),
                                    "cached": cached_urls(con, cand_id),
                                    "await_profile": 1 if r.get("verdict") == "insufficient"
                                    and not profile_urls(con, cand_id) else None,
                                    "cost_usd": cost * cost_share if cost is not None else None,
                                    "usage": meta.get("usage"), **extra}, ensure_ascii=False)}


def _write(con, row: dict) -> None:
    with db.tx(con):
        con.execute(f"INSERT OR REPLACE INTO verifications({','.join(COLS)}) VALUES ({','.join('?' * len(COLS))})",
                    [row.get(k) for k in COLS])
        con.execute("UPDATE candidates SET status='verified' WHERE cand_id=?", (row["cand_id"],))


def verify(con: sqlite3.Connection, cand_id: int, *, model: str = DEFAULT_MODEL, reader=_default_reader,
           links_reader=_default_links, caller: Callable = call_claude, fastpath: bool | None = None,
           before_ai: Callable | None = None) -> dict | None:
    """Verify one candidate and write `verifications`. Skips if already verified (criterion 18).
    The rule fast path runs first; `before_ai` (the throttle) is called only right before a model call."""
    if _has_final(con, cand_id):
        return None
    b, row = _prepare(con, cand_id, reader=reader, links_reader=links_reader, fastpath=fastpath)
    if row is None:
        if before_ai:
            before_ai()
        r, raw, meta = judge(b, model, caller=caller)
        row = _model_row(con, cand_id, r, raw, meta, model)
    _write(con, row)
    return row


def verify_batch(con: sqlite3.Connection, cand_ids: list[int], *, model: str = DEFAULT_MODEL,
                 reader=_default_reader, links_reader=_default_links, caller: Callable = call_claude,
                 batch_caller: Callable = call_claude_batch, fastpath: bool | None = None,
                 before_ai: Callable | None = None, batch_size: int | None = None) -> dict:
    """Verify several candidates: rule/empty ones are written without the AI; the rest go to the model in
    batches of up to `batch_size` per CLI call. Each batch item is validated and post-processed exactly like a
    single verification; an item that is missing or invalid is re-run alone. No CLI call when nothing needs AI.
    Returns stats {done, rule, ai_calls, batch_calls, single_calls, cost_usd, errors: {cand_id: msg}}.
    A usage-limit ModelError propagates (unwritten candidates stay as the caller left them)."""
    size = batch_size or BATCH_SIZE
    st = {"done": 0, "rule": 0, "ai_calls": 0, "batch_calls": 0, "single_calls": 0, "cost_usd": 0.0, "errors": {}}
    need: list[tuple[int, Bundle]] = []
    for cid in cand_ids:
        if _has_final(con, cid):
            continue
        try:
            b, row = _prepare(con, cid, reader=reader, links_reader=links_reader, fastpath=fastpath)
        except Exception as e:  # noqa: BLE001
            st["errors"][cid] = str(e)[:300]
            continue
        if row is not None:
            _write(con, row)
            st["done"] += 1
            st["rule"] += str(row.get("model", "")).startswith("rule:")
        else:
            need.append((cid, b))

    def single(cid, b):
        if before_ai:
            before_ai()
        st["ai_calls"] += 1
        st["single_calls"] += 1
        try:
            r, raw, meta = judge(b, model, caller=caller)
        except ModelError as e:
            if e.limit_hit:
                raise
            st["errors"][cid] = str(e)[:300]
            return
        _write(con, _model_row(con, cid, r, raw, meta, model))
        st["done"] += 1
        st["cost_usd"] += meta.get("cost_usd") or 0

    chunks, cur, chars = [], [], 0
    for cid, b in need:
        msg = build_prompt(b)
        if cur and (len(cur) >= size or chars + len(msg) > BATCH_CHARS):
            chunks.append(cur)
            cur, chars = [], 0
        cur.append((cid, b, msg))
        chars += len(msg)
    if cur:
        chunks.append(cur)
    for chunk in chunks:
        if len(chunk) == 1:
            single(chunk[0][0], chunk[0][1])
            continue
        if before_ai:
            before_ai()
        st["ai_calls"] += 1
        st["batch_calls"] += 1
        try:
            items, meta = batch_caller([m for _, _, m in chunk], model)
        except ModelError as e:
            if e.limit_hit:
                raise
            items, meta = {}, {}
        st["cost_usd"] += meta.get("cost_usd") or 0
        for i, (cid, b, _) in enumerate(chunk, 1):
            it = items.get(i)
            if it is None or validate(it):
                single(cid, b)          # missing or invalid item: re-run this candidate alone
                continue
            r = postprocess(b, it)
            _write(con, _model_row(con, cid, r, it, meta, model, cost_share=1 / len(chunk),
                                   batch={"size": len(chunk), "n": i}))
            st["done"] += 1
    return st


# ----------------------------------------------------------------------------- queue
GATED_SOURCES = ("openalex", "openalex_name", "orcid", "wikidata", "dblp")   # scholarly.should_verify decides these


def _gate(con, cand_id: int) -> tuple[bool, bool]:
    """(verify_now, deferred). Agent 4's gate for OpenAlex/ORCID; keyword candidates always pass."""
    from .. import scholarly
    if scholarly.should_verify(con, cand_id):      # logs its own reason to data/work/scholarly_gate.jsonl
        return True, False
    from ..scholarly.gate import decide
    return False, decide(con, cand_id)[1].startswith("deferred")


def _lock_path():
    from .. import paths
    return paths.CACHE_DIR / "locks" / "verify_queue.lock"


def runner_pid() -> int | None:
    """PID of the live verify queue runner, from the lock file; None if no runner holds the lock."""
    import fcntl
    p = _lock_path()
    if not p.exists():
        return None
    with open(p, "a+") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.seek(0)
            txt = f.read().strip()
            return int(txt) if txt.isdigit() else None
        fcntl.flock(f, fcntl.LOCK_UN)
        return None          # nobody holds it: any pid in the file is stale


def stop_runner(timeout_s: float = 60) -> str:
    """SIGTERM the runner named in the lock file (only if its cmdline is a verify run) and wait for it."""
    import signal
    pid = runner_pid()
    if pid is None:
        return "no runner"
    try:
        cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        return f"pid {pid} not found"
    if "verify" not in cmd or " run" not in cmd:
        return f"pid {pid} is not a verify runner ({cmd[:80]!r}); not signalled"
    os.kill(pid, signal.SIGTERM)
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        if runner_pid() is None:
            return f"stopped pid {pid}"
        time.sleep(0.5)
    return f"pid {pid} still holds the lock after {timeout_s}s"


def die_with_parent() -> None:
    """Linux: get SIGTERM when the parent process dies (e.g. 'uv run' killed by a tool's time limit)."""
    import ctypes
    import signal
    try:
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, int(signal.SIGTERM))   # PR_SET_PDEATHSIG = 1
    except (OSError, AttributeError):
        pass
    if os.getppid() == 1:            # parent already gone before prctl took effect
        os.kill(os.getpid(), signal.SIGTERM)


def _gate_batch(con) -> dict[int, tuple[bool, bool]]:
    """One batch decision for every pending OpenAlex/ORCID candidate (Agent 4's decide_many)."""
    from ..scholarly.gate import _surname_key, decide_many
    try:
        return {cid: (ok, (not ok) and reason.startswith("deferred")) for cid, (ok, reason) in decide_many(con).items()}
    finally:
        release_memory(_surname_key)


def release_memory(*caches) -> None:
    """Give the batch gate's memo caches and freed heap back to the OS (the host has 8 GB for 6 crawl shards, the
    export and this runner): ~150 MB of a 360 MB gate pass stayed resident otherwise."""
    import gc
    for c in caches:
        c.cache_clear()
    gc.collect()
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


def run_queue(con: sqlite3.Connection, workers: int = 2, *, model: str = DEFAULT_MODEL, limit: int | None = None,
              db_path=None, throttle: Throttle | None = None, caller: Callable = call_claude,
              reader=_default_reader, links_reader=_default_links, retry_errors: bool = False,
              gate: Callable = _gate, watch_s: float | None = None, sleep: Callable = time.sleep,
              batch_caller: Callable | None = None, batch_size: int | None = None) -> dict:
    """Process pending candidates with N worker threads, each gated by the shared throttle.

    One pass walks the pending candidates in cand_id order. OpenAlex/ORCID candidates first go through
    `scholarly.should_verify`; rejected ones stay `pending`. "Deferred" ones (institution not crawled
    yet) are re-asked on every pass; other rejections are not re-asked by the same process. With
    `watch_s`, a new pass starts every `watch_s` seconds until the process is killed (phase 3).

    Resumable: only one queue runner may exist (file lock); on start it returns rows a killed run left
    `in_progress` to `pending`. Finished candidates are never redone."""
    import fcntl
    from .. import paths
    lock_dir = paths.CACHE_DIR / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lk = open(lock_dir / "verify_queue.lock", "a+")   # "a+": never truncate the holder's pid
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lk.close()
        raise RuntimeError(f"another verify queue runner is active (pid {runner_pid() or '?'})")
    lk.seek(0)
    lk.truncate()
    lk.write(str(os.getpid()))   # pidfile for 'bdfc verify stop'
    lk.flush()
    try:
        _reconcile_status(con)
        if retry_errors:
            con.execute("UPDATE candidates SET status='pending' WHERE status='error'")
        db_file = db_path or con.execute("PRAGMA database_list").fetchone()["file"]
        thr = throttle or Throttle(model=model, db_path=db_file)
        rejected: dict[int, str] = {}  # gate rejections -> urls then: re-asked by this process only when urls change
        total = {"done": 0, "error": 0, "skipped": 0, "deferred": 0, "rule": 0, "ai_calls": 0, "cost_usd": 0.0,
                 "passes": 0}
        decided, decided_at = {}, 0.0
        asked: dict[int, str] = {}     # cand_id -> its urls when the gate was last asked per candidate
        while True:
            pass_gate = gate
            if gate is _gate:     # default: one batch decision, reused for GATE_REFRESH_S; per-candidate for new ids
                if time.time() - decided_at >= GATE_REFRESH_S:
                    decided, decided_at = _gate_batch(con), time.time()   # ~6 CPU-min on 10k pending (names)
                    asked.clear()
                    for k in range(0, len(decided), 500):      # the batch already saw every attached page
                        ch = [c for c in list(decided)[k:k + 500] if not decided[c][0]]
                        asked.update({r["cand_id"]: r["urls"] or "[]" for r in con.execute(
                            f"SELECT cand_id, urls FROM candidates WHERE cand_id IN ({','.join('?' * len(ch))})", ch)} if ch else {})
                pass_gate = lambda c, cid, d=decided, sn=asked: _cached_gate(c, cid, d, sn)  # noqa: E731
            if total["passes"]:
                _reconcile_status(con)     # between passes no worker holds a claim: free any stuck in_progress
            st = _one_pass(db_file, workers, model=model, limit=limit, thr=thr, caller=caller, reader=reader,
                           links_reader=links_reader, gate=pass_gate, rejected=rejected,
                           batch_caller=batch_caller, batch_size=batch_size)
            for k in ("done", "error", "skipped", "deferred", "rule", "ai_calls", "cost_usd"):
                total[k] += st[k]
            total["passes"] += 1
            log.info("verify pass %d: %s", total["passes"], st)
            if limit is not None:
                limit -= st["done"] + st["error"]
            if watch_s is None or (limit is not None and limit <= 0):
                return total
            sleep(watch_s)
            _requeue_stale(con)     # pages cached since the last pass (Agent 6's crawls): redo their rows now
    finally:
        fcntl.flock(lk, fcntl.LOCK_UN)
        lk.close()


def _requeue_stale(con: sqlite3.Connection) -> int:
    """Watch mode: what `reverify-stale` does at a relaunch, every pass (2 s), so a page cached an hour ago is not
    waiting for the next relaunch. Rows are backed up and flagged only; the queue replaces them atomically."""
    from .. import paths
    try:
        ids = stale_verifications(con)
        if not ids:
            return 0
        out = paths.HOME / "data" / "work" / f"reverify_backup_{now_iso().replace(':', '')}.jsonl"
        n = reset_for_reverify(con, ids, out)
        log.info("verify: %d stale verifications queued for re-verification (backup %s)", n, out)
        return n
    except Exception:          # never let the maintenance step kill the runner
        log.exception("verify: requeue of stale verifications failed")
        return 0


def _cached_gate(con, cand_id: int, decided: dict, asked: dict | None = None) -> tuple[bool, bool]:
    """The batch decision, except that a candidate still *deferred* in it is asked again when it now has a fetched
    web page attached (Agent 6 caches pages for deferred name-discovery leads): its decision may have changed since
    the batch ran, and waiting for the next refresh would delay it up to GATE_REFRESH_S. Each url set is asked once
    (`asked`): a per-candidate gate call costs seconds, and a page without BD hits stays deferred."""
    d = decided.get(cand_id)
    if d is None or d[0]:
        return d if d is not None else _gate(con, cand_id)
    # deferred or rejected: a page attached since the batch (web leads, --candidate-urls) can change the decision,
    # e.g. a page on the institution's own domain lifts the "ORCID employment is all abroad" rejection (cand 8286)
    r = con.execute("SELECT urls FROM candidates WHERE cand_id=?", (cand_id,)).fetchone()
    urls = (r["urls"] or "[]") if r else "[]"
    try:
        has_page = any(u.startswith("http") and "orcid.org/" not in u for u in json.loads(urls))
    except ValueError:
        has_page = False
    if not has_page or (asked is not None and asked.get(cand_id) == urls):
        return d
    out = _gate(con, cand_id)
    if asked is not None:
        asked[cand_id] = urls
    return out


def _reconcile_status(con: sqlite3.Connection) -> None:
    """Only the single queue runner (file lock) claims candidates, so when no pass is running an `in_progress`
    candidate is stuck: back to `pending`, or `verified` if it already has a verification."""
    con.execute("UPDATE candidates SET status='pending' WHERE status='in_progress' "
                "AND cand_id NOT IN (SELECT cand_id FROM verifications)")
    con.execute("UPDATE candidates SET status='verified' WHERE status!='verified' "
                "AND cand_id IN (SELECT cand_id FROM verifications)")


PLAN_REFRESH_S = 300
GATE_REFRESH_S = float(os.environ.get("BDFC_GATE_REFRESH_S", 3600))   # the scholarly batch gate costs minutes of CPU; deferrals change slowly (crawl status). Env: shorter while a crawl drains
# Connsier 2026-11-30: keyword candidates first, then candidates at institutions whose crawl is done,
# then the rest (no seed-list-specific ordering: that would bias the evaluation).
PRIORITY_SQL = """
SELECT c.cand_id, c.source, c.status = 'verified' AS redo FROM candidates c
LEFT JOIN institutions i ON i.inst_id = c.inst_id LEFT JOIN verifications v ON v.cand_id = c.cand_id
WHERE c.status = 'pending' OR (c.status = 'verified' AND json_extract(v.raw_json, '$.reverify') = 1)
ORDER BY (c.source != 'keyword'), (COALESCE(i.crawl_status, '') != 'done'), c.cand_id
"""


def _one_pass(db_file, workers, *, model, limit, thr, caller, reader, links_reader, gate, rejected,
              batch_caller=None, batch_size=None) -> dict:
    # Batching needs a batch caller; a custom single `caller` (tests) without one means one candidate per call.
    bcaller = batch_caller if batch_caller is not None else (call_claude_batch if caller is call_claude else None)
    bsize = (batch_size or BATCH_SIZE) if bcaller is not None else 1
    stats = {"done": 0, "error": 0, "skipped": 0, "deferred": 0, "rule": 0, "ai_calls": 0, "cost_usd": 0.0}
    lock = threading.Lock()
    budget = [limit]
    seen: set[int] = set()   # handed out (or gated out) in this pass
    plan: list = []          # pending ids in priority order, rebuilt every PLAN_REFRESH_S
    planned_at = [0.0]

    def next_id(wc) -> tuple[int, str, bool] | None:
        with lock:
            if not plan or time.time() - planned_at[0] > PLAN_REFRESH_S:
                plan[:] = [(r[0], r[1], bool(r[2])) for r in wc.execute(PRIORITY_SQL) if r[0] not in seen]
                plan.reverse()                      # pop() from the end = highest priority first
                planned_at[0] = time.time()
            while plan:
                cid, source, redo = plan.pop()
                if cid not in seen:
                    seen.add(cid)
                    return cid, source, redo
            return None

    def take() -> bool:
        with lock:
            if budget[0] is None:
                return True
            if budget[0] <= 0:
                return False
            budget[0] -= 1
            return True

    def give_back(cid=None):
        with lock:
            if budget[0] is not None:
                budget[0] += 1
            if cid is not None:                       # revisit it in this pass
                seen.discard(cid)
                planned_at[0] = 0.0

    def worker():
        wc = db.connect(db_file)
        try:
            while True:
                batch = []
                while len(batch) < bsize and take():
                    nxt = next_id(wc)
                    if nxt is None:
                        give_back()
                        break
                    cid, source, redo = nxt
                    if redo:                # re-verification: already gated; stays 'verified' with its old row
                        batch.append(cid)
                        continue
                    if source in GATED_SOURCES:
                        try:
                            urls_now = (wc.execute("SELECT urls FROM candidates WHERE cand_id=?", (cid,)).fetchone()
                                        or {"urls": None})["urls"] or "[]"
                            ok, deferred = (False, False) if rejected.get(cid) == urls_now else gate(wc, cid)
                        except Exception as e:  # noqa: BLE001 - a gate failure must not kill the worker
                            log.error("gate failed for cand %s: %s: %s", cid, type(e).__name__, str(e)[:200])
                            ok, deferred = False, True      # try again next pass
                        if not ok:
                            give_back()
                            with lock:
                                stats["deferred" if deferred else "skipped"] += 1
                                if not deferred:
                                    rejected[cid] = urls_now      # not re-asked until its urls change
                            continue
                    if wc.execute("UPDATE candidates SET status='in_progress' WHERE cand_id=? AND status='pending'",
                                  (cid,)).rowcount != 1:
                        give_back()
                        continue
                    batch.append(cid)
                if not batch:
                    return
                try:
                    st = verify_batch(wc, batch, model=model, reader=reader, links_reader=links_reader,
                                      caller=caller, batch_caller=bcaller or call_claude_batch,
                                      before_ai=thr.wait_if_needed, batch_size=bsize)
                except ModelError as e:
                    if not e.limit_hit:
                        raise
                    # plan limit: put unwritten candidates back, block every worker until reset
                    log.warning("usage limit reported by CLI; blocking until window reset")
                    for cid in batch:
                        if not wc.execute("SELECT 1 FROM verifications WHERE cand_id=?", (cid,)).fetchone():
                            wc.execute("UPDATE candidates SET status='pending' WHERE cand_id=?", (cid,))
                            give_back(cid)
                    if hasattr(thr, "report_limit_hit"):
                        thr.report_limit_hit()
                    continue
                except Exception as e:  # noqa: BLE001 - a bad batch must not stop the queue
                    st = {"done": 0, "rule": 0, "ai_calls": 0, "cost_usd": 0.0,
                          "errors": {cid: str(e)[:300] for cid in batch}}
                for cid, msg in st["errors"].items():
                    log.error("cand %s failed: %s", cid, msg)
                    wc.execute("UPDATE candidates SET status='error' WHERE cand_id=? "   # never un-verify a redo
                               "AND cand_id NOT IN (SELECT cand_id FROM verifications)", (cid,))
                with lock:
                    stats["done"] += st["done"]
                    stats["rule"] += st["rule"]
                    stats["ai_calls"] += st["ai_calls"]
                    stats["cost_usd"] += st["cost_usd"]
                    stats["error"] += len(st["errors"])
        finally:
            wc.close()

    ts = [threading.Thread(target=worker, daemon=True) for _ in range(max(1, workers))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return stats


# ----------------------------------------------------------------------------- maintenance
TX_BATCH = 500  # max rows per write transaction on census.db (crawlers share the write lock)


def reset_for_reverify(con: sqlite3.Connection, cand_ids: list[int], backup_path) -> int:
    """Queue verified candidates for re-verification WITHOUT removing anything: their verification rows are backed
    up (JSON lines) and flagged `reverify` in raw_json; the candidate stays 'verified' and the old row stays
    visible until the queue writes its replacement with one INSERT OR REPLACE (same transaction as the status),
    so a reader never sees a verified person disappear (Connsier 2026-12-01). Safe while the runner is active."""
    rows = [dict(r) for k in range(0, len(cand_ids), TX_BATCH) for r in con.execute(
        f"SELECT * FROM verifications WHERE cand_id IN ({','.join('?' * len(cand_ids[k:k + TX_BATCH]))})",
        cand_ids[k:k + TX_BATCH])]
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    with open(backup_path, "a") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    ids = [r["cand_id"] for r in rows]
    for k in range(0, len(ids), TX_BATCH):  # short write transactions (DB rule: <= 500 rows each)
        chunk = ids[k:k + TX_BATCH]
        with db.tx(con):
            con.execute("UPDATE verifications SET raw_json=json_set(COALESCE(raw_json,'{}'),'$.reverify',1) "
                        f"WHERE cand_id IN ({','.join('?' * len(chunk))})", chunk)
    return len(rows)


def _has_final(con, cand_id: int) -> bool:
    """A verification exists and is not waiting to be redone."""
    return con.execute("SELECT 1 FROM verifications WHERE cand_id=? AND "
                       "COALESCE(json_extract(raw_json,'$.reverify'),0)=0", (cand_id,)).fetchone() is not None


def backfill_orcid_titles(con: sqlite3.Connection) -> int:
    """Fill blank titles of ORCID verifications with the ORCID role text (or a marked description)."""
    rows = con.execute("SELECT v.cand_id, c.source_note FROM verifications v JOIN candidates c USING(cand_id) "
                       "WHERE c.source='orcid' AND (v.title IS NULL OR v.title='')").fetchall()
    upd = []
    for r in rows:
        try:
            t = orcid_title(json.loads(r["source_note"] or "{}"))
        except ValueError:
            t = None
        if t:
            upd.append((t, r["cand_id"]))
    for k in range(0, len(upd), TX_BATCH):
        with db.tx(con):
            con.executemany("UPDATE verifications SET title=? WHERE cand_id=?", upd[k:k + TX_BATCH])
    return len(upd)


def note_sha(con: sqlite3.Connection, cand_id: int) -> str:
    """Fingerprint of the candidate's source_note + urls at verification time (detects later enrichment)."""
    import hashlib
    r = con.execute("SELECT source_note, urls FROM candidates WHERE cand_id=?", (cand_id,)).fetchone()
    return hashlib.sha1(f"{r['source_note'] or ''}\x00{r['urls'] or ''}".encode()).hexdigest()[:16]


def cached_urls(con: sqlite3.Connection, cand_id: int) -> list[str]:
    """The candidate's urls (and listing profile) that are fetched OK right now: the pages its bundle can read."""
    c = con.execute("SELECT c.urls, l.profile_url FROM candidates c LEFT JOIN listings l USING(listing_id) "
                    "WHERE c.cand_id=?", (cand_id,)).fetchone()
    if c is None:
        return []
    urls = ([c["profile_url"]] if c["profile_url"] else []) + json.loads(c["urls"] or "[]")
    return sorted({u for u in urls if con.execute("SELECT 1 FROM pages WHERE url=? AND status='ok'", (u,)).fetchone()})


PROFILE_PAGE_TYPES = ("profile", "directory")


def profile_urls(con: sqlite3.Connection, cand_id: int) -> list[str]:
    """The person's official faculty page(s) we can read: the listing profile, or a cached url fetched as a
    profile/directory page. A verdict decided without one rests on OpenAlex/ORCID/Wikidata text alone."""
    c = con.execute("SELECT c.urls, l.profile_url FROM candidates c LEFT JOIN listings l USING(listing_id) "
                    "WHERE c.cand_id=?", (cand_id,)).fetchone()
    if c is None:
        return []
    out = []
    for u in ([c["profile_url"]] if c["profile_url"] else []) + json.loads(c["urls"] or "[]"):
        pg = con.execute("SELECT page_type FROM pages WHERE url=? AND status='ok'", (u,)).fetchone()
        if pg and (u == c["profile_url"] or pg["page_type"] in PROFILE_PAGE_TYPES):
            out.append(u)
    return sorted(set(out))


def mark_await_profile(con: sqlite3.Connection, *, dry_run: bool = False) -> dict:
    """Owner audit (2026-12-01): 'insufficient' verdicts decided without the person's faculty profile are not real
    negatives. Flag them (raw_json.await_profile=1); reverify-stale redoes them once a profile is readable
    (Agent 6's --insufficient-followup adds the url, or a listing match gives a profile_url)."""
    rows = con.execute("SELECT cand_id, json_extract(raw_json,'$.await_profile') aw FROM verifications "
                       "WHERE verdict='insufficient' AND model != 'none'").fetchall()
    without = [r["cand_id"] for r in rows if not profile_urls(con, r["cand_id"])]
    todo = [c for c, aw in ((r["cand_id"], r["aw"]) for r in rows) if c in set(without) and not aw]
    if not dry_run:
        for k in range(0, len(todo), TX_BATCH):
            chunk = todo[k:k + TX_BATCH]
            with db.tx(con):
                con.execute("UPDATE verifications SET raw_json=json_set(COALESCE(raw_json,'{}'),'$.await_profile',1) "
                            f"WHERE cand_id IN ({','.join('?' * len(chunk))})", chunk)
    return {"insufficient": len(rows), "with_profile": len(rows) - len(without), "without_profile": len(without),
            "newly_flagged": len(todo), "dry_run": dry_run}


def _fetched_since(con, cand_id: int, cached: str | None, created_at: str) -> bool:
    """A listed url is readable now but was not when the row was verified: compared with the row's `cached` list,
    or, for rows from before that list existed, by the page's fetched_at being later than the verification."""
    now = cached_urls(con, cand_id)
    if cached is not None:
        return bool(set(now) - set(json.loads(cached)))
    return any(con.execute("SELECT 1 FROM pages WHERE url=? AND fetched_at > ?", (u, created_at)).fetchone() for u in now)


def stale_verifications(con: sqlite3.Connection) -> list[int]:
    """Verified OpenAlex/ORCID/Wikidata/DBLP candidates whose note or urls changed since they were verified, or
    (AI-verified only) one of whose urls got fetched after it (e.g. a Wikipedia article Agent 4 linked, fetched later by the crawler).
    Rows verified before note_sha existed count as stale only if they now carry ORCID enrichment; rows verified
    before the cached list existed use the page's fetch time."""
    out = []
    for r in con.execute("SELECT v.cand_id, json_extract(v.raw_json,'$.note_sha') sha, "
                         "json_extract(v.raw_json,'$.cached') cached, v.model, v.created_at, "
                         "json_extract(v.raw_json,'$.await_profile') await_profile, "
                         "json_extract(c.source_note,'$.orcid_record_text') IS NOT NULL enriched "
                         "FROM verifications v JOIN candidates c USING(cand_id) "
                         f"WHERE c.source IN ({','.join('?' * len(GATED_SOURCES))}) AND v.model != 'none' "
                         f"AND v.model != '{OWNER_MODEL}'",
                         sorted(GATED_SOURCES)):
        if (r["sha"] is None and r["enriched"]) or (r["sha"] is not None and r["sha"] != note_sha(con, r["cand_id"])):
            out.append(r["cand_id"])
        elif not r["model"].startswith("rule:") and _fetched_since(con, r["cand_id"], r["cached"], r["created_at"]):
            out.append(r["cand_id"])
        elif r["await_profile"] and profile_urls(con, r["cand_id"]):
            out.append(r["cand_id"])
    # Keyword candidates that were NOT accepted: a page attached and fetched after the verification (a web lead's
    # CV/profile, `bdfc scholarly web-leads` 2026-12-04: e.g. 22188, 22209 verified insufficient on 12-01, their lead
    # page with the BUET degree came later). Rows without the `cached` list (11 CV-step rows, 2026-12-05: 13260,
    # 13289...) compare the page's fetched_at with the verification time; a redo writes the list, so no churn.
    for r in con.execute("SELECT v.cand_id, json_extract(v.raw_json,'$.cached') cached, v.created_at "
                         "FROM verifications v JOIN candidates c USING(cand_id) WHERE c.source='keyword' "
                         f"AND v.verdict != 'bd_origin' AND v.model != 'none' AND v.model != '{OWNER_MODEL}' "
                         "AND v.model NOT LIKE 'rule:%'"):
        if _fetched_since(con, r["cand_id"], r["cached"], r["created_at"]):
            out.append(r["cand_id"])
    return out


def reapply_rules(con: sqlite3.Connection, cand_ids: list[int], *, reader=_default_reader,
                  links_reader=_default_links, dry_run: bool = False) -> list[tuple[int, str, str]]:
    """Re-run postprocess (code rules, quote check, tiers) on the stored model output, without an AI call.
    Returns [(cand_id, old 'verdict/confidence/basis', new ...)] for rows that change."""
    changed = []
    for cid in cand_ids:
        v = con.execute("SELECT * FROM verifications WHERE cand_id=?", (cid,)).fetchone()
        if v is None or v["model"] == "none":
            continue
        raw = json.loads(v["raw_json"])
        if not isinstance(raw.get("output"), dict):
            # rule rows: only the title classification can change (role_from_title, as the fast path does)
            rt = v["role_type"]
            if v["model"].startswith("rule:") and v["title"] and not v["title"].startswith(NO_ROLE_TITLE):
                rt = role_from_title(v["title"])
            if rt != v["role_type"]:
                changed.append((cid, f"role {v['role_type']}", f"role {rt}"))
                if not dry_run:
                    with db.tx(con):
                        con.execute("UPDATE verifications SET role_type=? WHERE cand_id=?", (rt, cid))
            continue
        row = postprocess(gather(con, cid, reader=reader, links_reader=links_reader), raw["output"])
        old = f"{v['verdict']}/{v['confidence']}/{v['origin_basis']}"
        new = f"{row['verdict']}/{row['confidence']}/{row['origin_basis']}"
        if old == new and all(row.get(k) == v[k] for k in ("evidence_url", "evidence_quote", "quote_verified", "role_type", "title",
                                                    "undergrad_institution", "ms_institution", "phd_institution")):
            continue
        changed.append((cid, old, new))
        if dry_run:
            continue
        raw["rule_note"] = row.get("rule_note")
        cols = [k for k in COLS if k not in ("cand_id", "model", "raw_json", "created_at")]
        with db.tx(con):
            con.execute(f"UPDATE verifications SET {', '.join(f'{k}=?' for k in cols)}, raw_json=? WHERE cand_id=?",
                        [row.get(k) for k in cols] + [json.dumps(raw, ensure_ascii=False), cid])
    return changed


OWNER_DEGREE = re.compile(r"(?i)\b(B\.?\s?S\.?\s?S|BBS|B\.?\s?Com|B\.?\s?Arch|M\.?\s?S\.?\s?S|MBS|B\.?\s?Sc|B\.?\s?S|B\.?\s?A|BBA|B\.?\s?Tech|B\.?\s?E|B\.?\s?Pharm|MBBS|BDS|LLB|M\.?D|"
                          r"bachelor\w*|undergrad\w*|M\.?\s?Sc|M\.?\s?S|M\.?\s?A|MBA|M\.?\s?Phil|M\.?\s?Tech|master\w*)\b")
OWNER_MASTERS = re.compile(r"(?i)\b(M\.?\s?S\.?\s?S|MBS|M\.?\s?Sc|M\.?\s?S|M\.?\s?A|MBA|M\.?\s?Phil|M\.?\s?Tech|master\w*)\b")
OWNER_MODEL = "rule:owner_seed"


def owner_seed_file():
    """$BDFC_HOME/data/seed/owner.csv (where Owner rows are added), else this checkout's copy."""
    from .. import paths
    live = paths.HOME / "data" / "seed" / "owner.csv"
    return live if live.exists() else paths.SEED_DIR / "owner.csv"


_INITIAL = re.compile(r"^[a-z]$")


def _name_tokens(name: str) -> set[str]:
    """Lower-case name words without punctuation, single-letter initials or honorifics (for matching only)."""
    words = re.sub(r"[^\w\s]", " ", unicodedata.normalize("NFKC", name or "").lower()).split()
    return {w for w in words if not _INITIAL.match(w) and w not in ("dr", "prof", "md")}


def _owner_inst(con, row: dict) -> str | None:
    if (iid := (row.get("inst_id") or "").strip()):
        return iid
    r = con.execute("SELECT inst_id FROM institutions WHERE lower(name)=lower(?)",
                    ((row.get("institution") or "").strip(),)).fetchone()
    if r is None and (dom := (row.get("domain") or "").strip().lower()):
        r = con.execute("SELECT inst_id FROM institutions WHERE lower(primary_domain)=? ORDER BY inst_id LIMIT 1",
                        (dom,)).fetchone()
    return r[0] if r else None


def _owner_candidates(con, row: dict) -> tuple[list[int], str]:
    """All candidate records of the Owner-named person: with ids, the one _owner_candidate finds; by name, every
    candidate at the institution whose name words equal the row's (the same person found by several sources,
    merged by the export), else the single subset match."""
    cid, how = _owner_candidate(con, row)
    if how != "ambiguous":
        return ([cid] if cid is not None else []), how
    inst, want = _owner_inst(con, row), _name_tokens(row.get("name") or "")
    same = [r[0] for r in con.execute("SELECT cand_id, name FROM candidates WHERE inst_id=? ORDER BY cand_id", (inst,))
            if _name_tokens(r[1]) == want]
    return (same, "name_all") if same else ([], "ambiguous")


def _owner_candidate(con, row: dict) -> tuple[int | None, str]:
    """(cand_id, how). cand_id, else ORCID, else OpenAlex id. A row that gives an ORCID or OpenAlex id is never
    matched by name (a namesake at the same institution must not be overwritten, e.g. two Chanchal Roys at USask).
    Otherwise: the one candidate at the row's institution whose name words contain the row's (or vice versa,
    ignoring initials); several such candidates -> 'ambiguous' (not written; give a cand_id/orcid)."""
    if (cid := (row.get("cand_id") or "").strip()).isdigit():
        return int(cid), "cand_id"
    oid = (row.get("orcid") or "").strip().rstrip("/").rsplit("/", 1)[-1]
    oa = (row.get("openalex_id") or "").strip().rstrip("/").rsplit("/", 1)[-1]
    if oid:
        r = con.execute("SELECT cand_id FROM candidates WHERE orcid=? OR json_extract(source_note,'$.orcid')=? "
                        "OR urls LIKE ? ORDER BY cand_id LIMIT 1", (oid, oid, f'%orcid.org/{oid}"%')).fetchone()
        if r:
            return r[0], "orcid"
    if oa:
        r = con.execute("SELECT cand_id FROM candidates WHERE openalex_id IN (?, ?) ORDER BY cand_id LIMIT 1",
                        (oa, f"https://openalex.org/{oa}")).fetchone()
        if r:
            return r[0], "openalex_id"
    if oid or oa:
        return None, "new"
    inst = _owner_inst(con, row)
    want = _name_tokens(row.get("name") or "")
    if inst is None or not want:
        return None, "no_institution"
    hits = [r[0] for r in con.execute("SELECT cand_id, name FROM candidates WHERE inst_id=?", (inst,))
            if (t := _name_tokens(r[1])) and (want <= t or t <= want) and len(want & t) >= 2]
    if len(hits) > 1:
        return None, "ambiguous"
    return (hits[0], "name") if hits else (None, "new")


def _owner_rehome(con, cid: int, inst: str | None, *, dry_run: bool = False) -> bool:
    """The Owner's seed row names the institution where the person is now: move the candidate there (OpenAlex
    can home a person at an old postdoc), flagged source_note.rehome_basis='owner_seed'. True if it moved."""
    if inst is None:
        return False
    r = con.execute("SELECT inst_id, source_note FROM candidates WHERE cand_id=?", (cid,)).fetchone()
    if r is None or r["inst_id"] == inst:
        return False
    if not dry_run:
        note = json.loads(r["source_note"] or "{}")
        note.update(rehome_basis="owner_seed", rehome_before=r["inst_id"])
        with db.tx(con):
            con.execute("UPDATE candidates SET inst_id=?, source_note=? WHERE cand_id=?",
                        (inst, json.dumps(note, ensure_ascii=False), cid))
    return True


def _owner_profile(con, cid: int, row: dict, inst: str | None, *, dry_run: bool = False) -> bool:
    """owner.csv `profile_url` (+ `profile_file`, a page saved by hand): the person's official page at the seed
    institution, cached as a profile page and added to the candidate's urls. A candidate that came from a listing at
    ANOTHER institution (re-homed) drops that listing link, so the export does not take its profile/title."""
    purl = (row.get("profile_url") or "").strip()
    if not purl:
        return False
    if (pf := (row.get("profile_file") or "").strip()) and not dry_run \
            and not con.execute("SELECT 1 FROM pages WHERE url=? AND status='ok'", (purl,)).fetchone():
        import_evidence_file(con, purl, pf, page_type="profile", inst_id=inst)
    c = con.execute("SELECT urls, listing_id, source_note FROM candidates WHERE cand_id=?", (cid,)).fetchone()
    urls = json.loads(c["urls"] or "[]")
    lst = con.execute("SELECT inst_id FROM listings WHERE listing_id=?", (c["listing_id"],)).fetchone() if c["listing_id"] else None
    drop = lst is not None and inst is not None and lst["inst_id"] != inst
    if purl in urls and not drop:
        return False
    if not dry_run:
        note = json.loads(c["source_note"] or "{}")
        if drop:
            note["rehome_listing_before"] = c["listing_id"]
        with db.tx(con):
            con.execute("UPDATE candidates SET urls=?, listing_id=?, source_note=? WHERE cand_id=?",
                        (json.dumps(urls if purl in urls else urls + [purl]), None if drop else c["listing_id"],
                         json.dumps(note, ensure_ascii=False), cid))
    return True


def _owner_create_candidate(con, row: dict, url: str) -> int | None:
    """An Owner-confirmed person with no candidate yet: a source='owner_seed' candidate (schema 801cd68) carrying the
    row's own ids (if any), also marked in source_note. Needs a known institution. Not gated (decided by rule)."""
    inst = _owner_inst(con, row)
    if inst is None:
        return None
    oid = (row.get("orcid") or "").strip().rstrip("/").rsplit("/", 1)[-1] or None
    oa = (row.get("openalex_id") or "").strip().rstrip("/").rsplit("/", 1)[-1] or None
    urls = [url] + ([orcid_url(oid)] if oid else [])
    note = {"owner_seed": 1, "orcid": oid, "openalex_id": oa, "notes": row.get("notes")}
    with db.tx(con):
        cur = con.execute("INSERT INTO candidates(source,name,inst_id,openalex_id,orcid,source_note,urls,status,created_at) "
                          "VALUES (?,?,?,?,?,?,?, 'pending', ?)",
                          ("owner_seed", (row.get("name") or "").strip(), inst, oa, oid,
                           json.dumps(note, ensure_ascii=False), json.dumps(urls), now_iso()))
    return cur.lastrowid


OWNER_GRAD = re.compile(r"(?i)\b(graduated|graduate of|alumn\w*|degree|diploma)\b")   # with a named BD institution
OWNER_BORN = re.compile(r"(?i)\b(born in|born and|brought up|raised|grew up|growing up|native of|hometown|homeland|childhood)\b")
OWNER_BASIS_ALIAS = {"raised": "born_raised_bd", "born": "born_raised_bd", "born_raised": "born_raised_bd"}


def _owner_include(row: dict) -> bool:
    return (row.get("owner_include") or "").strip().lower() in ("1", "y", "yes", "true") \
        or "owner_include" in (row.get("notes") or "")


def import_evidence_file(con: sqlite3.Connection, url: str, file: str, *, dry_run: bool = False,
                         page_type: str = "news", inst_id: str | None = None) -> str | None:
    """A page saved by hand under data/evidence/ (the crawler's client got a 403, a plain request with the same honest
    User-Agent got 200; Owner-named people only, README there) is put in the page cache under its URL, so the quote
    check (criterion 4), the QA invariants and the export read it like any fetched page. Returns the text."""
    from .. import paths
    from ..crawler import extract, store
    f = paths.HOME / "data" / "evidence" / file
    if not f.is_file() or f.resolve().parent != (paths.HOME / "data" / "evidence").resolve():
        return None
    if f.suffix.lower() == ".pdf":      # a CV / thesis PDF saved by hand: the crawler's own PDF extraction
        text, links = extract.pdf_to_text_links(f.read_bytes())
    else:
        text, links = extract.html_to_text_links(f.read_text(encoding="utf-8", errors="replace"), url)
    if dry_run:
        return text
    from urllib.parse import urlsplit
    store.put_many(paths.CACHE_DIR, [("text", url, text.encode("utf-8")),
                                     ("links", url, json.dumps(links, ensure_ascii=False).encode("utf-8"))])
    host = (urlsplit(url).hostname or "").lower()
    with db.tx(con):
        con.execute("INSERT OR REPLACE INTO pages(url, domain, page_type, inst_id, status, http_status, content_type, "
                    "fetched_at, error) VALUES (?, ?, ?, ?, 'ok', 200, ?, ?, 'saved by hand: data/evidence/' || ?)",
                    (url, host, page_type, inst_id, "application/pdf" if f.suffix.lower() == ".pdf" else "text/html", now_iso(), file))
    return text


def owner_seed(con: sqlite3.Connection, *, dry_run: bool = False, reader=_default_reader) -> dict:
    """Owner decisions (Connsier 2026-12-01): an owner.csv row with `evidence_url` (else source_url) and a verbatim
    `evidence_quote` (on the cached page, criterion 4) with Bangladesh evidence becomes a verification by rule
    (model rule:owner_seed): no AI, no gate.
      High/bd_undergrad|bd_masters: the quote names a degree and a BD institution; High/born_raised_bd: it says
      born/raised/grew up; otherwise Medium/indirect (Owner-confirmed, BD in the quote but no explicit degree or
      birth, e.g. "studying engineering in Bangladesh").
    `title` sets role_type; `owner_include` (column, or the word in notes) marks raw_json.owner_include=1: the Owner
    named this person, so the export keeps them whatever the title (visiting, part-time, unclear).
    The candidate is re-homed to the seed row's institution (inst_id column, else name, else domain) when it sits
    elsewhere: source_note.rehome_basis='owner_seed', rehome_before=<old inst>.
    Upserted atomically; reverify-stale never redoes these rows."""
    import csv
    from collections import Counter
    from ..keywords import scan
    stats, out, rehomed = Counter(), [], []
    with open(owner_seed_file(), newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for row in rows:
        q = (row.get("evidence_quote") or "").strip()
        url = (row.get("evidence_url") or row.get("source_url") or "").strip()
        if not q or not url:
            stats["no_quote"] += 1
            continue
        text = reader(url)
        if not text and (ef := (row.get("evidence_file") or "").strip()):
            text = import_evidence_file(con, url, ef, dry_run=dry_run)
            if text:
                stats["evidence_file_imported"] += 1
        exact = find_verbatim(q, text) if text else None
        if not exact:
            stats["quote_not_on_cached_page"] += 1
            log.warning("owner_seed: quote for %s not on cached %s", row.get("name"), url)
            continue
        canon = canonical_bd_institution(exact)
        lead = (row.get("lead_source") or "").strip()
        community = False
        if not (canon or any(h.strength == "strong" for h in scan(exact))):
            # an Owner-provided lead list (e.g. a Bangladeshi student association's faculty page): the quote names the
            # person on that page, the community listing is the (indirect) evidence, never a degree
            sur = next(iter(sorted(_name_tokens(row.get("name") or ""), key=len, reverse=True)), None)
            if lead and sur and sur in exact.lower():
                community = True
            else:
                stats["quote_has_no_bd_evidence"] += 1
                log.warning("owner_seed: quote for %s has no Bangladesh evidence", row.get("name"))
                continue
        cids, how = _owner_candidates(con, row)
        if not cids and how == "new" and not dry_run:
            if (cid := _owner_create_candidate(con, row, url)) is not None:
                cids = [cid]
                stats["created"] += 1
        if not cids:
            stats["would_create" if (how == "new" and dry_run) else f"no_candidate_{how}"] += 1
            if not (how == "new" and dry_run):
                log.warning("owner_seed: no candidate for %s (%s): %s", row.get("name"), row.get("institution"), how)
            continue
        stats["people"] += 1
        seed_inst = _owner_inst(con, row)
        for cid in cids:
            if _owner_rehome(con, cid, seed_inst, dry_run=dry_run):
                stats["rehomed"] += 1
                rehomed.append(cid)
            if _owner_profile(con, cid, row, seed_inst, dry_run=dry_run):
                stats["profile_attached"] += 1
        want = (row.get("origin_basis") or "").strip()
        want = OWNER_BASIS_ALIAS.get(want, want)
        degree = bool(OWNER_DEGREE.search(exact)) or bool(canon and OWNER_GRAD.search(exact))
        born = bool(OWNER_BORN.search(exact))
        auto_deg = "bd_masters" if (OWNER_MASTERS.search(exact) and not re.search(
            r"(?i)\b(B\.?\s?Sc|B\.?\s?S|B\.?\s?A|bachelor|BBA|MBBS|BDS)\b", exact)) else "bd_undergrad"
        if community:
            conf, basis = "Medium", "indirect"
        elif degree and want in ("bd_undergrad", "bd_masters"):
            conf, basis = "High", want
        elif born and want == "born_raised_bd":
            conf, basis = "High", "born_raised_bd"
        elif degree:
            conf, basis = "High", auto_deg
        elif born:
            conf, basis = "High", "born_raised_bd"
        else:
            conf, basis = "Medium", "indirect"
        title = (row.get("title") or "").strip() or None
        include = _owner_include(row)
        for cid in cids:
            new = {k: None for k in COLS}
            new.update(cand_id=cid, verdict="bd_origin", confidence=conf, origin_basis=basis,
                       name=(row.get("name") or "").strip() or None, title=title,
                       role_type=role_from_title(title) if title else None,
                       undergrad_institution=canon if basis == "bd_undergrad" else None,
                       undergrad_country="Bangladesh" if basis == "bd_undergrad" else None,
                       ms_institution=canon if basis == "bd_masters" else None,
                       evidence_url=url, evidence_quote=exact, quote_verified=1, model=OWNER_MODEL,
                       raw_json=json.dumps({"rule_note": "owner_seed: Owner decision in data/seed/owner.csv" + (f"; listed as faculty by {lead}" if community else ""),
                                            "owner_include": 1 if include else None, "matched_by": how,
                                            "owner_notes": row.get("notes"), "note_sha": note_sha(con, cid)},
                                           ensure_ascii=False), created_at=now_iso())
            old = con.execute("SELECT model, evidence_quote, title, origin_basis, confidence, role_type, "
                              "json_extract(raw_json,'$.owner_include') FROM verifications WHERE cand_id=?",
                              (cid,)).fetchone()
            if old and tuple(old) == (OWNER_MODEL, exact, title, basis, conf, new["role_type"], 1 if include else None):
                stats["unchanged"] += 1
                if not dry_run and con.execute("UPDATE candidates SET status='verified' WHERE cand_id=? AND status!='verified'",
                                               (cid,)).rowcount:
                    stats["status_restored"] += 1        # a re-fetch set the candidate back to pending: the Owner row stands
                continue
            stats[f"decided_{conf}"] += 1
            out.append(new)
    if not dry_run:
        for k in range(0, len(out), TX_BATCH):
            with db.tx(con):
                for new in out[k:k + TX_BATCH]:
                    con.execute(f"INSERT OR REPLACE INTO verifications({','.join(COLS)}) VALUES ({','.join('?' * len(COLS))})",
                                [new.get(c) for c in COLS])
                    con.execute("UPDATE candidates SET status='verified' WHERE cand_id=?", (new["cand_id"],))
        stats["written"] = len(out)
    stats["cand_ids"] = [n["cand_id"] for n in out]
    stats["rehomed_ids"] = rehomed
    return dict(stats)


def fastpath_pending(con: sqlite3.Connection, *, dry_run: bool = False, reader=_default_reader,
                     links_reader=_default_links) -> dict:
    """Rule fast path (no AI) for every pending candidate, including those the scholarly gate defers until their
    institution is crawled (Connsier 2026-12-01). Candidates the gate rejects outright are left alone; anything
    the rules cannot decide stays pending for the gated AI queue. Writes in transactions of <= TX_BATCH rows."""
    from collections import Counter
    from . import fastpath as F
    from ..scholarly.gate import decide_many
    gate = decide_many(con, record=False)
    pending = [r[0] for r in con.execute(
        "SELECT c.cand_id FROM candidates c LEFT JOIN verifications v USING(cand_id) WHERE c.status='pending' "
        "OR (c.status='verified' AND json_extract(v.raw_json,'$.reverify')=1) ORDER BY c.cand_id")]
    stats, rows = Counter(), []
    for cid in pending:
        ok, reason = gate.get(cid, (True, ""))
        if not ok and not reason.startswith("deferred"):
            stats["gate_rejected"] += 1
            continue
        stats["checked"] += 1
        b = gather(con, cid, reader=reader, links_reader=links_reader)
        fp = F.decide(b, b.person["source"], b.person["name"]) if (b.pages or b.notes) else None
        if fp is None and (ab := abbrev_only(b)) is not None:
            stats[ABBREV_MODEL] += 1
            rows.append(_abbrev_row(con, cid, ab))
            continue
        if fp is None:
            continue
        stats[f"{fp['model']}:{'deferred' if not ok else 'ready'}"] += 1
        rows.append({**fp, "cand_id": cid, "created_at": now_iso(),
                     "raw_json": json.dumps({"rule_note": fp["rule_note"], "note_sha": note_sha(con, cid),
                                             "by": "fastpath-pending"}, ensure_ascii=False)})
    stats["decided"] = len(rows)
    if not dry_run:
        for k in range(0, len(rows), TX_BATCH):
            with db.tx(con):
                for row in rows[k:k + TX_BATCH]:
                    if _has_final(con, row["cand_id"]):
                        continue          # the runner got there first
                    con.execute(f"INSERT OR REPLACE INTO verifications({','.join(COLS)}) VALUES ({','.join('?' * len(COLS))})",
                                [row.get(c) for c in COLS])
                    con.execute("UPDATE candidates SET status='verified' WHERE cand_id=?", (row["cand_id"],))
                    stats["written"] += 1
    return dict(stats)


def replay_bd_rules(con: sqlite3.Connection, *, dry_run: bool = False, reader=_default_reader,
                    links_reader=_default_links) -> dict:
    """Re-run the fast-path rules over every stored rule:bd_bachelor / rule:bd_masters row (no AI). Rows the rules
    no longer decide are flagged `reverify` (old row stays visible; the AI queue redoes them, then replaces the
    row atomically). Rows still decided but with another quote/level are replaced in place by the rule row."""
    from collections import Counter
    from . import fastpath as F
    stats, flag, repl = Counter(), [], []
    for r in con.execute("SELECT v.cand_id, v.evidence_quote, v.model FROM verifications v "
                         "WHERE v.model IN ('rule:bd_bachelor','rule:bd_masters') "
                         "AND COALESCE(json_extract(v.raw_json,'$.reverify'),0)=0 ORDER BY v.cand_id").fetchall():
        stats["checked"] += 1
        try:
            b = gather(con, r["cand_id"], reader=reader, links_reader=links_reader)
        except KeyError:                      # verification of a candidate that no longer exists
            stats["orphan"] += 1
            continue
        fp = F.decide(b, b.person["source"], b.person["name"]) if (b.pages or b.notes) else None
        if fp is None:
            flag.append(r["cand_id"])
        elif fp["evidence_quote"] != r["evidence_quote"] or fp["model"] != r["model"]:
            repl.append({**fp, "cand_id": r["cand_id"], "created_at": now_iso(),
                         "raw_json": json.dumps({"rule_note": fp["rule_note"], "note_sha": note_sha(con, r["cand_id"]),
                                                 "by": "replay-bd-rules"}, ensure_ascii=False)})
        else:
            stats["unchanged"] += 1
    stats["undecided_to_ai"], stats["replaced_by_rule"] = len(flag), len(repl)
    if not dry_run:
        from .. import paths
        if flag:
            reset_for_reverify(con, flag, paths.HOME / "data" / "work" / f"reverify_backup_replay_{now_iso().replace(':', '')}.jsonl")
        for k in range(0, len(repl), TX_BATCH):
            with db.tx(con):
                for row in repl[k:k + TX_BATCH]:
                    con.execute(f"INSERT OR REPLACE INTO verifications({','.join(COLS)}) VALUES ({','.join('?' * len(COLS))})",
                                [row.get(c) for c in COLS])
    out = dict(stats)
    out["flagged_ids"] = flag
    return out


def fastpath_dryrun(con: sqlite3.Connection, *, reader=_default_reader, links_reader=_default_links) -> dict:
    """Which already-verified (model-decided) rows the rule fast path would have decided, and whether the rule
    (always bd_origin/High) disagrees with the stored verdict."""
    from . import fastpath as F
    out = {"checked": 0, "rule_decided": 0, "agree": 0, "basis_differs": 0, "disagree": []}
    for r in con.execute("SELECT v.cand_id, v.verdict, v.confidence, v.origin_basis FROM verifications v "
                         "WHERE v.model NOT LIKE 'rule:%' AND v.model != 'none'").fetchall():
        out["checked"] += 1
        b = gather(con, r["cand_id"], reader=reader, links_reader=links_reader)
        fp = F.decide(b, b.person["source"], b.person["name"])
        if not fp:
            continue
        out["rule_decided"] += 1
        if r["verdict"] == "bd_origin" and r["confidence"] == "High":
            out["agree"] += 1
            out["basis_differs"] += r["origin_basis"] != fp["origin_basis"]
        else:
            out["disagree"].append({"cand_id": r["cand_id"], "stored": f"{r['verdict']}/{r['confidence']}/{r['origin_basis']}",
                                    "rule": f"{fp['origin_basis']} via {fp['evidence_url']}", "quote": fp["evidence_quote"]})
    return out
