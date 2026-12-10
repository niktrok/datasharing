"""Command line interface: ``dkg <command> ...`` (or ``python -m diavgeia_kg``)."""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import logging
import sqlite3
import sys
from pathlib import Path

from . import analytics, graph, pipeline, redflags, store
from .export import export

DEFAULT_DB = "data/diavgeia.db"


# ------------------------------------------------------------------ output
def _fmt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:.4g}" if 0 < abs(v) < 1 else f"{v:,.2f}"
    if isinstance(v, (list, dict)):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def table(rows: list[dict], cols: list[str] | None = None, width: int = 48) -> None:
    if not rows:
        print("(no rows)")
        return
    cols = cols or list(rows[0].keys())
    cells = [[_fmt(r.get(c))[:width] for c in cols] for r in rows]
    widths = [max(len(c), *(len(row[i]) for row in cells)) for i, c in enumerate(cols)]
    print("  ".join(c.ljust(w) for c, w in zip(cols, widths)))
    print("  ".join("-" * w for w in widths))
    for row in cells:
        print("  ".join(v.ljust(w) for v, w in zip(row, widths)))


def emit(args, data) -> None:
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    elif isinstance(data, list):
        table(data)
    elif isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, list) and v and isinstance(v[0], dict):
                print(f"\n## {k}")
                table(v)
            else:
                print(f"{k}: {_fmt(v)}")
    else:
        print(data)


def _date(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def _resolve_node(g, text: str, types=None) -> str:
    hits = graph.find_nodes(g, text, types=types)
    if not hits:
        sys.exit(f"no node matches {text!r}")
    if len(hits) > 1 and text not in g:
        print(f"{text!r} is ambiguous, using the first of:", file=sys.stderr)
        for h in hits[:10]:
            print("   ", graph.label(g, h), file=sys.stderr)
    return hits[0]


# ---------------------------------------------------------------- commands
def cmd_fetch_orgs(args, conn):
    from .client import DiavgeiaClient
    n = pipeline.fetch_organizations(conn, DiavgeiaClient(delay=args.delay), args.org or None,
                                     with_signers=not args.no_signers, with_units=not args.no_units)
    print(f"stored {n} organizations")


def cmd_fetch(args, conn):
    from .client import DiavgeiaClient
    client = DiavgeiaClient(delay=args.delay)
    orgs = args.org
    if args.all_orgs:
        orgs = [r["uid"] for r in conn.execute("SELECT uid FROM organizations")]
        if not orgs:
            sys.exit("no organizations stored; run fetch-orgs first")
    if not orgs:
        sys.exit("give --org UID (repeatable) or --all-orgs")
    n = pipeline.fetch_decisions(conn, client, orgs, args.since, args.until, types=args.type,
                                 window_days=args.window, resume=not args.refetch)
    print(f"fetched {n} decisions; now run: dkg build")


def cmd_load(args, conn):
    for p in args.files:
        print(f"{p}: {pipeline.load_json_dump(conn, Path(p))} decisions")


def cmd_build(args, conn):
    emit(args, pipeline.build(conn, fuzzy_threshold=args.fuzzy))


def cmd_stats(args, conn):
    counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("raw_decisions", "organizations", "signers", "decisions", "parties", "entities",
                        "entity_candidates")}
    emit(args, {**counts, "graph": graph.summary(graph.build_graph(conn))})


def cmd_search(args, conn):
    from .normalize import basic_normalize, clean_afm
    afm = clean_afm(args.text) if args.text.strip().isdigit() else None
    like = f"%{basic_normalize(args.text)}%"
    conn.create_function("NORM", 1, basic_normalize)
    rows = analytics._rows(conn.execute(
        """SELECT e.entity_id AS id, 'entity' AS type, e.canonical_name AS name, e.afm, e.kind, e.n_records
           FROM entities e WHERE e.afm = ? OR e.entity_id IN
             (SELECT entity_id FROM entity_aliases WHERE NORM(name) LIKE ?)
           UNION ALL
           SELECT 'org:'||uid, 'org', label, vat_number, category, NULL FROM organizations
             WHERE NORM(label) LIKE ? OR uid = ? OR vat_number = ?
           UNION ALL
           SELECT 'signer:'||uid, 'signer', first_name||' '||last_name, NULL, org_uid, NULL FROM signers
             WHERE NORM(first_name||' '||last_name) LIKE ? OR NORM(last_name||' '||first_name) LIKE ?
           LIMIT ?""",
        (afm, like, like, args.text, afm, like, like, args.limit)))
    emit(args, rows)


