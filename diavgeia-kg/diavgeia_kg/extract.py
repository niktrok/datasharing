"""Turn a raw Diavgeia decision into normalised records.

Diavgeia's ``extraFieldValues`` differ per decision type and have changed
over the years (e.g. ``person`` vs ``sponsor[].sponsorAFMName``), so the
extractor walks the structure generically: any object carrying an ``afm``
is a counterparty, and the nearest amount-like sibling is its amount.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterator

from .normalize import clean_afm, is_valid_afm

# Decision type -> role of the counterparty in our graph.
TYPE_ROLES = {
    "Δ.1": "award",        # Ανάθεση έργων / προμηθειών / υπηρεσιών / μελετών
    "Δ.2.2": "award",      # Κατακύρωση
    "Δ.2.1": "tender",     # Περίληψη διακήρυξης
    "Β.1.3": "commitment", # Ανάληψη υποχρέωσης
    "Β.2.1": "approval",   # Έγκριση δαπάνης
    "Β.2.2": "payment",    # Οριστικοποίηση πληρωμής
}

# Latin look-alikes users type on the command line
_LATIN_TO_GREEK = str.maketrans({"B": "Β", "D": "Δ", "A": "Α", "E": "Ε", "G": "Γ"})


def normalize_type_id(t: str) -> str:
    return t.strip().upper().translate(_LATIN_TO_GREEK)


AMOUNT_KEYS = (
    "expenseAmount", "awardAmount", "amountWithVAT", "amount", "estimatedAmount",
    "amountWithKae", "paymentAmount", "contractAmount",
)
DECISION_AMOUNT_KEYS = ("awardAmount", "amountWithVAT", "expenseAmount", "estimatedAmount", "contractAmount")
ADA_RE = re.compile(r"\b[0-9Α-ΩA-Z]{6,12}-[0-9Α-ΩA-Z]{3}\b")
CPV_RE = re.compile(r"\b(\d{8})(?:-\d)?\b")

DIRECT_MARKERS = ("ΑΠΕΥΘΕΙΑΣ", "ΧΩΡΙΣ ΔΙΑΓΩΝΙΣΜ", "ΔΙΑΠΡΑΓΜΑΤΕΥΣΗ ΧΩΡΙΣ", "DIRECT")


@dataclass
class Party:
    role: str
    afm_raw: str | None
    afm: str | None
    afm_valid: bool
    name_raw: str | None
    country: str | None = None
    amount: float | None = None
    currency: str | None = None
    amount_is_allocated: bool = False


@dataclass
class ExtractedDecision:
    ada: str
    org_uid: str | None
    type_id: str | None
    role: str
    issue_date: str | None
    subject: str | None
    amount: float | None
    currency: str | None
    procedure: str | None
    is_direct: bool | None
    url: str | None
    signer_uids: list[str] = field(default_factory=list)
    unit_uids: list[str] = field(default_factory=list)
    cpvs: list[str] = field(default_factory=list)
    related_adas: list[str] = field(default_factory=list)
    parties: list[Party] = field(default_factory=list)


# ---------------------------------------------------------------- helpers
def parse_amount(value: Any) -> tuple[float | None, str | None]:
    """Accept {"amount": 12.3, "currency": "EUR"}, numbers, or strings like
    "12.345,67"."""
    if value is None:
        return None, None
    if isinstance(value, dict):
        if "amount" in value:
            amt, _ = parse_amount(value.get("amount"))
            return amt, value.get("currency") or "EUR"
        for k in ("amountWithVAT", "expenseAmount"):
            if k in value:
                return parse_amount(value[k])
        return None, None
    if isinstance(value, list):
        total, cur, seen = 0.0, None, False
        for item in value:
            amt, c = parse_amount(item)
            if amt is not None:
                total += amt
                cur = cur or c
                seen = True
        return (total, cur) if seen else (None, None)
    if isinstance(value, bool):
        return None, None
    if isinstance(value, (int, float)):
        return float(value), "EUR"
    text = str(value).strip().replace("€", "").replace(" ", "")
    if not text:
        return None, None
    if "," in text and "." in text:
        # whichever separator comes last is the decimal separator
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        return float(text), "EUR"
    except ValueError:
        return None, None


def _party_from(obj: dict) -> dict | None:
    """If obj describes a counterparty, return its identity sub-dict."""
    if "afm" in obj and not isinstance(obj["afm"], (dict, list)):
        return obj
    for key in ("sponsorAFMName", "afmName", "person", "contractor", "beneficiary"):
        sub = obj.get(key)
        if isinstance(sub, dict) and "afm" in sub:
            return sub
    return None


def _amount_from(obj: dict) -> tuple[float | None, str | None]:
    for key in AMOUNT_KEYS:
        if key in obj:
            amt, cur = parse_amount(obj[key])
            if amt is not None:
                return amt, cur
    return None, None


# Keys that hold the issuing/paying body itself, not a counterparty
# (e.g. Β.2.2 payments carry {"org": {"afm": <body's own ΑΦΜ>, ...}}).
PAYER_KEYS = {"org", "organization", "payer"}


def _walk(node: Any, path: tuple[str, ...] = (), skip: set[str] | None = None
          ) -> Iterator[tuple[tuple[str, ...], Any]]:
    yield path, node
    if isinstance(node, dict):
        for k, v in node.items():
            if skip and k in skip:
                continue
            yield from _walk(v, path + (str(k),), skip)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v, path, skip)


def _strings(node: Any) -> Iterator[str]:
    for _, v in _walk(node):
        if isinstance(v, (str, int)) and not isinstance(v, bool):
            yield str(v)


# ------------------------------------------------------------------- main
def extract_parties(extra: dict, role: str) -> list[Party]:
    parties: list[Party] = []
    seen: set[int] = set()
    for _, node in _walk(extra, skip=PAYER_KEYS):
        if not isinstance(node, dict) or id(node) in seen:
            continue
        ident = _party_from(node)
        if ident is None:
            continue
        seen.add(id(ident))
        afm = clean_afm(ident.get("afm"))
        amt, cur = _amount_from(node)
        country = ident.get("afmCountry") or ident.get("country")
        parties.append(
            Party(
                role=role,
                afm_raw=None if ident.get("afm") is None else str(ident.get("afm")),
                afm=afm,
                afm_valid=is_valid_afm(afm) and (country in (None, "", "EL", "GR")),
                name_raw=(ident.get("name") or ident.get("afmName") or "").strip() or None,
                country=country,
                amount=amt,
                currency=cur,
            )
        )
    # de-duplicate identical (afm, name) pairs listed twice in one decision
    uniq: dict[tuple, Party] = {}
    for p in parties:
        key = (p.afm, (p.name_raw or "").upper())
        if key in uniq:
            if p.amount is not None:
                uniq[key].amount = (uniq[key].amount or 0) + p.amount
        else:
            uniq[key] = p
    return list(uniq.values())


def decision_amount(extra: dict) -> tuple[float | None, str | None]:
    for key in DECISION_AMOUNT_KEYS:
        if key in extra:
            amt, cur = parse_amount(extra[key])
            if amt is not None:
                return amt, cur
    return None, None


def find_procedure(extra: dict) -> str | None:
    for path, v in _walk(extra):
        if path and isinstance(v, str) and any(
            k in path[-1].lower() for k in ("contest", "procedure", "awardtype", "contracttype")
        ):
            return v
    return None


def is_direct_award(procedure: str | None, subject: str | None) -> bool | None:
    from .normalize import basic_normalize

    text = basic_normalize(f"{procedure or ''} {subject or ''}")
    if any(m in text for m in DIRECT_MARKERS):
        return True
    if procedure:
        return False
    return None


def extract(decision: dict) -> ExtractedDecision:
    from .store import ms_to_date

    extra = decision.get("extraFieldValues") or {}
    type_id = decision.get("decisionTypeId")
    role = TYPE_ROLES.get(type_id or "", "other")
    amount, currency = decision_amount(extra)
    procedure = find_procedure(extra)

    cpvs = sorted(
        {m.group(1) for path, v in _walk(extra) if path and "cpv" in path[-1].lower()
         for m in CPV_RE.finditer(" ".join(_strings(v)))}
    )
    own = decision.get("ada")
    related = sorted(
        {m.group(0) for path, v in _walk(extra)
         if path and ("ada" in path[-1].lower() or "related" in path[-1].lower())
         for m in ADA_RE.finditer(" ".join(_strings(v)))} - {own}
    )

    parties = extract_parties(extra, role)
    # allocate the decision amount when parties carry no amount of their own
    if amount is not None and parties and all(p.amount is None for p in parties):
        share = amount / len(parties)
        for p in parties:
            p.amount, p.currency = share, currency
            p.amount_is_allocated = len(parties) > 1
    if amount is None and parties and any(p.amount is not None for p in parties):
        amount = sum(p.amount or 0 for p in parties)
        currency = next((p.currency for p in parties if p.currency), "EUR")

    return ExtractedDecision(
        ada=own,
        org_uid=None if decision.get("organizationId") is None else str(decision.get("organizationId")),
        type_id=type_id,
        role=role,
        issue_date=ms_to_date(decision.get("issueDate")),
        subject=decision.get("subject"),
        amount=amount,
        currency=currency,
        procedure=procedure,
        # Δ.2.2 (κατακύρωση) concludes a tender, so it is competitive by definition
        is_direct=(False if type_id == "Δ.2.2" else is_direct_award(procedure, decision.get("subject")))
        if role == "award" else None,
        url=decision.get("url") or decision.get("documentUrl"),
        signer_uids=[str(s) for s in decision.get("signerIds") or []],
        unit_uids=[str(u) for u in decision.get("unitIds") or []],
        cpvs=cpvs,
        related_adas=related,
        parties=parties,
    )
