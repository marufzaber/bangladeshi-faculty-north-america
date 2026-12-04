"""Turn fetched bodies into clean text + links. Pure functions, no I/O."""
from __future__ import annotations

import io
import re
from urllib.parse import urljoin, urlsplit, urlunsplit

import lxml.html
from lxml import etree

DROP_TAGS = {"script", "style", "noscript", "template", "svg", "canvas", "iframe", "object", "head"}
BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "body", "br", "caption", "dd", "details", "dialog",
    "div", "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4",
    "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre", "section", "summary", "table",
    "tbody", "td", "tfoot", "th", "thead", "title", "tr", "ul", "option", "label", "legend",
}
_WS = re.compile(r"[ \t\r\f\v ​]+")
_CHARSET = re.compile(r"charset=[\"']?([\w.:-]+)", re.I)


def kind_of(content_type: str | None, body: bytes) -> str:
    """'html' | 'pdf' | 'text' | 'xml' | 'other' from header + sniffing."""
    ct = (content_type or "").split(";")[0].strip().lower()
    head = body[:1024].lstrip().lower()
    if body[:5] == b"%PDF-" or ct == "application/pdf":
        return "pdf"
    if ct in ("text/html", "application/xhtml+xml") or head.startswith((b"<!doctype html", b"<html")):
        return "html"
    if ct.endswith("xml") or head.startswith(b"<?xml"):
        # sitemaps and feeds; an XML prolog followed by <html> is still HTML
        return "html" if b"<html" in head else "xml"
    if ct.startswith("text/") or (not ct and _looks_texty(body)):
        return "text"
    return "other"


def _looks_texty(body: bytes) -> bool:
    sample = body[:2048]
    return bool(sample) and b"\x00" not in sample


def decode(body: bytes, content_type: str | None) -> str:
    m = _CHARSET.search(content_type or "")
    if m:
        try:
            return body.decode(m.group(1), errors="replace")
        except LookupError:
            pass
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        pass
    m = re.search(rb"<meta[^>]+charset=[\"']?([\w.:-]+)", body[:4096], re.I)
    if m:
        try:
            return body.decode(m.group(1).decode("ascii"), errors="replace")
        except LookupError:
            pass
    return body.decode("cp1252", errors="replace")


def clean_lines(text: str) -> str:
    out, blank = [], False
    for line in text.splitlines():
        line = _WS.sub(" ", line).strip()
        if line:
            out.append(line)
            blank = False
        elif not blank and out:
            blank = True
    return "\n".join(out)


def _clean_href(href: str, base: str) -> str | None:
    href = (href or "").strip()
    if not href or href.startswith("#"):
        return None
    if href.startswith(("http://", "https://")) and "/." not in href:
        return href.split("#", 1)[0]  # fast path: already absolute, nothing to resolve
    try:
        absu = urljoin(base, href)
        s = urlsplit(absu)
    except ValueError:
        return None
    if s.scheme not in ("http", "https", "mailto"):
        return None
    return urlunsplit((s.scheme, s.netloc, s.path, s.query, ""))


def parse_html_doc(html: str):
    """lxml document from a str (tolerates XML encoding declarations)."""
    parser = lxml.html.HTMLParser(encoding="utf-8", remove_comments=True)
    return lxml.html.document_fromstring(html.encode("utf-8", errors="replace") or b"<html></html>", parser=parser)


def html_to_text_links(html: str, base_url: str) -> tuple[str, list[dict]]:
    try:
        doc = parse_html_doc(html)
    except (etree.ParserError, ValueError):
        return clean_lines(html), []
    base_el = doc.find(".//base[@href]")
    base = urljoin(base_url, base_el.get("href")) if base_el is not None else base_url

    title_el = doc.find(".//title")
    title = (title_el.text_content().strip() if title_el is not None else "")

    links: list[dict] = []
    seen: dict[str, int] = {}
    for a in doc.iter("a", "area"):
        href = _clean_href(a.get("href", ""), base)
        if not href:
            continue
        txt = _WS.sub(" ", "".join(a.itertext()) if a.tag == "a" else (a.get("alt") or "")).strip()
        if href in seen:
            if txt and not links[seen[href]]["text"]:
                links[seen[href]]["text"] = txt
            continue
        seen[href] = len(links)
        links.append({"href": href, "text": txt})

    parts: list[str] = []

    def walk(el):
        tag = el.tag if isinstance(el.tag, str) else None
        if tag is None:  # comments / processing instructions
            if el.tail:
                parts.append(el.tail)
            return
        tag = tag.lower()
        if tag in DROP_TAGS:
            if el.tail:
                parts.append(el.tail)
            return
        block = tag in BLOCK_TAGS
        if block:
            parts.append("\n")
        elif tag in ("td", "th"):
            parts.append(" ")
        if el.text:
            parts.append(el.text)
        for ch in el:
            walk(ch)
        if block:
            parts.append("\n")
        if el.tail:
            parts.append(el.tail)

    body = doc.find("body")
    try:
        walk(body if body is not None else doc)
        text = clean_lines("".join(parts))
    except RecursionError:  # absurdly deep markup
        text = clean_lines(doc.text_content())
    if title and not text.startswith(title):
        text = f"{title}\n{text}" if text else title
    return text, links


def xml_to_text_links(xml: str, base_url: str) -> tuple[str, list[dict]]:
    """Sitemaps: every <loc> becomes a link; text = the locs, one per line."""
    locs = re.findall(r"<(?:\w+:)?loc>\s*(.*?)\s*</(?:\w+:)?loc>", xml, re.S | re.I)
    links = []
    for loc in locs:
        loc = loc.replace("&amp;", "&").strip()
        if loc.startswith("<![CDATA["):
            loc = loc[9:].removesuffix("]]>").strip()
        h = _clean_href(loc, base_url)
        if h:
            links.append({"href": h, "text": ""})
    if links:
        return "\n".join(l["href"] for l in links), links
    return clean_lines(re.sub(r"<[^>]+>", "\n", xml)), []


MAX_PDF_PAGES = 80


def pdf_to_text_links(body: bytes) -> tuple[str, list[dict]]:
    from pypdf import PdfReader  # imported lazily: slow import

    reader = PdfReader(io.BytesIO(body), strict=False)
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception:  # noqa: BLE001 - unreadable encrypted PDF
            raise ValueError("encrypted PDF")
    texts, links, seen = [], [], set()
    for page in reader.pages[:MAX_PDF_PAGES]:
        try:
            texts.append(page.extract_text() or "")
        except Exception:  # noqa: BLE001 - pypdf raises many types on odd PDFs
            texts.append("")
        try:
            for annot in page.get("/Annots") or []:
                a = annot.get_object()
                uri = (a.get("/A") or {}).get("/URI")
                if uri and str(uri) not in seen and str(uri).startswith(("http://", "https://", "mailto:")):
                    seen.add(str(uri))
                    links.append({"href": str(uri), "text": ""})
        except Exception:  # noqa: BLE001
            pass
    return clean_lines("\n".join(texts)), links
