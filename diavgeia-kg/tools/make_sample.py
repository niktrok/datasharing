"""Generate the SYNTHETIC sample dataset bundled with the package.

Everything here is fictional: body names, companies, people, ΑΔΑ and ΑΦΜ.
ΑΦΜ are drawn from the 0000xxxxx range (checksum-valid but not issued in
practice) so that they cannot point at a real taxpayer.

The data is shaped like Diavgeia API responses and contains planted
patterns so that every red-flag indicator has something to find:

* contract splitting and threshold bunching (Δήμος Δοκιμούπολης -> Δοκιμαστική Κατασκευαστική)
* the same company written 4 ways, with/without ΑΦΜ and in Latin script
* supplier concentration and signer affinity
* a natural-person contractor with the same name as a signing official
* payments exceeding awards
* a hospital and a region with competitive tenders and shared suppliers
"""
from __future__ import annotations

import datetime as dt
import json
import random
import sys
from pathlib import Path

random.seed(7)


def afm(n: int) -> str:
    body = f"0000{n:04d}"
    total = sum(int(body[i]) * 2 ** (8 - i) for i in range(8))
    return body + str((total % 11) % 10)


def ms(d: dt.date) -> int:
    return int(dt.datetime(d.year, d.month, d.day, 10, tzinfo=dt.timezone.utc).timestamp() * 1000)


_ada_n = 0


def ada() -> str:
    global _ada_n
    _ada_n += 1
    return f"ΣΝΘ{_ada_n:04d}ΔΚΜ-{'ΑΒΓΔΕΖ'[_ada_n % 6]}{_ada_n % 10}{'ΧΨΩ'[_ada_n % 3]}"


ORGS = [
    {"uid": "99990001", "label": "ΔΗΜΟΣ ΔΟΚΙΜΟΥΠΟΛΗΣ", "abbreviation": "Δ.ΔΟΚ", "category": "MUNICIPALITY",
     "status": "active", "vatNumber": afm(9001), "latinName": "MUNICIPALITY OF DOKIMOUPOLI"},
    {"uid": "99990002", "label": "ΓΕΝΙΚΟ ΝΟΣΟΚΟΜΕΙΟ ΔΟΚΙΜΟΥΠΟΛΗΣ", "abbreviation": "ΓΝΔ", "category": "HOSPITAL",
     "status": "active", "vatNumber": afm(9002), "supervisorId": "99990003"},
    {"uid": "99990003", "label": "ΠΕΡΙΦΕΡΕΙΑ ΥΠΟΔΕΙΓΜΑΤΟΣ", "abbreviation": "ΠΥ", "category": "REGION",
     "status": "active", "vatNumber": afm(9003)},
]
SIGNERS = {
    "99990001": [
        {"uid": "S1", "firstName": "Ιωάννης", "lastName": "Παραδειγματόπουλος", "active": True},
        {"uid": "S2", "firstName": "Μαρία", "lastName": "Υποθετική", "active": True},
    ],
    "99990002": [{"uid": "S3", "firstName": "Γεώργιος", "lastName": "Δοκιμαστής", "active": True}],
    "99990003": [{"uid": "S4", "firstName": "Ελένη", "lastName": "Πλασματική", "active": True}],
}
UNITS = {
    "99990001": [{"uid": "U1", "label": "ΔΙΕΥΘΥΝΣΗ ΤΕΧΝΙΚΩΝ ΥΠΗΡΕΣΙΩΝ", "active": True}],
    "99990002": [{"uid": "U2", "label": "ΤΜΗΜΑ ΠΡΟΜΗΘΕΙΩΝ", "active": True}],
    "99990003": [{"uid": "U3", "label": "ΔΙΕΥΘΥΝΣΗ ΑΝΑΠΤΥΞΗΣ", "active": True}],
}

