"""
Map a Dataverse harvest (dataverse_harvest.Harvest) to DCAT-AP-NL 3.0 RDF,
the second of the two vocabularies NDE's "Requirements for Datasets"
accepts (https://docs.nde.nl/requirements-datasets/#rdf). schema_mapper.py
maps the same harvest to schema.org; both mint the same dataset, file,
creator and contact IRIs, so the two graphs describe the same subjects.

Dataverse.nl doesn't offer a DCAT export itself (its /api/info/exportFormats
lists DDI, DataCite, Dublin Core, schema.org, OAI-ORE and Croissant only),
so everything here is built from the native-API JSON:

  - Every file in the dataset's latest version is a dcat:Distribution.
    Public files get dcat:downloadURL (and the same dcat:accessURL);
    restricted ones get only an accessURL pointing at the DOI landing
    page, where access can be requested, plus dct:accessRights RESTRICTED.
    Media type, byte size, issue date and checksum (spdx:Checksum, as
    DCAT 3 recommends) come straight from Dataverse's file metadata.
  - DCAT-AP-NL puts dct:license on distributions rather than the dataset,
    so the dataset's licence is copied onto each of them. A dataset with
    no files at all gets a single landing-page distribution (accessURL =
    the DOI, text/html) so its licence still has somewhere to live.
  - Dataverse subjects become dcat:theme from the EU data-theme list where
    there's a sensible match (SUBJECT_TO_THEME); every subject and keyword
    is also kept as dcat:keyword.
  - Publications are dct:isReferencedBy only when Dataverse records a URL
    or DOI for them -- DCAT expects a resource there, and a bare citation
    string isn't one.

Not carried over from the schema.org graph, for lack of a DCAT-AP property:
creator/contact affiliations, subtitle, kindOfData and IISG's own
nativeViewer link. Gaps NDE will flag (see report.txt): datasets without a
machine-readable licence leave their distributions without dct:license,
which becomes a hard requirement in NDE's v2.0 rules (from 2027-05-03).
Dataverse's public API redacts most contact emails, so those contact
points get IISG's functional address (FALLBACK_CONTACT_EMAIL) instead.
"""

import re

from rdflib import Graph, Literal, Namespace, URIRef
from rdflib.namespace import DCAT, DCTERMS, FOAF, RDF, XSD

from dataverse_harvest import (
    BASE_URL, FALLBACK_CONTACT_EMAIL, PUBLISHER_NAME, PUBLISHER_URI,
    content_languages, contact_iri, creator_iri, datafile_url, dataset_iri,
    field, file_iri, normalize_license, sub,
)

SPDX = Namespace("http://spdx.org/rdf/terms#")
LOCN = Namespace("http://www.w3.org/ns/locn#")
VCARD = Namespace("http://www.w3.org/2006/vcard/ns#")
# DCAT 3 term; rdflib's DCAT namespace is the closed DCAT 2 one
DCAT_VERSION = URIRef("http://www.w3.org/ns/dcat#version")

PUBLISHER_IRI = URIRef(PUBLISHER_URI)

IANA_MEDIA_TYPE = "https://www.iana.org/assignments/media-types/"
EU_LANGUAGE = Namespace("http://publications.europa.eu/resource/authority/language/")
EU_ACCESS_RIGHT = Namespace("http://publications.europa.eu/resource/authority/access-right/")
EU_DATA_THEME = Namespace("http://publications.europa.eu/resource/authority/data-theme/")
EU_FILE_TYPE = Namespace("http://publications.europa.eu/resource/authority/file-type/")

# IANA-registered archive types -> EU file type
COMPRESSED_FORMAT = {"application/zip": "ZIP", "application/gzip": "GZIP"}

BCP47_TO_EU_LANGUAGE = {
    "en": "ENG", "nl": "NLD", "de": "DEU", "fr": "FRA",
    "ru": "RUS", "es": "SPA", "it": "ITA", "pt": "POR",
}

# Dataverse's fixed subject list -> EU data themes. Arts and Humanities lands
# on EDUC ("Education, culture and sport"), the theme NDE's Dataset Register
# assigns to heritage datasets by default anyway.
SUBJECT_TO_THEME = {
    "Agricultural Sciences": "AGRI",
    "Arts and Humanities": "EDUC",
    "Business and Management": "ECON",
    "Earth and Environmental Sciences": "ENVI",
    "Law": "JUST",
    "Medicine, Health and Life Sciences": "HEAL",
    "Social Sciences": "SOCI",
    "Astronomy and Astrophysics": "TECH",
    "Chemistry": "TECH",
    "Computer and Information Science": "TECH",
    "Engineering": "TECH",
    "Mathematical Sciences": "TECH",
    "Physics": "TECH",
}

