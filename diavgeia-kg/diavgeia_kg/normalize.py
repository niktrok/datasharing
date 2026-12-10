"""Text and identifier normalisation used for entity disambiguation.

Greek procurement data is messy: the same company appears as
"ΑΛΦΑ ΤΕΧΝΙΚΗ Α.Ε.", "Αλφα Τεχνική ΑΕ", "ALFA TECHNIKI S.A." and so on, and
tax numbers (ΑΦΜ) are sometimes missing, padded, or mistyped.  Everything in
this module is pure and deterministic so that it can be unit tested.
"""
from __future__ import annotations

import re
import unicodedata

# --------------------------------------------------------------------------
# ΑΦΜ (Greek tax id)
# --------------------------------------------------------------------------

_AFM_DIGITS = re.compile(r"\D")


def clean_afm(raw: object) -> str | None:
    """Strip everything but digits and left-pad to 9 digits.

    Returns None when the result cannot be a Greek ΑΦΜ.
    """
    if raw is None:
        return None
    digits = _AFM_DIGITS.sub("", str(raw))
    if not digits or len(digits) > 9:
        return None
    digits = digits.zfill(9)
    if digits == "000000000":
        return None
    return digits


def is_valid_afm(afm: str | None) -> bool:
    """Validate a 9-digit Greek ΑΦΜ with its mod-11 check digit."""
    if not afm or len(afm) != 9 or not afm.isdigit() or afm == "000000000":
        return False
    total = sum(int(afm[i]) * (2 ** (8 - i)) for i in range(8))
    return (total % 11) % 10 == int(afm[8])


def afm_suggests_legal_entity(afm: str | None) -> bool | None:
    """Weak heuristic: ΑΦΜ of legal entities usually begin with 8 or 9, or 09.

    Returns None when there is no signal.
    """
    if not afm or not is_valid_afm(afm):
        return None
    if afm[0] in "89" or afm.startswith("09"):
        return True
    if afm[0] in "01":
        return False
    return None


# --------------------------------------------------------------------------
# Names
# --------------------------------------------------------------------------

# Legal-form markers, written in normalised form (upper case, no accents,
# no punctuation).  Multi-token forms must come before their prefixes.
LEGAL_FORMS: list[tuple[str, str]] = [
    ("ΑΝΩΝΥΜΗ ΕΤΑΙΡΕΙΑ", "AE"),
    ("ΑΝΩΝΥΜΟΣ ΕΤΑΙΡΕΙΑ", "AE"),
    ("ΕΤΑΙΡΕΙΑ ΠΕΡΙΟΡΙΣΜΕΝΗΣ ΕΥΘΥΝΗΣ", "EPE"),
    ("ΙΔΙΩΤΙΚΗ ΚΕΦΑΛΑΙΟΥΧΙΚΗ ΕΤΑΙΡΕΙΑ", "IKE"),
    ("ΟΜΟΡΡΥΘΜΗ ΕΤΑΙΡΕΙΑ", "OE"),
    ("ΕΤΕΡΟΡΡΥΘΜΗ ΕΤΑΙΡΕΙΑ", "EE"),
    ("ΚΟΙΝΟΠΡΑΞΙΑ", "JV"),
    ("ΜΟΝΟΠΡΟΣΩΠΗ", "MONO"),
    ("ΜΟΝΟΠΡΟΣΩΠΙΚΗ", "MONO"),
    ("ΜΟΝ", "MONO"),
    ("ΚΑΙ ΣΙΑ", "SIA"),
    ("ΣΙΑ", "SIA"),
    ("ΑΝΩΝΥΜΗ", "AE"),
    ("ΑΕΒΕ", "AE"),
    ("ΑΒΕΕ", "AE"),
    ("ΑΤΕ", "AE"),
    ("ΑΕ", "AE"),
    ("ΕΠΕ", "EPE"),
    ("ΙΚΕ", "IKE"),
    ("ΟΕ", "OE"),
    ("ΕΕ", "EE"),
    ("ΚΟΙΝΣΕΠ", "KOINSEP"),
    ("ΑΜΚΕ", "AMKE"),
    ("SOCIETE ANONYME", "AE"),
    ("SA", "AE"),
    ("S A", "AE"),
    ("LTD", "LTD"),
    ("LIMITED", "LTD"),
    ("PLC", "LTD"),
    ("GMBH", "GMBH"),
    ("LLC", "LLC"),
    ("INC", "INC"),
    ("BV", "BV"),
    ("SRL", "SRL"),
]

