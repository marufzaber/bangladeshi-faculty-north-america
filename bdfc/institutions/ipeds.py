"""US institutions from IPEDS.

In scope (SPEC §3): degree-granting, 4-year or above, public or private nonprofit,
participating in Title IV, active this year, in the 50 states + DC + US territories.

- tier: Carnegie Classification **2025** Research Activity Designation (IPEDS HD2024
  `CARNEGIERSCH`): 1 -> R1, 2 -> R2, anything else -> US-other.
- carnegie: the 2025 Institutional Classification label (`CARNEGIEIC`).
- has_med_school: the institution reports an MD (CIP 51.1201) or DO (CIP 51.1202) program at the
  doctor's-professional level in IPEDS Completions. (HD's `MEDICAL` flag is derived from 2012-13 data
  and also counts dentistry and veterinary medicine, so it is not used.)
- est_faculty: full-time instructional staff, all ranks (IPEDS HR S{SIS_YEAR}_SIS, FACSTAT=0, SISTOTL).
"""
from __future__ import annotations

import csv
from pathlib import Path

from .common import homepage_url, host_domain

IN_SECTORS = {"1", "2"}            # public / private not-for-profit, 4-year or above
TITLE_IV = {"1", "2"}              # participates, or branch of a participating main campus
FREELY_ASSOCIATED = {"FM", "MH", "PW"}   # sovereign states that IPEDS also covers: not US
MD_DO_CIPS = {"51.1201", "51.1202"}
DOCTOR_PROFESSIONAL = {"17", "18"}

CARNEGIE_RSCH = {
    "1": "Research 1: Very High Spending and Doctorate Production",
    "2": "Research 2: High Spending and Doctorate Production",
    "3": "Research Colleges and Universities",
    "-2": "No research designation",
}
CARNEGIE_IC = {
    "-2": "Not classified",
    "1": "Mixed Associate Large", "2": "Mixed Associate Medium", "3": "Mixed Associate Small",
    "4": "Mixed Associate/Baccalaureate", "5": "Mixed Baccalaureate",
    "6": "Mixed Undergraduate/Graduate-Doctorate Large", "7": "Mixed Undergraduate/Graduate-Doctorate Medium",
    "8": "Mixed Undergraduate/Graduate-Doctorate Small",
    "9": "Mixed Undergraduate/Graduate-Master's Large/Medium", "10": "Mixed Undergraduate/Graduate-Master's Small",
    "11": "Professions-focused Associate Large/Medium", "12": "Professions-focused Associate Small",
    "13": "Professions-focused Associate/Baccalaureate", "14": "Professions-focused Baccalaureate Medium",
    "15": "Professions-focused Baccalaureate Small",
    "16": "Professions-focused Undergraduate/Graduate-Doctorate Large",
    "17": "Professions-focused Undergraduate/Graduate-Doctorate Medium",
    "18": "Professions-focused Undergraduate/Graduate-Doctorate Small",
    "19": "Professions-focused Undergraduate/Graduate-Master's Large/Medium",
    "20": "Professions-focused Undergraduate/Graduate-Master's Small",
    "21": "Special Focus: Applied and Career Studies", "22": "Special Focus: Arts and Sciences",
    "23": "Special Focus: Arts, Music, and Design", "24": "Special Focus: Business",
    "25": "Special Focus: Graduate Studies", "26": "Special Focus: Law",
    "27": "Special Focus: Medical Schools and Centers", "28": "Special Focus: Nursing",
    "29": "Special Focus: Other Health Professions", "30": "Special Focus: Technology, Engineering, and Sciences",
    "31": "Special Focus: Theological Studies",
}

# Separate registrable domains where an institution's medical school / academic health system
# publishes faculty profiles (subdomains of primary_domain are not listed: they are covered anyway).
# Keyed by IPEDS UNITID.
EXTRA_DOMAINS: dict[str, list[str]] = {
    "162928": ["hopkinsmedicine.org"],        # Johns Hopkins University
    "215062": ["pennmedicine.org"],           # University of Pennsylvania
    "198419": ["dukehealth.org"],             # Duke University
    "221999": ["vumc.org"],                   # Vanderbilt University (VUMC)
    "170976": ["michiganmedicine.org"],       # University of Michigan-Ann Arbor
    "193900": ["nyulangone.org"],             # New York University
    "139658": ["emoryhealthcare.org"],        # Emory University
    "144050": ["uchicagomedicine.org"],       # University of Chicago
    "110662": ["uclahealth.org"],             # University of California-Los Angeles
    "236948": ["uw.edu", "uwmedicine.org"],   # University of Washington-Seattle Campus
    "204796": ["osumc.edu"],                  # Ohio State University-Main Campus
    "155317": ["kumc.edu"],                   # University of Kansas (KU Medical Center)
    "196097": ["stonybrookmedicine.edu"],     # Stony Brook University
    "199847": ["wakehealth.edu"],             # Wake Forest University
    "168148": ["tuftsmedicine.org"],          # Tufts University
    "134130": ["ufhealth.org"],               # University of Florida
    "234076": ["uvahealth.com"],              # University of Virginia-Main Campus
    "100663": ["uabmedicine.org"],            # University of Alabama at Birmingham
    "146719": ["loyolamedicine.org"],         # Loyola University Chicago
    "153658": ["uihc.org"],                   # University of Iowa
    "240444": ["uwhealth.org"],               # University of Wisconsin-Madison
    "135726": ["umiamihealth.org"],           # University of Miami
    "126562": ["cuanschutz.edu"],             # University of Colorado Denver/Anschutz Medical Campus
    "159939": ["lsuneworleans.edu"],          # University of New Orleans, renamed LSU New Orleans (2025)
    # Medical-school sweep (medsweep.py + manual review, 2026-11-30): med school outside primary_domain.
    "151111": ["medicine.iu.edu", "iupui.edu"],  # Indiana University-Indianapolis (IU School of Medicine; ex-IUPUI)
    # IU campuses: primary_domain is a *.iu.edu landing page, departments live on IU's other domains.
    "151351": ["indiana.edu"],                # Indiana University-Bloomington
    "151333": ["iuk.edu"],                    # Indiana University-Kokomo
    "151342": ["iusb.edu"],                   # Indiana University-South Bend
    "151360": ["iun.edu"],                    # Indiana University-Northwest
    "151379": ["ius.edu"],                    # Indiana University-Southeast
    "151388": ["iue.edu"],                    # Indiana University-East
    "149222": ["siumed.edu"],                 # Southern Illinois University-Carbondale (SIU School of Medicine)
    "174066": ["med.umn.edu"],                # University of Minnesota-Twin Cities (UMN Medical School, incl. Duluth campus)
    "186380": ["rwjms.rutgers.edu", "njms.rutgers.edu"],  # Rutgers-New Brunswick (RBHS reports MD here)
    "141574": ["jabsom.hawaii.edu"],          # University of Hawaii at Manoa (John A. Burns SOM)
    "190567": ["med.cuny.edu"],               # CUNY City College (CUNY School of Medicine)
    "193405": ["mountsinai.org"],             # Icahn School of Medicine at Mount Sinai (faculty profiles)
    "190424": ["med.cornell.edu", "weillcornell.org"],    # Weill Cornell Medicine
    "228909": ["unthealth.edu"],              # UNT Health Science Center, renamed UNT Health Fort Worth (TCOM)
    "492689": ["ttuhscep.edu"],               # Texas Tech HSC El Paso (Foster School of Medicine)
    "176017": ["umc.edu"],                    # University of Mississippi (UM Medical Center)
    "123961": ["keckmedicine.org"],           # University of Southern California (Keck Medicine)
    "173957": ["mayoclinic.org"],             # Mayo Clinic College of Medicine and Science
    "497693": ["kansashsu.org"],              # Kansas Health Science University (KansasCOM)
}

