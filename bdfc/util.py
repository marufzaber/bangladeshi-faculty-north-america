"""Small shared helpers. Keep this file tiny; module-specific helpers live in their module."""
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_url(url: str) -> str:
    """Lowercase scheme+host, drop fragment, drop default ports, keep path/query as-is."""
    s = urlsplit(url.strip())
    host = (s.hostname or "").lower()
    port = f":{s.port}" if s.port and s.port not in (80, 443) else ""
    path = s.path or "/"
    return urlunsplit((s.scheme.lower() or "https", host + port, path, s.query, ""))


def domain_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")
