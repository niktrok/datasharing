"""Self-contained interactive network view (no external scripts).

The layout is computed here with NetworkX (force-directed) and embedded as
JSON; the page draws it on a canvas with pan/zoom, hover, search, filters,
a details panel and a ranked table view.
"""
from __future__ import annotations

import json
import math
import sqlite3
from collections import defaultdict
from pathlib import Path

import networkx as nx

from . import redflags


def build_data(conn: sqlite3.Connection, orgs: list[str] | None = None,
               include_signers: bool = True, min_amount: float = 0.0,
               flags: list | None = None) -> dict:
    where = "d.org_uid IS NOT NULL AND p.role IN ('award','payment')"
    params: list = []
    if orgs:
        where += f" AND d.org_uid IN ({','.join('?' * len(orgs))})"
        params += orgs
    rows = conn.execute(
        f"""SELECT d.org_uid, p.entity_id, p.role, SUM(COALESCE(p.amount,0)) AS amount, COUNT(*) AS n
            FROM parties p JOIN decisions d ON d.ada=p.ada WHERE {where}
            GROUP BY d.org_uid, p.entity_id, p.role""", params).fetchall()

    ent_total: dict[str, float] = defaultdict(float)
    for r in rows:
        ent_total[r["entity_id"]] += r["amount"] or 0
    keep = {e for e, t in ent_total.items() if t >= min_amount}

    nodes: dict[str, dict] = {}
    edges: list[dict] = []
    org_labels = {r["uid"]: r["label"] for r in conn.execute("SELECT uid, label FROM organizations")}
    ents = {r["entity_id"]: dict(r) for r in conn.execute(
        "SELECT entity_id, canonical_name, afm, kind FROM entities")}

    def add_entity(eid: str) -> None:
        if eid not in nodes:
            e = ents.get(eid, {})
            nodes[eid] = {"id": eid, "label": e.get("canonical_name") or eid, "type": "entity",
                          "kind": e.get("kind") or "unknown", "afm": e.get("afm"),
                          "award": 0.0, "payment": 0.0, "n": 0, "flags": []}

    for r in rows:
        if r["entity_id"] not in keep:
            continue
        org = f"org:{r['org_uid']}"
        nodes.setdefault(org, {"id": org, "label": org_labels.get(r["org_uid"], org), "type": "org",
                               "kind": "org", "award": 0.0, "payment": 0.0, "n": 0, "flags": []})
        add_entity(r["entity_id"])
        for k in (org, r["entity_id"]):
            nodes[k][r["role"]] += r["amount"] or 0
            nodes[k]["n"] += r["n"]
        edges.append({"s": org, "t": r["entity_id"], "rel": r["role"],
                      "amount": round(r["amount"] or 0, 2), "n": r["n"]})

    if include_signers:
        srows = conn.execute(
            f"""SELECT ds.signer_uid, d.org_uid, p.entity_id, SUM(COALESCE(p.amount,0)) AS amount, COUNT(*) AS n
                FROM parties p JOIN decisions d ON d.ada=p.ada JOIN decision_signers ds ON ds.ada=d.ada
                WHERE {where.replace("IN ('award','payment')", "= 'award'")}
                GROUP BY ds.signer_uid, p.entity_id""", params).fetchall()
        signers = {r["uid"]: r for r in conn.execute("SELECT uid, first_name, last_name, org_uid FROM signers")}
        for r in srows:
            if r["entity_id"] not in nodes:
                continue
            sid = f"signer:{r['signer_uid']}"
            if sid not in nodes:
                s = signers.get(r["signer_uid"])
                name = f"{s['first_name'] or ''} {s['last_name'] or ''}".strip() if s else r["signer_uid"]
                nodes[sid] = {"id": sid, "label": name or sid, "type": "signer", "kind": "signer",
                              "award": 0.0, "payment": 0.0, "n": 0, "flags": []}
                if f"org:{r['org_uid']}" in nodes:
                    edges.append({"s": sid, "t": f"org:{r['org_uid']}", "rel": "works_at", "amount": 0, "n": 0})
            nodes[sid]["award"] += r["amount"] or 0
            nodes[sid]["n"] += r["n"]
            edges.append({"s": sid, "t": r["entity_id"], "rel": "signed", "amount": round(r["amount"] or 0, 2),
                          "n": r["n"]})

    for f in flags if flags is not None else redflags.run(conn):
        for key in (f.entity_id, f"org:{f.org_uid}" if f.org_uid else None,
                    f"signer:{f.signer_uid}" if f.signer_uid else None):
            if key and key in nodes:
                nodes[key]["flags"].append({"flag": f.flag, "severity": f.severity, "detail": f.detail,
                                            "adas": f.adas[:10] if isinstance(f.adas, list) else f.adas})

    # force-directed layout; payment and official edges pull less than awards
    g = nx.Graph()
    g.add_nodes_from(nodes)
    weight = {"award": 1.0, "payment": 0.4, "signed": 0.5, "works_at": 0.8}
    for e in edges:
        w = weight[e["rel"]] * (1 + math.log10(1 + e["amount"]) / 3)
        if g.has_edge(e["s"], e["t"]):
            g[e["s"]][e["t"]]["w"] += w
        else:
            g.add_edge(e["s"], e["t"], w=w)
    n = max(g.number_of_nodes(), 1)
    pos = nx.spring_layout(g, weight="w", k=1.6 / math.sqrt(n), iterations=150, seed=7)
    for k, (x, y) in pos.items():
        nodes[k]["x"], nodes[k]["y"] = round(float(x), 5), round(float(y), 5)
    for v in nodes.values():
        v["award"], v["payment"] = round(v["award"], 2), round(v["payment"], 2)
    return {"nodes": list(nodes.values()), "edges": edges}


