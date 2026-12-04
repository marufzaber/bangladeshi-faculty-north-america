"""`bdfc eval ...` subcommands. Wire into bdfc/cli.py with `register(sub)` and `run(args)`."""
from pathlib import Path

from .. import db, paths
from . import score


def register(sub) -> None:
    p = sub.add_parser("eval", help="recall/precision scoring against seed lists")
    esub = p.add_subparsers(dest="eval_cmd", required=True)
    r = esub.add_parser("recall", help="score owner.csv + self.csv and write recall_report.md")
    r.add_argument("--seed", action="append", metavar="LABEL=PATH",
                   help="score these seed lists instead of owner/self (repeatable)")
    s = esub.add_parser("precision-sample", help="draw 50 High + 50 Medium rows for hand re-check")
    s.add_argument("--high", type=int, default=50)
    s.add_argument("--medium", type=int, default=50)
    s.add_argument("--model-prefix", help="only rows whose verifier model starts with this, e.g. rule:")
    s.add_argument("--out", type=Path, help="output CSV (default data/out/precision_sample.csv)")
    d = esub.add_parser("discovery-batch", help="seed names (diaspora/search leads) new to us -> discovery_batch.csv")
    d.add_argument("--out", type=Path)
    m = esub.add_parser("listing-match", help="batch names with an exact listing-name match -> keyword candidates")
    m.add_argument("--batch", type=Path, help="default data/work/eval/discovery_batch.csv")
    m.add_argument("--apply", action="store_true", help="write candidates (default: dry run)")


def run(args) -> None:
    if args.eval_cmd in ("discovery-batch", "listing-match"):
        from . import discovery
        return discovery.main(args)
    con = db.connect()
    if args.eval_cmd == "recall":
        seeds = None
        if args.seed:
            seeds = {k: Path(v) for k, v in (x.split("=", 1) for x in args.seed)}
        out = score.run_all(con, seeds=seeds)
        print(out)
        print(out.read_text().split("## Seed list")[0])
    elif args.eval_cmd == "precision-sample":
        print(score.precision_sample(con, args.high, args.medium, out_path=args.out,
                                     model_prefix=args.model_prefix))
