"""`bdfc <command>` entry point. Each module registers its subcommand here (Connsier merges)."""
import argparse

from . import db
from .institutions import cli as inst_cli
from .verify import __main__ as verify_cli
from .scholarly import cli as scholarly_cli
from .eval import cli as eval_cli
from .crawler import cli as crawler_cli
from .merge import cli as merge_cli
from .directories import crawl as dir_crawl


def main(argv=None):
    ap = argparse.ArgumentParser(prog="bdfc")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db", help="create tables in the shared database")
    inst_cli.add_parser(sub)
    verify_cli.add_parser(sub)
    scholarly_cli.add_parser(sub)
    eval_cli.register(sub)
    crawler_cli.add_parser(sub)
    merge_cli.add_parser(sub)
    dir_crawl.add_cli(sub)
    args = ap.parse_args(argv)
    if args.cmd == "init-db":
        db.init(db.connect())
        print("ok")
    elif args.cmd == "institutions":
        inst_cli.run(args)
    elif args.cmd == "verify":
        verify_cli.run(args)
    elif args.cmd == "scholarly":
        scholarly_cli.run(args)
    elif args.cmd == "eval":
        eval_cli.run(args)
    elif args.cmd == "crawler":
        crawler_cli.run(args)
    elif args.cmd == "export":
        merge_cli.run(args)
    elif args.cmd == "crawl":
        dir_crawl.run_cli(args, db.connect())


if __name__ == "__main__":
    main()
