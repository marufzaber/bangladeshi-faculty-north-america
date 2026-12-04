"""Accuracy check of the verifier on hand-labelled cases (tests/fixtures/verify/labelled.py).

`python -m bdfc.verify eval --models claude-haiku-5-5,claude-sonnet-5-5` prints a table and writes
data/out/verify_model_eval.md. Uses real plan usage (one call per case per model), behind the throttle.
"""
from __future__ import annotations

import importlib.util
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import paths
from .throttle import Throttle
from .verify import Bundle, call_claude, judge

FIXTURE = paths.REPO / "tests" / "fixtures" / "verify" / "labelled.py"


def load_cases(path: Path = FIXTURE) -> list[dict]:
    spec = importlib.util.spec_from_file_location("bdfc_labelled", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.CASES


def to_bundle(case: dict) -> Bundle:
    pages = [{**p, "hits": []} for p in case.get("pages", [])]
    return Bundle(None, {"name": None, "institution": case.get("inst")}, pages=pages, notes=list(case.get("notes", [])),
                  meta=case.get("meta", {}))


def score(row: dict, exp: dict) -> dict:
    ev = exp["verdict"] if isinstance(exp["verdict"], (list, tuple)) else [exp["verdict"]]
    r = {"verdict": row["verdict"] in ev,
         "tier": row["confidence"] == exp["confidence"] and row["origin_basis"] == exp["origin_basis"],
         "role": exp["role_type"] is None or row["role_type"] == exp["role_type"],
         "quote": "bd_origin" not in ev or bool(row["quote_verified"])}
    r["all"] = all(r.values())
    return r


def run(models: list[str], workers: int = 4, cases: list[dict] | None = None) -> dict:
    cases = cases or load_cases()
    results = {}
    for m in models:
        thr = Throttle(model=m)

        def one(c, m=m, thr=thr):
            thr.wait_if_needed()
            t0 = time.time()
            try:
                row, raw, meta = judge(to_bundle(c), m, caller=call_claude)
            except Exception as e:  # noqa: BLE001
                return {"id": c["id"], "error": str(e)[:200]}
            return {"id": c["id"], "row": row, "score": score(row, c["expect"]), "cost": meta.get("cost_usd") or 0,
                    "secs": time.time() - t0, "usage": meta.get("usage"), "injection": raw.get("injection_suspected")}

        with ThreadPoolExecutor(workers) as ex:
            results[m] = list(ex.map(one, cases))
    return results


def report(results: dict, cases: list[dict]) -> str:
    exp = {c["id"]: c["expect"] for c in cases}
    lines = ["| model | n | verdict | tier+basis | role | quote verified | all correct | avg list-price $/call | avg in/out tokens | avg s |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    detail = []
    for m, rs in results.items():
        ok = [r for r in rs if "score" in r]
        n = len(rs)
        f = lambda k: f"{sum(r['score'][k] for r in ok)}/{n}"
        tin = sum((r["usage"] or {}).get("input_tokens", 0) + (r["usage"] or {}).get("cache_read_input_tokens", 0)
                  + (r["usage"] or {}).get("cache_creation_input_tokens", 0) for r in ok) / max(1, len(ok))
        tout = sum((r["usage"] or {}).get("output_tokens", 0) for r in ok) / max(1, len(ok))
        lines.append(f"| {m} | {n} | {f('verdict')} | {f('tier')} | {f('role')} | {f('quote')} | {f('all')} | "
                     f"{sum(r['cost'] for r in ok) / max(1, len(ok)):.4f} | {tin:.0f}/{tout:.0f} | "
                     f"{sum(r['secs'] for r in ok) / max(1, len(ok)):.1f} |")
        for r in rs:
            if "error" in r:
                detail.append(f"- {m} `{r['id']}`: ERROR {r['error']}")
            elif not r["score"]["all"]:
                row, e = r["row"], exp[r["id"]]
                detail.append(f"- {m} `{r['id']}`: got {row['verdict']}/{row['confidence']}/{row['origin_basis']}/"
                              f"{row['role_type']} q={row['quote_verified']}; expected {e['verdict']}/{e['confidence']}/"
                              f"{e['origin_basis']}/{e['role_type']}")
    return "\n".join(lines + ["", "Misses:"] + (detail or ["- none"]))


def run_batch(model: str, cases: list[dict] | None = None, batch_size: int = 8) -> dict:
    """Batch-mode accuracy on the labelled cases: same scoring, plus CLI calls used."""
    from .verify import BATCH_SIZE, ModelError, build_prompt, call_claude_batch, postprocess, validate
    cases = cases or load_cases()
    thr = Throttle(model=model)
    res, calls, cost = [], {"batch": 0, "single": 0}, 0.0
    for k in range(0, len(cases), batch_size or BATCH_SIZE):
        chunk = cases[k:k + batch_size]
        bundles = [to_bundle(c) for c in chunk]
        thr.wait_if_needed()
        calls["batch"] += 1
        try:
            items, meta = call_claude_batch([build_prompt(b) for b in bundles], model)
        except ModelError:
            items, meta = {}, {}
        cost += meta.get("cost_usd") or 0
        for i, (c, b) in enumerate(zip(chunk, bundles), 1):
            it = items.get(i)
            if it is None or validate(it):
                thr.wait_if_needed()
                calls["single"] += 1
                row, raw, m = judge(b, model, caller=call_claude)
                cost += m.get("cost_usd") or 0
            else:
                row = postprocess(b, it)
            res.append({"id": c["id"], "row": row, "score": score(row, c["expect"]), "cost": 0, "secs": 0,
                        "usage": {}})
    return {"results": res, "calls": calls, "cost_usd": cost, "n": len(cases)}
