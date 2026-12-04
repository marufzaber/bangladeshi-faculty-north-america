"""Helpers shared by the US and Canadian builders."""
import re
import unicodedata
from urllib.parse import urlsplit

TIERS = ("R1", "R2", "U15", "US-other", "CA-other")


def homepage_url(raw: str) -> str:
    """'www.uah.edu/' -> 'https://www.uah.edu/' (keeps any path, e.g. branch-campus pages)."""
    raw = (raw or "").strip()
    if not raw:
        return ""
    if not re.match(r"^[a-z][a-z0-9+.-]*://", raw, re.I):
        raw = "https://" + raw
    return raw


def host_domain(url: str) -> str:
    """Host without scheme/port/path and without a leading 'www'/'www2.' label: 'https://www2.acadiau.ca/' -> 'acadiau.ca'."""
    url = homepage_url(url)
    if not url:
        return ""
    host = (urlsplit(url).hostname or "").lower().strip(".")
    return re.sub(r"^www\d*\.", "", host)


def norm_name(s: str) -> str:
    """Accent/quote/case-insensitive name key; drops a trailing '(The)'."""
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = re.sub(r"\(the\)", "", s, flags=re.I)
    s = re.sub(r"[^a-z0-9]+", " ", s.lower())
    return s.strip()


def slug(s: str) -> str:
    return norm_name(s).replace(" ", "-")
