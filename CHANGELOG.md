# Changelog

## v1.2.0 — 2026-10-28

Adds a DCAT-AP-NL 3.0 output alongside the schema.org one — the second
vocabulary NDE's Requirements for Datasets accepts — and splits the
script so both are fed by a single harvest. The schema.org mapping is
moved as-is (output verified isomorphic before the two fixes below).

Two fixes in the shared code, so they affect both outputs:

- **CC licence IRIs get their trailing slash.** Dataverse serves e.g.
  `http://creativecommons.org/licenses/by-sa/4.0` without one, which NDE's
  validator rejects; 139 datasets affected.
- **ORCIDs entered as full URLs** no longer produce
  `https://orcid.org/https://orcid.org/…` creator IRIs — they now land on
  the same ORCID node as the bare-identifier form (26 author entries).

- **Shared harvest** (`dataverse_harvest.py`): API client, ROR
  resolution and the IRI-minting rules, used by both mappers. Each
  harvest is saved as raw JSON under `data/raw/knaw-huc/`, and
  `--from-raw` re-runs just the mappers against it, offline.
- **schema.org mapper** (`schema_mapper.py`): the former `GraphBuilder`,
  moved out of `dataverse_to_rdf.py` as-is.
- **DCAT-AP-NL mapper** (`dcat_mapper.py`), written to
  `knaw-huc-dataverse.dcat.ttl` (+ `.dcat.jsonld`): every file is a
  `dcat:Distribution` with media type, byte size, `spdx:Checksum` and the
  dataset's licence; restricted files get the DOI landing page as
  `dcat:accessURL` and `dct:accessRights` RESTRICTED; a dataset without
  files gets one landing-page distribution. Subjects map to EU data
  themes, languages to EU language IRIs, coverage to `dct:Location` /
  `dct:PeriodOfTime`, contacts to `vcard:Kind`.
- `report.txt` gains a DCAT-AP-NL section (distributions without a
  licence, contacts given the fallback email, unmapped media types, ...).
- **Contact email fallback** (both outputs): Dataverse's public API
  redacts the contact email for most datasets, which NDE requires, so
  those contact points now get IISG's functional address `data@iisg.nl`
  (433 contact points). The DCAT output now passes NDE's SHACL shapes
  without violations.

## v1.1.0 — 2026-09-21

Restores three fields dropped in the v1.0.0 rewrite, closing
[#2](https://github.com/knaw-iisg/dataverse-etl/issues/2). Additive only —
none of these touch dataset identity, authority resolution, or class
choices from v1.0.0.

- **Dataset contact**: `schema:contactPoint` → `schema:ContactPoint`
  (name, and email when Dataverse's API actually exposes one), with
  affiliation resolved through the same ROR pipeline as authors.
- **Per-file checksum**: `iisg:checksumAlgorithm` + `iisg:checksumValue`
  on each `schema:DataDownload`, modeled as two properties rather than an
  MD5-only one since the algorithm varies (both MD5 and SHA-1 observed on
  this collection).
- **`kindOfData` / `subtitle`**: standard Dataverse citation fields, now
  emitted as `discovery#kindOfData` / `discovery#subtitle` (DDI Discovery
  vocab, matching the vocab already used by the legacy export).

See `documents/changes_dataverse_rdf_migration_v1.md` for the full
old-vs-new data model comparison these changes follow up on.

## v1.0.0 — 2026-09-21

Initial NDE-aligned rewrite of the KNAW-HuC Dataverse harvester: DOI-based
dataset IRIs, ORCID-linked creators, ROR-resolved organizations, and
standard schema.org classes (`DataDownload`, `Place`, `DataCatalog`)
replacing the legacy IISG export's opaque numeric IDs, unauthenticated
free-text people/orgs, and custom vocabulary.
