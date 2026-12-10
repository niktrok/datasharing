"""Load the knowledge graph into a labelled property graph database.

Two backends share one schema:

* **LadybugDB** (``real_ladybug``, the maintained fork of Kùzu): embedded,
  no server, Cypher.  Written with bulk ``COPY`` from CSV.
* **Neo4j**: a server, for its visual tools (Browser, Bloom, NeoDash).
  Written with batched ``UNWIND ... MERGE`` through the official driver.

Schema (labels / relationship types)::

    (:Body)-[:ISSUED]->(:Decision)-[:AWARDED_TO|PAID_TO|COMMITTED_TO|APPROVED_FOR|RELATED_PARTY]->(:Contractor)
    (:Official)-[:SIGNED]->(:Decision)       (:Official)-[:WORKS_AT]->(:Body)
    (:Unit)-[:ISSUED_BY_UNIT]->(:Decision)   (:Unit)-[:PART_OF]->(:Body)
    (:Body)-[:SUPERVISED_BY]->(:Body)        (:Decision)-[:HAS_CPV]->(:Cpv)
    (:Decision)-[:RELATES_TO]->(:Decision)
    (:Body)-[:CONTRACTED {awarded, paid, n_awards, n_payments}]->(:Contractor)   # aggregate shortcut
    (:Contractor)-[:POSSIBLE_SAME_AS {reason, score}]->(:Contractor)
    (:Contractor)-[:NAME_MATCHES_OFFICIAL]->(:Official)
    (:RedFlag)-[:CONCERNS]->(:Body|:Contractor|:Official)
    (:RedFlag)-[:EVIDENCE]->(:Decision)
"""
from __future__ import annotations

import csv
import hashlib
import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import redflags

ROLE_REL = {"award": "AWARDED_TO", "payment": "PAID_TO", "commitment": "COMMITTED_TO",
            "approval": "APPROVED_FOR", "tender": "RELATED_PARTY", "other": "RELATED_PARTY"}

# column name -> type; the first column is always the primary key `id`
NODE_SCHEMA: dict[str, dict[str, str]] = {
    "Body": {"id": "STRING", "uid": "STRING", "name": "STRING", "category": "STRING", "vat": "STRING"},
    "Unit": {"id": "STRING", "name": "STRING"},
    "Official": {"id": "STRING", "name": "STRING", "first_name": "STRING", "last_name": "STRING",
                 "body_uid": "STRING", "active": "BOOLEAN"},
    "Decision": {"id": "STRING", "ada": "STRING", "type_id": "STRING", "role": "STRING", "date": "DATE",
                 "subject": "STRING", "amount": "DOUBLE", "procedure": "STRING", "is_direct": "BOOLEAN",
                 "url": "STRING"},
    "Contractor": {"id": "STRING", "name": "STRING", "afm": "STRING", "kind": "STRING",
                   "n_names": "INT64", "aliases": "STRING", "awarded": "DOUBLE", "paid": "DOUBLE"},
    "Cpv": {"id": "STRING", "code": "STRING"},
    "RedFlag": {"id": "STRING", "flag": "STRING", "severity": "STRING", "detail": "STRING", "amount": "DOUBLE"},
}

# type -> (list of (from_label, to_label), property columns)
REL_SCHEMA: dict[str, tuple[list[tuple[str, str]], dict[str, str]]] = {
    "ISSUED": ([("Body", "Decision")], {}),
    "ISSUED_BY_UNIT": ([("Unit", "Decision")], {}),
    "PART_OF": ([("Unit", "Body")], {}),
    "SUPERVISED_BY": ([("Body", "Body")], {}),
    "WORKS_AT": ([("Official", "Body")], {}),
    "SIGNED": ([("Official", "Decision")], {}),
    "HAS_CPV": ([("Decision", "Cpv")], {}),
    "RELATES_TO": ([("Decision", "Decision")], {}),
    **{rel: ([("Decision", "Contractor")],
             {"amount": "DOUBLE", "allocated": "BOOLEAN", "name_as_written": "STRING",
              "match": "STRING", "match_score": "DOUBLE"})
       for rel in sorted(set(ROLE_REL.values()))},
    "CONTRACTED": ([("Body", "Contractor")],
                   {"awarded": "DOUBLE", "paid": "DOUBLE", "n_awards": "INT64", "n_payments": "INT64"}),
    "POSSIBLE_SAME_AS": ([("Contractor", "Contractor")], {"reason": "STRING", "score": "DOUBLE"}),
    "NAME_MATCHES_OFFICIAL": ([("Contractor", "Official")], {"reason": "STRING"}),
    "CONCERNS": ([("RedFlag", "Body"), ("RedFlag", "Contractor"), ("RedFlag", "Official")], {}),
    "EVIDENCE": ([("RedFlag", "Decision")], {}),
}