# companies: (afm, canonical name)
C_KAT = (afm(1001), "ΔΟΚΙΜΑΣΤΙΚΗ ΚΑΤΑΣΚΕΥΑΣΤΙΚΗ Α.Ε.")
C_PLI = (afm(1002), "ΥΠΟΔΕΙΓΜΑ ΠΛΗΡΟΦΟΡΙΚΗ Ε.Π.Ε.")
C_MED = (afm(1003), "ΠΛΑΣΜΑ ΙΑΤΡΙΚΑ ΕΙΔΗ Α.Ε.")
C_MED2 = (afm(1004), "ΦΑΝΤΑΣΙΑ ΙΑΤΡΙΚΗ Ι.Κ.Ε.")
C_CLEAN = (afm(1005), "ΣΕΝΑΡΙΟ ΚΑΘΑΡΙΣΜΟΙ Ο.Ε.")
C_ENERGY = (afm(1006), "ΘΕΩΡΙΑ ΕΝΕΡΓΕΙΑΚΗ Α.Ε.")
P_SIGNER_NAMESAKE = (afm(2001), "ΠΑΡΑΔΕΙΓΜΑΤΟΠΟΥΛΟΣ ΙΩΑΝΝΗΣ ΤΟΥ ΚΩΝΣΤΑΝΤΙΝΟΥ")
P_OTHER = (afm(2002), "ΕΙΚΟΝΙΚΟΥ ΑΝΝΑ")

decisions: list[dict] = []


def decision(org, type_id, date, subject, extra, signer, unit):
    a = ada()
    decisions.append({
        "ada": a, "protocolNumber": f"{random.randint(100, 9999)}/{date.year}", "subject": subject,
        "issueDate": ms(date), "publishTimestamp": ms(date) + 3600_000,
        "submissionTimestamp": ms(date) + 3600_000, "decisionTypeId": type_id,
        "organizationId": org, "unitIds": [unit], "signerIds": [signer], "thematicCategoryIds": ["20"],
        "extraFieldValues": extra, "status": "PUBLISHED", "versionId": a.lower() + "-v1",
        "url": f"https://example.invalid/decision/{a}", "documentUrl": f"https://example.invalid/doc/{a}",
        "privateData": False, "attachments": [],
    })
    return a


def award(org, date, who, amount, subject, signer, unit, direct=True, cpv="45000000-7", afm_override="KEEP"):
    a_fm, name = who
    person = {"afm": a_fm if afm_override == "KEEP" else afm_override, "afmType": "EL", "afmCountry": "EL",
              "name": name}
    extra = {
        "awardAmount": {"amount": amount, "currency": "EUR"},
        "person": [person],
        "cpv": [cpv],
        "contestProgressType": "Απευθείας ανάθεση" if direct else "Ανοικτός διαγωνισμός",
        "documentType": "ΑΠΟΦΑΣΗ ΑΝΑΘΕΣΗΣ",
    }
    return decision(org, "Δ.1", date, subject, extra, signer, unit)


def payment(org, date, who, amount, subject, signer, unit, related=None):
    a_fm, name = who
    extra = {
        "financialYear": date.year,
        "sponsor": [{"sponsorAFMName": {"afm": a_fm, "afmType": "EL", "afmCountry": "EL", "name": name},
                     "expenseAmount": {"amount": amount, "currency": "EUR"}, "cpv": ["45000000-7"]}],
    }
    if related:
        extra["relatedDecisions"] = [{"relatedDecisionsADA": related}]
    return decision(org, "Β.2.2", date, subject, extra, signer, unit)


D = dt.date
M, H, R = "99990001", "99990002", "99990003"

# --- Δήμος: contract splitting + name variants + bunching ------------------
variants = [
    (C_KAT[0], C_KAT[1]),
    (None, "Δοκιμαστική Κατασκευαστική ΑΕ"),                 # no ΑΦΜ
    (afm(1001)[:-1] + "0" if afm(1001)[-1] != "0" else afm(1001)[:-1] + "1",
     "ΔΟΚΙΜΑΣΤΙΚΗ ΚΑΤΑΣΚΕΥΑΣΤΙΚΗ ΑΝΩΝΥΜΗ ΕΤΑΙΡΕΙΑ"),      # mistyped ΑΦΜ
    (None, "DOKIMASTIKI KATASKEVASTIKI S.A."),               # Latin script
]
split_dates = [D(2024, 3, 4), D(2024, 3, 25), D(2024, 4, 15), D(2024, 5, 6)]
for i, (d, amt) in enumerate(zip(split_dates, [35_900, 36_400, 34_800, 36_900])):
    a_fm, name = variants[i]
    award(M, d, (a_fm, name), amt, f"Συντήρηση οδικού δικτύου - τμήμα {i + 1}", "S1", "U1")
