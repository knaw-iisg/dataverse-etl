"""
Harvest the KNAW-HuC collection on Dataverse.nl and publish it as RDF in
both vocabularies NDE's "Requirements for Datasets" accepts
(https://docs.nde.nl/requirements-datasets/#rdf):

  - schema.org  -> knaw-huc-dataverse.ttl / .jsonld       (schema_mapper.py)
  - DCAT-AP-NL  -> knaw-huc-dataverse.dcat.ttl / .jsonld  (dcat_mapper.py)

The harvest itself (dataverse_harvest.py) runs once and feeds both
mappers, so the two outputs always describe the same snapshot with the
same IRIs. It is also saved as raw JSON under data/raw/, and --from-raw
re-runs just the mappers against that, without touching dataverse.nl --
handy when only the mapping changed.

Meant to be run on a schedule (e.g. weekly via cron): each run re-harvests
the full collection and overwrites the output files, so each run is a
fresh snapshot rather than an incremental diff.

Setup:
    pip install -r requirements.txt
    export DATAVERSE_API_KEY=...   # or pass --api-key

See each module's docstring for its mapping decisions and known gaps.
"""

import argparse
import os
import sys
from pathlib import Path

import dcat_mapper
import schema_mapper
from dataverse_harvest import (
    DEFAULT_ALIAS, RAW_DIR, AffiliationResolver, Harvest, build_session, harvest,
)

DEFAULT_LANG = "en"
OUTPUT_DIR = Path(__file__).resolve().parent / "data" / "derived" / "knaw-huc"


def counted(items):
    return [f"{count:>3}x  {name!r}" for name, count in sorted(items.items(), key=lambda kv: -kv[1])]


def write_report(h, schema_report, dcat_report, path):
    lines = [
        f"datasets processed: {schema_report['processed']}",
        f"datasets with fetch errors: {len(h.errors) + len(schema_report['errors'])}",
        f"datasets skipped as deaccessioned: {len(h.skipped_deaccessioned)}",
        f"datasets missing a machine-readable license: {len(schema_report['missing_license'])}",
        f"datasets with no creator authority identifier (ORCID/ISNI/VIAF): {schema_report['no_creator_id']}",
        f"creator identifiers malformed at the source: {len(schema_report['malformed_identifier'])}",
        f"datasets with no description: {len(schema_report['no_description'])}",
        f"distinct author affiliations that didn't resolve to a ROR org: {len(schema_report['unresolved_affiliation'])}",
        "",
        "--- DCAT-AP-NL ---",
        f"datasets mapped: {dcat_report['processed']}",
        f"distributions without dct:license: {dcat_report['distributions_without_license']}",
        f"contact points given the fallback email (Dataverse redacted theirs): {dcat_report['contacts_given_fallback_email']}",
        f"publications without a URL/DOI (no dct:isReferencedBy): {dcat_report['citations_without_iri']}",
        f"datasets without files, given a landing-page distribution: {len(dcat_report['landing_page_distribution'])}",
        *(f"  {pid}" for pid in dcat_report["landing_page_distribution"]),
        "unrecognized file media types (no dcat:mediaType):",
        *(f"  {line}" for line in counted(dcat_report["unknown_media_type"])),
        "unregistered x- media types (an NDE violation from v2.0, fix in Dataverse):",
        *(f"  {line}" for line in counted(dcat_report["unregistered_media_type"])),
        "unrecognized checksum algorithms (no spdx:checksum):",
        *(f"  {line}" for line in counted(dcat_report["unknown_checksum_algorithm"])),
        "temporal coverage dates not in ISO 8601 shape (left untyped):",
        *(f"  {v}" for v in dcat_report["untyped_temporal"]),
        "",
        "--- errors ---",
        *h.errors,
        *schema_report["errors"],
        *(f"[dcat] {e}" for e in dcat_report["errors"] if e not in schema_report["errors"]),
        "",
        "--- missing license ---",
        *schema_report["missing_license"],
        "",
        "--- malformed identifier (fix in Dataverse) ---",
        *schema_report["malformed_identifier"],
        "",
        "--- unresolved affiliation, by frequency (not necessarily bad data -- some are genuinely small/obscure orgs) ---",
        *counted(schema_report["unresolved_affiliation"]),
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--alias", default=DEFAULT_ALIAS)
    parser.add_argument("--lang", default=DEFAULT_LANG)
    parser.add_argument("--limit", type=int, default=None, help="only harvest N datasets, for testing")
    parser.add_argument("--api-key", default=os.environ.get("DATAVERSE_API_KEY"),
                        help="Dataverse API token, for restricted metadata (or set DATAVERSE_API_KEY)")
    parser.add_argument("--out-dir", type=Path, default=OUTPUT_DIR)
    parser.add_argument("--out-nt", type=Path,
                        help="also write both vocabularies together as N-Triples to this file")
    parser.add_argument("--raw-dir", type=Path, default=RAW_DIR,
                        help="where the raw harvest is saved to / read from")
    parser.add_argument("--from-raw", action="store_true",
                        help="skip harvesting; re-map the raw harvest already in --raw-dir")
    args = parser.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    args.raw_dir.mkdir(parents=True, exist_ok=True)
    ror_cache = args.raw_dir / "ror-cache.json"

    if args.from_raw:
        h = Harvest.load(args.raw_dir)
        print(f"Loaded {len(h.datasets)} datasets from {args.raw_dir}")
    else:
        if not args.api_key:
            print("Warning: no API key given (--api-key or DATAVERSE_API_KEY) -- "
                  "restricted datasets will be skipped/incomplete.", file=sys.stderr)
        h = harvest(build_session(args.api_key), args.alias, limit=args.limit)
        h.save(args.raw_dir)
    # a fresh harvest also re-asks ROR, rather than trusting last run's answers
    resolver = AffiliationResolver(ror_cache, reuse=args.from_raw)

    print("Mapping to schema.org ...")
    schema_graph, schema_report = schema_mapper.build_graph(h, resolver, args.lang)
    resolver.save()
    print("Mapping to DCAT-AP-NL ...")
    dcat_graph, dcat_report = dcat_mapper.build_graph(h, args.lang)

    outputs = [
        (schema_graph, args.out_dir / "knaw-huc-dataverse.ttl", args.out_dir / "knaw-huc-dataverse.jsonld"),
        (dcat_graph, args.out_dir / "knaw-huc-dataverse.dcat.ttl", args.out_dir / "knaw-huc-dataverse.dcat.jsonld"),
    ]
    for graph, ttl_path, jsonld_path in outputs:
        graph.serialize(str(ttl_path), format="turtle")
        graph.serialize(str(jsonld_path), format="json-ld")
        print(f"Wrote {len(graph)} triples to:\n  {ttl_path}\n  {jsonld_path}")

    if args.out_nt is not None:
        args.out_nt.parent.mkdir(parents=True, exist_ok=True)
        combined = schema_graph + dcat_graph
        combined.serialize(str(args.out_nt), format="nt", encoding="utf-8")
        print(f"Wrote {len(combined)} triples to:\n  {args.out_nt}")

    report_path = args.out_dir / "report.txt"
    write_report(h, schema_report, dcat_report, report_path)
    print(f"Report: {report_path}")


if __name__ == "__main__":
    main()
