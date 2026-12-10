from __future__ import annotations

import datetime as dt
from importlib import resources

import pytest

from diavgeia_kg import graph, pipeline, redflags, store
from diavgeia_kg.client import DiavgeiaClient
from diavgeia_kg.extract import extract, normalize_type_id, parse_amount
from diavgeia_kg.normalize import classify_name, clean_afm, is_valid_afm, name_key, person_key


# ------------------------------------------------------------- normalize
def test_afm_checksum():
    assert is_valid_afm("000010017")
    assert not is_valid_afm("000010010")
    assert not is_valid_afm("000000000")
    assert clean_afm("EL 10017") == "000010017"
    assert clean_afm("1234567890") is None


@pytest.mark.parametrize("variant", [
    "ΔΟΚΙΜΑΣΤΙΚΗ ΚΑΤΑΣΚΕΥΑΣΤΙΚΗ Α.Ε.",
    "Δοκιμαστική Κατασκευαστική ΑΕ",
    "ΔΟΚΙΜΑΣΤΙΚΗ ΚΑΤΑΣΚΕΥΑΣΤΙΚΗ ΑΝΩΝΥΜΗ ΕΤΑΙΡΕΙΑ",
    "DOKIMASTIKI KATASKEVASTIKI S.A.",
    "Κατασκευαστική Δοκιμαστική",
])
def test_name_key_variants_converge(variant):
    assert name_key(variant) == name_key("ΔΟΚΙΜΑΣΤΙΚΗ ΚΑΤΑΣΚΕΥΑΣΤΙΚΗ Α.Ε.")


def test_classify():
    assert classify_name("ΥΠΟΔΕΙΓΜΑ ΠΛΗΡΟΦΟΡΙΚΗ Ε.Π.Ε.") == "company"
    assert classify_name("ΠΑΠΑΔΟΠΟΥΛΟΣ ΙΩΑΝΝΗΣ") == "person"
    assert classify_name("ACME SOLUTIONS") == "company"


def test_person_key_order_independent():
    assert person_key("Ιωάννης", "Παπαδόπουλος") == person_key("ΠΑΠΑΔΟΠΟΥΛΟΣ", "ΙΩΑΝΝΗΣ")


# --------------------------------------------------------------- extract
@pytest.mark.parametrize("raw,expected", [
    ("12.345,67", 12345.67), ("12,345.67", 12345.67), ("1500", 1500.0),
    ({"amount": 10, "currency": "EUR"}, 10.0), ([{"amount": 1}, {"amount": 2}], 3.0), (None, None),
])
def test_parse_amount(raw, expected):
    assert parse_amount(raw)[0] == expected


def test_type_id_latin_lookalikes():
    assert normalize_type_id("d.1") == "Δ.1"
    assert normalize_type_id("B.2.2") == "Β.2.2"


def test_extract_award_and_payment_shapes():
    award = extract({
        "ada": "ΑΒΓΔ123456-ΧΨΩ", "organizationId": 1, "decisionTypeId": "Δ.1", "issueDate": 1704067200000,
        "subject": "Απευθείας ανάθεση υπηρεσιών",
        "extraFieldValues": {"awardAmount": {"amount": 1000, "currency": "EUR"},
                             "person": [{"afm": "000010017", "name": "Α"}, {"afm": "000010029", "name": "Β"}],
                             "cpv": ["72000000-5"], "textRelatedADA": "ΖΗΘΙ123456-ΚΛΜ"},
    })
    assert award.role == "award" and award.is_direct is True
    assert [p.amount for p in award.parties] == [500, 500]
    assert all(p.amount_is_allocated for p in award.parties)
    assert award.cpvs == ["72000000"] and award.related_adas == ["ΖΗΘΙ123456-ΚΛΜ"]
    assert award.issue_date == "2024-01-01"

    payment = extract({
        "ada": "ΑΒΓΔ123457-ΧΨΩ", "decisionTypeId": "Β.2.2",
        "extraFieldValues": {"sponsor": [
            {"sponsorAFMName": {"afm": "10017", "name": "Α"}, "expenseAmount": {"amount": 70}},
            {"sponsorAFMName": {"afm": "999999999", "name": "Γ"}, "expenseAmount": {"amount": 30}},
        ]},
    })
    assert payment.role == "payment" and payment.amount == 100
    assert [(p.afm, p.afm_valid, p.amount) for p in payment.parties] == [
        ("000010017", True, 70), ("999999999", False, 30)]


