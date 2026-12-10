"""Entity resolution: decide which counterparty records are the same
real-world company or person.

Strategy, from strongest to weakest evidence:

1. A valid Greek ΑΦΜ (checksum verified) is authoritative: every record
   with the same ΑΦΜ is one entity, whatever the spelling of the name.
2. Records without a valid ΑΦΜ are attached to an ΑΦΜ entity when their
   normalised, transliterated, legal-form-free name key matches exactly one
   such entity.
3. Otherwise a fuzzy match (token-sort ratio, blocked on shared tokens) above
   ``fuzzy_threshold`` attaches them, with the score recorded.
4. Anything left becomes a name-only entity, grouped by name key.

Nothing is merged on weaker evidence than that.  Suspicious situations are
written to ``entity_candidates`` for human review instead:

* ``same_name_different_afm``  - two ΑΦΜ share a name key (rebrand, branch,
  data error, or a genuinely different firm)
* ``afm_name_conflict``        - one ΑΦΜ appears with very different names
* ``ambiguous_name``           - a name-only record matches several ΑΦΜ
* ``contractor_matches_signer`` - a natural-person contractor's name
  matches a public official who signs decisions
"""
from __future__ import annotations

import hashlib
import sqlite3
from collections import Counter, defaultdict

from .normalize import basic_normalize, classify_name, name_key, person_key

try:
    from rapidfuzz import fuzz
except ImportError:  # pragma: no cover - fallback without the C extension
    import difflib

    class fuzz:  # type: ignore[no-redef]
        @staticmethod
        def token_sort_ratio(a: str, b: str) -> float:
            a2, b2 = " ".join(sorted(a.split())), " ".join(sorted(b.split()))
            return 100 * difflib.SequenceMatcher(None, a2, b2).ratio()

        @staticmethod
        def token_set_ratio(a: str, b: str) -> float:
            sa, sb = set(a.split()), set(b.split())
            if sa <= sb or sb <= sa:
                return 100.0
            return fuzz.token_sort_ratio(a, b)

        @staticmethod
        def partial_ratio(a: str, b: str) -> float:
            return 100.0 if a in b else fuzz.token_sort_ratio(a, b)


def _acronym(a: str, b: str) -> bool:
    """True if single-token ``a`` is the initials of ``b`` (ΟΤΕ / ΟΡΓΑΝΙΣΜΟΣ
    ΤΗΛΕΠΙΚΟΙΝΩΝΙΩΝ ΤΗΣ ΕΛΛΑΔΟΣ)."""
    from .normalize import basic_normalize, split_legal_form
    a_core = split_legal_form(basic_normalize(a))[0].replace(" ", "")
    b_toks = split_legal_form(basic_normalize(b))[0].split()
    if len(a_core) < 2 or len(b_toks) < 2:
        return False
    initials = "".join(t[0] for t in b_toks)
    content = "".join(t[0] for t in b_toks if len(t) > 3)
    return a_core in (initials, content) or initials.startswith(a_core) and len(a_core) >= 3


def name_similarity(a: str, b: str) -> float:
    """0-100. Tolerant of abbreviations, subsets and acronyms, used to decide
    whether two names under one ΑΦΜ are plausibly the same firm."""
    ka, kb = name_key(a), name_key(b)
    if not ka or not kb:
        return 0.0
    if _acronym(a, b) or _acronym(b, a):
        return 100.0
    short, long_ = sorted((ka, kb), key=len)
    return max(fuzz.token_set_ratio(ka, kb), fuzz.partial_ratio(short, long_) if len(short) >= 4 else 0)


def _name_entity_id(key: str) -> str:
    return "name:" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def _afm_entity_id(afm: str, country: str | None) -> str:
    if country and country not in ("EL", "GR"):
        return f"vat:{country}{afm}"
    return f"afm:{afm}"


