"""Aggregate queries and network analytics."""
from __future__ import annotations

import sqlite3
from collections import defaultdict

import networkx as nx
from networkx.algorithms import bipartite

from .graph import contract_graph


def _rows(cur) -> list[dict]:
    return [dict(r) for r in cur.fetchall()]


# ---------------------------------------------------------------- rankings
def top_entities(conn: sqlite3.Connection, role: str = "award", limit: int = 25,
                 org_uid: str | None = None, kind: str | None = None) -> list[dict]:
    where, params = ["p.role = ?"], [role]
    if org_uid:
        where.append("d.org_uid = ?")
        params.append(org_uid)
    if kind:
        where.append("e.kind = ?")
        params.append(kind)
    q = f"""
        SELECT e.entity_id, e.canonical_name, e.afm, e.kind,
               ROUND(SUM(COALESCE(p.amount,0)),2) AS total, COUNT(DISTINCT p.ada) AS n,
               COUNT(DISTINCT d.org_uid) AS n_orgs,
               ROUND(100.0*SUM(CASE WHEN d.is_direct=1 THEN COALESCE(p.amount,0) END)
                     / NULLIF(SUM(COALESCE(p.amount,0)),0),1) AS direct_pct
        FROM parties p JOIN decisions d ON d.ada=p.ada JOIN entities e ON e.entity_id=p.entity_id
        WHERE {' AND '.join(where)}
        GROUP BY e.entity_id ORDER BY total DESC LIMIT ?
    """
    return _rows(conn.execute(q, (*params, limit)))


def top_orgs(conn: sqlite3.Connection, role: str = "award", limit: int = 25) -> list[dict]:
    q = """
        SELECT d.org_uid, o.label, ROUND(SUM(COALESCE(p.amount,0)),2) AS total,
               COUNT(DISTINCT p.ada) AS n, COUNT(DISTINCT p.entity_id) AS n_contractors
        FROM parties p JOIN decisions d ON d.ada=p.ada LEFT JOIN organizations o ON o.uid=d.org_uid
        WHERE p.role=? GROUP BY d.org_uid ORDER BY total DESC LIMIT ?
    """
    return _rows(conn.execute(q, (role, limit)))


def hhi(shares: list[float]) -> float:
    """Herfindahl-Hirschman index on 0..10000 scale."""
    total = sum(shares)
    if total <= 0:
        return 0.0
    return sum((100 * s / total) ** 2 for s in shares)