# -------------------------------------------------------------- pipeline
@pytest.fixture(scope="module")
def conn(tmp_path_factory):
    c = store.connect(tmp_path_factory.mktemp("db") / "t.db")
    with resources.as_file(resources.files("diavgeia_kg") / "sample_data" / "sample.json") as p:
        pipeline.load_json_dump(c, p)
    pipeline.build(c)
    yield c
    c.close()


def test_variants_resolved_to_one_entity(conn):
    rows = conn.execute("SELECT entity_id, match_method FROM parties WHERE name_raw LIKE '%OKIMASTIKI%' "
                        "OR name_raw LIKE 'Δοκιμαστική%' OR name_raw LIKE '%ΑΝΩΝΥΜΗ ΕΤΑΙΡΕΙΑ'").fetchall()
    assert len(rows) == 3
    assert {r["entity_id"] for r in rows} == {"afm:000010017"}
    assert {r["match_method"] for r in rows} == {"name_exact"}


def test_redflags_find_planted_patterns(conn):
    found = {f.flag for f in redflags.run(conn)}
    assert {"split_purchase", "supplier_concentration", "contractor_name_matches_official",
            "payments_exceed_awards", "threshold_bunching", "high_direct_award_share"} <= found


def test_path_between_contractors(conn):
    g = graph.build_graph(conn)
    paths = graph.shortest_paths(g, "afm:000020011", "afm:000010066", k=1)
    assert paths and len(paths[0]) == 5
    assert all(not n.startswith("cpv:") for n in paths[0])


def test_rebuild_is_idempotent(conn):
    before = conn.execute("SELECT COUNT(*) FROM parties").fetchone()[0]
    pipeline.build(conn)
    assert conn.execute("SELECT COUNT(*) FROM parties").fetchone()[0] == before


def test_newer_version_wins(tmp_path):
    c = store.connect(tmp_path / "v.db")
    base = {"ada": "ΑΒΓΔ123456-ΧΨΩ", "decisionTypeId": "Δ.1", "status": "PUBLISHED"}
    store.upsert_decision(c, {**base, "subject": "new", "submissionTimestamp": 2})
    store.upsert_decision(c, {**base, "subject": "old", "submissionTimestamp": 1})
    assert '"new"' in c.execute("SELECT json FROM raw_decisions").fetchone()[0]


# ---------------------------------------------------------------- client
class FakeResp:
    def __init__(self, data):
        self.status_code, self._data, self.url, self.text = 200, data, "x", ""

    def json(self):
        return self._data


class FakeSession:
    def __init__(self, total):
        self.headers, self.calls, self.total = {}, [], total

    def get(self, url, params=None, timeout=None):
        self.calls.append(params)
        page, size = params["page"], params["size"]
        n = max(0, min(size, self.total - page * size))
        return FakeResp({"info": {"total": self.total, "size": size, "page": page},
                         "decisions": [{"ada": f"{page}-{i}"} for i in range(n)]})


def test_client_paginates():
    s = FakeSession(total=1203)
    client = DiavgeiaClient(delay=0, session=s)
    got = list(client.search(org="1", from_issue_date=dt.date(2024, 1, 1)))
    assert len(got) == 1203 and len(s.calls) == 3
    assert s.calls[0]["from_issue_date"] == "2024-01-01"


def test_real_payment_layout_excludes_paying_body():
    # Shape observed on the live API (values fictional): Β.2.2 carries the
    # paying body under "org", which must not become a payee.
    dec = extract({
        "ada": "9ΑΒΓΔ6Ι-ΧΨΩ", "decisionTypeId": "Β.2.2",
        "extraFieldValues": {
            "org": {"afm": "000090013", "afmCountry": "EL", "name": "Δήμος Δοκιμούπολης"},
            "sponsor": [{"sponsorAFMName": {"afm": "000010017", "afmCountry": "EL", "name": "Α"},
                         "expenseAmount": {"amount": 70, "currency": "EUR"}, "cpv": None}],
            "skipVatReason": None, "relatedDecisions": None, "documentType": "ΠΡΑΞΗ",
        },
    })
    assert [p.afm for p in dec.parties] == ["000010017"]
    nopayee = extract({"ada": "9ΑΒΓΔ6Ι-ΧΨΑ", "decisionTypeId": "Β.2.2", "extraFieldValues": {
        "org": {"afm": "000090013", "name": "Δήμος"}, "sponsor": None, "skipVatReason": "SKIP_VAT_REASON_1"}})
    assert nopayee.parties == []


