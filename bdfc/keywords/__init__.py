"""Bangladesh keyword lists, scanner and name lexicon. See INTERFACES.md › keywords."""
from .canon import canonical_bd_institution
from .degrees import has_degree_info, has_undergrad_info
from .names import NAME_THRESHOLD, name_score
from .ref import list_sizes
from .scan import Hit, scan, scan_page

__all__ = ["Hit", "scan", "scan_page", "has_degree_info", "has_undergrad_info", "name_score", "NAME_THRESHOLD",
           "canonical_bd_institution", "list_sizes"]
