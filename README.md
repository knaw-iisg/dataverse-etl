# KNAW-HuC Dataverse → NDE RDF

This project produces two related RDF graphs describing IISG/KNAW-HuC's
Dataverse holdings, following NDE's
[Requirements for Datasets](https://docs.nde.nl/requirements-datasets/).
The current collection is published in both vocabularies that spec
accepts: schema.org (`schema:Dataset` / `schema:DataCatalog`) and
DCAT-AP-NL 3.0 (`dcat:Dataset` / `dcat:Catalog`). Note: the *other* NDE
spec, [SCHEMA-AP-NDE](https://docs.nde.nl/schema-profile/), covers heritage
*objects* (CreativeWork/Person/Place), not dataset records — it doesn't
apply here.

## Public instance

This pipeline's output is merged with six others into a single public
knowledge graph, browsable at **https://kb.zijdeman.nl** and queryable
directly at **https://sparql.zijdeman.nl** (or via QLever's own query UI
at **https://kg.zijdeman.nl**) -- see
[iisg-kb-viewer](https://github.com/knaw-iisg/iisg-kb-viewer) and
[triplestore](https://github.com/knaw-iisg/triplestore).

## The two graphs, and how they relate

| | **1. Current collection** | **2. Legacy crosswalk** |
|---|---|---|
| Script | `dataverse_to_rdf.py` | `build_legacy_crosswalk.py` |
| Output | `data/derived/knaw-huc/knaw-huc-dataverse.ttl` (+ `.jsonld`) in schema.org, `knaw-huc-dataverse.dcat.ttl` (+ `.dcat.jsonld`) in DCAT-AP-NL | `legacy-crosswalk.trig` |
| Source | live [KNAW-HuC collection](https://dataverse.nl/dataverse/KNAW-HuC) on dataverse.nl, via the REST API | a static `.trig` export of IISG's old, now-retired Dataverse instance |
| Runs | weekly, on a schedule (fresh snapshot every time) | once, or again only if a new legacy export shows up |
| Dataset IRIs | `https://iisg.amsterdam/id/dataset/{DOI-suffix}` | `https://iisg.amsterdam/id/dataset/{old-numeric-id}` |

IISG used to run its own Dataverse instance, identified by sequential
numeric IDs and `hdl.handle.net` handles. That instance is gone — the
collection now lives on dataverse.nl under KNAW-HuC, identified by DOIs.
Graph 2 bridges the two: for each legacy dataset, it resolves its old
handle (live, via `hdl.handle.net`) to find the DOI it now redirects to,
then asserts `owl:sameAs` between the legacy IRI and graph 1's DOI-based
IRI for the same dataset — so anyone still holding a reference to the old
IDs can follow it through to the current record. Graph 2 is static once
built; it doesn't need re-running unless IISG produces a fresh export of
the old instance.

## Setup

```bash
pip install -r requirements.txt
```

## Creating graph 1: the current collection

```bash
export DATAVERSE_API_KEY=your-token   # optional, see below
python dataverse_to_rdf.py
```

The API key lets the harvest see restricted datasets' metadata; without
it, restricted datasets will be incomplete or skipped. Also writes
`report.txt` (counts processed, and known compliance gaps: missing
licenses, creators without an authority ID, contact points that got the
fallback email `data@iisg.nl` because Dataverse redacted theirs, etc.).

The run is one harvest feeding two mappers, so both vocabularies always
describe the same snapshot, with the same IRIs:

| Module | Does |
|---|---|
| `dataverse_harvest.py` | Dataverse API client, ROR affiliation resolution, the IRI-minting rules both mappers share; saves each harvest as raw JSON under `data/raw/knaw-huc/` |
| `schema_mapper.py` | harvest → schema.org (`knaw-huc-dataverse.ttl`) |
| `dcat_mapper.py` | harvest → DCAT-AP-NL (`knaw-huc-dataverse.dcat.ttl`): every file a `dcat:Distribution`, licence copied onto each, restricted files reachable via the DOI landing page |
| `dataverse_to_rdf.py` | the entry point: harvest once, run both mappers, write the report |

Dataverse.nl has no DCAT export of its own, which is why the DCAT side is
mapped here rather than harvested.

Useful flags: `--limit 10` for a quick test run, `--alias`/`--lang` to
target a different collection or default language, and `--from-raw` to
re-run only the mappers against the last saved harvest -- no requests to
dataverse.nl or ROR, so a mapping change can be tried in seconds.

Both outputs can be checked in NDE's
[Dataset Register validator](https://datasetregister.netwerkdigitaalerfgoed.nl/en/validate),
or locally against its SHACL shapes
(`https://datasetregister.netwerkdigitaalerfgoed.nl/api/shacl`) with
pyshacl.

To keep this graph current, schedule it weekly — each run re-harvests the
whole collection and overwrites the output, rather than diffing:

```
0 5 * * 1 cd /path/to/dataverse-etl && DATAVERSE_API_KEY=... /path/to/venv/bin/python dataverse_to_rdf.py >> harvest.log 2>&1
```

## Docker

```bash
# Build and run the offline CLI check for your local architecture:
docker build --target test .
docker build -t dataverse-etl .

# Save a fresh harvest and both RDF exports outside the container:
mkdir -p data
docker run --rm --user "$(id -u):$(id -g)" \
  -e DATAVERSE_API_KEY -v "$PWD/data:/data" dataverse-etl \
  --raw-dir /data/raw --out-dir /data/output

# Re-map that snapshot without contacting Dataverse or ROR:
docker run --rm --network none --user "$(id -u):$(id -g)" \
  -v "$PWD/data:/data" dataverse-etl \
  --from-raw --raw-dir /data/raw --out-dir /data/output
```

The image runs as UID/GID `10001:10001` by default. Mounted directories must
be writable by the selected user. Pass the optional `DATAVERSE_API_KEY`
through the runtime secret mechanism; do not put it in the image or command.
Explicit raw/output paths keep writes outside the application directory.
The image runs the existing current-collection CLI; it does not rebuild the
static legacy crosswalk.

After merging to `main`, push a version tag such as `v0.1.0`. GitHub Actions
builds and tests `linux/amd64` and `linux/arm64`, then publishes one multi-arch
image to `ghcr.io/knaw-iisg/dataverse-etl` with version, `sha-<commit>` and
`latest` tags. Publication uses `GITHUB_TOKEN`. Set the GHCR package visibility
to public for unauthenticated pulls. In a fork, the image uses the fork's owner.

Pushes to `ldmax/...` branches and manual workflow runs build and test without
publishing. Release tags must use `vMAJOR.MINOR.PATCH` and reference a commit
on `main`.

```bash
# Only after merge, using a new version:
git fetch origin
git tag v0.1.0 origin/main
git push origin v0.1.0
```

### Airflow execution

LDMax supplies scheduling, dataset selection, validation, publication and
QLever indexing. Configure its existing DAG with the image and the confirmed
LDMax dataset slug. Resolve `latest` once per run and reuse that image digest
for retries. No Airflow dependency is needed in this image.

The DAG overrides the container entry point with a complete command and
provides a writable `/work` directory. The following command adapts both
existing current-collection Turtle exports to the DAG's expected
`/work/output/data.nt`, preserving their RDF terms. It does not include the
separate static legacy crosswalk. Configure it as `sh`, `-ec`, and the script
below in the DAG's command array:

```sh
python /app/dataverse_to_rdf.py --raw-dir /work/raw --out-dir /work/output
python - <<'PYTHON'
from rdflib import Graph
from pathlib import Path
output = Path('/work/output')
graph = Graph()
for name in ('knaw-huc-dataverse.ttl', 'knaw-huc-dataverse.dcat.ttl'):
    graph.parse(output / name, format='turtle')
graph.serialize(output / 'data.nt', format='nt')
PYTHON
```

This is an execution example, not a deployed DAG configuration. Confirm the
dataset slug and runtime secret injection in LDMax before a live run. Keep
`report.txt` and raw snapshots available when diagnosing harvest results:
the existing CLI can report per-dataset errors while exiting successfully.
Container checks verify execution and RDF serialization, not harvest
completeness or NDE conformance. `--limit` produces a partial snapshot;
use LDMax's test-run mode for initial validation without publication.

## Creating graph 2: the legacy crosswalk

Only needed once (or again if you get a new export of the old instance).
Ask IISG for a `.trig(.gz)` export of the old
`https://iisg.amsterdam/graph/dataverse` graph, place it under
`data/source/` (gitignored), then:

```bash
python build_legacy_crosswalk.py --trig data/source/<export>.trig.gz
```

This makes ~369 live requests to `hdl.handle.net` to resolve each legacy
handle to its current DOI, so it takes a few minutes. Datasets it can't
resolve automatically are printed for manual follow-up — see
`build_legacy_crosswalk.py`'s module docstring for the handful already
resolved by hand.

## What this doesn't cover

Both scripts here only ever produce static files (`.ttl`/`.jsonld`/`.trig`)
— a bulk dump you load somewhere else. That satisfies NDE's core
requirement ("publishers *must* make their dataset descriptions available
in RDF"), but not two further things the spec recommends (*should*, not
*must*):

- **Resolvable per-dataset IRIs.** Every dataset here gets an identity
  like `https://iisg.amsterdam/id/dataset/10.34894/NQOASN`, but that URI
  isn't backed by a live web server in this project — visiting it
  resolves to nothing. (Each dataset's *DOI* does resolve, but to the
  Dataverse.nl landing page, not to this graph.)
- **A live SPARQL endpoint** over the data, so it can be queried instead
  of downloaded and loaded elsewhere first.

Neither gap is filled by this repo — it's covered by IISG's existing
Triply/DRUID infrastructure loading this dump, not by anything here.

See the module docstrings in `schema_mapper.py`, `dcat_mapper.py` and
`build_legacy_crosswalk.py` for the specific mapping decisions and known
gaps (license, creator identifiers, spatial coverage, ROR/affiliation
resolution, collection hierarchy).