def test_short_ada_and_kataκyrosi():
    dec = extract({"ada": "9ΑΒΓΔ6Ι-ΧΨΩ", "decisionTypeId": "Δ.2.2",
                   "extraFieldValues": {"person": [{"afm": "000010017", "name": "Α"}],
                                        "awardAmount": {"amount": 5}, "textRelatedADA": "6ΖΗΘΙ46-ΚΛΜ"}})
    assert dec.related_adas == ["6ΖΗΘΙ46-ΚΛΜ"] and dec.is_direct is False


def test_payroll_group_not_a_person():
    assert classify_name("ΔΟΚΙΜΟΣ ΓΕΩΡΓΙΟΣ & Λοιποί Μόνιμοι Υπάλληλοι") == "group"


def test_viz_data_and_page(conn, tmp_path):
    from diavgeia_kg import viz
    data = viz.build_data(conn)
    ids = {n["id"] for n in data["nodes"]}
    assert {"org:99990001", "afm:000010017", "signer:S1"} <= ids
    assert all("x" in n and "y" in n for n in data["nodes"])
    assert all(e["s"] in ids and e["t"] in ids for e in data["edges"])
    flagged = next(n for n in data["nodes"] if n["id"] == "afm:000010017")
    assert any(f["flag"] == "split_purchase" for f in flagged["flags"])
    page = viz.write_html(data, tmp_path / "n.html", "t", "s").read_text(encoding="utf-8")
    assert "__DATA__" not in page and "<script src" not in page


def test_ladybug_roundtrip_and_query_viz(conn, tmp_path):
    pytest.importorskip("real_ladybug")
    from diavgeia_kg import graphdb, viz
    counts = graphdb.to_ladybug(graphdb.collect(conn), tmp_path / "g.lbug")
    assert counts["(:Contractor)"] == 9 and counts["[:CONTRACTED]"] > 0
    res = graphdb.ladybug_query(tmp_path / "g.lbug",
        "MATCH (b:Body)-[c:CONTRACTED]->(k:Contractor {afm: $afm}) RETURN b.name, c.awarded", {"afm": "000010017"})
    rows = []
    while res.has_next():
        rows.append(res.get_next())
    assert len(rows) == 2
    # flags only attach to what they CONCERN, not to evidence decisions
    res = graphdb.ladybug_query(tmp_path / "g.lbug",
        "MATCH (f:RedFlag {flag:'split_purchase'})-[r:CONCERNS]->(x), (f)-[e:EVIDENCE]->(d:Decision) RETURN f, r, x, e, d")
    data = graphdb.result_to_viz(res)
    flagged = {n["id"] for n in data["nodes"] if n["flags"]}
    assert "afm:000010017" in flagged and not any(i.startswith("dec:") for i in flagged)
    page = viz.write_html(data, tmp_path / "q.html", "t", "s").read_text(encoding="utf-8")
    assert '"mode":"query"' in page


def test_ladybug_csv_quotes_late_in_file(tmp_path):
    # LadybugDB sniffs the CSV dialect from early rows; quotes appearing only
    # later in a file must still load (regression for a real-data failure).
    pytest.importorskip("real_ladybug")
    from diavgeia_kg import graphdb
    g = graphdb.GraphRows()
    g.nodes["Contractor"] = [{"id": f"afm:{i}", "name": "plain"} for i in range(1500)]
    g.nodes["Contractor"].append({"id": "afm:x", "name": 'Α.Ο. "ΦΙΛΟΚΤΗΤΗΣ", ΜΟΣΧΟΣ,,ΑΘΑΝΑΣΙΟΣ'})
    graphdb.to_ladybug(g, tmp_path / "q.lbug")
    res = graphdb.ladybug_query(tmp_path / "q.lbug", "MATCH (c:Contractor {id:'afm:x'}) RETURN c.name")
    assert res.get_next()[0] == 'Α.Ο. "ΦΙΛΟΚΤΗΤΗΣ", ΜΟΣΧΟΣ,,ΑΘΑΝΑΣΙΟΣ'
