"""Match institutions to ROR ids using the ROR data dump (CSV, schema v2).

ROR carries no IPEDS ids (only FundRef/GRID/ISNI/Wikidata), so matching uses, in order:
  1. url:    ROR website == our homepage_url (host minus www + path; separates branch campuses)
  2. name:   normalized name equal to a ROR display name/label/alias, same country + state/province
  3. domain: ROR website host or `domains` == primary_domain, only if no other institution of ours
             shares that domain (else ambiguous)
  4. fuzzy:  rapidfuzz ratio >= FUZZY_MIN on names, same country + state, one clear best
  5. parent: our homepage host is a subdomain of an education record's domain and that record's name is
             contained in ours (Rutgers-Camden -> Rutgers; Teachers College at Columbia -> Columbia).
             This is the parent institution, which is what OpenAlex/ORCID affiliations usually name.
Only `active` ROR records are considered. ROR files US territories under their own country code
(PR, GU, VI, AS, MP), so those rows are matched by that code. Domain matches must be type 'education'
with a loosely similar name, or any type with a very similar name, so a hospital or a
historical predecessor sharing the domain is not picked. Ties prefer 'education',
then name similarity.
"""
from __future__ import annotations

import csv
import re
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlsplit

from rapidfuzz import fuzz

from .common import homepage_url, host_domain, norm_name

FUZZY_MIN = 95
NAME_SIM_MIN = 85        # any-type domain match: token_sort_ratio
EDU_DOMAIN_SIM_MIN = 60  # education-type domain match: token_set_ratio
TERRITORIES = {"PR", "GU", "VI", "AS", "MP"}
_DROP = re.compile(r"\b(main campus|campus immersion|the|at)\b")


def url_key(url: str) -> str:
    url = homepage_url(url)
    if not url:
        return ""
    path = urlsplit(url).path.lower()
    path = re.sub(r"/(index\.\w+|default\.\w+|home)?$", "", path).rstrip("/")
    return host_domain(url) + path


def name_key(s: str) -> str:
    s = re.sub(r"[\u2010-\u2015]", " ", s)  # en/em dashes -> space before ASCII folding
    return re.sub(r"\s+", " ", _DROP.sub(" ", norm_name(s))).strip()


def _names(cell: str, comma_list: bool = False) -> list[str]:
    """'en: Kent State University; fr: Université ...' -> ['Kent State University', 'Université ...'].
    Aliases may be comma-joined within one language ('en: Rutgers, Rutgers University'): with
    comma_list, the pieces are added as well as the whole."""
    out = []
    for part in cell.split("; "):
        part = re.sub(r"^[a-z_]+: ", "", part.strip())
        if part:
            out.append(part)
            if comma_list and ", " in part:
                out += [p for p in part.split(", ") if p]
    return out


def load_ror(path: Path, countries=("US", "CA", *sorted(TERRITORIES))) -> list[dict]:
    csv.field_size_limit(10**8)
    recs = []
    with open(path, encoding="utf-8", newline="") as f:
        for x in csv.DictReader(f):
            if x["status"] != "active" or x["locations.geonames_details.country_code"] not in countries:
                continue
            names = _names(x["names.types.ror_display"]) + _names(x["names.types.label"]) + _names(x["names.types.alias"], comma_list=True)
            recs.append({
                "id": x["id"],
                "country": x["locations.geonames_details.country_code"],
                "state": x["locations.geonames_details.country_subdivision_code"],
                "website": url_key(x["links.type.website"]),
                "domains": {d.strip().lower().removeprefix("www.") for d in x["domains"].split(";") if d.strip()},
                "names": {name_key(n) for n in names if name_key(n)},
                "edu": "education" in x["types"],
            })
    return recs


def _sim(nk: str, rec: dict) -> float:
    return max((fuzz.token_set_ratio(nk, n) for n in rec["names"]), default=0)


def match(rows: list[dict], recs: list[dict]) -> dict[str, tuple[str, str]]:
    """-> {inst_id: (ror_id, method)} for the institutions that matched."""
    by_url, by_dom, by_name, by_place = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
    for r in recs:
        if r["website"]:
            by_url[(r["country"], r["website"])].append(r)
        for d in r["domains"] | {r["website"].split("/")[0]} - {""}:
            by_dom[(r["country"], d)].append(r)
        for n in r["names"]:
            by_name[(r["country"], n)].append(r)
        by_place[r["country"]].append(r)
    shared = Counter(x["primary_domain"] for x in rows)

    def best(cands, nk):
        cands = list({c["id"]: c for c in cands}.values())
        if len(cands) <= 1:
            return cands[0] if cands else None
        sys_ok = "system" in nk
        score = lambda c: (c["edu"], sys_ok or not any("system" in n for n in c["names"]), _sim(nk, c),
                           max((fuzz.ratio(nk, n) for n in c["names"]), default=0))
        cands.sort(key=score, reverse=True)
        return None if score(cands[0]) == score(cands[1]) else cands[0]

    out = {}
    for x in rows:
        nk = name_key(x["name"])
        st = x["state_prov"]
        cty = st if x["country"] == "US" and st in TERRITORIES else x["country"]
        here = lambda c: cty in TERRITORIES or c["state"] == st
        home = url_key(x.get("homepage_url") or "")
        hit, method = best(by_url.get((cty, home), []), nk), "url"
        if hit is None:
            hit, method = best([c for c in by_name.get((cty, nk), []) if here(c)], nk), "name"
        if hit is None and shared[x["primary_domain"]] == 1:
            cands = [c for c in by_dom.get((cty, x["primary_domain"]), []) if (c["edu"] and _sim(nk, c) >= EDU_DOMAIN_SIM_MIN)
                     or max((fuzz.token_sort_ratio(nk, n) for n in c["names"]), default=0) >= NAME_SIM_MIN]
            hit, method = best(cands, nk), "domain"
        if hit is None:
            scored = sorted(((max(fuzz.ratio(nk, n) for n in r["names"]), r["edu"], r["id"], r)
                             for r in by_place.get(cty, []) if r["names"] and here(r)),
                            key=lambda t: t[:2], reverse=True)
            if scored and scored[0][0] >= FUZZY_MIN and (len(scored) == 1 or scored[1][:2] < scored[0][:2]):
                hit, method = scored[0][3], "fuzzy"
        if hit is None:
            labels = home.split("/")[0].split(".")
            for k in range(1, len(labels) - 1):
                parent = ".".join(labels[k:])
                cands = [c for c in by_dom.get((cty, parent), []) if c["edu"] and _sim(nk, c) == 100]
                if cands:
                    hit, method = best(cands, nk), "parent"
                    break
        if hit is not None:
            out[x["inst_id"]] = (hit["id"], method)
    return out