for d, amt in [(D(2024, 9, 2), 36_100), (D(2024, 10, 1), 35_500), (D(2024, 12, 9), 36_800),
               (D(2024, 12, 18), 120_000)]:
    a = award(M, d, C_KAT, amt, "Εργασίες ασφαλτόστρωσης", "S1", "U1", direct=amt < 40_000)
    payment(M, d + dt.timedelta(days=40), C_KAT, amt * 2.5, "Πληρωμή εργασιών ασφαλτόστρωσης", "S2", "U1", a)

# other suppliers of the municipality (smaller)
for d, who, amt in [(D(2024, 2, 1), C_CLEAN, 12_000), (D(2024, 6, 1), C_PLI, 8_000),
                    (D(2024, 7, 1), C_ENERGY, 15_000), (D(2024, 12, 20), C_CLEAN, 9_000)]:
    award(M, d, who, amt, "Παροχή υπηρεσιών", "S2", "U1", cpv="90910000-9")

# natural person contractor with the same name as signer S1, signed by S1
award(M, D(2024, 11, 5), P_SIGNER_NAMESAKE, 6_500, "Μελέτη στατικής επάρκειας", "S1", "U1", cpv="71300000-1")
award(M, D(2024, 8, 5), P_OTHER, 4_000, "Νομικές υπηρεσίες", "S2", "U1", cpv="79100000-5")

# --- Νοσοκομείο: competitive tenders, two medical suppliers -------------------
for i in range(8):
    d = D(2024, 1 + i, 10)
    who = C_MED if i % 3 else C_MED2
    decision(H, "Δ.2.1", d - dt.timedelta(days=30), f"Διακήρυξη προμήθειας αναλωσίμων #{i}",
             {"estimatedAmount": {"amount": 80_000, "currency": "EUR"}, "cpv": ["33140000-3"],
              "contestProgressType": "Ανοικτός διαγωνισμός"}, "S3", "U2")
    award(H, d, who, random.randint(60_000, 90_000), f"Κατακύρωση προμήθειας αναλωσίμων #{i}", "S3", "U2",
          direct=False, cpv="33140000-3")
award(H, D(2024, 5, 5), C_CLEAN, 45_000, "Καθαριότητα κτιρίων", "S3", "U2", direct=False, cpv="90910000-9")
award(H, D(2024, 6, 6), C_PLI, 22_000, "Υποστήριξη πληροφοριακού συστήματος", "S3", "U2", cpv="72000000-5")

# --- Περιφέρεια: big projects, shares suppliers with the others -----------------
award(R, D(2024, 4, 1), C_KAT, 1_250_000, "Κατασκευή περιφερειακής οδού", "S4", "U3", direct=False)
award(R, D(2024, 5, 1), C_ENERGY, 640_000, "Ενεργειακή αναβάθμιση κτιρίων", "S4", "U3", direct=False,
      cpv="09330000-1")
award(R, D(2024, 6, 1), C_PLI, 300_000, "Ψηφιακές υπηρεσίες", "S4", "U3", direct=False, cpv="72000000-5")
award(R, D(2024, 7, 1), (afm(1007), "ΝΕΑ ΕΤΑΙΡΕΙΑ ΣΥΜΒΟΥΛΩΝ Ι.Κ.Ε."), 450_000, "Τεχνικός σύμβουλος", "S4",
      "U3", cpv="71300000-1")
payment(R, D(2024, 9, 1), C_KAT, 400_000, "Πληρωμή 1ου λογαριασμού", "S4", "U3")

out = {
    "_note": "SYNTHETIC sample data for demos and tests. All names, ΑΔΑ and ΑΦΜ are fictional.",
    "organizations": ORGS, "signers": SIGNERS, "units": UNITS, "decisions": decisions,
}
target = Path(sys.argv[1] if len(sys.argv) > 1 else
              Path(__file__).resolve().parent.parent / "diavgeia_kg" / "sample_data" / "sample.json")
target.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
print(f"wrote {len(decisions)} decisions to {target}")
