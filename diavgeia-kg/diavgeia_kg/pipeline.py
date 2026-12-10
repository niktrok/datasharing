"""Fetch from the API into the raw tables, then build the derived tables."""
from __future__ import annotations

import datetime as dt
import json
import logging
import sqlite3
from pathlib import Path
from typing import Iterable

from . import store
from .client import DiavgeiaClient
from .extract import extract, normalize_type_id
from .resolve import resolve

log = logging.getLogger(__name__)

DEFAULT_TYPES = ["Δ.1", "Δ.2.1", "Δ.2.2", "Β.1.3", "Β.2.1", "Β.2.2"]


# ------------------------------------------------------------------ fetch
def fetch_organizations(
    conn: sqlite3.Connection,
    client: DiavgeiaClient,
    org_uids: Iterable[str] | None = None,
    with_signers: bool = True,
    with_units: bool = True,
) -> int:
    if org_uids:
        orgs = [o for o in (client.organization(u) for u in org_uids) if o]
    else:
        orgs = client.organizations()
    for o in orgs:
        store.upsert_organization(conn, o)
        uid = str(o.get("uid"))
        if with_units:
            for u in client.units(uid):
                store.upsert_unit(conn, uid, u)
        if with_signers:
            for s in client.signers(uid):
                store.upsert_signer(conn, uid, s)
        conn.commit()
    types = client.decision_types()
    for t in types:
        conn.execute(
            "INSERT OR REPLACE INTO decision_types VALUES (?,?,?)",
            (t.get("uid"), t.get("label"), t.get("parent")),
        )
    conn.commit()
    return len(orgs)


def fetch_decisions(
    conn: sqlite3.Connection,
    client: DiavgeiaClient,
    org_uids: list[str],
    start: dt.date,
    end: dt.date,
    types: list[str] | None = None,
    window_days: int = 31,
    resume: bool = True,
) -> int:
    types = [normalize_type_id(t) for t in (types or DEFAULT_TYPES)]
    total = 0
    for org in org_uids:
        for t in types:
            cur = start
            while cur <= end:
                w_end = min(end, cur + dt.timedelta(days=window_days - 1))
                done = conn.execute(
                    "SELECT n FROM fetch_log WHERE org_uid=? AND type_id=? AND from_date=? AND to_date=?",
                    (org, t, cur.isoformat(), w_end.isoformat()),
                ).fetchone()
                # windows that are still "open" (end in the future/today) are always refetched
                if resume and done and w_end < dt.date.today():
                    cur = w_end + dt.timedelta(days=1)
                    continue
                n = 0
                for d in client.search(org=org, type=t, from_issue_date=cur, to_issue_date=w_end):
                    store.upsert_decision(conn, d)
                    n += 1
                conn.execute(
                    "INSERT OR REPLACE INTO fetch_log (org_uid, type_id, from_date, to_date, n) VALUES (?,?,?,?,?)",
                    (org, t, cur.isoformat(), w_end.isoformat(), n),
                )
                conn.commit()
                log.info("org=%s type=%s %s..%s: %d decisions", org, t, cur, w_end, n)
                total += n
                cur = w_end + dt.timedelta(days=1)
    return total


def load_json_dump(conn: sqlite3.Connection, path: Path) -> int:
    """Load a JSON file shaped like the API ({"decisions": [...],
    "organizations": [...], "signers": {...}, "units": {...}})."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    for o in data.get("organizations", []):
        store.upsert_organization(conn, o)
    for org_uid, units in (data.get("units") or {}).items():
        for u in units:
            store.upsert_unit(conn, org_uid, u)
    for org_uid, signers in (data.get("signers") or {}).items():
        for s in signers:
            store.upsert_signer(conn, org_uid, s)
    for d in data.get("decisions", []):
        store.upsert_decision(conn, d)
    conn.commit()
    return len(data.get("decisions", []))


# ------------------------------------------------------------------ build
def build(conn: sqlite3.Connection, fuzzy_threshold: float = 92.0) -> dict:
    store.clear_derived(conn)
    n = 0
    for row in conn.execute(
        "SELECT json FROM raw_decisions WHERE status IS NULL OR status IN ('PUBLISHED','PENDING_REVOCATION')"
    ).fetchall():
        d = json.loads(row["json"])
        e = extract(d)
        conn.execute(
            "INSERT OR REPLACE INTO decisions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (e.ada, e.org_uid, e.type_id, e.role, e.issue_date, e.subject, e.amount, e.currency,
             e.procedure, None if e.is_direct is None else int(e.is_direct), e.url,
             1 + (1 if d.get("correctedVersionId") else 0)),
        )
        conn.executemany("INSERT OR IGNORE INTO decision_signers VALUES (?,?)", [(e.ada, s) for s in e.signer_uids])
        conn.executemany("INSERT OR IGNORE INTO decision_units VALUES (?,?)", [(e.ada, u) for u in e.unit_uids])
        conn.executemany("INSERT OR IGNORE INTO decision_cpv VALUES (?,?)", [(e.ada, c) for c in e.cpvs])
        conn.executemany("INSERT OR IGNORE INTO decision_links VALUES (?,?)", [(e.ada, r) for r in e.related_adas])
        conn.executemany(
            """INSERT INTO parties (ada, role, afm_raw, afm, afm_valid, country, name_raw,
                                    amount, amount_is_allocated, currency)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            [(e.ada, p.role, p.afm_raw, p.afm, int(p.afm_valid), p.country, p.name_raw,
              p.amount, int(p.amount_is_allocated), p.currency) for p in e.parties],
        )
        n += 1
    stats = resolve(conn, fuzzy_threshold=fuzzy_threshold)
    conn.commit()
    return {"decisions": n, **stats}