def _entity_id(conn, text: str) -> str:
    from .normalize import clean_afm
    if conn.execute("SELECT 1 FROM entities WHERE entity_id=?", (text,)).fetchone():
        return text
    afm = clean_afm(text)
    if afm:
        r = conn.execute("SELECT entity_id FROM entities WHERE afm=?", (afm,)).fetchone()
        if r:
            return r["entity_id"]
    g = graph.build_graph(conn, include_cpv=False)
    return _resolve_node(g, text, types=("entity",))


def cmd_entity(args, conn):
    emit(args, analytics.entity_profile(conn, _entity_id(conn, args.entity)))


def cmd_org(args, conn):
    uid = args.org.removeprefix("org:")
    if not conn.execute("SELECT 1 FROM decisions WHERE org_uid=? LIMIT 1", (uid,)).fetchone():
        g = graph.build_graph(conn, include_cpv=False)
        uid = _resolve_node(g, args.org, types=("org",)).removeprefix("org:")
    emit(args, analytics.org_profile(conn, uid, role=args.role))


def cmd_top(args, conn):
    if args.what == "contractors":
        emit(args, analytics.top_entities(conn, role=args.role, limit=args.limit, kind=args.kind,
                                          org_uid=args.org))
    else:
        emit(args, analytics.top_orgs(conn, role=args.role, limit=args.limit))


def cmd_path(args, conn):
    g = graph.build_graph(conn, include_cpv=args.via_cpv, include_candidates=args.via_candidates)
    a, b = _resolve_node(g, args.source), _resolve_node(g, args.target)
    paths = graph.shortest_paths(g, a, b, k=args.k, exclude_types=() if args.via_cpv else ("cpv",),
                                 max_len=args.max_len)
    if args.json:
        emit(args, paths)
        return
    if not paths:
        print("no path found")
    for i, p in enumerate(paths, 1):
        print(f"\npath {i} (length {len(p) - 1}):")
        print("\n".join(graph.describe_path(g, p)))


def cmd_neighbors(args, conn):
    g = graph.build_graph(conn, include_cpv=args.with_cpv, include_candidates=True)
    n = _resolve_node(g, args.node)
    sub = graph.ego(g, n, depth=args.depth)
    if args.html:
        export(sub, Path(args.html), "html")
        print(f"wrote {args.html} ({sub.number_of_nodes()} nodes)")
        return
    rows = []
    for u, v, d in sub.edges(data=True):
        rows.append({"from": graph.label(g, u), "rel": d.get("rel"), "to": graph.label(g, v),
                     "amount": d.get("amount")})
    emit(args, rows[: args.limit])


def cmd_centrality(args, conn):
    emit(args, analytics.centrality(conn, roles=tuple(args.role), limit=args.limit))


def cmd_communities(args, conn):
    emit(args, analytics.communities(conn, roles=tuple(args.role), min_size=args.min_size,
                                     resolution=args.resolution))


def cmd_co(args, conn):
    emit(args, analytics.co_contractors(conn, _entity_id(conn, args.entity), limit=args.limit))


def _cfg(args) -> redflags.Config:
    cfg = redflags.Config()
    if args.threshold:
        cfg.direct_award_threshold = args.threshold
    if args.net_amounts:
        cfg.amounts_include_vat = False
    return cfg


def cmd_redflags(args, conn):
    org = args.org.removeprefix("org:") if args.org else None
    ent = _entity_id(conn, args.entity) if args.entity else None
    flags = redflags.run(conn, _cfg(args), only=args.only, org_uid=org, entity_id=ent)
    rows = [f.as_dict() for f in flags]
    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(redflags.Flag.__dataclass_fields__))
            w.writeheader()
            w.writerows(rows)
        print(f"wrote {len(rows)} flags to {args.csv}")
        return
    emit(args, rows[: args.limit])