@dataclass
class GraphRows:
    nodes: dict[str, list[dict]] = field(default_factory=dict)
    # rel type -> {(from_label, to_label): [ {from, to, **props} ]}
    rels: dict[str, dict[tuple[str, str], list[dict]]] = field(default_factory=dict)

    def rel(self, rtype: str, a: str, b: str, src: str, dst: str, **props) -> None:
        self.rels.setdefault(rtype, {}).setdefault((a, b), []).append({"from": src, "to": dst, **props})

    def counts(self) -> dict[str, int]:
        out = {f"(:{k})": len(v) for k, v in self.nodes.items()}
        out |= {f"[:{k}]": sum(len(x) for x in v.values()) for k, v in self.rels.items()}
        return out


def collect(conn: sqlite3.Connection, flags: list | None = None, with_cpv: bool = True) -> GraphRows:
    """Read the derived SQLite tables into backend-neutral rows."""
    g = GraphRows()
    q = lambda sql, *p: conn.execute(sql, p).fetchall()  # noqa: E731

    bodies = {r["uid"]: r for r in q("SELECT uid, label, category, vat_number, supervisor_uid FROM organizations")}
    used_bodies = {r[0] for r in q("SELECT DISTINCT org_uid FROM decisions WHERE org_uid IS NOT NULL")}
    used_bodies |= {r[0] for r in q("SELECT DISTINCT org_uid FROM signers")}
    used_bodies |= {bodies[u]["supervisor_uid"] for u in list(used_bodies) if u in bodies and bodies[u]["supervisor_uid"]}
    g.nodes["Body"] = [{"id": f"org:{u}", "uid": u, "name": bodies[u]["label"] if u in bodies else u,
                        "category": bodies[u]["category"] if u in bodies else None,
                        "vat": bodies[u]["vat_number"] if u in bodies else None} for u in sorted(used_bodies)]
    for u in used_bodies:
        sup = bodies.get(u, {}) and bodies[u]["supervisor_uid"]
        if sup and sup in used_bodies:
            g.rel("SUPERVISED_BY", "Body", "Body", f"org:{u}", f"org:{sup}")

    units = {r["uid"]: r for r in q("SELECT uid, org_uid, label FROM units")}
    used_units = {r[0] for r in q("SELECT DISTINCT unit_uid FROM decision_units")}
    g.nodes["Unit"] = [{"id": f"unit:{u}", "name": units[u]["label"] if u in units else u} for u in sorted(used_units)]
    for u in used_units:
        if u in units and units[u]["org_uid"] in used_bodies:
            g.rel("PART_OF", "Unit", "Body", f"unit:{u}", f"org:{units[u]['org_uid']}")

    signers = {r["uid"]: r for r in q("SELECT uid, org_uid, first_name, last_name, active FROM signers")}
    used_signers = set(signers) | {r[0] for r in q("SELECT DISTINCT signer_uid FROM decision_signers")}
    g.nodes["Official"] = []
    for s in sorted(used_signers):
        r = signers.get(s)
        g.nodes["Official"].append({
            "id": f"signer:{s}", "name": f"{r['first_name'] or ''} {r['last_name'] or ''}".strip() if r else s,
            "first_name": r["first_name"] if r else None, "last_name": r["last_name"] if r else None,
            "body_uid": r["org_uid"] if r else None, "active": bool(r["active"]) if r else None})
        if r and r["org_uid"] in used_bodies:
            g.rel("WORKS_AT", "Official", "Body", f"signer:{s}", f"org:{r['org_uid']}")

    g.nodes["Decision"] = []
    for d in q("SELECT * FROM decisions"):
        g.nodes["Decision"].append({
            "id": f"dec:{d['ada']}", "ada": d["ada"], "type_id": d["type_id"], "role": d["role"],
            "date": d["issue_date"], "subject": d["subject"], "amount": d["amount"], "procedure": d["procedure"],
            "is_direct": None if d["is_direct"] is None else bool(d["is_direct"]), "url": d["url"]})
        if d["org_uid"]:
            g.rel("ISSUED", "Body", "Decision", f"org:{d['org_uid']}", f"dec:{d['ada']}")
    adas = {d["ada"] for d in q("SELECT ada FROM decisions")}
    for r in q("SELECT ada, signer_uid FROM decision_signers"):
        g.rel("SIGNED", "Official", "Decision", f"signer:{r['signer_uid']}", f"dec:{r['ada']}")
    for r in q("SELECT ada, unit_uid FROM decision_units"):
        g.rel("ISSUED_BY_UNIT", "Unit", "Decision", f"unit:{r['unit_uid']}", f"dec:{r['ada']}")
    for r in q("SELECT ada, related_ada FROM decision_links"):
        if r["related_ada"] in adas:
            g.rel("RELATES_TO", "Decision", "Decision", f"dec:{r['ada']}", f"dec:{r['related_ada']}")
    if with_cpv:
        codes = sorted({r[0] for r in q("SELECT DISTINCT cpv FROM decision_cpv")})
        g.nodes["Cpv"] = [{"id": f"cpv:{c}", "code": c} for c in codes]
        for r in q("SELECT ada, cpv FROM decision_cpv"):
            g.rel("HAS_CPV", "Decision", "Cpv", f"dec:{r['ada']}", f"cpv:{r['cpv']}")

    aliases: dict[str, list[str]] = {}
    for r in q("SELECT entity_id, name FROM entity_aliases ORDER BY n DESC"):
        aliases.setdefault(r["entity_id"], []).append(r["name"])
    totals = {r["entity_id"]: r for r in q(
        """SELECT entity_id, SUM(CASE WHEN role='award' THEN COALESCE(amount,0) END) AS awarded,
                  SUM(CASE WHEN role='payment' THEN COALESCE(amount,0) END) AS paid
           FROM parties GROUP BY entity_id""")}
    g.nodes["Contractor"] = [{
        "id": e["entity_id"], "name": e["canonical_name"], "afm": e["afm"], "kind": e["kind"],
        "n_names": e["n_names"], "aliases": " | ".join(aliases.get(e["entity_id"], [])[:20]),
        "awarded": totals[e["entity_id"]]["awarded"] if e["entity_id"] in totals else None,
        "paid": totals[e["entity_id"]]["paid"] if e["entity_id"] in totals else None,
    } for e in q("SELECT * FROM entities")]

    for p in q("SELECT ada, role, entity_id, amount, amount_is_allocated, name_raw, match_method, match_score FROM parties"):
        g.rel(ROLE_REL.get(p["role"], "RELATED_PARTY"), "Decision", "Contractor", f"dec:{p['ada']}", p["entity_id"],
              amount=p["amount"], allocated=bool(p["amount_is_allocated"]), name_as_written=p["name_raw"],
              match=p["match_method"], match_score=p["match_score"])
    for r in q("""SELECT d.org_uid, p.entity_id,
                         SUM(CASE WHEN p.role='award' THEN COALESCE(p.amount,0) END) AS awarded,
                         SUM(CASE WHEN p.role='payment' THEN COALESCE(p.amount,0) END) AS paid,
                         SUM(p.role='award') AS n_awards, SUM(p.role='payment') AS n_payments
                  FROM parties p JOIN decisions d ON d.ada=p.ada
                  WHERE d.org_uid IS NOT NULL AND p.role IN ('award','payment')
                  GROUP BY d.org_uid, p.entity_id"""):
        g.rel("CONTRACTED", "Body", "Contractor", f"org:{r['org_uid']}", r["entity_id"],
              awarded=r["awarded"], paid=r["paid"], n_awards=r["n_awards"], n_payments=r["n_payments"])

    ent_ids = {e["id"] for e in g.nodes["Contractor"]}
    for c in q("SELECT a, b, reason, score FROM entity_candidates WHERE a != b"):
        if c["reason"] == "contractor_matches_signer":
            g.rel("NAME_MATCHES_OFFICIAL", "Contractor", "Official", c["a"], c["b"], reason=c["reason"])
        elif c["a"] in ent_ids and c["b"] in ent_ids:
            g.rel("POSSIBLE_SAME_AS", "Contractor", "Contractor", c["a"], c["b"], reason=c["reason"], score=c["score"])

    g.nodes["RedFlag"] = []
    official_ids = {o["id"] for o in g.nodes["Official"]}
    for f in flags if flags is not None else redflags.run(conn):
        key = "|".join([f.flag, f.org_uid or "", f.entity_id or "", f.signer_uid or "", ",".join(f.adas)])
        fid = "flag:" + hashlib.sha1(key.encode()).hexdigest()[:12]
        g.nodes["RedFlag"].append({"id": fid, "flag": f.flag, "severity": f.severity, "detail": f.detail,
                                   "amount": f.amount})
        if f.org_uid and f.org_uid in used_bodies:
            g.rel("CONCERNS", "RedFlag", "Body", fid, f"org:{f.org_uid}")
        if f.entity_id and f.entity_id in ent_ids:
            g.rel("CONCERNS", "RedFlag", "Contractor", fid, f.entity_id)
        if f.signer_uid and f"signer:{f.signer_uid}" in official_ids:
            g.rel("CONCERNS", "RedFlag", "Official", fid, f"signer:{f.signer_uid}")
        for a in f.adas:
            if a in adas:
                g.rel("EVIDENCE", "RedFlag", "Decision", fid, f"dec:{a}")
    # de-duplicate flags that hash to the same id
    seen: set[str] = set()
    g.nodes["RedFlag"] = [n for n in g.nodes["RedFlag"] if not (n["id"] in seen or seen.add(n["id"]))]
    for rtype in ("CONCERNS", "EVIDENCE"):
        for pair, rows in g.rels.get(rtype, {}).items():
            uniq = {(r["from"], r["to"]): r for r in rows}
            g.rels[rtype][pair] = list(uniq.values())
    return g


