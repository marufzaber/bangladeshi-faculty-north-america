"""Shared helper (not an adapter): CourseLeaf catalog faculty appendices.

CourseLeaf renders each person as
    <div class="faculty"><span class="name">Kevork N. Abazajian</span>,
      <span class="degree">Ph.D. University of California, San Diego</span>,
      <span class="title"><em>Professor</em></span> <span class="department"><em> of Physics ...</em></span></div>
(the "First Last, Degree, Title" order that parse.parse_catalog_text, which expects "Last, First", misses).
"""
from __future__ import annotations

import re

import lxml.html

from .. import parse

_WS = re.compile(r"\s+")


def _txt(el) -> str:
    return _WS.sub(" ", el.text_content()).strip(" ,;")


def parse_faculty_divs(html: str) -> list[parse.Entry]:
    doc = lxml.html.document_fromstring(html.encode("utf-8", "replace"))
    out: list[parse.Entry] = []
    for div in doc.xpath('//div[contains(concat(" ", normalize-space(@class), " "), " faculty ")]'
                         '[span[contains(@class, "name")]]'):
        name_el = div.xpath('./span[contains(@class, "name")]')[0]
        name = parse.clean_name(_txt(name_el))
        if not name or not parse.looks_like_name(name):
            continue
        degree = "; ".join(_txt(s) for s in div.xpath('./span[contains(@class, "degree")]'))
        title = " ".join(_txt(s) for s in div.xpath('./span[contains(@class, "title")]'))
        dept = "; ".join(_txt(s) for s in div.xpath('./span[contains(@class, "department")]'))
        full_title = _WS.sub(" ", f"{title} {dept}").strip() or None
        rest = _txt(div)[len(_txt(name_el)):].strip(" ,;")
        out.append(parse.Entry(name=name, title=full_title, department=None,
                               education=(degree or rest)[:1500] or None))
    return out
