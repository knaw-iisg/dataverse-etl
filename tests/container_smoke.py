"""Exercise the CLI with a synthetic raw harvest, without network access."""
import subprocess
import sys
import tempfile
from pathlib import Path

from rdflib import Graph, URIRef
from rdflib.compare import isomorphic
from rdflib.namespace import RDF, SDO, DCAT

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dataverse_harvest import Harvest

with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    raw, output = root / "raw", root / "output"
    snapshot = Harvest("KNAW-HuC")
    snapshot.datasets.append({
        "pid": "doi:10.0000/TEST", "dv_alias": "KNAW-HuC",
        "data": {
            "persistentUrl": "https://doi.org/10.0000/TEST",
            "protocol": "doi", "authority": "10.0000", "identifier": "TEST",
            "latestVersion": {
                "metadataBlocks": {"citation": {"fields": [
                    {"typeName": "title", "value": "Synthetic container test"}
                ]}},
                "files": [],
            },
        },
    })
    snapshot.save(raw)
    command = [
        sys.executable, str(Path(__file__).resolve().parents[1] / "dataverse_to_rdf.py"),
        "--from-raw", "--raw-dir", str(raw), "--out-dir", str(output),
    ]
    subprocess.run(command, check=True)
    nt_path = root / "nt" / "data.nt"
    assert not nt_path.exists()
    subprocess.run([*command, "--out-nt", str(nt_path)], check=True)
    subject = URIRef("https://iisg.amsterdam/id/dataset/10.0000/TEST")
    for suffix, vocabulary in (("", SDO), (".dcat", DCAT)):
        stem = output / f"knaw-huc-dataverse{suffix}"
        turtle = Graph().parse(str(stem) + ".ttl", format="turtle")
        jsonld = Graph().parse(str(stem) + ".jsonld", format="json-ld")
        assert (subject, RDF.type, vocabulary.Dataset) in turtle
        assert isomorphic(turtle, jsonld), "Turtle and JSON-LD differ"
    # The optional export must preserve both complete RDF vocabularies.
    combined = Graph()
    for name in ("knaw-huc-dataverse.ttl", "knaw-huc-dataverse.dcat.ttl"):
        combined.parse(output / name, format="turtle")
    staged = Graph().parse(nt_path, format="nt")
    assert isomorphic(combined, staged)
    assert (subject, RDF.type, SDO.Dataset) in staged
    assert (subject, RDF.type, DCAT.Dataset) in staged
    report = (output / "report.txt").read_text()
    assert "datasets processed: 1\n" in report
    assert "datasets with fetch errors: 0\n" in report
    assert "datasets mapped: 1\n" in report
    print("Offline CLI smoke test passed (both vocabularies and serializations).")
