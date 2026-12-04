"""`bdfc institutions build|shards|summary`. Hook into bdfc/cli.py with add_parser(sub) + run(args)."""
from .. import db
from . import build as b


def add_parser(sub) -> None:
    p = sub.add_parser("institutions", help="build the institution list / assign shards")
    p.add_argument("action", choices=["build", "shards", "summary"])


def run(args) -> None:
    con = db.connect()
    db.init(con)
    if args.action == "build":
        print(f"{b.build(con)} institutions -> {b.csv_path()}")
        print(b.summary(con))
    elif args.action == "shards":
        summ = b.assign_shards(con)
        print(f"-> {b.write_shards_md(con)}")
        for s, d in sorted(summ.items()):
            print(f"shard {s}: n={d['n']} weight={d['weight']:.0f} med={d['med']} {dict(d['tiers'])}")
    else:
        print(b.summary(con))