def cmd_risk(args, conn):
    flags = redflags.run(conn, _cfg(args))
    labels = {r["entity_id"]: r["canonical_name"] for r in conn.execute("SELECT entity_id, canonical_name FROM entities")}
    labels |= {f"org:{r['uid']}": r["label"] for r in conn.execute("SELECT uid, label FROM organizations")}
    rows = redflags.risk_scores(flags)[: args.limit]
    for r in rows:
        r["label"] = labels.get(r["node"])
    emit(args, rows)


def cmd_review(args, conn):
    q = "SELECT c.*, ea.canonical_name AS a_name, eb.canonical_name AS b_name FROM entity_candidates c " \
        "LEFT JOIN entities ea ON ea.entity_id=c.a LEFT JOIN entities eb ON eb.entity_id=c.b"
    params = ()
    if args.reason:
        q += " WHERE c.reason=?"
        params = (args.reason,)
    emit(args, analytics._rows(conn.execute(q + " LIMIT ?", (*params, args.limit))))


def cmd_export(args, conn):
    g = graph.build_graph(conn, include_cpv=not args.no_cpv, include_candidates=args.with_candidates)
    if args.contracts_only:
        g = graph.contract_graph(conn)
        import networkx as nx
        g = nx.MultiDiGraph(g)
    p = export(g, Path(args.out), args.format)
    print(f"wrote {p} ({g.number_of_nodes()} nodes, {g.number_of_edges()} edges)")


def cmd_viz(args, conn):
    from . import viz
    orgs = [o.removeprefix("org:") for o in args.org] if args.org else None
    data = viz.build_data(conn, orgs=orgs, include_signers=not args.no_signers,
                          min_amount=args.min_amount, flags=redflags.run(conn, _cfg(args)))
    years = conn.execute("SELECT MIN(issue_date), MAX(issue_date) FROM decisions").fetchone()
    n_orgs = sum(1 for n in data["nodes"] if n["type"] == "org")
    title = args.title or "Public bodies and their suppliers"
    sub = (f"{n_orgs} public bodies · {len(data['nodes']) - n_orgs} suppliers and officials · "
           f"decisions {years[0]} to {years[1]} · source: Diavgeia OpenData")
    p = viz.write_html(data, Path(args.out), title, sub)
    print(f"wrote {p} ({len(data['nodes'])} nodes, {len(data['edges'])} edges)")


def cmd_graphdb(args, conn):
    import os
    from . import graphdb
    g = graphdb.collect(conn, flags=redflags.run(conn), with_cpv=not args.no_cpv)
    if args.backend == "ladybug":
        counts = graphdb.to_ladybug(g, args.path)
        where = args.path
    else:
        password = args.password or os.environ.get("NEO4J_PASSWORD")
        if not password:
            sys.exit("give --password or set NEO4J_PASSWORD")
        counts = graphdb.to_neo4j(g, args.uri, args.user, password, database=args.database, wipe=args.wipe)
        where = args.uri
        style = graphdb.write_neo4j_style(Path(args.style))
        print(f"Neo4j Browser style: run `:style` and drop {style} on it")
    emit(args, counts)
    print(f"loaded into {args.backend} at {where}")


def cmd_cypher(args, conn):
    from . import graphdb, viz
    params = json.loads(args.params) if args.params else None
    res = graphdb.ladybug_query(args.path, args.query, params)
    if args.viz:
        data = graphdb.result_to_viz(res)
        p = viz.write_html(data, Path(args.viz), args.title or "Cypher query result", args.query[:200])
        print(f"wrote {p} ({len(data['nodes'])} nodes, {len(data['edges'])} edges)")
        return
    cols = res.get_column_names()
    rows = []
    while res.has_next():
        rows.append({c: (v if not isinstance(v, dict) else {k: x for k, x in v.items() if not k.startswith("_")})
                     for c, v in zip(cols, res.get_next())})
        if len(rows) >= args.limit:
            break
    emit(args, rows)


def cmd_sql(args, conn):
    emit(args, analytics._rows(conn.execute(args.query)))


def cmd_demo(args, conn):
    from importlib import resources
    sample = resources.files("diavgeia_kg") / "sample_data" / "sample.json"
    with resources.as_file(sample) as p:
        n = pipeline.load_json_dump(conn, p)
    print(f"loaded {n} SYNTHETIC sample decisions into {args.db}")
    emit(args, pipeline.build(conn))
    print("\ntry:  dkg --db", args.db, "redflags")


