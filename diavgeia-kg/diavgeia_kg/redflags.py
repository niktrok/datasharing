"""Procurement red-flag indicators.

A red flag is a *lead for review*, not evidence of wrongdoing.  Each
indicator is based on widely used integrity indicators for public
procurement (e.g. single sourcing, contract splitting below thresholds,
supplier concentration, conflicts of interest) and is computed only from
what Diavgeia publishes, which has gaps.  Always read the source decision
(``url``) before drawing conclusions.
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date


@dataclass
class Config:
    # Ν. 4412/2016 art. 118 as amended: direct award up to €30,000 excl. VAT.
    direct_award_threshold: float = 30_000.0
    amounts_include_vat: bool = True
    vat_rate: float = 0.24
    split_window_days: int = 90
    bunching_band: float = 0.10           # within 10% below the threshold
    concentration_share: float = 0.5      # one supplier >= 50% of a body's awards
    concentration_min_total: float = 100_000.0
    direct_share: float = 0.7
    direct_min_awards: int = 10
    signer_affinity_share: float = 0.6
    signer_min_awards: int = 5
    payment_overrun_ratio: float = 1.2
    history_years: int = 2
    large_first_award: float = 200_000.0
    year_end_share: float = 0.3
    year_end_min_awards: int = 20

    @property
    def threshold(self) -> float:
        t = self.direct_award_threshold
        return t * (1 + self.vat_rate) if self.amounts_include_vat else t


@dataclass
class Flag:
    flag: str
    severity: str            # low / medium / high
    detail: str
    org_uid: str | None = None
    entity_id: str | None = None
    signer_uid: str | None = None
    amount: float | None = None
    adas: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        d = asdict(self)
        d["adas"] = ",".join(self.adas)
        return d


def _d(s: str | None) -> date | None:
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


def _awards(conn):
    return conn.execute(
        """SELECT d.ada, d.org_uid, d.issue_date, d.is_direct, d.subject, p.entity_id,
                  COALESCE(p.amount, 0) AS amount
           FROM parties p JOIN decisions d ON d.ada=p.ada
           WHERE p.role='award' AND d.org_uid IS NOT NULL"""
    ).fetchall()


def _similar_subjects(subjects: list[str | None], cutoff: float = 85.0) -> str | None:
    """Return one subject if two awards in the list describe the same work."""
    from rapidfuzz import fuzz

    from .normalize import basic_normalize

    def core(x: str) -> str:
        toks = [t for t in basic_normalize(x).split() if t not in _BOILERPLATE and len(t) > 2]
        return " ".join(toks)

    norm = [core(x) for x in subjects if x]
    for i, a in enumerate(norm):
        for b in norm[i + 1 :]:
            if len(a) > 10 and fuzz.token_sort_ratio(a, b) >= cutoff:
                return a[:80]
    return None


# words that every award subject shares and that say nothing about the work
_BOILERPLATE = set(
    "ΑΠΕΥΘΕΙΑΣ ΑΝΑΘΕΣΗ ΑΝΑΘΕΣΗΣ ΤΗΣ ΤΟΥ ΤΩΝ ΤΗΝ ΤΟΝ ΜΕ ΤΙΤΛΟ ΥΠΗΡΕΣΙΑΣ ΥΠΗΡΕΣΙΩΝ ΠΡΟΜΗΘΕΙΑΣ "
    "ΠΡΟΜΗΘΕΙΑ ΕΡΓΑΣΙΕΣ ΕΡΓΑΣΙΩΝ ΔΑΠΑΝΕΣ ΔΑΠΑΝΗ ΔΙΟΡΓΑΝΩΣΗΣ ΓΙΑ ΚΑΙ ΣΤΟ ΣΤΗΝ ΣΤΑ ΑΠΟ ΔΗΜΟΥ ΔΗΜΟΣ "
    "ΑΠΟΦΑΣΗ ΕΓΚΡΙΣΗ ΑΝΑΛΗΨΗ ΔΕ".split()
)


# ------------------------------------------------------------- indicators
def split_purchases(conn, cfg: Config) -> list[Flag]:
    """Several sub-threshold awards from one body to one supplier within a
    short window whose sum exceeds the direct-award threshold."""
    groups = defaultdict(list)
    for r in _awards(conn):
        if 0 < r["amount"] <= cfg.threshold + 0.01 and r["is_direct"] != 0 and _d(r["issue_date"]):
            groups[(r["org_uid"], r["entity_id"])].append(r)
    flags = []
    for (org, ent), rows in groups.items():
        rows.sort(key=lambda r: r["issue_date"])
        i, n = 0, len(rows)
        while i < n:
            start = _d(rows[i]["issue_date"])
            j = i
            while j + 1 < n and (_d(rows[j + 1]["issue_date"]) - start).days <= cfg.split_window_days:
                j += 1
            window = rows[i : j + 1]
            total = sum(r["amount"] for r in window)
            if len(window) >= 2 and total > cfg.threshold:
                same_subject = _similar_subjects([r["subject"] for r in window])
                flags.append(Flag(
                    "split_purchase",
                    "high" if total > 2 * cfg.threshold or same_subject else "medium",
                    f"{len(window)} sub-threshold awards in {cfg.split_window_days} days "
                    f"({window[0]['issue_date']}..{window[-1]['issue_date']}) totalling {total:,.0f} "
                    f"> threshold {cfg.threshold:,.0f}"
                    + (f"; near-identical subjects: {same_subject!r}" if same_subject else ""),
                    org_uid=org, entity_id=ent, amount=round(total, 2),
                    adas=[r["ada"] for r in window]))
                i = j + 1
            else:
                i += 1
    return flags


def threshold_bunching(conn, cfg: Config) -> list[Flag]:
    """Bodies with an unusual share of awards just below the threshold."""
    lo = cfg.threshold * (1 - cfg.bunching_band)
    per_org = defaultdict(lambda: [0, 0, []])
    for r in _awards(conn):
        if r["amount"] <= 0:
            continue
        s = per_org[r["org_uid"]]
        s[0] += 1
        if lo <= r["amount"] <= cfg.threshold + 0.01:
            s[1] += 1
            s[2].append(r["ada"])
    # under a smooth distribution, a 10% band just under the threshold would
    # hold only a few percent of awards
    flags = []
    for org, (n, near, adas) in per_org.items():
        if n >= 10 and near >= 3 and near / n >= 0.15:
            flags.append(Flag("threshold_bunching", "medium",
                              f"{near}/{n} awards ({100*near/n:.0f}%) are within {cfg.bunching_band:.0%} "
                              f"below the {cfg.threshold:,.0f} threshold", org_uid=org, adas=adas[:50]))
    return flags


def supplier_concentration(conn, cfg: Config) -> list[Flag]:
    totals = defaultdict(lambda: defaultdict(float))
    adas = defaultdict(list)
    for r in _awards(conn):
        totals[r["org_uid"]][r["entity_id"]] += r["amount"]
        adas[(r["org_uid"], r["entity_id"])].append(r["ada"])
    flags = []
    for org, by_ent in totals.items():
        total = sum(by_ent.values())
        if total < cfg.concentration_min_total:
            continue
        ent, amt = max(by_ent.items(), key=lambda kv: kv[1])
        share = amt / total
        if share >= cfg.concentration_share:
            flags.append(Flag("supplier_concentration", "high" if share >= 0.8 else "medium",
                              f"one supplier receives {share:.0%} of {total:,.0f} awarded by this body "
                              f"({len(by_ent)} suppliers in total)",
                              org_uid=org, entity_id=ent, amount=round(amt, 2), adas=adas[(org, ent)][:50]))
    return flags


def high_direct_award_share(conn, cfg: Config) -> list[Flag]:
    rows = conn.execute(
        """SELECT org_uid, COUNT(*) AS n, SUM(is_direct=1) AS nd,
                  SUM(COALESCE(amount,0)) AS amt,
                  SUM(CASE WHEN is_direct=1 THEN COALESCE(amount,0) ELSE 0 END) AS amt_d
           FROM decisions WHERE role='award' AND is_direct IS NOT NULL GROUP BY org_uid"""
    ).fetchall()
    flags = []
    for r in rows:
        if r["n"] >= cfg.direct_min_awards and r["amt"] and r["amt_d"] / r["amt"] >= cfg.direct_share:
            flags.append(Flag("high_direct_award_share", "medium",
                              f"{r['amt_d']/r['amt']:.0%} of award value ({r['nd']}/{r['n']} awards) "
                              f"was awarded without competition", org_uid=r["org_uid"],
                              amount=round(r["amt_d"], 2)))
    return flags


def signer_affinity(conn, cfg: Config) -> list[Flag]:
    """A signing official whose awards go disproportionately to one supplier."""
    rows = conn.execute(
        """SELECT ds.signer_uid, p.entity_id, d.org_uid, COALESCE(p.amount,0) AS amount, d.ada
           FROM parties p JOIN decisions d ON d.ada=p.ada JOIN decision_signers ds ON ds.ada=d.ada
           WHERE p.role='award'"""
    ).fetchall()
    per = defaultdict(lambda: defaultdict(list))
    for r in rows:
        per[r["signer_uid"]][r["entity_id"]].append(r)
    flags = []
    for signer, by_ent in per.items():
        n = sum(len(v) for v in by_ent.values())
        total = sum(x["amount"] for v in by_ent.values() for x in v)
        if n < cfg.signer_min_awards or total <= 0:
            continue
        ent, recs = max(by_ent.items(), key=lambda kv: sum(x["amount"] for x in kv[1]))
        amt = sum(x["amount"] for x in recs)
        if amt / total >= cfg.signer_affinity_share and len(by_ent) > 1 or (len(by_ent) == 1 and n >= 2 * cfg.signer_min_awards):
            flags.append(Flag("signer_supplier_affinity", "medium",
                              f"{amt/total:.0%} of the award value signed by this official "
                              f"({len(recs)}/{n} awards) went to one supplier",
                              org_uid=recs[0]["org_uid"], entity_id=ent, signer_uid=signer,
                              amount=round(amt, 2), adas=[x["ada"] for x in recs][:50]))
    return flags


def contractor_is_signer(conn, cfg: Config) -> list[Flag]:
    """Natural-person contractor whose name matches an official who signs
    decisions. Names are not unique: this needs manual verification."""
    flags = []
    for c in conn.execute("SELECT a, b FROM entity_candidates WHERE reason='contractor_matches_signer'"):
        signer = c["b"].split(":", 1)[1]
        s = conn.execute("SELECT org_uid FROM signers WHERE uid=?", (signer,)).fetchone()
        org = s["org_uid"] if s else None
        # awards are contracts; payments to a namesake official are usually
        # salary, overtime or travel allowances and only worth a low flag
        recs = conn.execute(
            """SELECT p.ada, p.role, COALESCE(p.amount,0) AS amount, d.org_uid,
                      EXISTS(SELECT 1 FROM decision_signers ds WHERE ds.ada=p.ada AND ds.signer_uid=?) AS self_signed
               FROM parties p JOIN decisions d ON d.ada=p.ada WHERE p.entity_id=?""",
            (signer, c["a"])).fetchall()
        awards = [r for r in recs if r["role"] == "award"]
        own = [r for r in awards if r["self_signed"]]
        same_org = [r for r in awards if r["org_uid"] == org]
        if own:
            sev, detail, hit = "high", f"signed {len(own)} award(s) to a contractor with the same name", own
        elif same_org:
            sev, detail, hit = "medium", f"{len(same_org)} award(s) from the official's own body to a contractor with the same name", same_org
        elif awards:
            sev, detail, hit = "low", "contractor with the same name as an official of another body", awards
        else:
            sev, detail, hit = "low", "only payments (likely salary/allowances) to a person with an official's name", recs
        flags.append(Flag("contractor_name_matches_official", sev, detail + " (name match only, verify identity)",
                          org_uid=org, entity_id=c["a"], signer_uid=signer,
                          amount=round(sum(r["amount"] for r in hit), 2) if hit else None,
                          adas=[r["ada"] for r in hit][:50]))
    return flags


def payments_exceed_awards(conn, cfg: Config) -> list[Flag]:
    """Payments to a supplier exceed its awards from the same body.

    Only payments issued on/after the first award seen are counted, since
    earlier payments belong to contracts outside the fetched period.  Even
    so, contracts awarded before the fetched period are invisible, so the
    flag is only 'medium' when at least ``cfg.history_years`` of the body's
    decisions precede the first counted award.
    """
    coverage = {r["org_uid"]: r["start"] for r in conn.execute(
        "SELECT org_uid, MIN(issue_date) AS start FROM decisions GROUP BY org_uid")}
    rows = conn.execute(
        """WITH first_award AS (
               SELECT d.org_uid, p.entity_id, MIN(d.issue_date) AS first
               FROM parties p JOIN decisions d ON d.ada=p.ada WHERE p.role='award'
               GROUP BY d.org_uid, p.entity_id)
           SELECT f.org_uid, f.entity_id, f.first,
                  SUM(CASE WHEN p.role='award' THEN COALESCE(p.amount,0) END) AS awarded,
                  SUM(CASE WHEN p.role='payment' AND d.issue_date >= f.first THEN COALESCE(p.amount,0) END) AS paid,
                  GROUP_CONCAT(CASE WHEN p.role='payment' AND d.issue_date >= f.first THEN d.ada END) AS adas
           FROM first_award f
           JOIN decisions d ON d.org_uid=f.org_uid
           JOIN parties p ON p.ada=d.ada AND p.entity_id=f.entity_id
           GROUP BY f.org_uid, f.entity_id"""
    ).fetchall()
    flags = []
    for r in rows:
        awarded, paid = r["awarded"] or 0, r["paid"] or 0
        if awarded > 0 and paid > awarded * cfg.payment_overrun_ratio:
            start, first = _d(coverage.get(r["org_uid"])), _d(r["first"])
            enough = bool(start and first and (first - start).days >= 365 * cfg.history_years)
            flags.append(Flag("payments_exceed_awards", "medium" if enough else "low",
                              f"paid {paid:,.0f} after {r['first']} vs awarded {awarded:,.0f} ({paid/awarded:.1f}x)"
                              + ("" if enough else "; fetch earlier years to rule out older contracts"),
                              org_uid=r["org_uid"], entity_id=r["entity_id"],
                              amount=round(paid - awarded, 2), adas=(r["adas"] or "").split(",")[:50]))
    return flags


def large_first_award(conn, cfg: Config) -> list[Flag]:
    rows = conn.execute(
        """SELECT p.entity_id, d.ada, d.org_uid, d.issue_date, COALESCE(p.amount,0) AS amount
           FROM parties p JOIN decisions d ON d.ada=p.ada
           WHERE p.role='award' ORDER BY d.issue_date"""
    ).fetchall()
    first = {}
    for r in rows:
        first.setdefault(r["entity_id"], r)
    return [Flag("large_first_award", "low",
                 f"first award seen for this supplier ({r['issue_date']}) is {r['amount']:,.0f}",
                 org_uid=r["org_uid"], entity_id=e, amount=r["amount"], adas=[r["ada"]])
            for e, r in first.items() if r["amount"] >= cfg.large_first_award]


def year_end_rush(conn, cfg: Config) -> list[Flag]:
    rows = conn.execute(
        """SELECT org_uid, substr(issue_date,1,4) AS y, COUNT(*) AS n,
                  SUM(substr(issue_date,6,2)='12') AS dec_n
           FROM decisions WHERE role='award' AND issue_date IS NOT NULL GROUP BY org_uid, y"""
    ).fetchall()
    return [Flag("year_end_rush", "low",
                 f"{r['dec_n']}/{r['n']} awards in {r['y']} were issued in December", org_uid=r["org_uid"])
            for r in rows if r["n"] >= cfg.year_end_min_awards and r["dec_n"] / r["n"] >= cfg.year_end_share]


def data_quality(conn, cfg: Config) -> list[Flag]:
    flags = []
    for r in conn.execute(
        """SELECT d.org_uid, COUNT(*) AS n, SUM(p.afm_valid=0) AS bad,
                  GROUP_CONCAT(CASE WHEN p.afm_valid=0 THEN p.ada END) AS adas
           FROM parties p JOIN decisions d ON d.ada=p.ada WHERE p.role IN ('award','payment')
           GROUP BY d.org_uid"""):
        if r["n"] >= 10 and r["bad"] / r["n"] >= 0.2:
            flags.append(Flag("missing_or_invalid_afm", "low",
                              f"{r['bad']}/{r['n']} counterparties have no valid ΑΦΜ",
                              org_uid=r["org_uid"], adas=(r["adas"] or "").split(",")[:50]))
    for c in conn.execute("SELECT * FROM entity_candidates WHERE reason IN ('afm_name_conflict','same_name_different_afm')"):
        flags.append(Flag(c["reason"], "low",
                          "one ΑΦΜ used with very different names" if c["reason"] == "afm_name_conflict"
                          else f"same name as {c['b']} but a different ΑΦΜ",
                          entity_id=c["a"]))
    return flags


INDICATORS = {
    "split_purchase": split_purchases,
    "threshold_bunching": threshold_bunching,
    "supplier_concentration": supplier_concentration,
    "high_direct_award_share": high_direct_award_share,
    "signer_supplier_affinity": signer_affinity,
    "contractor_name_matches_official": contractor_is_signer,
    "payments_exceed_awards": payments_exceed_awards,
    "large_first_award": large_first_award,
    "year_end_rush": year_end_rush,
    "data_quality": data_quality,
}
SEVERITY = {"high": 0, "medium": 1, "low": 2}


def run(conn: sqlite3.Connection, cfg: Config | None = None, only: list[str] | None = None,
        org_uid: str | None = None, entity_id: str | None = None) -> list[Flag]:
    cfg = cfg or Config()
    flags: list[Flag] = []
    for name, fn in INDICATORS.items():
        if only and name not in only:
            continue
        flags.extend(fn(conn, cfg))
    if org_uid:
        flags = [f for f in flags if f.org_uid == org_uid]
    if entity_id:
        flags = [f for f in flags if f.entity_id == entity_id]
    flags.sort(key=lambda f: (SEVERITY[f.severity], -(f.amount or 0)))
    return flags


def risk_scores(flags: list[Flag]) -> list[dict]:
    """Roll flags up into a simple per-entity / per-body score."""
    weight = {"high": 5, "medium": 2, "low": 1}
    scores = defaultdict(lambda: {"score": 0, "flags": defaultdict(int)})
    for f in flags:
        for key in filter(None, (f.entity_id, f"org:{f.org_uid}" if f.org_uid else None)):
            scores[key]["score"] += weight[f.severity]
            scores[key]["flags"][f.flag] += 1
    out = [{"node": k, "score": v["score"], "flags": dict(v["flags"])} for k, v in scores.items()]
    out.sort(key=lambda r: r["score"], reverse=True)
    return out
