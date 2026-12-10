# diavgeia-kg

Builds a **knowledge graph of Greek public spending** from the
[Diavgeia](https://diavgeia.gov.gr) OpenData API. You can query it, traverse
it, run network analytics on it and screen it for **procurement red flags**.
Under the hood it uses SQLite and NetworkX, and you drive it from a CLI
called `dkg`.

```
public body ─ISSUED→ decision ─AWARDED_TO / PAID_TO / COMMITTED_TO→ contractor (company | person)
     ↑                 ↑   └─HAS_CPV→ CPV category
  WORKS_AT          SIGNED            └─RELATES_TO→ other decision
     └── official ─────┘
```

## Install

```bash
cd diavgeia-kg
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
```

## Try it offline (synthetic data)

```bash
dkg --db data/demo.db demo        # loads the bundled SYNTHETIC sample and builds the graph
dkg --db data/demo.db redflags
dkg --db data/demo.db entity "Δοκιμαστική Κατασκευαστική"
```

The sample in `diavgeia_kg/sample_data/sample.json` is fictional (see
`tools/make_sample.py`) and includes planted problems, so every
indicator has something to find.

## Real data

```bash
# 1. reference data: organizations, their units and signing officials
dkg fetch-orgs                          # all bodies (takes a while)
dkg fetch-orgs --org 6114               # or only selected ones
dkg search "δημος αθηναιων"             # find a body's uid

# 2. decisions (default types: Δ.1, Δ.2.1, Δ.2.2, Β.1.3, Β.2.1, Β.2.2)
dkg -v fetch --org 6114 --since 2023-01-01 --until 2024-12-31
dkg fetch --org 6114 --type D.1 --type B.2.2 --since 2024-01-01   # Latin B/D accepted

# 3. extract parties and resolve entities (re-run after every fetch)
dkg build
```

Fetching is resumable. Every org/type/month window is logged, and finished
windows are skipped next time (use `--refetch` to override). Corrections
keep the same ΑΔΑ in Diavgeia, so only the newest version of each decision
is stored.

## The graph model

It is a **property graph**: typed nodes and typed, directed relationships,
each carrying attributes. It is held **in memory with NetworkX**
(`MultiDiGraph`) and rebuilt from SQLite on demand. There is no graph
database server. `dkg export --format neo4j` writes import CSVs if you
want one later.

| node | id | attributes |
|---|---|---|
| public body | `org:<uid>` | label, category, supervisor |
| unit | `unit:<uid>` | label |
| official (signer) | `signer:<uid>` | name |
| decision | `dec:<ΑΔΑ>` | type, role, date, amount, direct?, url |
| contractor | `afm:<ΑΦΜ>` / `vat:<CC><id>` / `name:<hash>` | canonical name, kind (company / person / group) |
| CPV category | `cpv:<code>` | |

Relationships: `ISSUED`, `ISSUED_BY_UNIT`, `SIGNED`, `WORKS_AT`, `PART_OF`,
`SUPERVISED_BY`, `AWARDED_TO`, `PAID_TO`, `COMMITTED_TO`, `APPROVED_FOR`,
`HAS_CPV`, `RELATES_TO`, and `POSSIBLE_SAME_AS` (unconfirmed, only when asked).

The network analytics run on a projection of this: a weighted bipartite
**body ↔ contractor** graph (edge = total amount and number of decisions).

## Graph databases: LadybugDB and Neo4j

The SQLite tables can be loaded into a labelled property graph database with
one shared schema:

```
(:Body)-[:ISSUED]->(:Decision)-[:AWARDED_TO|PAID_TO|COMMITTED_TO|APPROVED_FOR]->(:Contractor)
(:Official)-[:SIGNED]->(:Decision)      (:Official)-[:WORKS_AT]->(:Body)
(:Body)-[:CONTRACTED {awarded, paid, n_awards, n_payments}]->(:Contractor)   # aggregate shortcut
(:Decision)-[:HAS_CPV]->(:Cpv)          (:Decision)-[:RELATES_TO]->(:Decision)
(:RedFlag)-[:CONCERNS]->(:Body|:Contractor|:Official)   (:RedFlag)-[:EVIDENCE]->(:Decision)
(:Contractor)-[:POSSIBLE_SAME_AS]->(:Contractor)         (:Contractor)-[:NAME_MATCHES_OFFICIAL]->(:Official)
```

**LadybugDB** (embedded, no server; the maintained fork of Kùzu):

```bash
pip install -e '.[ladybug]'
dkg build && dkg graphdb ladybug --path data/graph.lbug      # rebuilds from scratch, ~1 s per 10k decisions

dkg cypher "MATCH (b:Body)-[c:CONTRACTED]->(k:Contractor) WHERE c.awarded > 0
            WITH k, count(b) AS bodies, sum(c.awarded) AS awarded WHERE bodies >= 3
            RETURN k.name, bodies, round(awarded, 0) ORDER BY awarded DESC"

# draw any query that returns nodes and relationships
dkg cypher "MATCH (f:RedFlag)-[r:CONCERNS]->(x), (f)-[e:EVIDENCE]->(d:Decision)
            WHERE f.severity = 'high' RETURN f, r, x, e, d" --viz exports/flags.html
```

The database is an ordinary LadybugDB file, so you can also open it from
Python (`real_ladybug`), or with any Kùzu-compatible tool.

**Neo4j** (server; best tooling for visual exploration: Browser, Bloom, NeoDash):

```bash
pip install -e '.[neo4j]'
docker run -d -p 7474:7474 -p 7687:7687 -e NEO4J_AUTH=neo4j/your-password neo4j:5-community
NEO4J_PASSWORD=your-password dkg graphdb neo4j --uri bolt://localhost:7687 --wipe
```

Then open http://localhost:7474, run `:style` and drop
`exports/neo4j-style.grass` on it, so that the colours match `dkg viz`.
Loading uses idempotent `MERGE`, so re-running it updates the database in
place. The Neo4j loader has not been tested against a live server yet.

Cypher dialects differ slightly. LadybugDB needs `round(x, 0)` with an
explicit precision, and words like `on` are reserved.

## Visualising

```bash
dkg viz --out exports/network.html            # every body in the database
dkg viz --org 6003 --min-amount 5000          # one body, suppliers above €5k
```

This writes a single self-contained HTML file with no external scripts, so
it works offline. It shows bodies, suppliers and (optionally) the officials
who signed the awards. The layout is force-directed and computed in Python.
Node size is the total amount, and red rings mark medium/high red flags.
You can switch between awards, payments or both, search by name or ΑΦΜ,
show flagged nodes only, and set a minimum amount. Clicking a node opens its
details, flags and links to the source decisions. The side panel is a
ranked table of the same data.

For very large graphs use `dkg export --format gexf` and open it in
[Gephi](https://gephi.org).

## Querying

| command | what it does |
|---|---|
| `dkg stats` | row counts, node/edge types |
| `dkg search TEXT` | contractors, bodies, officials by name (accent/case-insensitive, any alias) or ΑΦΜ |
| `dkg entity ΑΦΜ\|id\|name` | profile: aliases, totals per role, bodies, signing officials, CPVs, decisions, how each record was matched |
| `dkg org UID\|name` | spend, HHI concentration, direct-award share, top suppliers and signers, by year |
| `dkg top contractors [--role payment] [--kind person] [--org UID]` | rankings |
| `dkg path A B [-k 3]` | shortest connections between any two nodes (CPV hubs excluded unless `--via-cpv`) |
| `dkg neighbors NODE --depth 2 [--html out.html]` | ego network, optionally as an interactive page |
| `dkg centrality` | PageRank, betweenness and degree on the body↔contractor network |
| `dkg communities` | Louvain clusters of bodies and the suppliers they share |
| `dkg co-contractors ENTITY` | suppliers that serve the same bodies (overlap, Jaccard) |
| `dkg redflags [--org] [--entity] [--only X] [--csv f]` | procurement red flags |
| `dkg risk` | flags rolled up into a score per contractor and body |
| `dkg review` | entity-resolution cases left for a human |
| `dkg export --format graphml\|gexf\|json\|neo4j\|html` | Gephi / Cytoscape / Neo4j import / browser |
| `dkg sql "SELECT ..."` | read-only SQL on the tables |

Every command accepts `--json`.

## Entity disambiguation

Contractors show up with inconsistent names (`ΑΛΦΑ Α.Ε.`, `Άλφα ΑΕ`,
`ALFA S.A.`, `ΑΛΦΑ ΑΝΩΝΥΜΗ ΕΤΑΙΡΕΙΑ`) and with missing or mistyped ΑΦΜ.
`build` resolves them in this order of evidence:

1. **Valid ΑΦΜ** (mod-11 checksum verified) is authoritative. All records with the same ΑΦΜ become one entity.
2. **Exact name key**: the name is upper-cased, stripped of accents and
   punctuation, the legal form (ΑΕ/ΕΠΕ/ΙΚΕ/SA/LTD…) is removed, it is
   transliterated Greek→Latin, and its tokens are sorted. A record matches
   only when the key points to exactly one ΑΦΜ entity.
3. **Fuzzy match** (rapidfuzz token-sort ≥ 92, tune with `build --fuzzy`), blocked on rare tokens.
4. Anything else becomes a **name-only** entity.

Weaker evidence never triggers an automatic merge. Those cases go to
`dkg review` instead: same name with different ΑΦΜ, one ΑΦΜ with very
different names, ambiguous names, near-matches, and **natural-person
contractors whose name matches a signing official**. Each party record
keeps `match_method` and `match_score`, so you can always see why it was
linked. Contractors are also classified as `company` or `person` from legal
form, organisation words and the ΑΦΜ prefix.

## Red flags

Red flags are leads for review, not proof of wrongdoing. Always read the decision (`url`) first.

| flag | logic (defaults in `redflags.Config`) |
|---|---|
| `split_purchase` | ≥2 awards at or below the threshold from one body to one supplier within 90 days that add up to more than the direct-award threshold. Severity is high if the sum is >2× the threshold or two subjects describe the same work |
| `threshold_bunching` | ≥15% of a body's awards sit within 10% below the threshold |
| `supplier_concentration` | one supplier gets ≥50% of a body's award value (body total ≥ €100k) |
| `high_direct_award_share` | ≥70% of award value went to non-competitive procedures (≥10 awards) |
| `signer_supplier_affinity` | ≥60% of what one official signed went to one supplier |
| `contractor_name_matches_official` | person contractor has the same name as an official. Severity is high if that official signed the award |
| `payments_exceed_awards` | payments to a supplier exceed awards by more than 20% in the fetched period |
| `large_first_award` | a supplier's first award seen is ≥ €200k |
| `year_end_rush` | ≥30% of a body's yearly awards were issued in December |
| `missing_or_invalid_afm`, `afm_name_conflict`, `same_name_different_afm` | data-quality / identity problems |

Threshold: Ν. 4412/2016 art. 118 sets direct awards at up to €30,000
excluding VAT. Amounts are assumed to include 24% VAT (giving €37,200).
Change this with `--threshold` and `--net-amounts`.

## Caveats

Checked against live data (one municipality, all of 2025: 3,518 decisions):

* **Β.1.3 commitments carry no contractor** in the API, only budget lines
  (ΚΑΕ). They are stored as decisions with amounts but have no party edge.
* **Δ.1 awards have no procedure field**, so direct vs competitive is
  inferred from the subject ("Απευθείας ανάθεση…"), which often isn't stated.
  Δ.2.2 (κατακύρωση) is always treated as competitive. Most Δ.1 rows therefore
  have `is_direct = NULL`.
* **Β.2.2 payments include the paying body** under `org`. It is ignored, so a
  body never shows up as its own payee. About 9% of payments name no payee at all.
* **Payroll** is filed under one employee's ΑΦΜ ("Χ & Λοιποί Μόνιμοι
  Υπάλληλοι" = "X and other permanent staff"). Such entities get kind `group`
  and are not compared with officials' names.
* **Official ↔ contractor name matches** are mostly overtime, travel or
  allowance payments to staff. They are only medium/high when the person
  received an *award*.
* **`payments_exceed_awards`** stays `low` until at least 2 years of the
  body's history before the award have been fetched. Otherwise payments on
  older contracts look like overruns.

* Diavgeia's `extraFieldValues` differ by decision type and over time. The
  extractor walks them generically (any object with an `afm` is a party,
  and its nearest amount field is its amount), but check `dkg entity` output
  against a few source decisions for the bodies you study.
* When a decision lists several parties but only one total, the total is
  split equally between them and `amount_is_allocated=1` is set.
* Awards, commitments and payments are separate roles and are never summed together.
* Procedure type (direct vs competitive) is read from `contestProgressType`
  and the subject text. If neither says, it is unknown (`NULL`).
* Use a polite request delay (`--delay`, default 0.5 s). A full national
  fetch means millions of decisions, so start with a few bodies and years.

## Layout

```
diavgeia_kg/
  client.py     API client: retries, back-off, pagination, date windows
  store.py      SQLite schema: raw JSON layer + derived tables
  extract.py    decision -> parties, amounts, CPV, links, procedure
  normalize.py  ΑΦΜ checksum, Greek name normalisation, transliteration, person/company
  resolve.py    entity resolution + review candidates
  graph.py      NetworkX knowledge graph, paths, ego networks
  analytics.py  rankings, profiles, HHI, centrality, communities
  redflags.py   integrity indicators + risk roll-up
  export.py     GraphML / GEXF / JSON / Neo4j CSV / HTML
  cli.py        `dkg` command
tools/make_sample.py   generator for the synthetic sample
tests/                 pytest suite (offline)
```
