"""
Map a Dataverse harvest (dataverse_harvest.Harvest) to schema.org RDF
following the NDE "Requirements for Datasets" profile
(https://docs.nde.nl/requirements-datasets/), which is the NDE spec that
governs how to describe datasets in RDF (the sibling SCHEMA-AP-NDE profile
at https://docs.nde.nl/schema-profile/ covers heritage *objects* --
CreativeWork/Person/Place -- not dataset records, so it does not apply
here). dcat_mapper.py maps the same harvest to DCAT-AP-NL.

The dataset's DataCatalog membership walks the *full* Dataverse collection
hierarchy (via ownerId chains, not just the immediate parent dataverse),
and @lang tagging uses Dataverse's own per-dataset "Language" field when
set, falling back to --lang otherwise.

A dataset's "Contact" (Dataverse's datasetContact field) is emitted as
schema:contactPoint -> schema:ContactPoint, with its affiliation resolved
through the same ROR pipeline as authors. Dataverse's public API redacts
the contact email for most datasets (it's only used internally for the
"contact dataset owner" mail form), so where the API returns none,
schema:email falls back to IISG's functional address
(FALLBACK_CONTACT_EMAIL). Per-file schema:DataDownload also carries
iisg:checksumAlgorithm/iisg:checksumValue when Dataverse reports a
checksum -- kept as two properties rather than a single MD5-shaped one
since the algorithm varies per installation/file (observed both MD5 and
SHA-1 on this collection).

Known compliance gaps (see report.txt after a run):
  - schema:license is only emitted when Dataverse exposes a machine
    license URI; datasets published under free-text "termsOfUse" only
    are skipped and flagged in the report.
  - Creators without an ORCID/ISNI/VIAF/GND identifier get a locally
    minted fragment IRI rather than an authority-linked one.
  - schema:spatialCoverage is emitted as a plain-named Place, not linked
    to a GeoNames URI (Dataverse doesn't record one).
  - Each dataset's identity is minted under https://iisg.amsterdam/id/dataset/
    rather than the DOI, with the DOI kept only as the target of
    iisg:nativeViewer and schema:identifier. Resolving that IRI to
    RDF/HTML is handled by loading the dump into IISG's existing
    Triply/DRUID infrastructure (druid.datalegend.net, dataset
    IISG/iisg-kg), not by this pipeline.
"""

from rdflib import Graph, Literal, Namespace, URIRef
from rdflib.namespace import RDF, XSD, SDO

from dataverse_harvest import (
    BASE_URL, FALLBACK_CONTACT_EMAIL, PUBLISHER_NAME, PUBLISHER_URI,
    content_languages, contact_iri, creator_iri, datafile_url, dataset_iri,
    field, file_iri, normalize_license, sub,
)

PUBLISHER_IRI = URIRef(PUBLISHER_URI)

IISG_NATIVE_VIEWER = URIRef("https://iisg.amsterdam/vocab/nativeViewer")
IISG_CHECKSUM_ALGORITHM = URIRef("https://iisg.amsterdam/vocab/checksumAlgorithm")
IISG_CHECKSUM_VALUE = URIRef("https://iisg.amsterdam/vocab/checksumValue")

# DDI Discovery vocab, for the two standard Dataverse citation fields
# (kindOfData, subtitle) that don't have a schema.org equivalent.
DISCO = Namespace("http://rdf-vocabulary.ddialliance.org/discovery#")


