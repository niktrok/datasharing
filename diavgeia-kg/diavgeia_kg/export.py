"""Export the graph for Gephi / Cytoscape / Neo4j, or as a self-contained
interactive HTML view of a neighbourhood."""
from __future__ import annotations

import csv
import html
import json
from pathlib import Path

import networkx as nx

from .graph import node_type


def _clean(g: nx.MultiDiGraph) -> nx.MultiDiGraph:
    """GraphML/GEXF accept only scalar attributes and no None."""
    h = nx.MultiDiGraph()
    for n, d in g.nodes(data=True):
        h.add_node(n, **{k: v for k, v in d.items() if isinstance(v, (str, int, float, bool))})
    for u, v, d in g.edges(data=True):
        h.add_edge(u, v, **{k: v2 for k, v2 in d.items() if isinstance(v2, (str, int, float, bool))})
    return h


def export(g: nx.MultiDiGraph, path: Path, fmt: str) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "graphml":
        nx.write_graphml(_clean(g), path)
    elif fmt == "gexf":
        nx.write_gexf(_clean(g), path)
    elif fmt == "json":
        path.write_text(json.dumps(nx.node_link_data(g, edges="links"), ensure_ascii=False, default=str),
                        encoding="utf-8")
    elif fmt == "neo4j":
        # two CSVs for `neo4j-admin database import` / LOAD CSV
        path.mkdir(parents=True, exist_ok=True)
        with open(path / "nodes.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["id:ID", "label", "afm", "kind", "amount:float", "date", ":LABEL"])
            for n, d in g.nodes(data=True):
                w.writerow([n, d.get("label"), d.get("afm"), d.get("kind"), d.get("amount"),
                            d.get("date"), d.get("type", node_type(n)).capitalize()])
        with open(path / "edges.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow([":START_ID", ":END_ID", ":TYPE", "amount:float", "match"])
            for u, v, d in g.edges(data=True):
                w.writerow([u, v, d.get("rel"), d.get("amount"), d.get("match")])
    elif fmt == "html":
        write_html(g, path)
    else:
        raise ValueError(f"unknown format {fmt}")
    return path


COLORS = {"org": "#2a6f97", "unit": "#61a5c2", "signer": "#e09f3e", "decision": "#adb5bd",
          "entity": "#c0392b", "cpv": "#6a994e"}


def write_html(g: nx.MultiDiGraph, path: Path, title: str = "Diavgeia knowledge graph") -> None:
    """Standalone page using vis-network from a CDN. Fine for a few
    thousand nodes; use Gephi for anything bigger."""
    nodes, edges = [], []
    for n, d in g.nodes(data=True):
        t = d.get("type", node_type(n))
        tip = "<br>".join(f"{k}: {html.escape(str(v))}" for k, v in d.items() if v not in (None, ""))
        nodes.append({"id": n, "label": str(d.get("label", n))[:40], "title": f"{html.escape(n)}<br>{tip}",
                      "color": COLORS.get(t, "#999"), "shape": "dot" if t != "decision" else "square",
                      "size": 18 if t in ("org", "entity") else 10})
    for u, v, d in g.edges(data=True):
        amt = d.get("amount")
        lbl = d.get("rel", "") + (f" {amt:,.0f}€" if isinstance(amt, (int, float)) else "")
        edges.append({"from": u, "to": v, "label": lbl, "arrows": "to", "font": {"size": 9}})
    legend = " ".join(f'<span style="color:{c}">&#9679; {t}</span>' for t, c in COLORS.items())
    path.write_text(f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{html.escape(title)}</title>
<script src="https://unpkg.com/vis-network@9.1.9/standalone/umd/vis-network.min.js"></script>
<style>body{{margin:0;font-family:sans-serif}}#g{{width:100vw;height:94vh}}#l{{padding:6px}}</style>
</head><body><div id="l"><b>{html.escape(title)}</b> &nbsp; {legend}</div><div id="g"></div>
<script>
const data = {{nodes: new vis.DataSet({json.dumps(nodes, ensure_ascii=False)}),
              edges: new vis.DataSet({json.dumps(edges, ensure_ascii=False)})}};
new vis.Network(document.getElementById('g'), data, {{
  physics: {{solver: 'forceAtlas2Based', stabilization: {{iterations: 200}}}},
  interaction: {{hover: true, tooltipDelay: 100}}, edges: {{smooth: false, color: '#bbb'}}
}});
</script></body></html>""", encoding="utf-8")