CHECKSUM_ALGORITHM = {
    "MD5": SPDX.checksumAlgorithm_md5,
    "SHA-1": SPDX.checksumAlgorithm_sha1,
    "SHA-256": SPDX.checksumAlgorithm_sha256,
    "SHA-512": SPDX.checksumAlgorithm_sha512,
}

DOI_PREFIX_RE = re.compile(r"^(https?://(dx\.)?doi\.org/|doi:)", re.IGNORECASE)
MEDIA_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$")


def typed_date(value):
    """Dataverse coverage dates are free-ish text: type the ISO 8601 shapes
    that actually occur (year, year-month, full date), None otherwise."""
    v = value.strip()
    for pattern, datatype in ((r"\d{4}", XSD.gYear), (r"\d{4}-\d{2}", XSD.gYearMonth), (r"\d{4}-\d{2}-\d{2}", XSD.date)):
        if re.fullmatch(pattern, v):
            return Literal(v, datatype=datatype)
    return None


def media_type_iri(content_type):
    mt = content_type.split(";", 1)[0].strip().lower()
    return URIRef(IANA_MEDIA_TYPE + mt) if MEDIA_TYPE_RE.match(mt) else None


def publication_iri(p):
    url = sub(p, "publicationURL")
    if url and url.startswith(("http://", "https://")):
        return URIRef(url)
    id_type, id_number = sub(p, "publicationIDType"), sub(p, "publicationIDNumber")
    if id_type == "doi" and id_number:
        return URIRef("https://doi.org/" + DOI_PREFIX_RE.sub("", id_number.strip()))
    return None


