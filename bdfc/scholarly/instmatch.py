"""Match an external institution (ROR id, homepage domain, name) to an in-scope `institutions` row.

Order: ROR -> homepage domain -> normalized name -> fuzzy name. One ROR id may map to several of our rows
(branch campuses, joint records): then the external domain/name picks the branch, else the main campus.
"""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from urllib.parse import urlsplit

from rapidfuzz import fuzz, process

_STOP = re.compile(r"\b(the|of|at|in|and)\b")


def norm_name(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ").replace("univ.", "university")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\bst\b", "saint", s)
    s = _STOP.sub(" ", s)
    return " ".join(s.split())


def norm_domain(url_or_host: str | None) -> str:
    if not url_or_host:
        return ""
    h = url_or_host if "//" in url_or_host else "//" + url_or_host
    return (urlsplit(h).hostname or "").lower().removeprefix("www.")


def norm_ror(r: str | None) -> str:
    return (r or "").rstrip("/").rsplit("/", 1)[-1].lower()


class InstitutionMatcher:
    def __init__(self, con: sqlite3.Connection, fuzzy_cutoff: float = 96):
        cols = {r[1] for r in con.execute("PRAGMA table_info(institutions)")}
        sel = ("inst_id, name, country, primary_domain, extra_domains, est_faculty"
               + (", ror" if "ror" in cols else ""))
        self.by_ror: dict[str, list[str]] = {}
        self.domains: dict[str, set[str]] = {}
        self.size: dict[str, int] = {}
        self.by_domain: dict[str, list[str]] = {}
        self.by_name: dict[str, str] = {}
        self.names: dict[str, str] = {}      # inst_id -> normalized name
        self.country: dict[str, str] = {}
        self.fuzzy_cutoff = fuzzy_cutoff
        aliases: dict[str, list[tuple[str, bool]]] = {}
        for r in con.execute(f"SELECT {sel} FROM institutions"):
            iid = r["inst_id"]
            self.country[iid] = r["country"]
            n = norm_name(r["name"])
            self.names[iid] = n
            self.by_name.setdefault(n, iid)
            # IPEDS campus suffixes: "University of Michigan-Ann Arbor", "Purdue University-Main Campus"
            if "-" in r["name"]:
                left, right = r["name"].rsplit("-", 1)
                if len(left.split()) >= 2:
                    aliases.setdefault(norm_name(left), []).append((iid, "main campus" in right.lower()))
            doms = [r["primary_domain"]] + json.loads(r["extra_domains"] or "[]")
            for d in doms:
                d = norm_domain(d)
                if d:
                    self.by_domain.setdefault(d, []).append(iid)
                    self.domains.setdefault(iid, set()).add(d)
            self.size[iid] = (2 if "main campus" in r["name"].lower() else 1, r["est_faculty"] or 0)
            if "ror" in cols and r["ror"]:
                self.by_ror.setdefault(norm_ror(r["ror"]), []).append(iid)
        for a, ids in aliases.items():
            main = [i for i, is_main in ids if is_main]
            if a not in self.by_name and (len(ids) == 1 or len(main) == 1):
                self.by_name[a] = main[0] if main else ids[0][0]
        self._choices = list(self.names.items()) + [(i, a) for a, i in self.by_name.items()
                                                      if a != self.names[i]]

    def __len__(self):
        return len(self.names)

    def match_domain(self, url_or_host: str | None, name: str | None = None) -> str | None:
        host = norm_domain(url_or_host)
        while host and "." in host:
            ids = self.by_domain.get(host)
            if ids:
                if len(ids) == 1 or not name:
                    return ids[0]
                # several campuses share a domain: pick the best name match among them
                n = norm_name(name)
                return max(ids, key=lambda i: fuzz.token_sort_ratio(n, self.names[i]))
            host = host.split(".", 1)[1]   # med.stanford.edu -> stanford.edu
        return None

    def match_name(self, name: str | None, country: str | None = None) -> str | None:
        n = norm_name(name or "")
        if not n:
            return None
        iid = self.by_name.get(n)
        if iid and (not country or self.country[iid] == country):
            return iid
        choices = {k: v for k, (i, v) in enumerate(self._choices) if not country or self.country[i] == country}
        best = process.extractOne(n, choices, scorer=fuzz.ratio, score_cutoff=self.fuzzy_cutoff)
        return self._choices[best[2]][0] if best else None

    def _pick(self, ids: list[str], homepage: str | None, name: str | None) -> str:
        """Several of our rows share one ROR id: exact host, then name, then the main/largest campus."""
        if len(ids) == 1:
            return ids[0]
        host = norm_domain(homepage)
        exact = [i for i in ids if host and host in self.domains.get(i, ())]
        if len(exact) == 1:
            return exact[0]
        if name:
            n = norm_name(name)
            named = [i for i in ids if self.names[i] == n or self.by_name.get(n) == i]
            if len(named) == 1:
                return named[0]
        return max(exact or ids, key=lambda i: self.size[i])

    def same_inst(self, inst_id: str, *, ror: str | None = None, name: str | None = None,
                  country: str | None = None) -> bool:
        """Is this external affiliation the given institution? match() first; else a name comparison against
        that one institution only."""
        if not inst_id or inst_id not in self.names:
            return False
        if country and self.country[inst_id] != country:
            return False
        if self.match(ror=ror, name=name, country=country)[0] == inst_id:
            return True
        n = norm_name(name or "")
        own = [self.names[inst_id]] + [a for a, i in self.by_name.items() if i == inst_id]
        if not n or len(n.split()) < 2:
            return False
        # external name contains all of ours ("McGill University (Montreal Campus)"), or is a close variant
        # ("Memorial University of Newfoundland" vs "... and Labrador"); "University of Texas" is not UT Dallas
        return any(set(o.split()) <= set(n.split()) or fuzz.ratio(n, o) >= 85 for o in own)

    def match(self, *, ror: str | None = None, homepage: str | None = None, name: str | None = None,
              country: str | None = None) -> tuple[str | None, str | None]:
        """-> (inst_id, method) with method in {'ror','domain','name'}; (None, None) if no match."""
        if ror and (ids := self.by_ror.get(norm_ror(ror))):
            return self._pick(ids, homepage, name), "ror"
        if homepage and (iid := self.match_domain(homepage, name)):
            if not country or self.country[iid] == country:
                return iid, "domain"
        if name and (iid := self.match_name(name, country)):
            return iid, "name"
        return None, None
