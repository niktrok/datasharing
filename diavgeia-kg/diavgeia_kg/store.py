"""SQLite storage: raw API payloads plus the normalised, resolved tables
that the graph is built from."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SCHEMA = """
-- raw layer: exactly what the API returned --------------------------------
CREATE TABLE IF NOT EXISTS raw_decisions (
    ada            TEXT PRIMARY KEY,
    version_id     TEXT,
    org_uid        TEXT,
    type_id        TEXT,
    issue_date     TEXT,
    submitted_ms   INTEGER,
    status         TEXT,
    json           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_raw_org ON raw_decisions(org_uid);

CREATE TABLE IF NOT EXISTS organizations (
    uid TEXT PRIMARY KEY, label TEXT, latin_name TEXT, abbreviation TEXT,
    category TEXT, vat_number TEXT, supervisor_uid TEXT, status TEXT, json TEXT
);
CREATE TABLE IF NOT EXISTS units (
    uid TEXT PRIMARY KEY, org_uid TEXT, label TEXT, category TEXT,
    parent_uid TEXT, active INTEGER, json TEXT
);
CREATE TABLE IF NOT EXISTS signers (
    uid TEXT PRIMARY KEY, org_uid TEXT, first_name TEXT, last_name TEXT,
    active INTEGER, person_key TEXT, json TEXT
);
CREATE TABLE IF NOT EXISTS decision_types (uid TEXT PRIMARY KEY, label TEXT, parent TEXT);

CREATE TABLE IF NOT EXISTS fetch_log (
    org_uid TEXT, type_id TEXT, from_date TEXT, to_date TEXT,
    n INTEGER, fetched_at TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (org_uid, type_id, from_date, to_date)
);

-- derived layer: rebuilt by `build` ---------------------------------------
CREATE TABLE IF NOT EXISTS decisions (
    ada TEXT PRIMARY KEY, org_uid TEXT, type_id TEXT, role TEXT,
    issue_date TEXT, subject TEXT, amount REAL, currency TEXT,
    procedure TEXT, is_direct INTEGER, url TEXT, n_versions INTEGER
);
CREATE INDEX IF NOT EXISTS ix_dec_org ON decisions(org_uid);

CREATE TABLE IF NOT EXISTS decision_signers (ada TEXT, signer_uid TEXT, PRIMARY KEY (ada, signer_uid));
CREATE TABLE IF NOT EXISTS decision_units   (ada TEXT, unit_uid TEXT,   PRIMARY KEY (ada, unit_uid));
CREATE TABLE IF NOT EXISTS decision_cpv     (ada TEXT, cpv TEXT,        PRIMARY KEY (ada, cpv));
CREATE TABLE IF NOT EXISTS decision_links   (ada TEXT, related_ada TEXT, PRIMARY KEY (ada, related_ada));

CREATE TABLE IF NOT EXISTS parties (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ada TEXT, role TEXT,
    afm_raw TEXT, afm TEXT, afm_valid INTEGER, country TEXT,
    name_raw TEXT,
    amount REAL, amount_is_allocated INTEGER, currency TEXT,
    entity_id TEXT, match_method TEXT, match_score REAL
);
CREATE INDEX IF NOT EXISTS ix_parties_entity ON parties(entity_id);
CREATE INDEX IF NOT EXISTS ix_parties_ada ON parties(ada);

CREATE TABLE IF NOT EXISTS entities (
    entity_id TEXT PRIMARY KEY, canonical_name TEXT, afm TEXT, kind TEXT,
    n_names INTEGER, n_records INTEGER
);
CREATE TABLE IF NOT EXISTS entity_aliases (
    entity_id TEXT, name TEXT, n INTEGER, PRIMARY KEY (entity_id, name)
);
-- candidate links that were *not* merged automatically (human review)
CREATE TABLE IF NOT EXISTS entity_candidates (
    a TEXT, b TEXT, reason TEXT, score REAL, PRIMARY KEY (a, b, reason)
);
"""

DERIVED_TABLES = [
    "decisions", "decision_signers", "decision_units", "decision_cpv", "decision_links",
    "parties", "entities", "entity_aliases", "entity_candidates",
]


def connect(path: str | Path) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def _dumps(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def ms_to_date(ms: object) -> str | None:
    import datetime as dt

    if ms in (None, ""):
        return None
    try:
        return dt.datetime.fromtimestamp(int(ms) / 1000, tz=dt.timezone.utc).date().isoformat()
    except (TypeError, ValueError):
        return str(ms)[:10]


def upsert_decision(conn: sqlite3.Connection, d: dict) -> None:
    """Keep only the newest version of each ΑΔΑ (corrections reuse the ΑΔΑ)."""
    ada = d.get("ada")
    if not ada:
        return
    submitted = d.get("submissionTimestamp") or d.get("publishTimestamp") or 0
    row = conn.execute("SELECT submitted_ms FROM raw_decisions WHERE ada=?", (ada,)).fetchone()
    if row and (row["submitted_ms"] or 0) > int(submitted):
        return
    conn.execute(
        """INSERT OR REPLACE INTO raw_decisions
           (ada, version_id, org_uid, type_id, issue_date, submitted_ms, status, json)
           VALUES (?,?,?,?,?,?,?,?)""",
        (
            ada, d.get("versionId"), d.get("organizationId"), d.get("decisionTypeId"),
            ms_to_date(d.get("issueDate")), int(submitted), d.get("status"), _dumps(d),
        ),
    )


def upsert_organization(conn: sqlite3.Connection, o: dict) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO organizations
           (uid, label, latin_name, abbreviation, category, vat_number, supervisor_uid, status, json)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            str(o.get("uid")), o.get("label"), o.get("latinName"), o.get("abbreviation"),
            o.get("category"), o.get("vatNumber"), o.get("supervisorId"), o.get("status"), _dumps(o),
        ),
    )


def upsert_unit(conn: sqlite3.Connection, org_uid: str, u: dict) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO units (uid, org_uid, label, category, parent_uid, active, json) VALUES (?,?,?,?,?,?,?)",
        (str(u.get("uid")), org_uid, u.get("label"), u.get("category"), u.get("parentId"),
         int(bool(u.get("active", True))), _dumps(u)),
    )


def upsert_signer(conn: sqlite3.Connection, org_uid: str, s: dict) -> None:
    from .normalize import person_key

    conn.execute(
        "INSERT OR REPLACE INTO signers (uid, org_uid, first_name, last_name, active, person_key, json) VALUES (?,?,?,?,?,?,?)",
        (str(s.get("uid")), s.get("organizationId") or org_uid, s.get("firstName"), s.get("lastName"),
         int(bool(s.get("active", True))), person_key(s.get("firstName"), s.get("lastName")), _dumps(s)),
    )


def clear_derived(conn: sqlite3.Connection) -> None:
    for t in DERIVED_TABLES:
        conn.execute(f"DELETE FROM {t}")