# ---------------------------------------------------------------- profiles
def entity_profile(conn: sqlite3.Connection, entity_id: str) -> dict:
    ent = conn.execute("SELECT * FROM entities WHERE entity_id=?", (entity_id,)).fetchone()
    if not ent:
        return {}
    aliases = _rows(conn.execute(
        "SELECT name, n FROM entity_aliases WHERE entity_id=? ORDER BY n DESC", (entity_id,)))
    by_role = _rows(conn.execute(
        """SELECT p.role, ROUND(SUM(COALESCE(p.amount,0)),2) AS total, COUNT(*) AS n,
                  MIN(d.issue_date) AS first, MAX(d.issue_date) AS last
           FROM parties p JOIN decisions d ON d.ada=p.ada WHERE p.entity_id=? GROUP BY p.role""",
        (entity_id,)))
    orgs = _rows(conn.execute(
        """SELECT d.org_uid, o.label, p.role, ROUND(SUM(COALESCE(p.amount,0)),2) AS total, COUNT(*) AS n
           FROM parties p JOIN decisions d ON d.ada=p.ada LEFT JOIN organizations o ON o.uid=d.org_uid
           WHERE p.entity_id=? GROUP BY d.org_uid, p.role ORDER BY total DESC LIMIT 25""",
        (entity_id,)))
    signers = _rows(conn.execute(
        """SELECT s.uid, s.first_name || ' ' || s.last_name AS name, COUNT(DISTINCT p.ada) AS n,
                  ROUND(SUM(COALESCE(p.amount,0)),2) AS total
           FROM parties p JOIN decision_signers ds ON ds.ada=p.ada
           LEFT JOIN signers s ON s.uid=ds.signer_uid
           WHERE p.entity_id=? GROUP BY ds.signer_uid ORDER BY total DESC LIMIT 15""",
        (entity_id,)))
    cpvs = _rows(conn.execute(
        """SELECT c.cpv, COUNT(*) AS n FROM parties p JOIN decision_cpv c ON c.ada=p.ada
           WHERE p.entity_id=? GROUP BY c.cpv ORDER BY n DESC LIMIT 10""", (entity_id,)))
    decisions = _rows(conn.execute(
        """SELECT d.ada, d.issue_date, d.type_id, p.role, p.amount, d.is_direct, p.match_method,
                  p.name_raw, substr(d.subject,1,90) AS subject
           FROM parties p JOIN decisions d ON d.ada=p.ada WHERE p.entity_id=?
           ORDER BY d.issue_date DESC LIMIT 30""", (entity_id,)))
    review = _rows(conn.execute(
        "SELECT * FROM entity_candidates WHERE a=? OR b=?", (entity_id, entity_id)))
    matches = _rows(conn.execute(
        "SELECT match_method, COUNT(*) AS n FROM parties WHERE entity_id=? GROUP BY match_method",
        (entity_id,)))
    return {"entity": dict(ent), "aliases": aliases, "by_role": by_role, "orgs": orgs,
            "signers": signers, "cpv": cpvs, "decisions": decisions,
            "how_records_were_matched": matches, "review_candidates": review}


def org_profile(conn: sqlite3.Connection, org_uid: str, role: str = "award") -> dict:
    org = conn.execute("SELECT uid, label, category, vat_number FROM organizations WHERE uid=?",
                       (org_uid,)).fetchone()
    contractors = top_entities(conn, role=role, org_uid=org_uid, limit=1_000_000)
    totals = [c["total"] or 0 for c in contractors]
    total = sum(totals)
    direct = conn.execute(
        """SELECT SUM(CASE WHEN is_direct=1 THEN COALESCE(amount,0) END) AS direct_amt,
                  SUM(COALESCE(amount,0)) AS amt,
                  SUM(is_direct=1) AS direct_n, COUNT(*) AS n
           FROM decisions WHERE org_uid=? AND role='award'""", (org_uid,)).fetchone()
    by_year = _rows(conn.execute(
        """SELECT substr(d.issue_date,1,4) AS year, d.role, ROUND(SUM(COALESCE(p.amount,0)),2) AS total,
                  COUNT(DISTINCT d.ada) AS n
           FROM decisions d JOIN parties p ON p.ada=d.ada WHERE d.org_uid=?
           GROUP BY year, d.role ORDER BY year""", (org_uid,)))
    signers = _rows(conn.execute(
        """SELECT s.uid, s.first_name || ' ' || s.last_name AS name, COUNT(DISTINCT ds.ada) AS n
           FROM decisions d JOIN decision_signers ds ON ds.ada=d.ada
           LEFT JOIN signers s ON s.uid=ds.signer_uid
           WHERE d.org_uid=? GROUP BY ds.signer_uid ORDER BY n DESC LIMIT 15""", (org_uid,)))
    return {
        "org": dict(org) if org else {"uid": org_uid},
        "role": role,
        "total": round(total, 2),
        "n_contractors": len(contractors),
        "hhi": round(hhi(totals), 1),
        "top1_share_pct": round(100 * max(totals) / total, 1) if total else None,
        "direct_award_share_by_value_pct": (round(100 * (direct["direct_amt"] or 0) / direct["amt"], 1)
                                             if direct and direct["amt"] else None),
        "direct_awards": direct["direct_n"] if direct else None,
        "awards": direct["n"] if direct else None,
        "top_contractors": contractors[:20],
        "by_year": by_year,
        "top_signers": signers,
    }


