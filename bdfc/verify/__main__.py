"""`python -m bdfc.verify {run,eval,throttle}` (also wired as `bdfc verify` by Connsier)."""
import argparse
import json
import logging

from .. import db


def add_parser(sub):
    p = sub.add_parser("verify", help="AI verification of candidates (throttled)")
    p.add_argument("action", nargs="?", default="run", choices=["run", "eval", "throttle", "reverify-indirect", "backfill-titles", "reapply-rules", "reverify-stale", "stop", "fastpath-dryrun", "fastpath-pending", "replay-bd-rules", "owner-seed", "await-profile"])
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--model", default=None)
    p.add_argument("--models", default="claude-haiku-5-5,claude-sonnet-5-5", help="eval only")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--retry-errors", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="reapply-rules: only list the changes")
    p.add_argument("--source", default=None, help="reapply-rules: only candidates of this source")
    p.add_argument("--watch", type=float, default=None, metavar="SECONDS",
                   help="keep running: a new pass every SECONDS (new + deferred candidates)")
    p.add_argument("--recheck-deferred", action="store_true",
                   help="no-op kept for clarity: every pass re-asks the scholarly gate for pending candidates")
    return p


def run(args):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    from . import verify as V
    if args.action == "throttle":
        from .throttle import Throttle
        d = Throttle(model=args.model or V.DEFAULT_MODEL).check()
        print(json.dumps({"paused": d.paused, "reason": d.reason, "window": d.window_label, "used_percent": d.used_percent}))
    elif args.action == "reverify-indirect":
        from .. import paths
        from ..util import now_iso
        con = db.connect()
        ids = [r[0] for r in con.execute("SELECT cand_id FROM verifications WHERE origin_basis='indirect'")]
        out = paths.HOME / "data" / "work" / f"reverify_backup_{now_iso().replace(':', '')}.jsonl"
        print(json.dumps({"reset": V.reset_for_reverify(con, ids, out), "backup": str(out)}))
    elif args.action == "fastpath-dryrun":
        print(json.dumps(V.fastpath_dryrun(db.connect()), ensure_ascii=False, indent=1))
    elif args.action == "await-profile":
        print(json.dumps(V.mark_await_profile(db.connect(), dry_run=args.dry_run)))
    elif args.action == "owner-seed":
        print(json.dumps(V.owner_seed(db.connect(), dry_run=args.dry_run)))
    elif args.action == "fastpath-pending":
        print(json.dumps(V.fastpath_pending(db.connect(), dry_run=args.dry_run)))
    elif args.action == "replay-bd-rules":
        print(json.dumps(V.replay_bd_rules(db.connect(), dry_run=args.dry_run)))
    elif args.action == "stop":
        print(V.stop_runner())
    elif args.action == "reverify-stale":
        from .. import paths
        from ..util import now_iso
        con = db.connect()
        ids = V.stale_verifications(con)
        if args.dry_run:
            print(json.dumps({"stale": ids}))
        else:
            out = paths.HOME / "data" / "work" / f"reverify_backup_{now_iso().replace(':', '')}.jsonl"
            print(json.dumps({"reset": V.reset_for_reverify(con, ids, out), "ids": ids, "backup": str(out)}))
    elif args.action == "reapply-rules":
        con = db.connect()
        q = "SELECT v.cand_id FROM verifications v JOIN candidates c USING(cand_id)"
        ids = [r[0] for r in (con.execute(q + " WHERE c.source=?", (args.source,)) if args.source else con.execute(q))]
        ch = V.reapply_rules(con, ids, dry_run=args.dry_run)
        for c in ch:
            print(*c)
        print(json.dumps({"checked": len(ids), "changed": len(ch), "dry_run": args.dry_run}))
    elif args.action == "backfill-titles":
        print(json.dumps({"titles_filled": V.backfill_orcid_titles(db.connect())}))
    elif args.action == "eval":
        from . import evaluate as E
        cases = E.load_cases()
        res = E.run(args.models.split(","), workers=args.workers, cases=cases)
        md = E.report(res, cases)
        print(md)
        from .. import paths
        out = paths.OUT_DIR / "verify_model_eval.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("# Verifier model comparison (synthetic labelled cases)\n\n" + md + "\n")
        (paths.CACHE_DIR / "verify_eval_raw.json").parent.mkdir(parents=True, exist_ok=True)
        (paths.CACHE_DIR / "verify_eval_raw.json").write_text(json.dumps(res, default=str, indent=1))
    else:
        import os
        if not os.environ.get("BDFC_HOME"):
            logging.warning("BDFC_HOME is not set: using this checkout's data/, not the shared run data "
                            "(export BDFC_HOME=/home/isomux/bd-faculty-census)")
        import signal

        def _term(signum, _frame):
            raise SystemExit(128 + signum)
        signal.signal(signal.SIGTERM, _term)   # clean exit: release the lock, log the reason
        V.die_with_parent()                    # never outlive the launcher (e.g. a killed 'uv run')
        con = db.connect()
        code = 0
        try:
            print(json.dumps(V.run_queue(con, workers=args.workers, model=args.model or V.DEFAULT_MODEL,
                                         limit=args.limit, retry_errors=args.retry_errors,
                                         watch_s=args.watch)))
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
            raise
        except BaseException:
            code = 1
            raise
        finally:
            logging.getLogger("bdfc.verify").info("verify runner pid %d exiting (code %s)", os.getpid(), code)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(prog="bdfc")
    sub = ap.add_subparsers(dest="cmd", required=True)
    add_parser(sub)
    import sys
    run(ap.parse_args(["verify", *sys.argv[1:]]))
