"""Department-coverage audit: which core departments have no listings at a big institution?

A department counts as covered for an institution when at least MIN_LISTINGS of its listings match the
department's regex in title, department or profile/dir URL host+path. Used to find department sites
that the directory discovery never reached (e.g. www.cs.usask.ca).
"""
from __future__ import annotations

import re
import sqlite3

MIN_LISTINGS = 3
DEPTS: dict[str, tuple[str, list[str]]] = {
    # key: (regex over title/department/url, host-label guesses for the department site)
    "CS": (r"computer science|computing|\bcs\b|\bcse\b|informatics|\bEECS\b", ["cs", "cse", "csc", "compsci", "computing", "eecs"]),
    "ECE": (r"electrical|computer engineering|\bece\b|\bee\b|\beecs\b", ["ece", "ee", "eecs", "engr", "electrical"]),
    "ME": (r"mechanical|\bme\b|aerospace|mechatronics", ["me", "mae", "mech", "mechanical"]),
    "Civil": (r"civil|environmental engineering|\bcee\b", ["ce", "cee", "civil"]),
    "ChemE": (r"chemical engineering|chemical and|\bchbe\b|\bche\b", ["che", "chbe", "chemeng", "cheme"]),
    "Industrial": (r"industrial|systems engineering|operations research", ["ie", "ise", "ieor", "industrial"]),
    "Chemistry": (r"chemistry|biochemistry", ["chem", "chemistry"]),
    "Physics": (r"physics|astronomy", ["physics", "phys"]),
    "Math": (r"mathematic|statistic|\bmath\b|\bstat\b", ["math", "stat", "mathematics", "stats"]),
    "Biology": (r"biolog|biomedical|bioengineering|biosciences|genetics|microbiology", ["bio", "biology", "biosci", "bme"]),
    "Medicine": (r"medicine|medical|clinical|surgery|pathology|pediatrics|neurology|oncology|radiology|anesthesi", ["med", "medicine", "som"]),
    "Pharmacy": (r"pharmac", ["pharmacy", "pharm"]),
    "PublicHealth": (r"public health|epidemiolog|biostatistic|health policy|environmental health", ["sph", "publichealth", "ph"]),
    "Business": (r"business|management|finance|accounting|marketing|information systems", ["business", "biz", "management"]),
    "Economics": (r"economic", ["econ", "economics"]),
}
_RX = {k: re.compile(v[0], re.I) for k, v in DEPTS.items()}


def coverage(con: sqlite3.Connection, inst_id: str) -> dict[str, int]:
    cnt = dict.fromkeys(DEPTS, 0)
    for title, dept, purl, durl in con.execute(
            "SELECT title, department, profile_url, dir_url FROM listings WHERE inst_id=? AND title_class!='excluded'",
            (inst_id,)):
        blob = " ".join(x for x in (title, dept, purl, durl) if x)
        for k, rx in _RX.items():
            if rx.search(blob):
                cnt[k] += 1
    return cnt


def gaps(con: sqlite3.Connection, min_est: int = 300, tiers=None) -> list[tuple[str, str, str]]:
    """-> [(inst_id, dept_key, tier)] for institutions that have listings but < MIN_LISTINGS in dept_key."""
    out = []
    q = ("SELECT inst_id, tier, est_faculty FROM institutions WHERE est_faculty>=? AND inst_id IN "
         "(SELECT DISTINCT inst_id FROM listings) ORDER BY est_faculty DESC")
    for iid, tier, est in con.execute(q, (min_est,)).fetchall():
        if tiers and tier not in tiers:
            continue
        for k, n in coverage(con, iid).items():
            if n < MIN_LISTINGS:
                out.append((iid, k, tier))
    return out