# Words that, when present, strongly indicate an organisation rather than a
# natural person.
ORG_WORDS = {
    "ΕΤΑΙΡΕΙΑ", "ΕΤΑΙΡΙΑ", "ΤΕΧΝΙΚΗ", "ΚΑΤΑΣΚΕΥΑΣΤΙΚΗ", "ΕΜΠΟΡΙΚΗ", "ΣΥΜΒΟΥΛΟΙ",
    "ΣΥΜΒΟΥΛΕΥΤΙΚΗ", "ΥΠΗΡΕΣΙΕΣ", "ΒΙΟΜΗΧΑΝΙΑ", "ΣΥΝΕΤΑΙΡΙΣΜΟΣ", "ΔΗΜΟΣ",
    "ΙΔΡΥΜΑ", "ΣΥΛΛΟΓΟΣ", "ΚΕΝΤΡΟ", "ΟΡΓΑΝΙΣΜΟΣ", "ΤΡΑΠΕΖΑ", "ΠΑΝΕΠΙΣΤΗΜΙΟ",
    "ΝΟΣΟΚΟΜΕΙΟ", "ΥΠΟΥΡΓΕΙΟ", "ΠΕΡΙΦΕΡΕΙΑ", "ΓΡΑΦΕΙΟ", "ΕΚΔΟΣΕΙΣ", "ΟΜΙΛΟΣ",
    "SYSTEMS", "SERVICES", "SOLUTIONS", "GROUP", "TECHNOLOGIES", "CONSULTING",
    "HOLDINGS", "COMPANY", "CORPORATION", "INTERNATIONAL", "HELLAS",
    "ΔΕΗ", "ΟΤΕ", "ΕΥΔΑΠ", "ΕΛΤΑ",
}

_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)
_SPACES = re.compile(r"\s+")


def strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(c for c in decomposed if unicodedata.category(c) != "Mn")


def basic_normalize(name: str | None) -> str:
    """Upper case, no accents, final sigma folded, punctuation removed.

    Dotted abbreviations are collapsed first so that "Α.Ε." becomes "ΑΕ"
    rather than "Α Ε".
    """
    if not name:
        return ""
    text = strip_accents(str(name)).upper()  # 'ς'.upper() == 'Σ'
    text = text.replace("&", " ΚΑΙ ")
    # collapse dotted abbreviations: Α.Ε. / S.A. / Ε.Π.Ε.
    text = re.sub(r"\b((?:\w\.){2,})", lambda m: m.group(1).replace(".", ""), text)
    text = _PUNCT.sub(" ", text)
    return _SPACES.sub(" ", text).strip()


def split_legal_form(normalized: str) -> tuple[str, list[str]]:
    """Remove legal-form markers from a normalised name.

    Returns (core_name, [form tags]).
    """
    tokens = normalized.split()
    forms: list[str] = []
    out: list[str] = []
    i = 0
    while i < len(tokens):
        matched = False
        for marker, tag in LEGAL_FORMS:
            mtoks = marker.split()
            if tokens[i : i + len(mtoks)] == mtoks:
                forms.append(tag)
                i += len(mtoks)
                matched = True
                break
        if not matched:
            out.append(tokens[i])
            i += 1
    return " ".join(out), forms