# WEBADDR hosts whose first label is a web-server/marketing name, not a campus: 'new.uno.edu' -> 'uno.edu'.
# Campus subdomains (d.umn.edu, newark.rutgers.edu, behrend.psu.edu) are kept.
GENERIC_SUBDOMAINS = {"new", "web", "home", "my", "site", "main", "portal", "info", "welcome",
                      "wwwcp", "wp", "go", "suny"}
# Hand-checked cases outside that rule: the institution's own site sits on a subdomain of the parent
# organisation's domain, and its faculty are listed on the parent domain.
DOMAIN_OVERRIDES = {"rushu.rush.edu": "rush.edu", "college.mayo.edu": "mayo.edu"}


def canonical_domain(host: str, taken: set[str]) -> str:
    """Drop one generic first label (or apply an override) unless that would collide with another
    institution's primary_domain in `taken`."""
    if host in DOMAIN_OVERRIDES:
        cand = DOMAIN_OVERRIDES[host]
    else:
        first, _, rest = host.partition(".")
        if first not in GENERIC_SUBDOMAINS or rest.count(".") < 1:
            return host
        cand = rest
    return host if cand in taken else cand


def _read(path: Path):
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
        for row in csv.DictReader(f):
            yield {k.strip(): (v or "").strip() for k, v in row.items() if k}


def in_scope(r: dict) -> bool:
    return (r["SECTOR"] in IN_SECTORS and r["DEGGRANT"] == "1" and r["CYACTIVE"] == "1"
            and r["OPEFLAG"] in TITLE_IV and r["STABBR"] not in FREELY_ASSOCIATED)


def med_unitids(completions_csv: Path) -> set[str]:
    return {r["UNITID"] for r in _read(completions_csv)
            if r["CIPCODE"].strip('"') in MD_DO_CIPS and r["AWLEVEL"] in DOCTOR_PROFESSIONAL}


def faculty_counts(sis_csv: Path) -> dict[str, int]:
    out = {}
    for r in _read(sis_csv):
        if r["FACSTAT"] == "0" and r.get("SISTOTL", "").lstrip("-").isdigit():
            n = int(r["SISTOTL"])
            if n >= 0:
                out[r["UNITID"]] = n
    return out


def load_us(hd_csv: Path, completions_csv: Path, sis_csv: Path, source: str) -> list[dict]:
    med = med_unitids(completions_csv)
    fac = faculty_counts(sis_csv)
    rows = []
    for r in _read(hd_csv):
        if not in_scope(r):
            continue
        if "CARNEGIERSCH" not in r:
            raise ValueError(f"{hd_csv} has no CARNEGIERSCH column (need HD2024 or later)")
        u = r["UNITID"]
        rsch = r["CARNEGIERSCH"]
        home = homepage_url(r["WEBADDR"])
        rows.append({
            "inst_id": f"US-{u}",
            "name": r["INSTNM"],
            "country": "US",
            "state_prov": r["STABBR"],
            "city": r["CITY"],
            "tier": {"1": "R1", "2": "R2"}.get(rsch, "US-other"),
            "carnegie": CARNEGIE_IC.get(r["CARNEGIEIC"], r["CARNEGIEIC"]),
            "has_med_school": int(u in med),
            "primary_domain": host_domain(home),
            "extra_domains": list(EXTRA_DOMAINS.get(u, [])),
            "est_faculty": fac.get(u),
            "homepage_url": home,
            "source": source,
        })
    hosts = {r["primary_domain"] for r in rows}
    for r in rows:
        r["primary_domain"] = canonical_domain(r["primary_domain"], hosts - {r["primary_domain"]})
    return rows
