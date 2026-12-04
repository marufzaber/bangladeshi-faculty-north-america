"""Offline scale benchmark: N crawler processes x M sites against a local fake web server.

    uv run python -m bdfc.crawler.bench --procs 6 --sites 300 --pages 10 --delay 1.0 --latency 0.3

Every site is a distinct hostname (b<proc>s<site>.test) routed to a local server by a test-only
transport, so robots, per-site locks, rate limits, extraction, cache files and SQLite writes all run
for real. Nothing leaves the machine.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import multiprocessing as mp
import os
import resource
import tempfile
import time

import httpx

PAGE = ("<html><head><title>Prof. {n}</title></head><body><nav>" + "<a href='/x{i}'>link {i}</a>" * 1
        + "</nav><h1>Prof. {n}</h1>" + "<p>Research interests include things and other things. " * 120
        + "</p><ul>" + "".join(f"<li><a href='/pub{i}'>Paper {i}</a></li>" for i in range(60)) + "</ul></body></html>")


async def _serve(port_q, latency: float):
    body_cache: dict[str, bytes] = {}

    async def handle(reader, writer):
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                path = head.split(b" ", 2)[1].decode()
                if latency:
                    await asyncio.sleep(latency)
                if path == "/robots.txt":
                    status, body = b"404 Not Found", b"no"
                else:
                    body = body_cache.get(path) or PAGE.format(n=path, i=1).encode()
                    body_cache.setdefault(path, body)
                    status = b"200 OK"
                writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Type: text/html; charset=utf-8\r\n"
                             b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    srv = await asyncio.start_server(handle, "127.0.0.1", 0, backlog=4096)
    port_q.put(srv.sockets[0].getsockname()[1])
    async with srv:
        await srv.serve_forever()


def _server_main(port_q, latency):
    asyncio.run(_serve(port_q, latency))


class LocalTransport(httpx.AsyncHTTPTransport):
    """Routes every request to the local bench server, keeping the original Host header."""

    def __init__(self, port: int, **kw):
        super().__init__(**kw)
        self.port = port

    async def handle_async_request(self, request):
        request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=self.port)
        return await super().handle_async_request(request)


def _worker(idx, port, home, sites, pages, delay, concurrency, res_q):
    os.environ["BDFC_HOME"] = home
    from bdfc import db
    F = importlib.import_module("bdfc.crawler.fetch")
    F.MIN_DELAY = delay
    con = F._tune(db.connect(os.path.join(home, "bench.db")))
    items = [(f"http://b{idx}s{s}.test/p{j}", "profile") for j in range(pages) for s in range(sites)]
    stats = {"ok": 0, "other": 0, "max_fds": 0}

    async def go():
        tr = LocalTransport(port, limits=httpx.Limits(max_connections=concurrency * 2,
                                                      max_keepalive_connections=concurrency))
        async with F.Crawler(concurrency=concurrency, con=con, transport=tr) as c:
            async for r in c.crawl(items, max_sites=sites):
                stats["ok" if r.ok else "other"] += 1
                if (stats["ok"] + stats["other"]) % 200 == 0:
                    stats["max_fds"] = max(stats["max_fds"], len(os.listdir("/proc/self/fd")))
                    if r.error and stats["other"] < 3:
                        print("ERR", r.error)

    t = time.time()
    asyncio.run(go())
    ru = resource.getrusage(resource.RUSAGE_SELF)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    io = dict(l.split(": ") for l in open("/proc/self/io").read().splitlines())
    stats["write_kb_per_page"] = round(int(io["write_bytes"]) / 1024 / max(1, stats["ok"]), 1)
    res_q.put({"idx": idx, "wall": time.time() - t, "cpu": ru.ru_utime + ru.ru_stime,
               "maxrss_mb": ru.ru_maxrss / 1024, **stats})


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--procs", type=int, default=6)
    ap.add_argument("--sites", type=int, default=300)
    ap.add_argument("--pages", type=int, default=10)
    ap.add_argument("--delay", type=float, default=1.0)
    ap.add_argument("--latency", type=float, default=0.3)
    ap.add_argument("--concurrency", type=int, default=64)
    a = ap.parse_args(argv)
    ctx = mp.get_context("spawn")
    home = tempfile.mkdtemp(prefix="bdfc-bench-")
    from bdfc import db
    os.environ["BDFC_HOME"] = home
    if os.environ.get("BENCH_PAGE_SIZE"):
        import sqlite3
        _c = sqlite3.connect(os.path.join(home, "bench.db"))
        _c.execute(f"PRAGMA page_size={os.environ['BENCH_PAGE_SIZE']}"); _c.execute("PRAGMA journal_mode=WAL"); _c.close()
    db.init(db.connect(os.path.join(home, "bench.db")))
    port_q, res_q = ctx.Queue(), ctx.Queue()
    server = ctx.Process(target=_server_main, args=(port_q, a.latency), daemon=True)
    server.start()
    port = port_q.get(timeout=20)
    t = time.time()
    ws = [ctx.Process(target=_worker, args=(i, port, home, a.sites, a.pages, a.delay, a.concurrency, res_q))
          for i in range(a.procs)]
    for w in ws:
        w.start()
    results = [res_q.get() for _ in ws]
    for w in ws:
        w.join()
    wall = time.time() - t
    server.terminate()
    n = sum(r["ok"] for r in results)
    ideal = a.pages * (a.delay + a.latency)
    print(json.dumps({"args": vars(a), "home": home, "pages_ok": n,
                      "pages_failed": sum(r["other"] for r in results), "wall_s": round(wall, 1),
                      "ideal_wall_s": round(ideal, 1), "pages_per_hour": round(n / wall * 3600),
                      "per_proc": [{k: round(v, 1) if isinstance(v, float) else v for k, v in r.items()}
                                   for r in sorted(results, key=lambda r: r["idx"])]}, indent=1))


if __name__ == "__main__":
    main()