def resolve(conn: sqlite3.Connection, fuzzy_threshold: float = 92.0) -> dict[str, int]:
    rows = conn.execute(
        "SELECT id, afm, afm_valid, country, name_raw FROM parties"
    ).fetchall()

    assignment: dict[int, tuple[str, str, float]] = {}  # party id -> (entity, method, score)
    names_by_entity: dict[str, Counter] = defaultdict(Counter)
    afm_of_entity: dict[str, str] = {}

    # ---- 1. authoritative ΑΦΜ -------------------------------------------
    unresolved = []
    for r in rows:
        if r["afm_valid"]:
            eid = _afm_entity_id(r["afm"], r["country"])
            assignment[r["id"]] = (eid, "afm", 1.0)
            afm_of_entity[eid] = r["afm"]
            if r["name_raw"]:
                names_by_entity[eid][r["name_raw"].strip()] += 1
        else:
            unresolved.append(r)

    # index ΑΦΜ entities by name key and by token for blocking
    key_to_entities: dict[str, set[str]] = defaultdict(set)
    for eid, names in names_by_entity.items():
        for n in names:
            k = name_key(n)
            if k:
                key_to_entities[k].add(eid)
    token_index: dict[str, set[str]] = defaultdict(set)
    for k in key_to_entities:
        for tok in k.split():
            token_index[tok].add(k)

    candidates: set[tuple[str, str, str, float]] = set()

    # ---- 2-4. records without a usable ΑΦΜ -------------------------------
    for r in unresolved:
        raw = (r["name_raw"] or "").strip()
        k = name_key(raw)
        if not k:
            eid = _name_entity_id(f"__unknown__:{r['afm'] or ''}")
            assignment[r["id"]] = (eid, "unknown", 0.0)
            names_by_entity[eid][raw or "(χωρίς όνομα)"] += 1
            continue
        exact = key_to_entities.get(k, set())
        if len(exact) == 1:
            eid = next(iter(exact))
            assignment[r["id"]] = (eid, "name_exact", 1.0)
        elif len(exact) > 1:
            eid = _name_entity_id(k)
            assignment[r["id"]] = (eid, "name_ambiguous", 0.0)
            for other in exact:
                candidates.add((eid, other, "ambiguous_name", 100.0))
        else:
            # fuzzy, blocked on the rarest shared token
            toks = sorted(k.split(), key=lambda t: len(token_index.get(t, ())))
            pool: set[str] = set()
            for t in toks[:2]:
                if 0 < len(token_index.get(t, ())) < 5000:
                    pool |= token_index[t]
            best, best_score = None, 0.0
            for cand in pool:
                s = fuzz.token_sort_ratio(k, cand)
                if s > best_score:
                    best, best_score = cand, s
            if best is not None and best_score >= fuzzy_threshold and len(key_to_entities[best]) == 1:
                eid = next(iter(key_to_entities[best]))
                assignment[r["id"]] = (eid, "name_fuzzy", best_score / 100)
            else:
                eid = _name_entity_id(k)
                assignment[r["id"]] = (eid, "name_only", 0.0)
                if best is not None and best_score >= fuzzy_threshold - 10:
                    for other in key_to_entities[best]:
                        candidates.add((eid, other, "possible_same_entity", best_score))
        if raw:
            names_by_entity[eid][raw] += 1

    conn.executemany(
        "UPDATE parties SET entity_id=?, match_method=?, match_score=? WHERE id=?",
        [(e, m, s, pid) for pid, (e, m, s) in assignment.items()],
    )

    # ---- entities table ---------------------------------------------------
    record_counts = Counter(e for e, _, _ in assignment.values())
    entity_rows, alias_rows, kinds = [], [], {}
    for eid, names in names_by_entity.items():
        canonical = max(names.items(), key=lambda kv: (kv[1], len(kv[0])))[0]
        afm = afm_of_entity.get(eid)
        votes = Counter(classify_name(n, afm) for n in names)
        votes.pop("unknown", None)
        # any payroll-style alias makes the whole ΑΦΜ a group of beneficiaries
        kind = "group" if votes.get("group") else (votes.most_common(1)[0][0] if votes else "unknown")
        kinds[eid] = kind
        entity_rows.append((eid, canonical, afm, kind, len(names), record_counts[eid]))
        alias_rows.extend((eid, n, c) for n, c in names.items())
    conn.executemany("INSERT OR REPLACE INTO entities VALUES (?,?,?,?,?,?)", entity_rows)
    conn.executemany("INSERT OR REPLACE INTO entity_aliases VALUES (?,?,?)", alias_rows)

    # ---- review candidates --------------------------------------------------
    for k, eids in key_to_entities.items():
        if len(eids) > 1:
            ordered = sorted(eids)
            for i, a in enumerate(ordered):
                for b in ordered[i + 1 :]:
                    candidates.add((a, b, "same_name_different_afm", 100.0))
    for eid, names in names_by_entity.items():
        if eid.startswith("name:") or len(names) < 2:
            continue
        # an alias conflicts if it resembles none of the other aliases
        ns = list(names)
        worst = min(max(name_similarity(a, b) for b in ns if b != a) for a in ns)
        if worst < 60:
            candidates.add((eid, eid, "afm_name_conflict", round(worst, 1)))

    signer_keys: dict[str, list[str]] = defaultdict(list)
    for s in conn.execute("SELECT uid, person_key FROM signers WHERE person_key != ''"):
        signer_keys[s["person_key"]].append(s["uid"])
    if signer_keys:
        for eid, names in names_by_entity.items():
            if kinds.get(eid) != "person":
                continue
            for n in names:
                toks = [t for t in basic_normalize(n).split() if t not in {"ΤΟΥ", "ΤΗΣ"}]
                # contractor names often include the father's name: try the
                # full token set and every pair of tokens
                keys = {person_key(" ".join(toks), "")}
                keys |= {person_key(a, b) for i, a in enumerate(toks) for b in toks[i + 1 :]}
                for pk in keys:
                    for suid in signer_keys.get(pk, []):
                        candidates.add((eid, f"signer:{suid}", "contractor_matches_signer", 100.0))

    conn.executemany("INSERT OR REPLACE INTO entity_candidates VALUES (?,?,?,?)", sorted(candidates))

    methods = Counter(m for _, m, _ in assignment.values())
    return {
        "records": len(rows),
        "entities": len(entity_rows),
        **{f"method_{k}": v for k, v in methods.items()},
        "review_candidates": len(candidates),
    }