# ------------------------------------------------------------- LadybugDB
def _csv_value(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return v.replace("\r", " ").replace("\n", " ")
    return v


def to_ladybug(g: GraphRows, path: str | Path, overwrite: bool = True) -> dict[str, int]:
    import real_ladybug as lb

    path = Path(path)
    if path.exists() and overwrite:
        shutil.rmtree(path) if path.is_dir() else path.unlink()
        for extra in (path.with_name(path.name + ".wal"),):
            if extra.exists():
                extra.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = lb.Connection(lb.Database(str(path)))

    for label, cols in NODE_SCHEMA.items():
        defs = ", ".join(f"{c} {t}" for c, t in cols.items())
        conn.execute(f"CREATE NODE TABLE {label}({defs}, PRIMARY KEY (id))")
    for rtype, (pairs, props) in REL_SCHEMA.items():
        ends = ", ".join(f"FROM {a} TO {b}" for a, b in pairs)
        extra = "".join(f", {c} {t}" for c, t in props.items())
        conn.execute(f"CREATE REL TABLE {rtype}({ends}{extra})")

    tmp = Path(tempfile.mkdtemp(prefix="dkg-lbug-"))
    try:
        def copy(table: str, cols: list[str], rows: list[dict], opts: str = "") -> None:
            if not rows:
                return
            # LadybugDB sniffs the CSV dialect from the first rows; if none of
            # them are quoted it stops honouring quotes later on, so the
            # dialect is always given explicitly (matches Python's csv module).
            f = tmp / f"{table}{abs(hash(opts))}.csv"
            with open(f, "w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(cols)
                for r in rows:
                    w.writerow([_csv_value(r.get(c)) for c in cols])
            conn.execute(f"COPY {table} FROM '{f.as_posix()}' (header=true, auto_detect=false, delim=',', quote='\"', escape='\"'{opts})")

        for label, cols in NODE_SCHEMA.items():
            copy(label, list(cols), g.nodes.get(label, []))
        for rtype, (pairs, props) in REL_SCHEMA.items():
            for a, b in pairs:
                rows = g.rels.get(rtype, {}).get((a, b), [])
                opts = f", from='{a}', to='{b}'" if len(pairs) > 1 else ""
                copy(rtype, ["from", "to", *props], rows, opts)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return g.counts()


def ladybug_query(path: str | Path, query: str, params: dict | None = None):
    import real_ladybug as lb

    conn = lb.Connection(lb.Database(str(path), read_only=True))
    return conn.execute(query, params or {})


# ----------------------------------------------------------------- Neo4j
def to_neo4j(g: GraphRows, uri: str, user: str, password: str, database: str | None = None,
             wipe: bool = False, batch: int = 5000) -> dict[str, int]:
    from neo4j import GraphDatabase

    with GraphDatabase.driver(uri, auth=(user, password)) as driver:
        with driver.session(database=database) as s:
            if wipe:
                s.run("MATCH (n) CALL { WITH n DETACH DELETE n } IN TRANSACTIONS OF 10000 ROWS").consume()
            for label in NODE_SCHEMA:
                s.run(f"CREATE CONSTRAINT {label.lower()}_id IF NOT EXISTS "
                      f"FOR (n:{label}) REQUIRE n.id IS UNIQUE").consume()
            for label, cols in NODE_SCHEMA.items():
                rows = g.nodes.get(label, [])
                date_cols = [c for c, t in cols.items() if t == "DATE"]
                sets = ", ".join(
                    f"n.{c} = " + (f"CASE WHEN r.{c} IS NULL THEN null ELSE date(r.{c}) END" if c in date_cols
                                   else f"r.{c}")
                    for c in cols if c != "id")
                cypher = f"UNWIND $rows AS r MERGE (n:{label} {{id: r.id}}) SET {sets}"
                for i in range(0, len(rows), batch):
                    s.run(cypher, rows=[{k: v for k, v in r.items()} for r in rows[i : i + batch]]).consume()
            for rtype, (pairs, props) in REL_SCHEMA.items():
                for a, b in pairs:
                    rows = g.rels.get(rtype, {}).get((a, b), [])
                    sets = (" SET " + ", ".join(f"x.{c} = r.{c}" for c in props)) if props else ""
                    # MERGE keeps re-syncs idempotent; parallel edges of one type between
                    # the same pair are not expected in this schema except party edges,
                    # which are keyed by decision so stay unique.
                    cypher = (f"UNWIND $rows AS r MATCH (a:{a} {{id: r.from}}) MATCH (b:{b} {{id: r.to}}) "
                              f"MERGE (a)-[x:{rtype}]->(b){sets}")
                    for i in range(0, len(rows), batch):
                        s.run(cypher, rows=rows[i : i + batch]).consume()
    return g.counts()


# Neo4j Browser style (`:style` then drop this file): colours follow the
# same validated palette as `dkg viz`.
NEO4J_GRASS = """node { diameter: 30px; color: #c2c2c2; border-color: #9c9c9c; text-color-internal: #191919; caption: '{name}'; }
node.Body { color: #257de0; border-color: #1757ac; text-color-internal: #ffffff; diameter: 60px; caption: '{name}'; }
node.Contractor { color: #f47230; border-color: #c25516; text-color-internal: #191919; diameter: 40px; caption: '{name}'; }
node.Official { color: #00b894; border-color: #008a6e; text-color-internal: #191919; diameter: 35px; caption: '{name}'; }
node.Decision { color: #e7e7e7; border-color: #c2c2c2; text-color-internal: #191919; diameter: 22px; caption: '{type_id}'; }
node.RedFlag { color: #dc3c3d; border-color: #a52a2b; text-color-internal: #ffffff; diameter: 32px; caption: '{flag}'; }
node.Cpv { color: #efefef; border-color: #c2c2c2; text-color-internal: #666666; diameter: 20px; caption: '{code}'; }
node.Unit { color: #b6d5f8; border-color: #84b9f3; text-color-internal: #191919; diameter: 30px; caption: '{name}'; }
relationship { color: #c2c2c2; shaft-width: 1px; caption: '<type>'; }
relationship.CONTRACTED { color: #666666; shaft-width: 3px; caption: '{awarded}'; }
relationship.AWARDED_TO { color: #f47230; shaft-width: 2px; caption: '{amount}'; }
relationship.PAID_TO { color: #9c9c9c; shaft-width: 1px; caption: '{amount}'; }
relationship.CONCERNS { color: #dc3c3d; shaft-width: 2px; }
relationship.EVIDENCE { color: #f18a59; shaft-width: 1px; }
"""


def write_neo4j_style(path: str | Path) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(NEO4J_GRASS, encoding="utf-8")
    return p


# ------------------------------------------------------- query -> viewer
_TYPE = {"Body": ("org", "org"), "Contractor": ("entity", None), "Official": ("signer", "signer")}
_REL = {"AWARDED_TO": "award", "PAID_TO": "payment", "SIGNED": "signed", "WORKS_AT": "works_at",
        "CONTRACTED": "award"}


def result_to_viz(result) -> dict:
    """Convert a LadybugDB query result (nodes + relationships) into the
    structure `viz.write_html` draws."""
    import math

    import networkx as nx

    g = result.get_as_networkx(directed=True)
    nodes, ids = [], {}
    for k, d in g.nodes(data=True):
        label = d.get("_LABEL")
        nid = d.get("id") or str(k)
        ids[k] = nid
        ntype, kind = _TYPE.get(label, ("other", label.lower() if label else "other"))
        name = d.get("name") or d.get("flag") or d.get("subject") or d.get("code") or nid
        nodes.append({"id": nid, "label": str(name)[:120], "type": ntype,
                      "kind": kind or d.get("kind") or "unknown", "afm": d.get("afm"),
                      "award": float(d.get("awarded") or 0), "payment": float(d.get("paid") or 0),
                      "n": 0, "flags": [], "graph_label": label, "_sev": d.get("severity"),
                      "_detail": d.get("detail")})
    edges = []
    for a, b, d in g.edges(data=True):
        rel = d.get("_LABEL", "")
        amount = d.get("amount") or d.get("awarded") or 0
        edges.append({"s": ids[a], "t": ids[b], "rel": _REL.get(rel, rel.lower()), "amount": float(amount or 0),
                      "n": 1, "_label": rel})
    by_id = {n["id"]: n for n in nodes}
    for e in edges:  # nodes without their own totals get them from the edges shown
        for end in (e["s"], e["t"]):
            n = by_id[end]
            if e["rel"] == "award" and not n["award"] and n["type"] != "other":
                n["_a"] = n.get("_a", 0) + e["amount"]
    for n in nodes:
        n["award"] = n["award"] or round(n.pop("_a", 0), 2)
        n.pop("_a", None)
    # red-flag nodes in the result become flags on what they concern
    for e in edges:
        s = by_id[e["s"]]
        if s["graph_label"] == "RedFlag" and e.pop("_label", None) == "CONCERNS":
            by_id[e["t"]]["flags"].append({"flag": s["label"], "severity": s["_sev"] or "medium",
                                           "detail": s["_detail"] or s["label"], "adas": []})
    for e in edges:
        e.pop("_label", None)
    for n in nodes:
        if n["graph_label"] == "RedFlag":
            n["label"] = "⚑ " + n["label"].replace("_", " ")
        n.pop("_sev", None), n.pop("_detail", None)
    lay = nx.Graph()
    lay.add_nodes_from(by_id)
    lay.add_edges_from((e["s"], e["t"]) for e in edges)
    pos = nx.spring_layout(lay, k=1.6 / math.sqrt(max(len(nodes), 1)), iterations=150, seed=7)
    for n in nodes:
        n["x"], n["y"] = round(float(pos[n["id"]][0]), 5), round(float(pos[n["id"]][1]), 5)
    return {"nodes": nodes, "edges": edges, "mode": "query"}