# ---------------------------------------------------------- network metrics
def centrality(conn: sqlite3.Connection, roles=("award",), limit: int = 25,
               betweenness_k: int | None = 500) -> dict[str, list[dict]]:
    """Key players in the public-body <-> contractor network."""
    g = contract_graph(conn, roles=roles)
    if g.number_of_nodes() == 0:
        return {}
    for _, _, d in g.edges(data=True):
        d["w"] = max(float(d.get("amount") or 0), 1.0)
    pr = nx.pagerank(g, weight="w")
    k = None if betweenness_k is None or betweenness_k >= g.number_of_nodes() else betweenness_k
    bc = nx.betweenness_centrality(g, k=k, seed=42)
    strength = dict(g.degree(weight="amount"))
    degree = dict(g.degree())

    def table(scores: dict, node_type: str) -> list[dict]:
        nodes = [n for n in scores if g.nodes[n]["type"] == node_type]
        nodes.sort(key=lambda n: scores[n], reverse=True)
        return [{"node": n, "label": g.nodes[n]["label"], "score": round(scores[n], 6),
                 "degree": degree[n], "amount": round(strength[n], 2)} for n in nodes[:limit]]

    return {
        "contractors_by_pagerank": table(pr, "entity"),
        "contractors_by_betweenness": table(bc, "entity"),
        "contractors_by_degree": table(degree, "entity"),
        "orgs_by_betweenness": table(bc, "org"),
    }


def communities(conn: sqlite3.Connection, roles=("award",), min_size: int = 3,
                resolution: float = 1.0, seed: int = 42) -> list[dict]:
    """Louvain communities on the weighted org <-> contractor graph:
    clusters of public bodies that buy from the same set of suppliers."""
    g = contract_graph(conn, roles=roles)
    if g.number_of_edges() == 0:
        return []
    for _, _, d in g.edges(data=True):
        d["w"] = max(float(d.get("amount") or 0), 1.0)
    comms = nx.community.louvain_communities(g, weight="w", resolution=resolution, seed=seed)
    out = []
    for i, c in enumerate(sorted(comms, key=len, reverse=True)):
        if len(c) < min_size:
            continue
        sub = g.subgraph(c)
        amount = sum(d["amount"] or 0 for *_, d in sub.edges(data=True))
        def top(t):
            nodes = [n for n in c if g.nodes[n]["type"] == t]
            nodes.sort(key=lambda n: sub.degree(n, weight="amount"), reverse=True)
            return [g.nodes[n]["label"] for n in nodes[:8]]
        out.append({"community": i, "size": len(c), "amount": round(amount, 2),
                    "orgs": top("org"), "contractors": top("entity")})
    return out


def co_contractors(conn: sqlite3.Connection, entity_id: str, roles=("award",), limit: int = 20) -> list[dict]:
    """Contractors that serve the same public bodies as ``entity_id``
    (weighted bipartite projection). High overlap among a small group of
    firms in the same CPV can indicate market sharing / bid rotation."""
    g = contract_graph(conn, roles=roles)
    if entity_id not in g:
        return []
    orgs = set(g.neighbors(entity_id))
    overlap: dict[str, set] = defaultdict(set)
    for o in orgs:
        for e in g.neighbors(o):
            if e != entity_id:
                overlap[e].add(o)
    rows = []
    for e, shared in overlap.items():
        union = orgs | set(g.neighbors(e))
        rows.append({"entity_id": e, "label": g.nodes[e]["label"], "shared_orgs": len(shared),
                     "jaccard": round(len(shared) / len(union), 3)})
    rows.sort(key=lambda r: (r["shared_orgs"], r["jaccard"]), reverse=True)
    return rows[:limit]


def contractor_projection(conn: sqlite3.Connection, roles=("award",)) -> nx.Graph:
    g = contract_graph(conn, roles=roles)
    ents = {n for n, d in g.nodes(data=True) if d["type"] == "entity"}
    return bipartite.weighted_projected_graph(g, ents)
