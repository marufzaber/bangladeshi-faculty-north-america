"""Crawler core (Agent 5). See INTERFACES.md, section 'crawler', and fetch.py's docstring."""
from .fetch import (BLOCKED_DOMAINS, PAGE_TYPES, USER_AGENT, Crawler, PageResult, afetch, fetch, is_blocked,
                    read_html, read_links, read_text, robots_sitemaps)
from .hosts import export as export_failed_sites
from .hosts import release as release_tripped
from .hosts import tripped as tripped_hosts
from .locks import registrable_domain, site_key

__all__ = ["export_failed_sites", "release_tripped", "tripped_hosts", "BLOCKED_DOMAINS", "PAGE_TYPES", "USER_AGENT", "Crawler", "PageResult", "afetch", "fetch",
           "is_blocked", "read_html", "read_links", "read_text", "registrable_domain", "robots_sitemaps", "site_key"]