# ELOT 743 style (simplified) Greek -> Latin transliteration, applied to
# already accent-stripped upper-case text.  Used so that a Greek and a Latin
# spelling of the same company produce comparable keys.
_DIGRAPHS = [
    ("ΟΥ", "OU"), ("ΑΥ", "AV"), ("ΕΥ", "EV"), ("ΜΠ", "B"), ("ΝΤ", "D"),
    ("ΓΚ", "G"), ("ΓΓ", "NG"), ("ΤΣ", "TS"), ("ΤΖ", "TZ"), ("ΑΙ", "E"),
    ("ΕΙ", "I"), ("ΟΙ", "I"), ("ΥΙ", "I"),
]
_SINGLE = str.maketrans({
    "Α": "A", "Β": "V", "Γ": "G", "Δ": "D", "Ε": "E", "Ζ": "Z", "Η": "I",
    "Θ": "TH", "Ι": "I", "Κ": "K", "Λ": "L", "Μ": "M", "Ν": "N", "Ξ": "X",
    "Ο": "O", "Π": "P", "Ρ": "R", "Σ": "S", "Τ": "T", "Υ": "I", "Φ": "F",
    "Χ": "CH", "Ψ": "PS", "Ω": "O",
})
# Latin spellings that collapse to the same phonetic key
_LATIN_FOLD = [("PH", "F"), ("KH", "CH"), ("Y", "I"), ("C(?!H)", "K"), ("W", "O"),
               ("MP", "B"), ("NT", "D"), ("AI", "E"), ("EI", "I"), ("OI", "I"),
               ("OU", "U")]


def transliterate(normalized: str) -> str:
    text = normalized
    for g, l in _DIGRAPHS:
        text = text.replace(g, l)
    return text.translate(_SINGLE)


def phonetic_key(normalized: str) -> str:
    """Script-independent key: Greek and Latin spellings converge."""
    text = transliterate(normalized)
    for pattern, repl in _LATIN_FOLD:
        text = re.sub(pattern, repl, text)
    text = re.sub(r"(.)\1+", r"\1", text)  # collapse doubled letters
    return text


def name_key(name: str | None) -> str:
    """Key for exact-match blocking: core name (legal form removed),
    transliterated, tokens sorted."""
    core, _ = split_legal_form(basic_normalize(name))
    return " ".join(sorted(phonetic_key(core).split()))


GROUP_WORDS = {"ΛΟΙΠΟΙ", "ΛΟΙΠΕΣ", "ΥΠΑΛΛΗΛΟΙ", "ΔΙΚΑΙΟΥΧΟΙ", "ΣΥΝΟΔΕΥΤΙΚΗ", "ΚΑΤΑΣΤΑΣΗ"}


def classify_name(name: str | None, afm: str | None = None) -> str:
    """Guess whether a counterparty is a 'company', a 'person', a 'group'
    (payroll-style lists such as "X & Λοιποί Μόνιμοι Υπάλληλοι") or 'unknown'."""
    norm = basic_normalize(name)
    if set(norm.split()) & GROUP_WORDS:
        return "group"
    core, forms = split_legal_form(norm)
    if forms:
        return "company"
    tokens = set(norm.split())
    if tokens & ORG_WORDS:
        return "company"
    legal = afm_suggests_legal_entity(afm)
    if legal is True:
        return "company"
    words = core.split()
    # natural persons are typically 2-4 alphabetic words (surname, name,
    # sometimes father's name), e.g. "ΠΑΠΑΔΟΠΟΥΛΟΣ ΙΩΑΝΝΗΣ ΤΟΥ ΓΕΩΡΓΙΟΥ"
    if 2 <= len(words) <= 5 and all(w.isalpha() for w in words):
        if legal is False or len(words) <= 4:
            return "person"
    return "unknown"


def person_key(first: str | None, last: str | None) -> str:
    """Order-independent key for a natural person's name."""
    toks = basic_normalize(f"{first or ''} {last or ''}").split()
    toks = [t for t in toks if t not in {"ΤΟΥ", "ΤΗΣ"}]
    return " ".join(sorted(phonetic_key(t) for t in toks))
