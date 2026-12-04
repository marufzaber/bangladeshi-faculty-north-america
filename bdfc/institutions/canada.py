"""Canadian institutions: Universities Canada member list (univcan.ca 'Our members' page).

- tier: U15 for the 15 members of the U15 Group of Canadian Research Universities, else CA-other.
- has_med_school: the 16 AFMC faculties of medicine whose university is a Universities Canada member
  (the 17th, NOSM University, is not a member), plus Toronto Metropolitan University (MD program
  opened 2025) and Simon Fraser University (MD program, first cohort 2026).
- est_faculty: not available from a free structured source -> NULL (sharding uses a tier median).
"""
from __future__ import annotations

from pathlib import Path

from bs4 import BeautifulSoup

from .common import homepage_url, host_domain, norm_name, slug

PROVINCES = {
    "Alberta": "AB", "British Columbia": "BC", "Manitoba": "MB", "New Brunswick": "NB",
    "Newfoundland & Labrador": "NL", "Newfoundland and Labrador": "NL", "Nova Scotia": "NS",
    "Ontario": "ON", "Prince Edward Island": "PE", "Québec": "QC", "Quebec": "QC",
    "Saskatchewan": "SK", "Yukon": "YT", "Northwest Territories": "NT", "Nunavut": "NU",
}

U15 = {norm_name(n) for n in [
    "University of Alberta", "University of British Columbia", "University of Calgary",
    "Dalhousie University", "Université Laval", "University of Manitoba", "McGill University",
    "McMaster University", "Université de Montréal", "University of Ottawa", "Queen's University",
    "University of Saskatchewan", "University of Toronto", "University of Waterloo", "Western University",
]}

MED = {norm_name(n) for n in [
    "University of British Columbia", "University of Alberta", "University of Calgary",
    "University of Saskatchewan", "University of Manitoba", "Western University", "McMaster University",
    "University of Toronto", "Queen's University", "University of Ottawa", "McGill University",
    "Université de Montréal", "Université Laval", "Université de Sherbrooke", "Dalhousie University",
    "Memorial University of Newfoundland and Labrador",
    "Toronto Metropolitan University", "Simon Fraser University",
]}

_SKIP_HOSTS = ("univcan.ca", "youtube.com", "facebook.com", "twitter.com", "x.com", "linkedin.com", "instagram.com")


def parse_members(html: str) -> list[tuple[str, str, str]]:
    """-> [(name, province_code, url)] from the members page (h2 = province, li>a = member)."""
    soup = BeautifulSoup(html, "lxml")
    root = soup.find("main") or soup
    out, prov = [], None
    for el in root.find_all(["h2", "li"]):
        if el.name == "h2":
            prov = PROVINCES.get(el.get_text(" ", strip=True))
            continue
        a = el.find("a", href=True)
        if prov is None or a is None:
            continue
        href = a["href"].strip()
        dom = host_domain(href)
        if not href.startswith("http") or any(dom == h or dom.endswith("." + h) for h in _SKIP_HOSTS):
            continue
        name = a.get_text(" ", strip=True).replace("’", "'")
        out.append((name, prov, href))
    return out


def display_name(name: str) -> str:
    """'University of British Columbia (The)' -> 'The University of British Columbia'."""
    if name.endswith("(The)"):
        return "The " + name[: -len("(The)")].strip()
    return name


def load_ca(html_path: Path, source: str) -> list[dict]:
    rows, seen = [], set()
    for name, prov, href in parse_members(html_path.read_text(encoding="utf-8")):
        key = norm_name(name)
        if key in seen:
            continue
        seen.add(key)
        home = homepage_url(href)
        rows.append({
            "inst_id": f"CA-{slug(name)}",
            "name": display_name(name),
            "country": "CA",
            "state_prov": prov,
            "city": None,
            "tier": "U15" if key in U15 else "CA-other",
            "carnegie": None,
            "has_med_school": int(key in MED),
            "primary_domain": host_domain(home),
            "extra_domains": [],
            "est_faculty": None,
            "homepage_url": home,
            "source": source,
        })
    return rows
