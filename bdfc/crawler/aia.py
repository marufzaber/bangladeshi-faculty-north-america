"""Incomplete TLS chains: some servers send only their leaf certificate (UNM's hsc.unm.edu, ...). Browsers
fetch the missing intermediate from the leaf's Authority Information Access URL; Python does not, so every
request fails with 'unable to get local issuer certificate'. This does the same, safely:

* the leaf is fetched WITHOUT trusting it (to read its AIA 'CA Issuers' URL; nothing else is sent);
* the intermediate is downloaded over plain HTTP (it is a public certificate; its authenticity does not
  matter, because it is only a chain-building hint);
* it goes into an SSL context next to certifi's roots, so the chain must still end at a certifi root, and the
  hostname and validity checks stay on. A bad or malicious intermediate cannot make a rogue chain verify.

Intermediates are cached on disk (cache/intermediates/). Self-signed, expired and hostname-mismatch
certificates are NOT touched: only the 'unable to get local issuer certificate' case is retried.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import ssl
from pathlib import Path

import certifi
import httpx

log = logging.getLogger("bdfc.crawler.aia")

ISSUER_ERROR = "unable to get local issuer certificate"
_URI = re.compile(rb"\x86(?:\x81([\x80-\xff])|([\x00-\x7f]))(?=http://)", re.S)   # GeneralName uniformResourceIdentifier [6], length, URL
MAX_DEPTH = 3


def is_issuer_error(exc: BaseException) -> bool:
    return ISSUER_ERROR in str(exc)


def aia_urls(der: bytes) -> list[str]:
    """CA-issuer URLs embedded in a DER certificate (OCSP / CRL URLs are skipped). Uses the DER length byte of each
    URI GeneralName, so the URL ends exactly where the certificate says."""
    out = []
    for m in _URI.finditer(der):
        n = m.group(1)[0] if m.group(1) else m.group(2)[0]
        u = der[m.end():m.end() + n].decode("ascii", "replace")
        low = u.lower()
        if "ocsp" in low or "crl" in low or not u.startswith("http://"):
            continue
        if u not in out:
            out.append(u)
    return out


def is_self_signed(pem: str) -> bool | None:
    """True/False from the certificate's subject vs issuer; None when it cannot be decoded. A self-signed
    certificate is a trust ANCHOR in an SSL context, so one fetched from the network must never be loaded: only
    intermediates (chain-building hints that still have to end at a certifi root) are."""
    import os
    import tempfile

    try:
        with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as f:
            f.write(pem)
        try:
            d = ssl._ssl._test_decode_cert(f.name)   # CPython helper; no third-party deps
        finally:
            os.unlink(f.name)
        return d.get("subject") == d.get("issuer")
    except Exception:  # noqa: BLE001
        return None


def _to_pem(blob: bytes) -> str | None:
    if blob.lstrip().startswith(b"-----BEGIN"):
        return blob.decode("ascii", "replace")
    try:
        return ssl.DER_cert_to_PEM_cert(blob)
    except Exception:  # noqa: BLE001
        return None


def _leaf_der(host: str, port: int = 443, timeout: float = 15.0) -> bytes | None:
    import socket

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE   # only to read the certificate; no request is sent
    try:
        with socket.create_connection((host, port), timeout=timeout) as s, ctx.wrap_socket(s, server_hostname=host) as t:
            return t.getpeercert(binary_form=True)
    except Exception as e:  # noqa: BLE001
        log.info("aia: %s: could not read leaf cert: %s", host, e)
        return None


def _download(url: str, timeout: float = 15.0) -> bytes | None:
    try:
        r = httpx.get(url, timeout=timeout, follow_redirects=True, trust_env=False)
        return r.content if r.status_code == 200 and 0 < len(r.content) < 200_000 else None
    except Exception as e:  # noqa: BLE001
        log.info("aia: %s: download failed: %s", url, e)
        return None


def _fetch_chain(host: str, store: Path) -> int:
    """Download the missing intermediates for host's leaf into store. Returns how many were stored (new or cached)."""
    store.mkdir(parents=True, exist_ok=True)
    der = _leaf_der(host)
    n = 0
    seen: set[str] = set()
    for _ in range(MAX_DEPTH):
        if not der:
            break
        nxt = None
        for u in aia_urls(der):
            if u in seen:
                continue
            seen.add(u)
            f = store / (hashlib.sha1(u.encode()).hexdigest() + ".pem")
            if f.exists():
                pem = f.read_text()
            else:
                blob = _download(u)
                pem = _to_pem(blob) if blob else None
                if not pem or is_self_signed(pem) is not False:
                    continue   # unreadable, or a root: never stored (see is_self_signed)
                tmp = f.with_suffix(".tmp")
                tmp.write_text(pem)
                tmp.replace(f)
            n += 1
            try:
                nxt = ssl.PEM_cert_to_DER_cert(pem)
            except Exception:  # noqa: BLE001
                nxt = None
            break
        der = nxt
    return n


def context(store: Path) -> ssl.SSLContext:
    """certifi roots + every cached intermediate (chain-building hints only)."""
    ctx = ssl.create_default_context(cafile=certifi.where())
    for f in sorted(store.glob("*.pem")) if store.exists() else []:
        try:
            pem = f.read_text()
            if is_self_signed(pem) is False:
                ctx.load_verify_locations(cadata=pem)
        except Exception:  # noqa: BLE001
            pass
    return ctx


async def learn(host: str, store: Path) -> int:
    return await asyncio.get_running_loop().run_in_executor(None, _fetch_chain, host, store)
