"""`bdfc scholarly openalex|orcid` subcommands."""
import json

from .. import db


def add_parser(sub):
    p = sub.add_parser("scholarly", help="OpenAlex + ORCID harvest of BD-affiliated people now in US/CA")
    s = p.add_subparsers(dest="scholarly_cmd", required=True)
    for name in ("openalex", "orcid", "orcid-enrich", "wikidata", "dblp", "regate", "wikipedia", "openalex-name", "rehome-listing", "coauthors", "fill-roles", "leads", "web-leads", "prune-foreign"):
        q = s.add_parser(name)
        q.add_argument("--db", help="database path (default: data/census.db)")
        q.add_argument("--fixture", action="store_true", help="load the 22-institution test fixture first")
        q.add_argument("--institutions", help="load institutions from this CSV first (e.g. data/ref/institutions.csv)")
        q.add_argument("--limit", type=int, help="stop after N authors (openalex) / N records (orcid)")
        q.add_argument("--offline", action="store_true", help="use cached responses only")
        q.add_argument("--max-age-days", type=float, help="refetch API responses cached longer ago than this (snapshot refresh)")
        q.add_argument("--reserve", type=int, default=100, help="OpenAlex credits kept in reserve (openalex-name, coauthors)")
    s.choices["openalex-name"].add_argument("--min-weight", type=float, default=0.8,
                                            help="name-lexicon weight floor (0.8 = narrow set; 0.5 = wider set)")
    s.choices["openalex"].add_argument("--bd-inst", action="append", help="OpenAlex BD institution id(s), e.g. I4210116924")
    s.choices["openalex"].add_argument("--refresh", action="store_true",
                                       help="update pending rows with the new institution match / note")
    s.choices["openalex"].add_argument("--prune", action="store_true",
                                       help="(full run) delete pending openalex rows no longer produced")
    s.choices["openalex"].add_argument("--current-inst", action="append", help="OpenAlex US/CA institution id(s)")
    s.choices["orcid"].add_argument("--refresh", action="store_true",
                                    help="update pending rows with the new institution match / note")
    s.choices["leads"].add_argument("csv", help="leads CSV: name,institution,inst_id,discovery,source_url")
    s.choices["web-leads"].add_argument("csv", help="web leads CSV: name,inst_id,url[,institution,source_url] (no OpenAlex author needed)")
    s.choices["orcid"].add_argument("--query", action="append", help="ORCID search query (default: all BD seeds)")


def run(args):
    from . import openalex, orcid
    from .fixture import load_institutions
    con = db.connect(args.db)
    db.init(con)
    if args.fixture:
        load_institutions(con)
    if args.institutions:
        load_institutions(con, args.institutions)
    if args.scholarly_cmd == "openalex":
        oc = openalex.client(offline=args.offline)
        oc.max_age_days = args.max_age_days
        st = openalex.harvest(con, oc, bd_inst_ids=args.bd_inst,
                              current_inst_ids=args.current_inst, limit=args.limit,
                              refresh=args.refresh, prune=args.prune)
    elif args.scholarly_cmd == "wikidata":
        from . import wikidata
        st = wikidata.harvest(con, wikidata.client(offline=args.offline), refresh=True)
    elif args.scholarly_cmd == "wikipedia":
        from . import wikidata
        st = wikidata.link_wikipedia(con, wikidata.client(offline=args.offline))
    elif args.scholarly_cmd == "openalex-name":
        from . import oaname
        st = oaname.harvest(con, oaname.OA.client(offline=args.offline), limit=args.limit, reserve=args.reserve,
                            min_w=args.min_weight)
    elif args.scholarly_cmd == "coauthors":
        from . import coauthors
        st = coauthors.run(con, coauthors.OA.client(offline=args.offline), reserve=args.reserve)
    elif args.scholarly_cmd == "prune-foreign":
        from .rehome import prune_foreign_verified
        st = prune_foreign_verified(con)
    elif args.scholarly_cmd == "web-leads":
        from .leads import web_leads
        st = web_leads(con, args.csv)
    elif args.scholarly_cmd == "leads":
        from . import leads
        st = leads.resolve(con, args.csv, leads.OA.client(offline=args.offline), reserve=args.reserve)
    elif args.scholarly_cmd == "fill-roles":
        from .rehome import fill_roles
        st = fill_roles(con, dry_run=args.limit == 0)
    elif args.scholarly_cmd == "rehome-listing":
        from .rehome import rehome_by_listing
        st = rehome_by_listing(con, dry_run=args.limit == 0)
    elif args.scholarly_cmd == "regate":
        from .gate import regate_report
        st = regate_report(con)
    elif args.scholarly_cmd == "dblp":
        from . import dblp
        st = dblp.harvest(con)
    elif args.scholarly_cmd == "orcid-enrich":
        st = orcid.enrich_openalex(con, orcid.client(offline=args.offline), limit=args.limit)
    else:
        rors = None
        if not args.query:
            rors = [v["ror"] for v in openalex.bd_institutions(openalex.client(offline=args.offline)).values()]
        st = orcid.harvest(con, orcid.client(offline=args.offline), bd_rors=rors, queries=args.query,
                           limit=args.limit, refresh=args.refresh)
    print(json.dumps(st, indent=1))
