"""python -m bdfc.news --inst ID [--inst ID ...] | --first N   (biggest first; institutions whose directory discovery has produced listings, not yet run)"""
import argparse
import json
import sys

from .. import db
from .run import crawl_news


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m bdfc.news")
    ap.add_argument("--inst", action="append")
    ap.add_argument("--first", type=int, help="the N largest institutions (by est_faculty) whose directory crawl is done")
    ap.add_argument("--budget", type=int, default=30)
    a = ap.parse_args(argv)
    con = db.connect()
    if a.inst:
        ids = a.inst
    else:
        ids = [r[0] for r in con.execute(
            "SELECT i.inst_id FROM institutions i WHERE i.crawl_status IN ('done','in_progress') AND EXISTS "
            "(SELECT 1 FROM directories d WHERE d.inst_id=i.inst_id AND d.status='done') "
            "AND NOT EXISTS (SELECT 1 FROM pages p WHERE p.inst_id=i.inst_id AND p.page_type='news') "
            "ORDER BY coalesce(i.est_faculty,0) DESC LIMIT ?",
            (a.first or 50,))]
    tot = {"urls": 0, "pages_ok": 0, "people": 0, "with_hits": 0, "leads": 0, "candidates": 0}
    for i in ids:
        st = crawl_news(con, i, a.budget)
        for k in tot:
            tot[k] += st[k]
        print(json.dumps({"inst": i, **st}), flush=True)
    print(json.dumps({"total": tot, "institutions": len(ids)}), flush=True)


if __name__ == "__main__":
    sys.exit(main())