class SchemaGraphBuilder:
    def __init__(self, lang, resolver):
        self.g = Graph()
        self.lang = lang
        self.resolver = resolver
        self.dataverse_cache = {}
        self.org_cache = {str(PUBLISHER_IRI): PUBLISHER_IRI}
        self.report = {
            "processed": 0,
            "errors": [],
            "missing_license": [],
            "malformed_identifier": [],
            "no_creator_id": 0,
            "no_description": [],
            "unresolved_affiliation": {},
            "contacts_given_fallback_email": 0,
        }

    def top_catalog(self, alias):
        catalog = URIRef(f"{BASE_URL}/dataverse/{alias}")
        self.g.add((catalog, RDF.type, SDO.DataCatalog))
        self.g.add((catalog, SDO.name, Literal(f"{PUBLISHER_NAME} Dataverse Collection", lang=self.lang)))
        self.g.add((catalog, SDO.description, Literal(
            "Research datasets published by the KNAW Humanities Cluster and its constituent "
            "institutes on the DataverseNL platform, spanning demographic, social and "
            "economic history.", lang=self.lang)))
        self.g.add((catalog, SDO.publisher, PUBLISHER_IRI))
        self.g.add((PUBLISHER_IRI, RDF.type, SDO.Organization))
        self.g.add((PUBLISHER_IRI, SDO.name, Literal(PUBLISHER_NAME, lang=self.lang)))
        return catalog

    def add_dataverse_chain(self, chain, top_catalog):
        """chain: dataverse info dicts, closest-to-dataset first (see
        resolve_ancestor_chain). Returns their DataCatalog URIRefs, same
        order, with isPartOf links up to top_catalog already added."""
        catalogs = []
        prev = top_catalog
        for d in reversed(chain):  # build top-down so isPartOf chains correctly
            cid = d["id"]
            if cid in self.dataverse_cache:
                catalog = self.dataverse_cache[cid]
            else:
                catalog = URIRef(f"{BASE_URL}/dataverse/{d['alias']}")
                self.g.add((catalog, RDF.type, SDO.DataCatalog))
                self.g.add((catalog, SDO.name, Literal(d.get("name") or d["alias"], lang=self.lang)))
                self.dataverse_cache[cid] = catalog
            self.g.add((catalog, SDO.isPartOf, prev))
            prev = catalog
            catalogs.append(catalog)
        catalogs.reverse()
        return catalogs

    def org_node(self, raw_name, lang):
        org = self.resolver.resolve(raw_name)
        if org is None:
            return None
        if not org.resolved:
            self.report["unresolved_affiliation"][org.name] = self.report["unresolved_affiliation"].get(org.name, 0) + 1
        node = URIRef(org.uri)
        if org.uri not in self.org_cache:
            self.g.add((node, RDF.type, SDO.Organization))
            name_lang = "en" if org.uri.startswith("https://ror.org/") or org.uri == str(PUBLISHER_IRI) else lang
            self.g.add((node, SDO.name, Literal(org.name, lang=name_lang)))
            self.org_cache[org.uri] = node
        if org.alt_name and org.alt_name != org.name:
            self.g.add((node, SDO.alternateName, Literal(org.alt_name, lang=lang)))
        return node

    def add_dataset(self, data, catalogs, top_catalog):
        pid = data["persistentUrl"]
        ds = URIRef(dataset_iri(data))
        # nativeViewer is what the IISG site follows to link out to the record;
        # schema:identifier is the semantically-correct place to just record
        # the DOI as an identifier. Both point at the DOI -- redundant, but
        # each is read by a different consumer.
        self.g.add((ds, IISG_NATIVE_VIEWER, URIRef(pid)))
        self.g.add((ds, SDO.identifier, URIRef(pid)))

        lv = data["latestVersion"]
        blocks = lv["metadataBlocks"]
        citation = blocks.get("citation", {}).get("fields", [])

        lang_codes = content_languages(citation)
        lang = lang_codes[0] if lang_codes else self.lang
        for code in lang_codes:
            self.g.add((ds, SDO.inLanguage, Literal(code)))

        self.g.add((ds, RDF.type, SDO.Dataset))
        self.g.add((ds, SDO.includedInDataCatalog, top_catalog))
        self.g.add((top_catalog, SDO.dataset, ds))
        for cat in catalogs:
            self.g.add((ds, SDO.includedInDataCatalog, cat))
            self.g.add((cat, SDO.dataset, ds))

        title = field(citation, "title") or data.get("identifier", pid)
        self.g.add((ds, SDO.name, Literal(title, lang=lang)))

        subtitle = field(citation, "subtitle")
        if subtitle:
            self.g.add((ds, DISCO.subtitle, Literal(subtitle, lang=lang)))

        descriptions = field(citation, "dsDescription") or []
        desc_text = "\n\n".join(
            sub(d, "dsDescriptionValue") for d in descriptions if sub(d, "dsDescriptionValue")
        )
        if desc_text:
            self.g.add((ds, SDO.description, Literal(desc_text, lang=lang)))
        else:
            self.report["no_description"].append(pid)

        self.g.add((ds, SDO.publisher, PUBLISHER_IRI))

        license_uri = normalize_license(lv.get("license"))
        if license_uri:
            self.g.add((ds, SDO.license, URIRef(license_uri)))
        else:
            self.report["missing_license"].append(pid)

        if data.get("publicationDate"):
            self.g.add((ds, SDO.datePublished, Literal(data["publicationDate"], datatype=XSD.date)))
        if lv.get("lastUpdateTime"):
            self.g.add((ds, SDO.dateModified, Literal(lv["lastUpdateTime"], datatype=XSD.dateTime)))
        date_deposit = field(citation, "dateOfDeposit") or data.get("publicationDate")
        if date_deposit:
            self.g.add((ds, SDO.dateCreated, Literal(date_deposit, datatype=XSD.date)))
        if lv.get("versionNumber") is not None:
            self.g.add((ds, SDO.version, Literal(f"{lv['versionNumber']}.{lv.get('versionMinorNumber', 0)}")))

        for kw_source, sub_field in (("subject", None), ("keyword", "keywordValue")):
            values = field(citation, kw_source) or []
            for v in values:
                text = sub(v, sub_field) if sub_field else v
                if text:
                    self.g.add((ds, SDO.keywords, Literal(text)))

        for kind in field(citation, "kindOfData") or []:
            if kind:
                self.g.add((ds, DISCO.kindOfData, Literal(kind)))

        publication = field(citation, "publication") or []
        for p in publication:
            cite = sub(p, "publicationCitation")
            if cite:
                self.g.add((ds, SDO.citation, Literal(cite)))

        geo = blocks.get("geospatial", {}).get("fields", [])
        coverage = field(geo, "geographicCoverage") or []
        for i, c in enumerate(coverage):
            country = sub(c, "country")
            if country:
                place = URIRef(f"{ds}#place-{i}")
                self.g.add((place, RDF.type, SDO.Place))
                self.g.add((place, SDO.name, Literal(country, lang=lang)))
                self.g.add((ds, SDO.spatialCoverage, place))

        time_period = field(citation, "timePeriodCovered") or []
        for tp in time_period:
            tstart, tend = sub(tp, "timePeriodCoveredStart"), sub(tp, "timePeriodCoveredEnd")
            if tstart or tend:
                self.g.add((ds, SDO.temporalCoverage, Literal(f"{tstart or ''}/{tend or ''}")))

        authors = field(citation, "author") or []
        has_authority_id = False
        for a in authors:
            name = sub(a, "authorName")
            if not name:
                continue
            iri, kind = creator_iri(ds, a)
            if kind == "authority":
                has_authority_id = True
            elif kind == "malformed":
                self.report["malformed_identifier"].append(
                    f"{pid}: {name} ({sub(a, 'authorIdentifierScheme')} {sub(a, 'authorIdentifier')!r})")
            person = URIRef(iri)
            self.g.add((person, RDF.type, SDO.Person))
            self.g.add((person, SDO.name, Literal(name, lang=lang)))
            org = self.org_node(sub(a, "authorAffiliation"), lang)
            if org:
                self.g.add((person, SDO.affiliation, org))
            self.g.add((ds, SDO.creator, person))
        if authors and not has_authority_id:
            self.report["no_creator_id"] += 1

        contacts = field(citation, "datasetContact") or []
        for c in contacts:
            name = sub(c, "datasetContactName")
            email = sub(c, "datasetContactEmail")
            if not name and not email:
                continue
            contact = URIRef(contact_iri(ds, name, email))
            if not email:
                email = FALLBACK_CONTACT_EMAIL
                self.report["contacts_given_fallback_email"] += 1
            self.g.add((contact, RDF.type, SDO.ContactPoint))
            if name:
                self.g.add((contact, SDO.name, Literal(name, lang=lang)))
            self.g.add((contact, SDO.email, Literal(email)))
            org = self.org_node(sub(c, "datasetContactAffiliation"), lang)
            if org:
                self.g.add((contact, SDO.affiliation, org))
            self.g.add((ds, SDO.contactPoint, contact))

        files = lv.get("files", [])
        any_public, any_restricted = False, False
        for f in files:
            df = f.get("dataFile", {})
            fid = df.get("id")
            if fid is None:
                continue
            restricted = f.get("restricted", False)
            any_public, any_restricted = any_public or not restricted, any_restricted or restricted
            dl = URIRef(file_iri(ds, fid))
            self.g.add((dl, RDF.type, SDO.DataDownload))
            self.g.add((ds, SDO.distribution, dl))
            name = df.get("filename") or f.get("label")
            if name:
                self.g.add((dl, SDO.name, Literal(name)))
            if df.get("contentType"):
                self.g.add((dl, SDO.encodingFormat, Literal(df["contentType"])))
            if df.get("filesize") is not None:
                self.g.add((dl, SDO.contentSize, Literal(str(df["filesize"]))))
            checksum = df.get("checksum") or {}
            if checksum.get("value"):
                self.g.add((dl, IISG_CHECKSUM_VALUE, Literal(checksum["value"])))
                if checksum.get("type"):
                    self.g.add((dl, IISG_CHECKSUM_ALGORITHM, Literal(checksum["type"])))
            if not restricted:
                self.g.add((dl, SDO.contentUrl, URIRef(datafile_url(fid))))
            else:
                self.g.add((dl, SDO.isAccessibleForFree, Literal(False)))
        if files and not any_public and any_restricted:
            self.g.add((ds, SDO.isAccessibleForFree, Literal(False)))

        self.report["processed"] += 1


def build_graph(harvest, resolver, lang):
    """-> (rdflib.Graph, report dict) for the whole harvest."""
    builder = SchemaGraphBuilder(lang, resolver)
    top_catalog = builder.top_catalog(harvest.alias)
    alias_to_catalogs = {
        alias: builder.add_dataverse_chain(chain, top_catalog)
        for alias, chain in sorted(harvest.chains.items())
    }
    for entry in harvest.datasets:
        try:
            builder.add_dataset(entry["data"], alias_to_catalogs.get(entry["dv_alias"], []), top_catalog)
        except Exception as e:
            builder.report["errors"].append(f"{entry['pid']}: {e}")
    return builder.g, builder.report
