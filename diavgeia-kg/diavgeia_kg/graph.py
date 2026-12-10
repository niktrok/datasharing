"""Build the knowledge graph (NetworkX) from the derived SQLite tables.

Node ids are prefixed by type:

    org:<uid>      public body (Φορέας)
    unit:<uid>     organisational unit
    signer:<uid>   public official who signs decisions
    dec:<ΑΔΑ>      a decision (award, payment, commitment, tender...)
    cpv:<code>     CPV procurement category
    afm:<ΑΦΜ>      contractor resolved by Greek tax id
    vat:<CC><id>   foreign contractor
    name:<hash>    contractor known only by name

Edge ``rel`` values:

    ISSUED, ISSUED_BY_UNIT, SIGNED, WORKS_AT, PART_OF, SUPERVISED_BY,
    AWARDED_TO, PAID_TO, COMMITTED_TO, APPROVED_FOR, TENDER_PARTY,
    HAS_CPV, RELATES_TO, POSSIBLE_SAME_AS (review candidates only)
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict

import networkx as nx

ROLE_REL = {
    "award": "AWARDED_TO",
    "payment": "PAID_TO",
    "commitment": "COMMITTED_TO",
    "approval": "APPROVED_FOR",
    "tender": "TENDER_PARTY",
    "other": "RELATED_PARTY",
}

ENTITY_PREFIXES = ("afm:", "vat:", "name:")


def node_type(node: str) -> str:
    prefix = node.split(":", 1)[0]
    return {"afm": "entity", "vat": "entity", "name": "entity"}.get(prefix, prefix)


def build_graph(
    conn: sqlite3.Connection,
    include_cpv: bool = True,
    include_candidates: bool = False,
) -> nx.MultiDiGraph:
    g = nx.MultiDiGraph()

    for o in conn.execute("SELECT uid, label, abbreviation, category, supervisor_uid FROM organizations"):
        g.add_node(f"org:{o['uid']}", type="org", label=o["label"] or o["uid"], category=o["category"])
        if o["supervisor_uid"]:
            g.add_edge(f"org:{o['uid']}", f"org:{o['supervisor_uid']}", rel="SUPERVISED_BY")
    for u in conn.execute("SELECT uid, org_uid, label, parent_uid FROM units"):
        g.add_node(f"unit:{u['uid']}", type="unit", label=u["label"] or u["uid"])
        g.add_edge(f"unit:{u['uid']}", f"org:{u['org_uid']}", rel="PART_OF")
    for s in conn.execute("SELECT uid, org_uid, first_name, last_name FROM signers"):
        label = f"{s['first_name'] or ''} {s['last_name'] or ''}".strip() or s["uid"]
        g.add_node(f"signer:{s['uid']}", type="signer", label=label)
        if s["org_uid"]:
            g.add_edge(f"signer:{s['uid']}", f"org:{s['org_uid']}", rel="WORKS_AT")
    for e in conn.execute("SELECT * FROM entities"):
        g.add_node(e["entity_id"], type="entity", label=e["canonical_name"], afm=e["afm"], kind=e["kind"])

    for d in conn.execute("SELECT * FROM decisions"):
        node = f"dec:{d['ada']}"
        g.add_node(node, type="decision", label=(d["subject"] or d["ada"])[:120], ada=d["ada"],
                   role=d["role"], type_id=d["type_id"], date=d["issue_date"], amount=d["amount"],
                   is_direct=d["is_direct"], url=d["url"])
        if d["org_uid"]:
            org = f"org:{d['org_uid']}"
            if org not in g:
                g.add_node(org, type="org", label=d["org_uid"])
            g.add_edge(org, node, rel="ISSUED", date=d["issue_date"])

    for r in conn.execute("SELECT ada, signer_uid FROM decision_signers"):
        s = f"signer:{r['signer_uid']}"
        if s not in g:
            g.add_node(s, type="signer", label=r["signer_uid"])
        g.add_edge(s, f"dec:{r['ada']}", rel="SIGNED")
    for r in conn.execute("SELECT ada, unit_uid FROM decision_units"):
        u = f"unit:{r['unit_uid']}"
        if u not in g:
            g.add_node(u, type="unit", label=r["unit_uid"])
        g.add_edge(u, f"dec:{r['ada']}", rel="ISSUED_BY_UNIT")
    for r in conn.execute("SELECT ada, related_ada FROM decision_links"):
        if f"dec:{r['related_ada']}" in g:
            g.add_edge(f"dec:{r['ada']}", f"dec:{r['related_ada']}", rel="RELATES_TO")
    if include_cpv:
        for r in conn.execute("SELECT ada, cpv FROM decision_cpv"):
            g.add_node(f"cpv:{r['cpv']}", type="cpv", label=r["cpv"])
            g.add_edge(f"dec:{r['ada']}", f"cpv:{r['cpv']}", rel="HAS_CPV")

    for p in conn.execute("SELECT ada, role, entity_id, amount, amount_is_allocated, name_raw, match_method FROM parties"):
        g.add_edge(f"dec:{p['ada']}", p["entity_id"], rel=ROLE_REL.get(p["role"], "RELATED_PARTY"),
                   amount=p["amount"], allocated=bool(p["amount_is_allocated"]),
                   name_as_written=p["name_raw"], match=p["match_method"])

    if include_candidates:
        for c in conn.execute("SELECT * FROM entity_candidates WHERE a != b"):
            if c["a"] in g and c["b"] in g:
                g.add_edge(c["a"], c["b"], rel="POSSIBLE_SAME_AS", reason=c["reason"], score=c["score"])
    return g


def contract_graph(conn: sqlite3.Connection, roles: tuple[str, ...] = ("award",)) -> nx.Graph:
    """Weighted bipartite graph public body <-> contractor.

    Edge attributes: amount (sum), n (number of decisions), adas.
    """
    q = f"""
        SELECT d.org_uid, p.entity_id, SUM(COALESCE(p.amount,0)) AS amount, COUNT(*) AS n,
               GROUP_CONCAT(d.ada) AS adas
        FROM parties p JOIN decisions d ON d.ada = p.ada
        WHERE p.role IN ({",".join("?" * len(roles))}) AND d.org_uid IS NOT NULL
        GROUP BY d.org_uid, p.entity_id
    """
    g = nx.Graph()
    labels = {r["uid"]: r["label"] for r in conn.execute("SELECT uid, label FROM organizations")}
    ents = {r["entity_id"]: r for r in conn.execute("SELECT entity_id, canonical_name, kind FROM entities")}
    for r in conn.execute(q, roles):
        org, ent = f"org:{r['org_uid']}", r["entity_id"]
        g.add_node(org, type="org", bipartite=0, label=labels.get(r["org_uid"], r["org_uid"]))
        e = ents.get(ent)
        g.add_node(ent, type="entity", bipartite=1, label=e["canonical_name"] if e else ent,
                   kind=e["kind"] if e else None)
        g.add_edge(org, ent, amount=r["amount"], n=r["n"], adas=r["adas"].split(","))
    return g


def label(g: nx.Graph, node: str) -> str:
    data = g.nodes[node] if node in g else {}
    return f"{data.get('label', node)} [{node}]"


def find_nodes(g: nx.Graph, text: str, types: tuple[str, ...] | None = None, limit: int = 20) -> list[str]:
    """Search nodes by id, ΑΦΜ or label substring (accent/case-insensitive)."""
    from .normalize import basic_normalize

    if text in g:
        return [text]
    needle = basic_normalize(text)
    digits = "".join(ch for ch in text if ch.isdigit())
    hits = []
    for n, data in g.nodes(data=True):
        if types and data.get("type") not in types:
            continue
        if (len(digits) == 9 and data.get("afm") == digits) or needle in basic_normalize(data.get("label")):
            hits.append(n)
            if len(hits) >= limit:
                break
    return hits


def shortest_paths(
    g: nx.MultiDiGraph,
    source: str,
    target: str,
    k: int = 3,
    exclude_types: tuple[str, ...] = ("cpv",),
    max_len: int = 10,
) -> list[list[str]]:
    """Up to k shortest simple paths ignoring edge direction.

    CPV nodes are excluded by default: they are hubs that connect almost
    everything and make paths meaningless.
    """
    simple = nx.Graph()
    for u, v, data in g.edges(data=True):
        if node_type(u) in exclude_types or node_type(v) in exclude_types:
            continue
        simple.add_edge(u, v)
    if source not in simple or target not in simple:
        return []
    out = []
    try:
        for path in nx.shortest_simple_paths(simple, source, target):
            if len(path) - 1 > max_len:
                break
            out.append(path)
            if len(out) >= k:
                break
    except nx.NetworkXNoPath:
        pass
    return out


def describe_path(g: nx.MultiDiGraph, path: list[str]) -> list[str]:
    lines = [label(g, path[0])]
    for a, b in zip(path, path[1:]):
        if g.has_edge(a, b):
            rel, arrow = next(iter(g.get_edge_data(a, b).values()))["rel"], "->"
        else:
            rel, arrow = next(iter(g.get_edge_data(b, a).values()))["rel"], "<-"
        lines.append(f"  {arrow} {rel} {arrow} {label(g, b)}")
    return lines


def ego(g: nx.MultiDiGraph, node: str, depth: int = 1) -> nx.MultiDiGraph:
    return nx.ego_graph(g, node, radius=depth, undirected=True)


def summary(g: nx.Graph) -> dict:
    by_type: dict[str, int] = defaultdict(int)
    for _, data in g.nodes(data=True):
        by_type[data.get("type", "?")] += 1
    rels: dict[str, int] = defaultdict(int)
    for *_, data in g.edges(data=True):
        rels[data.get("rel", "?")] += 1
    return {"nodes": g.number_of_nodes(), "edges": g.number_of_edges(),
            "node_types": dict(by_type), "relations": dict(rels)}