def write_html(data: dict, path: Path, title: str, subtitle: str) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html = _TEMPLATE.replace("__TITLE__", title).replace("__SUBTITLE__", subtitle).replace("__DATA__", payload)
    path.write_text(html, encoding="utf-8")
    return path


_TEMPLATE = r"""<!DOCTYPE html>
<html lang="el"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
.viz-root{color-scheme:light;--surface-1:#ffffff;--page:#f9f9f9;--text-primary:#191919;--text-secondary:#666666;
 --grid:#e7e7e7;--axis:#c2c2c2;--border:rgba(11,11,11,.10);--edge:rgba(25,25,25,.2);--edge-hi:rgba(25,25,25,.55);
 --s-org:#257de0;--s-company:#f47230;--s-person:#00b894;--s-other:#9c9c9c;--critical:#dc3c3d;--serious:#f18a59}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .viz-root{color-scheme:dark;--surface-1:#191919;--page:#0b0b0b;
 --text-primary:#efefef;--text-secondary:#9c9c9c;--grid:#303030;--axis:#474747;--border:rgba(255,255,255,.10);
 --edge:rgba(239,239,239,.14);--edge-hi:rgba(239,239,239,.6);--s-org:#338ced;--s-company:#e76624;--s-person:#00a888;--s-other:#7a7a7a}}
:root[data-theme="dark"] .viz-root{color-scheme:dark;--surface-1:#191919;--page:#0b0b0b;--text-primary:#efefef;--text-secondary:#9c9c9c;
 --grid:#303030;--axis:#474747;--border:rgba(255,255,255,.10);--edge:rgba(239,239,239,.14);--edge-hi:rgba(239,239,239,.6);
 --s-org:#338ced;--s-company:#e76624;--s-person:#00a888;--s-other:#7a7a7a}
*{box-sizing:border-box}
body{margin:0;font:13px/1.4 system-ui,-apple-system,"Segoe UI",sans-serif}
.viz-root{background:var(--page);color:var(--text-primary);height:100vh;display:flex;flex-direction:column}
header{padding:10px 14px 6px}
h1{font-size:15px;margin:0 0 2px;font-weight:600}
.sub{color:var(--text-secondary);font-size:12px}
.controls{display:flex;flex-wrap:wrap;gap:8px 14px;align-items:center;padding:6px 14px;border-bottom:1px solid var(--border)}
.controls label{display:flex;gap:5px;align-items:center;color:var(--text-secondary);cursor:pointer}
.controls input[type=search]{padding:5px 8px;border:1px solid var(--axis);border-radius:6px;background:var(--surface-1);color:var(--text-primary);width:220px}
.controls select,.controls input[type=range]{accent-color:var(--s-org)}
select{background:var(--surface-1);color:var(--text-primary);border:1px solid var(--axis);border-radius:6px;padding:4px}
.legend{display:flex;gap:12px;flex-wrap:wrap;color:var(--text-secondary);font-size:12px}
.legend span{display:flex;gap:5px;align-items:center}
main{flex:1;display:flex;min-height:0}
#wrap{flex:1;position:relative;background:var(--surface-1);min-width:0}
canvas{width:100%;height:100%;display:block;cursor:grab}
#tip{position:absolute;pointer-events:none;background:var(--surface-1);border:1px solid var(--border);border-radius:8px;
 padding:7px 9px;box-shadow:0 4px 14px rgba(0,0,0,.15);max-width:320px;display:none;font-size:12px}
#tip b{display:block;margin-bottom:2px}
aside{width:360px;overflow-x:hidden;border-left:1px solid var(--border);overflow:auto;background:var(--surface-1);padding:10px 12px}
aside h2{font-size:13px;margin:12px 0 6px;font-weight:600}
table{width:100%;border-collapse:collapse;font-size:12px;table-layout:fixed}
td{overflow-wrap:anywhere}
th.num{width:92px}
th.w2{width:64px}
td,th{padding:3px 4px;border-bottom:1px solid var(--grid);text-align:left;vertical-align:top}
th{color:var(--text-secondary);font-weight:500}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
tr.row{cursor:pointer} tr.row:hover{background:var(--page)}
.flag{border-left:3px solid var(--critical);padding:4px 6px;margin:4px 0;background:var(--page);border-radius:4px}
.flag.medium{border-color:var(--serious)} .flag.low{border-color:var(--axis)}
.muted{color:var(--text-secondary)}
.hint{position:absolute;left:10px;bottom:8px;color:var(--text-secondary);font-size:11px;background:var(--surface-1);padding:2px 6px;border-radius:4px}
.caveat{color:var(--text-secondary);font-size:11px;margin-top:14px}
button{background:var(--surface-1);color:var(--text-primary);border:1px solid var(--axis);border-radius:6px;padding:4px 8px;cursor:pointer}
</style></head>
<body><div class="viz-root">
<header><h1>__TITLE__</h1><div class="sub">__SUBTITLE__</div></header>
<div class="controls">
 <input id="q" type="search" placeholder="Search name or ΑΦΜ…" aria-label="Search">
 <label>Links <select id="rel"><option value="award">Awards</option><option value="payment">Payments</option><option value="both">Awards + payments</option></select></label>
 <label><input id="signers" type="checkbox"> Officials</label>
 <label><input id="flagged" type="checkbox"> Flagged only</label>
 <label>Min € <input id="min" type="range" min="0" max="6" step="0.25" value="0"><span id="minv">0</span></label>
 <button id="reset">Reset view</button>
 <div class="legend" aria-label="Legend">
  <span><svg width="12" height="12"><rect x="1" y="1" width="10" height="10" fill="var(--s-org)"/></svg>Public body</span>
  <span><svg width="12" height="12"><circle cx="6" cy="6" r="5" fill="var(--s-company)"/></svg>Company</span>
  <span><svg width="12" height="12"><path d="M6 1 L11 11 L1 11 Z" fill="var(--s-person)"/></svg>Individual</span>
  <span><svg width="12" height="12"><path d="M6 1 L11 6 L6 11 L1 6 Z" fill="var(--s-other)"/></svg>Official</span>
  <span><svg width="12" height="12"><circle cx="6" cy="6" r="4" fill="var(--s-other)"/></svg>Payroll / decision / other</span>
  <span><svg width="14" height="14"><circle cx="7" cy="7" r="5" fill="none" stroke="var(--critical)" stroke-width="2"/></svg>⚑ Red flag</span>
 </div>
</div>
<main>
 <div id="wrap"><canvas id="c" role="img" aria-label="Network of public bodies and their suppliers"></canvas><div id="tip"></div>
  <div class="hint">Scroll to zoom · drag to pan · click a node for details</div></div>
 <aside id="side"></aside>
</main>
</div>
<script>
const DATA = __DATA__;
const css = n => getComputedStyle(document.querySelector('.viz-root')).getPropertyValue(n).trim();
const fmt = v => '€' + Math.round(v).toLocaleString('el-GR');
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const N = new Map(DATA.nodes.map(n => [n.id, n]));
const adj = new Map(DATA.nodes.map(n => [n.id, []]));
DATA.edges.forEach(e => { adj.get(e.s).push(e); adj.get(e.t).push(e); });
const sevRank = {high:0, medium:1, low:2};
DATA.nodes.forEach(n => { n.worst = n.flags.length ? Math.min(...n.flags.map(f => sevRank[f.severity])) : 9; });

const canvas = document.getElementById('c'), ctx = canvas.getContext('2d'), tip = document.getElementById('tip');
const st = {rel:'award', signers:false, flagged:false, min:0, q:'', sel:null, hover:null, k:1, tx:0, ty:0};
let W = 0, H = 0, DPR = 1, visible = [], visEdges = [];

function value(n){ return st.rel === 'award' ? n.award : st.rel === 'payment' ? n.payment : n.award + n.payment; }
function radius(n){ const v = n.type === 'signer' ? n.award : value(n); const r = 2.5 + Math.sqrt(v) / 60; return Math.min(n.type === 'org' ? 22 : 16, Math.max(n.type === 'org' ? 7 : 3, r)); }
function color(n){ return n.type === 'org' ? css('--s-org') : n.type === 'signer' ? css('--s-other')
  : n.kind === 'company' ? css('--s-company') : n.kind === 'person' ? css('--s-person') : css('--s-other'); }

function relOk(e){ if (e.rel === 'signed' || e.rel === 'works_at') return st.signers;
  if (e.rel === 'award' || e.rel === 'payment') return st.rel === 'both' || e.rel === st.rel;
  return true; }
function filter(){
  const minV = st.min ? Math.pow(10, st.min + 2) : 0;   // slider 0..6 -> €100..€100M
  const live = new Set();
  DATA.edges.forEach(e => { if (relOk(e)) { live.add(e.s); live.add(e.t); } });
  visible = DATA.nodes.filter(n => live.has(n.id) && (n.type !== 'entity' || value(n) >= minV)
     && (!st.flagged || n.flags.length || n.type === 'org'));
  const vs = new Set(visible.map(n => n.id));
  visEdges = DATA.edges.filter(e => relOk(e) && vs.has(e.s) && vs.has(e.t));
  // drop officials / bodies left without edges
  const deg = new Map(); visEdges.forEach(e => { deg.set(e.s,(deg.get(e.s)||0)+1); deg.set(e.t,(deg.get(e.t)||0)+1); });
  visible = visible.filter(n => deg.get(n.id));
  renderTable();
}
// world coords: layout is roughly in [-1,1]
function fit(){ const xs = visible.map(n=>n.x), ys = visible.map(n=>n.y);
  if (!xs.length) return; const minx=Math.min(...xs), maxx=Math.max(...xs), miny=Math.min(...ys), maxy=Math.max(...ys);
  st.k = 0.9 * Math.min(W/(maxx-minx||1), H/(maxy-miny||1)); st.tx = W/2 - st.k*(minx+maxx)/2; st.ty = H/2 - st.k*(miny+maxy)/2; }
const sx = n => n.x*st.k + st.tx, sy = n => n.y*st.k + st.ty;

function shape(n, x, y, r){
  ctx.beginPath();
  if (n.type === 'org') ctx.rect(x-r, y-r, 2*r, 2*r);
  else if (n.type === 'signer') { ctx.moveTo(x, y-r); ctx.lineTo(x+r, y); ctx.lineTo(x, y+r); ctx.lineTo(x-r, y); ctx.closePath(); }
  else if (n.kind === 'person') { ctx.moveTo(x, y-r*1.15); ctx.lineTo(x+r, y+r*0.85); ctx.lineTo(x-r, y+r*0.85); ctx.closePath(); }
  else ctx.arc(x, y, r, 0, 2*Math.PI);
}
function focusSet(){ const id = st.sel || st.hover; if (!id) return null;
  const s = new Set([id]); adj.get(id).forEach(e => { if (relOk(e)) { s.add(e.s); s.add(e.t); } }); return s; }
function draw(){
  ctx.setTransform(DPR,0,0,DPR,0,0); ctx.fillStyle = css('--surface-1'); ctx.fillRect(0,0,W,H);
  const foc = focusSet(), q = st.q;
  const edgeC = css('--edge'), edgeHi = css('--edge-hi');
  const cur = st.sel || st.hover;
  const isHi = e => !!foc && (e.s === cur || e.t === cur);
  for (const pass of [false, true]){
    for (const e of visEdges){ if (isHi(e) !== pass) continue; const a = N.get(e.s), b = N.get(e.t);
      ctx.globalAlpha = foc && !pass ? 0.18 : 1;
      ctx.strokeStyle = pass ? edgeHi : edgeC;
      ctx.lineWidth = Math.max(DATA.mode === 'query' ? 1 : 0.6, Math.min(5, Math.log10(1+e.amount)-2.5)) * (pass ? 1.3 : 1);
      ctx.setLineDash(e.rel === 'payment' ? [4,3] : e.rel === 'signed' || e.rel === 'works_at' ? [1,3] : []);
      ctx.beginPath(); ctx.moveTo(sx(a), sy(a)); ctx.lineTo(sx(b), sy(b)); ctx.stroke(); } }
  ctx.setLineDash([]); ctx.globalAlpha = 1;
  const order = [...visible].sort((a,b) => (a.type==='org') - (b.type==='org') || radius(a) - radius(b));
  const surf = css('--surface-1'), crit = css('--critical'), ser = css('--serious');
  for (const n of order){ const x = sx(n), y = sy(n), r = radius(n);
    const dim = (foc && !foc.has(n.id)) || (q && !match(n, q));
    ctx.globalAlpha = dim ? 0.15 : 1;
    shape(n, x, y, r); ctx.fillStyle = color(n); ctx.fill(); ctx.lineWidth = 1.5; ctx.strokeStyle = surf; ctx.stroke();
    if (n.worst <= 1){ shape(n, x, y, r + 3.5); ctx.lineWidth = 2; ctx.strokeStyle = n.worst === 0 ? crit : ser; ctx.stroke(); }
  }
  ctx.globalAlpha = 1;
  // labels: bodies always, plus focus neighbourhood, search hits and the largest nodes
  ctx.font = '11px system-ui, sans-serif'; ctx.textBaseline = 'middle';
  const big = new Set([...visible].filter(n=>n.type!=='org').sort((a,b)=>value(b)-value(a)).slice(0, Math.round(6*st.k/ (W/2.2) + 6)).map(n=>n.id));
  const taken = [];
  for (const n of [...order].reverse()){
    const want = n.type === 'org' || (foc ? foc.has(n.id) : big.has(n.id)) || (q && match(n, q));
    if (!want || (foc && !foc.has(n.id) && n.type !== 'org')) continue;
    const x = sx(n) + radius(n) + 5, y = sy(n), t = (n.worst<=1?'⚑ ':'') + trunc(n.label, n.type==='org'?40:28);
    const w = ctx.measureText(t).width;
    if (taken.some(b => x < b[0]+b[2] && x+w > b[0] && Math.abs(y-b[1]) < 12)) continue;
    taken.push([x, y, w]);
    ctx.lineWidth = 3; ctx.strokeStyle = surf; ctx.strokeText(t, x, y);
    ctx.fillStyle = n.type === 'org' ? css('--text-primary') : css('--text-secondary'); ctx.fillText(t, x, y);
  }
}
const trunc = (s, n) => s.length > n ? s.slice(0, n-1) + '…' : s;
const norm = s => String(s||'').normalize('NFD').replace(/[̀-ͯ]/g,'').toUpperCase();
function match(n, q){ return norm(n.label).includes(q) || (n.afm && n.afm.includes(q)); }

function hit(mx, my){ let best = null, bd = 1e9;
  for (const n of visible){ const d = Math.hypot(sx(n)-mx, sy(n)-my); const r = Math.max(radius(n)+4, 8); if (d < r && d < bd){ bd = d; best = n; } }
  return best; }

function kindName(n){ if (n.graph_label && n.type==='other') return n.graph_label;
  return n.type==='org'?'Public body':n.type==='signer'?'Official':
  ({company:'Company',person:'Individual',group:'Payroll / group',unknown:'Unclassified'})[n.kind]||n.kind; }
function showTip(n, mx, my){
  if (!n){ tip.style.display='none'; return; }
  tip.innerHTML = `<b>${esc(n.label)}</b><span class="muted">${kindName(n)}${n.afm?' · ΑΦΜ '+n.afm:''}</span><br>`
   + (n.type==='signer' ? `Signed awards: ${fmt(n.award)} (${n.n})` : `Awards: ${fmt(n.award)}<br>Payments: ${fmt(n.payment)}`)
   + (n.flags.length ? `<br>⚑ ${n.flags.length} red flag${n.flags.length>1?'s':''}` : '');
  tip.style.display='block'; const r = canvas.getBoundingClientRect();
  tip.style.left = Math.min(mx + 14, r.width - tip.offsetWidth - 6) + 'px'; tip.style.top = Math.min(my + 14, r.height - tip.offsetHeight - 6) + 'px';
}

function renderTable(){
  const side = document.getElementById('side');
  if (st.sel){ renderDetails(side, N.get(st.sel)); return; }
  const ents = visible.filter(n=>n.type==='entity').sort((a,b)=>value(b)-value(a)).slice(0, 40);
  const flagged = visible.filter(n=>n.flags.length && n.worst<=1).sort((a,b)=>a.worst-b.worst || value(b)-value(a)).slice(0, 25);
  const label = st.rel==='award'?'awarded':st.rel==='payment'?'paid':'awarded + paid';
  side.innerHTML = `<h2>Top suppliers (${label})</h2><table><tr><th>Name</th><th class="num">Total</th><th class="num w2">Bodies</th></tr>`
   + ents.map(n => `<tr class="row" data-id="${esc(n.id)}"><td>${n.worst<=1?'⚑ ':''}${esc(trunc(n.label,34))}<div class="muted">${kindName(n)}</div></td><td class="num">${fmt(value(n))}</td><td class="num">${adj.get(n.id).filter(e=>e.rel!=='signed'&&relOk(e)).length}</td></tr>`).join('')
   + `</table><h2>Flagged (medium/high)</h2><table>` + (flagged.length ? flagged.map(n => `<tr class="row" data-id="${esc(n.id)}"><td>⚑ ${esc(trunc(n.label,30))}<div class="muted">${[...new Set(n.flags.filter(f=>sevRank[f.severity]<=1).map(f=>f.flag.replaceAll('_',' ')))].join(', ')}</div></td></tr>`).join('') : '<tr><td class="muted">None in view</td></tr>')
   + `</table><p class="caveat">Red flags are leads for review, not evidence of wrongdoing. Amounts as published on Diavgeia; awards and payments are separate and never added unless "Awards + payments" is selected.</p>`;
  side.querySelectorAll('tr.row').forEach(tr => tr.onclick = () => select(tr.dataset.id, true));
}
function renderDetails(side, n){
  const links = adj.get(n.id).filter(relOk).map(e => ({o: N.get(e.s===n.id?e.t:e.s), e})).filter(x=>x.o)
    .sort((a,b)=>b.e.amount-a.e.amount);
  side.innerHTML = `<button id="back">← All</button><h2>${esc(n.label)}</h2><div class="muted">${kindName(n)}${n.afm?' · ΑΦΜ '+n.afm:''} · ${esc(n.id)}</div>
   <table style="margin-top:8px">${n.type==='signer'?`<tr><td>Signed awards</td><td class="num">${fmt(n.award)}</td></tr>`:
     `<tr><td>Awards</td><td class="num">${fmt(n.award)}</td></tr><tr><td>Payments</td><td class="num">${fmt(n.payment)}</td></tr>`}
   <tr><td>Decisions</td><td class="num">${n.n}</td></tr></table>`
   + (n.flags.length ? `<h2>⚑ Red flags</h2>` + n.flags.sort((a,b)=>sevRank[a.severity]-sevRank[b.severity]).map(f =>
       `<div class="flag ${f.severity}"><b>${f.severity.toUpperCase()}</b> · ${esc(f.flag.replaceAll('_',' '))}<br>${esc(f.detail)}`
       + (f.adas && f.adas.length ? `<br><span class="muted">ΑΔΑ: ${(Array.isArray(f.adas)?f.adas:String(f.adas).split(',')).slice(0,6).map(a=>`<a href="https://diavgeia.gov.gr/decision/view/${encodeURIComponent(a)}" target="_blank" rel="noopener">${esc(a)}</a>`).join(' ')}</span>` : '')
       + `</div>`).join('') : '')
   + `<h2>Connections (${links.length})</h2><table><tr><th>Name</th><th class="w2">Link</th><th class="num">€</th></tr>`
   + links.slice(0,60).map(x => `<tr class="row" data-id="${esc(x.o.id)}"><td>${x.o.worst<=1?'⚑ ':''}${esc(trunc(x.o.label,30))}</td><td class="muted">${x.e.rel.replace('_',' ')}</td><td class="num">${x.e.amount?fmt(x.e.amount):''}</td></tr>`).join('') + '</table>';
  side.querySelector('#back').onclick = () => select(null);
  side.querySelectorAll('tr.row').forEach(tr => tr.onclick = () => select(tr.dataset.id, true));
}
function select(id, center){
  st.sel = id; if (id && center){ const n = N.get(id); if (!visible.includes(n)) { visible.push(n); }
    st.k = Math.max(st.k, Math.min(W,H) * 1.2); st.tx = W/2 - n.x*st.k; st.ty = H/2 - n.y*st.k; }
  renderTable(); draw(); }

function resize(){ const r = canvas.getBoundingClientRect(); DPR = window.devicePixelRatio || 1; W = r.width; H = r.height;
  canvas.width = W*DPR; canvas.height = H*DPR; draw(); }
let drag = null, moved = false;
canvas.addEventListener('mousedown', e => { drag = {x:e.offsetX, y:e.offsetY, tx:st.tx, ty:st.ty}; moved = false; canvas.style.cursor='grabbing'; });
window.addEventListener('mouseup', e => { canvas.style.cursor='grab';
  if (drag && !moved && e.target === canvas){ const n = hit(e.offsetX, e.offsetY); select(n ? n.id : null); } drag = null; });
canvas.addEventListener('mousemove', e => {
  if (drag){ const dx = e.offsetX-drag.x, dy = e.offsetY-drag.y; if (Math.abs(dx)+Math.abs(dy) > 3) moved = true;
    st.tx = drag.tx + dx; st.ty = drag.ty + dy; draw(); return; }
  const n = hit(e.offsetX, e.offsetY); const id = n ? n.id : null;
  if (id !== st.hover){ st.hover = id; draw(); } showTip(n, e.offsetX, e.offsetY); });
canvas.addEventListener('mouseleave', () => { st.hover = null; showTip(null); draw(); });
canvas.addEventListener('wheel', e => { e.preventDefault(); const f = Math.exp(-e.deltaY * 0.0015);
  st.tx = e.offsetX - (e.offsetX - st.tx) * f; st.ty = e.offsetY - (e.offsetY - st.ty) * f; st.k *= f; draw(); }, {passive:false});
const $ = id => document.getElementById(id);
$('rel').onchange = e => { st.rel = e.target.value; filter(); draw(); };
$('signers').onchange = e => { st.signers = e.target.checked; filter(); draw(); };
$('flagged').onchange = e => { st.flagged = e.target.checked; filter(); fit(); draw(); };
$('min').oninput = e => { st.min = +e.target.value; $('minv').textContent = st.min ? fmt(Math.pow(10, st.min+2)) : '0'; filter(); draw(); };
$('q').oninput = e => { st.q = norm(e.target.value.trim()); draw();
  const hits = st.q ? visible.filter(n => match(n, st.q)) : []; if (hits.length === 1) select(hits[0].id, true); };
$('reset').onclick = () => { st.sel = null; fit(); renderTable(); draw(); };
window.addEventListener('resize', resize);
matchMedia('(prefers-color-scheme: dark)').addEventListener('change', draw);
if (DATA.mode === 'query'){ st.signers = true; st.rel = 'both'; $('signers').checked = true; $('rel').value = 'both'; }
filter(); resize(); fit(); draw();
</script></body></html>
"""