class DcatGraphBuilder:
    def __init__(self, lang):
        self.g = Graph()
        self.g.bind("dcat", DCAT)
        self.g.bind("dct", DCTERMS)
        self.g.bind("foaf", FOAF)
        self.g.bind("vcard", VCARD)
        self.g.bind("spdx", SPDX)
        self.g.bind("locn", LOCN)
        self.lang = lang
        self.dataverse_cache = {}
        self.persons = set()
        self.report = {
            "processed": 0,
            "errors": [],
            "landing_page_distribution": [],
            "distributions_without_license": 0,
            "contacts_given_fallback_email": 0,
            "citations_without_iri": 0,
            "unknown_media_type": {},
            "unregistered_media_type": {},
            "unknown_checksum_algorithm": {},
            "untyped_temporal": [],
        }

    def top_catalog(self, alias):
        catalog = URIRef(f"{BASE_URL}/dataverse/{alias}")
        self.g.add((catalog, RDF.type, DCAT.Catalog))
        self.g.add((catalog, DCTERMS.title, Literal(f"{PUBLISHER_NAME} Dataverse Collection", lang=self.lang)))
        self.g.add((catalog, DCTERMS.description, Literal(
            "Research datasets published by the KNAW Humanities Cluster and its constituent "
            "institutes on the DataverseNL platform, spanning demographic, social and "
            "economic history.", lang=self.lang)))
        self.g.add((catalog, DCTERMS.publisher, PUBLISHER_IRI))
        self.g.add((PUBLISHER_IRI, RDF.type, FOAF.Organization))
        self.g.add((PUBLISHER_IRI, FOAF.name, Literal(PUBLISHER_NAME, lang=self.lang)))
        return catalog

    def add_dataverse_chain(self, chain, top_catalog):
        """Sub-collections as dcat:Catalogs nested via dcat:catalog /
        dct:isPartOf; returns them closest-to-dataset first."""
        catalogs = []
        prev = top_catalog
        for d in reversed(chain):
            cid = d["id"]
            if cid in self.dataverse_cache:
                catalog = self.dataverse_cache[cid]
            else:
                catalog = URIRef(f"{BASE_URL}/dataverse/{d['alias']}")
                self.g.add((catalog, RDF.type, DCAT.Catalog))
                self.g.add((catalog, DCTERMS.title, Literal(d.get("name") or d["alias"], lang=self.lang)))
                self.g.add((catalog, DCTERMS.publisher, PUBLISHER_IRI))
                self.dataverse_cache[cid] = catalog
            self.g.add((catalog, DCTERMS.isPartOf, prev))
            self.g.add((prev, DCAT.catalog, catalog))
            prev = catalog
            catalogs.append(catalog)
        catalogs.reverse()
        return catalogs

    def add_distribution(self, dist, title, access_url, license_uri, access_right):
        self.g.add((dist, RDF.type, DCAT.Distribution))
        if title:
            self.g.add((dist, DCTERMS.title, Literal(title)))
        self.g.add((dist, DCAT.accessURL, access_url))
        self.g.add((dist, DCTERMS.accessRights, access_right))
        if license_uri:
            self.g.add((dist, DCTERMS.license, URIRef(license_uri)))
        else:
            self.report["distributions_without_license"] += 1

    def add_dataset(self, data, catalogs, top_catalog):
        pid = data["persistentUrl"]
        ds = URIRef(dataset_iri(data))
        landing_page = URIRef(pid)

        lv = data["latestVersion"]
        blocks = lv["metadataBlocks"]
        citation = blocks.get("citation", {}).get("fields", [])

        lang_codes = content_languages(citation)
        lang = lang_codes[0] if lang_codes else self.lang

        self.g.add((ds, RDF.type, DCAT.Dataset))
        self.g.add((ds, DCTERMS.identifier, Literal(pid)))
        self.g.add((ds, DCAT.landingPage, landing_page))
        for code in lang_codes:
            self.g.add((ds, DCTERMS.language, EU_LANGUAGE[BCP47_TO_EU_LANGUAGE[code]]))

        for cat in [top_catalog, *catalogs]:
            self.g.add((ds, DCTERMS.isPartOf, cat))
            self.g.add((cat, DCAT.dataset, ds))

        title = field(citation, "title") or data.get("identifier", pid)
        self.g.add((ds, DCTERMS.title, Literal(title, lang=lang)))

        descriptions = field(citation, "dsDescription") or []
        desc_text = "\n\n".join(
            sub(d, "dsDescriptionValue") for d in descriptions if sub(d, "dsDescriptionValue")
        )
        if desc_text:
            self.g.add((ds, DCTERMS.description, Literal(desc_text, lang=lang)))

        self.g.add((ds, DCTERMS.publisher, PUBLISHER_IRI))

        if data.get("publicationDate"):
            self.g.add((ds, DCTERMS.issued, Literal(data["publicationDate"], datatype=XSD.date)))
        if lv.get("lastUpdateTime"):
            self.g.add((ds, DCTERMS.modified, Literal(lv["lastUpdateTime"], datatype=XSD.dateTime)))
        date_deposit = field(citation, "dateOfDeposit") or data.get("publicationDate")
        if date_deposit:
            self.g.add((ds, DCTERMS.created, Literal(date_deposit, datatype=XSD.date)))
        if lv.get("versionNumber") is not None:
            self.g.add((ds, DCAT_VERSION, Literal(f"{lv['versionNumber']}.{lv.get('versionMinorNumber', 0)}")))

        for subject in field(citation, "subject") or []:
            self.g.add((ds, DCAT.keyword, Literal(subject, lang="en")))
            if subject in SUBJECT_TO_THEME:
                self.g.add((ds, DCAT.theme, EU_DATA_THEME[SUBJECT_TO_THEME[subject]]))
        for kw in field(citation, "keyword") or []:
            text = sub(kw, "keywordValue")
            if text:
                self.g.add((ds, DCAT.keyword, Literal(text, lang=lang)))

        for p in field(citation, "publication") or []:
            if not sub(p, "publicationCitation") and not sub(p, "publicationURL"):
                continue
            ref = publication_iri(p)
            if ref:
                self.g.add((ds, DCTERMS.isReferencedBy, ref))
            else:
                self.report["citations_without_iri"] += 1

        geo = blocks.get("geospatial", {}).get("fields", [])
        for i, c in enumerate(field(geo, "geographicCoverage") or []):
            country = sub(c, "country")
            if country:
                place = URIRef(f"{ds}#place-{i}")
                self.g.add((place, RDF.type, DCTERMS.Location))
                self.g.add((place, LOCN.geographicName, Literal(country, lang=lang)))
                self.g.add((ds, DCTERMS.spatial, place))

        for i, tp in enumerate(field(citation, "timePeriodCovered") or []):
            tstart, tend = sub(tp, "timePeriodCoveredStart"), sub(tp, "timePeriodCoveredEnd")
            if not (tstart or tend):
                continue
            period = URIRef(f"{ds}#period-{i}")
            self.g.add((period, RDF.type, DCTERMS.PeriodOfTime))
            for value, prop in ((tstart, DCAT.startDate), (tend, DCAT.endDate)):
                if not value:
                    continue
                typed = typed_date(value)
                if typed is None:
                    self.report["untyped_temporal"].append(f"{pid}: {value!r}")
                    typed = Literal(value)
                self.g.add((period, prop, typed))
            self.g.add((ds, DCTERMS.temporal, period))

        for a in field(citation, "author") or []:
            name = sub(a, "authorName")
            if not name:
                continue
            person = URIRef(creator_iri(ds, a)[0])
            if person not in self.persons:
                # an ORCID-identified person is spelled differently across
                # datasets; NDE allows one name per language, so keep the first
                self.persons.add(person)
                self.g.add((person, RDF.type, FOAF.Person))
                self.g.add((person, FOAF.name, Literal(name, lang=lang)))
            self.g.add((ds, DCTERMS.creator, person))

        for c in field(citation, "datasetContact") or []:
            name = sub(c, "datasetContactName")
            email = sub(c, "datasetContactEmail")
            if not name and not email:
                continue
            contact = URIRef(contact_iri(ds, name, email))
            if not email:
                email = FALLBACK_CONTACT_EMAIL
                self.report["contacts_given_fallback_email"] += 1
            self.g.add((contact, RDF.type, VCARD.Kind))
            if name:
                self.g.add((contact, VCARD.fn, Literal(name, lang=lang)))
            self.g.add((contact, VCARD.hasEmail, URIRef(f"mailto:{email.strip()}")))
            self.g.add((ds, DCAT.contactPoint, contact))

        license_uri = normalize_license(lv.get("license"))
        any_public, any_restricted = False, False
        for f in lv.get("files", []):
            df = f.get("dataFile", {})
            fid = df.get("id")
            if fid is None:
                continue
            restricted = f.get("restricted", False)
            any_public, any_restricted = any_public or not restricted, any_restricted or restricted
            dist = URIRef(file_iri(ds, fid))
            self.g.add((ds, DCAT.distribution, dist))
            if restricted:
                self.add_distribution(dist, df.get("filename") or f.get("label"), landing_page,
                                      license_uri, EU_ACCESS_RIGHT.RESTRICTED)
            else:
                url = URIRef(datafile_url(fid))
                self.add_distribution(dist, df.get("filename") or f.get("label"), url,
                                      license_uri, EU_ACCESS_RIGHT.PUBLIC)
                self.g.add((dist, DCAT.downloadURL, url))
            description = df.get("description") or f.get("description")
            if description:
                self.g.add((dist, DCTERMS.description, Literal(description)))
            if df.get("contentType") in COMPRESSED_FORMAT:
                # NDE wants compression in dcat:compressFormat; Dataverse doesn't
                # say what's inside the archive, so dct:format names the archive
                # type to still give the distribution a format.
                self.g.add((dist, DCAT.compressFormat, URIRef(IANA_MEDIA_TYPE + df["contentType"])))
                self.g.add((dist, DCTERMS.format, EU_FILE_TYPE[COMPRESSED_FORMAT[df["contentType"]]]))
            elif df.get("contentType"):
                mt = media_type_iri(df["contentType"])
                if mt:
                    self.g.add((dist, DCAT.mediaType, mt))
                    if "/x-" in mt:
                        self.report["unregistered_media_type"][df["contentType"]] = \
                            self.report["unregistered_media_type"].get(df["contentType"], 0) + 1
                else:
                    self.report["unknown_media_type"][df["contentType"]] = \
                        self.report["unknown_media_type"].get(df["contentType"], 0) + 1
            if df.get("filesize") is not None:
                self.g.add((dist, DCAT.byteSize, Literal(df["filesize"], datatype=XSD.nonNegativeInteger)))
            issued = df.get("publicationDate") or df.get("creationDate")
            if issued:
                self.g.add((dist, DCTERMS.issued, Literal(issued, datatype=XSD.date)))
            checksum = df.get("checksum") or {}
            if checksum.get("value"):
                algorithm = CHECKSUM_ALGORITHM.get(checksum.get("type"))
                if algorithm:
                    node = URIRef(f"{dist}-checksum")
                    self.g.add((node, RDF.type, SPDX.Checksum))
                    self.g.add((node, SPDX.algorithm, algorithm))
                    self.g.add((node, SPDX.checksumValue, Literal(checksum["value"], datatype=XSD.hexBinary)))
                    self.g.add((dist, SPDX.checksum, node))
                else:
                    t = checksum.get("type")
                    self.report["unknown_checksum_algorithm"][t] = self.report["unknown_checksum_algorithm"].get(t, 0) + 1

        if not any_public and not any_restricted:
            dist = URIRef(f"{ds}#landing-page")
            self.add_distribution(dist, "Landing page", landing_page, license_uri, EU_ACCESS_RIGHT.PUBLIC)
            self.g.add((dist, DCAT.mediaType, URIRef(IANA_MEDIA_TYPE + "text/html")))
            self.g.add((ds, DCAT.distribution, dist))
            self.report["landing_page_distribution"].append(pid)

        access = EU_ACCESS_RIGHT.RESTRICTED if any_restricted else EU_ACCESS_RIGHT.PUBLIC
        self.g.add((ds, DCTERMS.accessRights, access))

        self.report["processed"] += 1


def build_graph(harvest, lang):
    """-> (rdflib.Graph, report dict) for the whole harvest."""
    builder = DcatGraphBuilder(lang)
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