# ------------------------------------------------------------------ parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dkg", description="Diavgeia knowledge graph")
    p.add_argument("--db", default=DEFAULT_DB, help=f"SQLite file (default {DEFAULT_DB})")
    p.add_argument("--json", action="store_true", help="JSON output")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("fetch-orgs", help="download organizations, units and signers")
    s.add_argument("--org", action="append", help="only these organization uids")
    s.add_argument("--no-signers", action="store_true")
    s.add_argument("--no-units", action="store_true")
    s.add_argument("--delay", type=float, default=0.5)
    s.set_defaults(fn=cmd_fetch_orgs)

    s = sub.add_parser("fetch", help="download decisions")
    s.add_argument("--org", action="append", help="organization uid (repeatable)")
    s.add_argument("--all-orgs", action="store_true", help="every stored organization (slow!)")
    s.add_argument("--since", type=_date, required=True)
    s.add_argument("--until", type=_date, default=dt.date.today())
    s.add_argument("--type", action="append", help=f"decision type (default {pipeline.DEFAULT_TYPES})")
    s.add_argument("--window", type=int, default=31, help="days per search window")
    s.add_argument("--refetch", action="store_true", help="ignore the fetch log")
    s.add_argument("--delay", type=float, default=0.5)
    s.set_defaults(fn=cmd_fetch)

    s = sub.add_parser("load", help="load API-shaped JSON files")
    s.add_argument("files", nargs="+")
    s.set_defaults(fn=cmd_load)

    s = sub.add_parser("build", help="extract parties, resolve entities")
    s.add_argument("--fuzzy", type=float, default=92.0, help="fuzzy-match threshold 0-100")
    s.set_defaults(fn=cmd_build)

    sub.add_parser("stats", help="counts and graph summary").set_defaults(fn=cmd_stats)

    s = sub.add_parser("search", help="find entities, bodies, officials by name or ΑΦΜ")
    s.add_argument("text")
    s.add_argument("--limit", type=int, default=30)
    s.set_defaults(fn=cmd_search)

    s = sub.add_parser("entity", help="profile of a contractor (id, ΑΦΜ or name)")
    s.add_argument("entity")
    s.set_defaults(fn=cmd_entity)

    s = sub.add_parser("org", help="profile of a public body")
    s.add_argument("org")
    s.add_argument("--role", default="award")
    s.set_defaults(fn=cmd_org)

    s = sub.add_parser("top", help="rankings")
    s.add_argument("what", choices=["contractors", "orgs"])
    s.add_argument("--role", default="award", choices=["award", "payment", "commitment", "approval"])
    s.add_argument("--kind", choices=["company", "person", "group", "unknown"])
    s.add_argument("--org")
    s.add_argument("--limit", type=int, default=25)
    s.set_defaults(fn=cmd_top)

    s = sub.add_parser("path", help="shortest connections between two nodes")
    s.add_argument("source")
    s.add_argument("target")
    s.add_argument("-k", type=int, default=3)
    s.add_argument("--max-len", type=int, default=10)
    s.add_argument("--via-cpv", action="store_true", help="allow paths through CPV categories")
    s.add_argument("--via-candidates", action="store_true", help="allow unconfirmed same-as links")
    s.set_defaults(fn=cmd_path)

    s = sub.add_parser("neighbors", help="ego network of a node")
    s.add_argument("node")
    s.add_argument("--depth", type=int, default=1)
    s.add_argument("--with-cpv", action="store_true")
    s.add_argument("--html", help="write an interactive HTML view instead")
    s.add_argument("--limit", type=int, default=200)
    s.set_defaults(fn=cmd_neighbors)

    s = sub.add_parser("centrality", help="key players in the contract network")
    s.add_argument("--role", action="append", default=None)
    s.add_argument("--limit", type=int, default=15)
    s.set_defaults(fn=cmd_centrality)

    s = sub.add_parser("communities", help="clusters of bodies and suppliers")
    s.add_argument("--role", action="append", default=None)
    s.add_argument("--min-size", type=int, default=3)
    s.add_argument("--resolution", type=float, default=1.0)
    s.set_defaults(fn=cmd_communities)

    s = sub.add_parser("co-contractors", help="suppliers serving the same bodies")
    s.add_argument("entity")
    s.add_argument("--limit", type=int, default=20)
    s.set_defaults(fn=cmd_co)

    for name, fn, hlp in (("redflags", cmd_redflags, "procurement red flags"),
                          ("risk", cmd_risk, "red flags rolled up per entity/body")):
        s = sub.add_parser(name, help=hlp)
        s.add_argument("--threshold", type=float, help="direct-award threshold excl. VAT (default 30000)")
        s.add_argument("--net-amounts", action="store_true", help="amounts in data exclude VAT")
        s.add_argument("--limit", type=int, default=100)
        if name == "redflags":
            s.add_argument("--only", action="append", choices=list(redflags.INDICATORS))
            s.add_argument("--org")
            s.add_argument("--entity")
            s.add_argument("--csv", help="write all flags to a CSV file")
        s.set_defaults(fn=fn)

    s = sub.add_parser("review", help="entity-resolution cases needing a human")
    s.add_argument("--reason", choices=["same_name_different_afm", "afm_name_conflict", "ambiguous_name",
                                        "possible_same_entity", "contractor_matches_signer"])
    s.add_argument("--limit", type=int, default=100)
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("export", help="export the graph")
    s.add_argument("--format", choices=["graphml", "gexf", "json", "neo4j", "html"], default="graphml")
    s.add_argument("--out", default="exports/diavgeia.graphml")
    s.add_argument("--no-cpv", action="store_true")
    s.add_argument("--with-candidates", action="store_true")
    s.add_argument("--contracts-only", action="store_true", help="only body<->contractor aggregate edges")
    s.set_defaults(fn=cmd_export)

    s = sub.add_parser("viz", help="interactive network page (self-contained HTML)")
    s.add_argument("--out", default="exports/network.html")
    s.add_argument("--org", action="append", help="limit to these bodies")
    s.add_argument("--min-amount", type=float, default=0.0, help="hide suppliers below this total")
    s.add_argument("--no-signers", action="store_true", help="leave out officials")
    s.add_argument("--title")
    s.add_argument("--threshold", type=float, help="direct-award threshold excl. VAT")
    s.add_argument("--net-amounts", action="store_true")
    s.set_defaults(fn=cmd_viz)

    s = sub.add_parser("graphdb", help="load the graph into LadybugDB (embedded) or Neo4j")
    s.add_argument("backend", choices=["ladybug", "neo4j"])
    s.add_argument("--path", default="data/graph.lbug", help="LadybugDB database file")
    s.add_argument("--uri", default="bolt://localhost:7687")
    s.add_argument("--user", default="neo4j")
    s.add_argument("--password", help="or set NEO4J_PASSWORD")
    s.add_argument("--database", help="Neo4j database name")
    s.add_argument("--wipe", action="store_true", help="Neo4j: delete everything first")
    s.add_argument("--style", default="exports/neo4j-style.grass")
    s.add_argument("--no-cpv", action="store_true")
    s.set_defaults(fn=cmd_graphdb)

    s = sub.add_parser("cypher", help="run Cypher on the LadybugDB graph (optionally draw it)")
    s.add_argument("query")
    s.add_argument("--path", default="data/graph.lbug")
    s.add_argument("--params", help="JSON object of query parameters")
    s.add_argument("--viz", help="write the returned nodes/relationships as an interactive page")
    s.add_argument("--title")
    s.add_argument("--limit", type=int, default=200)
    s.set_defaults(fn=cmd_cypher)

    s = sub.add_parser("sql", help="run a read-only SQL query")
    s.add_argument("query")
    s.set_defaults(fn=cmd_sql)

    sub.add_parser("demo", help="load the bundled synthetic sample and build").set_defaults(fn=cmd_demo)
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s %(message)s")
    if getattr(args, "role", "x") is None:
        args.role = ["award"]
    conn = store.connect(args.db)
    if args.cmd == "sql":
        conn.execute("PRAGMA query_only = ON")
    try:
        args.fn(args, conn)
    except BrokenPipeError:  # e.g. piping into `head`
        pass
    except sqlite3.Error as exc:
        sys.exit(f"database error: {exc}")
    except RuntimeError as exc:  # LadybugDB raises RuntimeError for query errors
        sys.exit(f"query error: {str(exc).strip()}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
