"""
Shared harvest for the KNAW-HuC collection on Dataverse.nl: everything both
RDF mappers (schema_mapper.py, dcat_mapper.py) need, fetched once.

Uses the standard Dataverse REST API (Search API + native dataset API,
see https://guides.dataverse.org/en/6.2/api/) with the API key sent as
X-Dataverse-key. Nothing more than that: no browser, no scraping.

A harvest is saved to RAW_DIR as plain JSON -- manifest.json (dataset
listing, collection hierarchy, fetch errors) plus one native-API response
per dataset under datasets/ -- so the mappers can be re-run against it
offline (dataverse_to_rdf.py --from-raw) without touching dataverse.nl.
The ROR lookups made while mapping are cached alongside it (ror-cache.json)
for the same reason.

Also holds the helpers that decide identity -- dataset, creator and
contact IRIs -- so both mappers mint exactly the same IRIs for the same
Dataverse record, and the two output graphs line up subject-for-subject.

Author affiliations are resolved to a canonical ROR (Research Organization
Registry) organization wherever possible -- a direct ROR URI in the field,
a hand-curated alias for KNAW-HuC's own constituent institutes, or a live
match against ROR's affiliation-matching API, in that order. Whatever
doesn't resolve falls back to a locally-minted IRI, which each mapper
counts in report.txt -- these are genuine Dataverse metadata gaps, tracked
as issues at https://github.com/knaw-iisg/metadata-quality.
"""

import hashlib
import json
import re
import sys
import time
from collections import namedtuple
from pathlib import Path

import requests

BASE_URL = "https://dataverse.nl"
DEFAULT_ALIAS = "KNAW-HuC"
REQUEST_DELAY = 0.2  # seconds between per-dataset API calls, be polite
RAW_DIR = Path(__file__).resolve().parent / "data" / "raw" / "knaw-huc"

PUBLISHER_URI = "https://huc.knaw.nl/"
PUBLISHER_NAME = "KNAW Humanities Cluster"
# for contacts whose email Dataverse redacts (NDE requires one per contact point)
FALLBACK_CONTACT_EMAIL = "data@iisg.nl"

IISG_ID_BASE = "https://iisg.amsterdam/id/dataset/"

CC_LICENSES = {
    "CC0-1.0": "https://creativecommons.org/publicdomain/zero/1.0/",
    "CC-BY-4.0": "https://creativecommons.org/licenses/by/4.0/",
    "CC-BY-SA-4.0": "https://creativecommons.org/licenses/by-sa/4.0/",
    "CC-BY-NC-4.0": "https://creativecommons.org/licenses/by-nc/4.0/",
    "CC-BY-ND-4.0": "https://creativecommons.org/licenses/by-nd/4.0/",
    "CC-BY-NC-SA-4.0": "https://creativecommons.org/licenses/by-nc-sa/4.0/",
    "CC-BY-NC-ND-4.0": "https://creativecommons.org/licenses/by-nc-nd/4.0/",
}

ID_SCHEME_URI = {
    "ORCID": "https://orcid.org/{}",
    "ISNI": "https://isni.org/isni/{}",
    "VIAF": "https://viaf.org/viaf/{}",
    "GND": "https://d-nb.info/gnd/{}",
}

LANG_TO_BCP47 = {
    "english": "en", "dutch": "nl", "german": "de", "french": "fr",
    "russian": "ru", "spanish": "es", "italian": "it", "portuguese": "pt",
}

ROR_API = "https://api.ror.org/v2/organizations"
ROR_URL_RE = re.compile(r"^https?://ror\.org/([0-9a-z]+)/?$", re.IGNORECASE)

# KNAW-HuC's own constituent institutes: hand-curated because ROR's affiliation
# matcher is deliberately conservative and won't confidently resolve common
# abbreviations/typos ("IISG", "Huygens Insitute") that make up a large share
# of this collection's author affiliations. Everything else falls through to
# the live ROR affiliation-matching API.
KNOWN_ROR_ALIASES = {
    "huygens": "https://ror.org/04x6kq749",
    "huygens ing": "https://ror.org/04x6kq749",
    "huygens institute": "https://ror.org/04x6kq749",
    "huygens insitute": "https://ror.org/04x6kq749",
    "huygens instituut": "https://ror.org/04x6kq749",
    "huygens.knaw.nl": "https://ror.org/04x6kq749",
    "huygens institute for the history and culture of the netherlands": "https://ror.org/04x6kq749",
    "huygens institute for history and culture of the netherlands": "https://ror.org/04x6kq749",
    "iisg": "https://ror.org/05dq4pp56",
    "iish": "https://ror.org/05dq4pp56",
    "international institute of social history": "https://ror.org/05dq4pp56",
    "meertens": "https://ror.org/05kaxyq51",
    "meertens institute": "https://ror.org/05kaxyq51",
    "meertens instituut": "https://ror.org/05kaxyq51",
    "dans": "https://ror.org/008pnp284",
    "dans-knaw": "https://ror.org/008pnp284",
    "data archiving and networked services": "https://ror.org/008pnp284",
    "knaw": "https://ror.org/043c0p156",
    "royal netherlands academy of arts and sciences": "https://ror.org/043c0p156",
    # the cluster itself has no distinct ROR (only parent KNAW does) --
    # point these at the same huc.knaw.nl node used for the publisher.
    "knaw humanities cluster": PUBLISHER_URI,
    "knaw-huc": PUBLISHER_URI,
    "humanities cluster": PUBLISHER_URI,
    "huc-di": PUBLISHER_URI,
}


# --- ROR (Research Organization Registry) client -----------------------------

def ror_canonical_name(cache, ror_uri):
    if ror_uri not in cache:
        ror_id = ror_uri.rstrip("/").rsplit("/", 1)[-1]
        name = None
        try:
            r = requests.get(f"{ROR_API}/{ror_id}", timeout=15)
            if r.status_code == 200:
                names = r.json().get("names", [])
                name = next((n["value"] for n in names if "ror_display" in n.get("types", [])), None)
        except requests.RequestException:
            pass
        cache[ror_uri] = name
    return cache[ror_uri]


def ror_match_affiliation(cache, text):
    if text not in cache:
        result = None
        try:
            r = requests.get(ROR_API, params={"affiliation": text}, timeout=15)
            if r.status_code == 200:
                chosen = next((it for it in r.json().get("items", []) if it.get("chosen")), None)
                if chosen:
                    org = chosen["organization"]
                    name = next(
                        (n["value"] for n in org["names"] if "ror_display" in n.get("types", [])),
                        org["id"],
                    )
                    result = (org["id"], name)
        except requests.RequestException:
            pass
        cache[text] = result
    return cache[text]


# uri: the org's IRI; name: its display name; alt_name: the raw Dataverse
# string when it differs from the display name; resolved: False for the
# locally-minted fallback.
Org = namedtuple("Org", "uri name alt_name resolved")


class AffiliationResolver:
    """Free-text Dataverse affiliation -> Org. Caches every ROR lookup, and
    persists them to cache_path (save) so a --from-raw re-run, which passes
    reuse=True to start from that file, stays offline."""

    def __init__(self, cache_path, reuse=False):
        self.cache_path = cache_path
        self.ror_id_cache = {}
        self.ror_affil_cache = {}
        if reuse and cache_path.exists():
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            self.ror_id_cache = cached["ror_id"]
            self.ror_affil_cache = {k: tuple(v) if v else None for k, v in cached["ror_affiliation"].items()}

    def save(self):
        self.cache_path.write_text(json.dumps(
            {"ror_id": self.ror_id_cache, "ror_affiliation": self.ror_affil_cache},
            ensure_ascii=False, indent=1), encoding="utf-8")

    def resolve(self, raw_name):
        if not raw_name:
            return None
        name = raw_name.strip()
        norm = name.lower()

        ror_url = ROR_URL_RE.match(name)
        if ror_url:
            uri = f"https://ror.org/{ror_url.group(1)}"
            return Org(uri, ror_canonical_name(self.ror_id_cache, uri) or uri, None, True)

        if norm in KNOWN_ROR_ALIASES:
            uri = KNOWN_ROR_ALIASES[norm]
            display = ror_canonical_name(self.ror_id_cache, uri) if uri.startswith("https://ror.org/") else PUBLISHER_NAME
            return Org(uri, display or name, name, True)

        match = ror_match_affiliation(self.ror_affil_cache, name)
        if match:
            uri, display = match
            return Org(uri, display, name, True)

        slug = hashlib.sha1(name.encode("utf-8")).hexdigest()[:10]
        return Org(f"{BASE_URL}/dataverse/{DEFAULT_ALIAS}#org-{slug}", name, None, False)


# --- Dataverse REST API client ----------------------------------------------

def build_session(api_key=None):
    session = requests.Session()
    session.headers.update({"Accept": "application/json"})
    if api_key:
        session.headers.update({"X-Dataverse-key": api_key})
    return session


def http_get_json(session, url, params=None, retries=5, backoff=5, max_backoff=60):
    """retries=5 with exponential backoff (5s, 10s, 20s, 40s -- capped at
    max_backoff) rather than the original flat 3x/5s: a transient upstream
    500 (dataverse.nl's own API, not us) that outlasts ~10s used to crash
    the whole nightly run and leave the previous day's output in place
    until the next night. Also retries on a connection-level exception
    (timeout, DNS, refused), which previously wasn't caught at all --
    only an HTTP response reaching the status-code check below was."""
    for attempt in range(retries):
        try:
            r = session.get(url, params=params, timeout=60)
        except requests.exceptions.RequestException as e:
            if attempt < retries - 1:
                wait = min(backoff * (2 ** attempt), max_backoff)
                print(f"  [retry {attempt + 1}] {url} -> {e!r}, retrying in {wait}s", file=sys.stderr)
                time.sleep(wait)
                continue
            raise
        content_type = r.headers.get("content-type", "")
        if r.status_code == 200 and "json" in content_type:
            return r.json()
        if "text/html" in content_type and "Anubis" in r.text[:2000]:
            raise RuntimeError(
                f"Blocked by dataverse.nl's Anubis bot-check on {url} (status {r.status_code}). "
                "This is an edge-layer check in front of the whole site, not a Dataverse API "
                "permission issue -- an API key does not clear it. This will start working once "
                "this harvester's IP/user agent is allowlisted."
            )
        if attempt < retries - 1:
            wait = min(backoff * (2 ** attempt), max_backoff)
            print(f"  [retry {attempt + 1}] {url} -> {r.status_code}, retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)
            continue
        r.raise_for_status()
        raise RuntimeError(f"Non-JSON response from {url} (status {r.status_code})")


# --- Dataverse harvesting -----------------------------------------------------

def list_dataset_pids(session, alias, per_page=100, limit=None):
    # The search API's pagination windows can overlap as the index shifts
    # between requests, occasionally returning the same dataset on two
    # pages -- dedupe defensively rather than re-processing it twice.
    pids = []
    seen = set()
    start = 0
    while True:
        payload = http_get_json(session, f"{BASE_URL}/api/search", params={
            "q": "*", "subtree": alias, "type": "dataset", "per_page": per_page, "start": start,
        })["data"]
        items = payload["items"]
        for it in items:
            pid = it["global_id"]
            if pid in seen:
                continue
            seen.add(pid)
            pids.append({"pid": pid, "dv_alias": it.get("identifier_of_dataverse")})
            if limit and len(pids) >= limit:
                return pids
        start += per_page
        if start >= payload["total_count"] or not items:
            break
    return pids


def fetch_dataset(session, pid):
    return http_get_json(
        session, f"{BASE_URL}/api/datasets/:persistentId/",
        params={"persistentId": pid},
    )["data"]


def get_dataverse_info(session, cache, ident):
    if ident not in cache:
        cache[ident] = http_get_json(session, f"{BASE_URL}/api/dataverses/{ident}")["data"]
    return cache[ident]


def resolve_ancestor_chain(session, cache, alias, top_id, max_depth=12):
    """Dataverses from `alias` up to (not including) top_id, closest-first."""
    chain = []
    current, seen = alias, set()
    for _ in range(max_depth):
        if current in seen:
            break
        seen.add(current)
        d = get_dataverse_info(session, cache, current)
        if d["id"] == top_id:
            break
        chain.append(d)
        owner = d.get("ownerId")
        if owner is None:
            break
        current = owner
    return chain


class Harvest:
    """One snapshot of the collection, as the mappers consume it.

    datasets: [{"pid", "dv_alias", "data"}] in listing order, `data` being
        the native-API response (deaccessioned and failed ones excluded).
    chains: sub-collection alias -> its dataverse chain, closest-first (see
        resolve_ancestor_chain), [] when the hierarchy couldn't be resolved.
    errors / skipped_deaccessioned: pids, for report.txt.
    """

    def __init__(self, alias):
        self.alias = alias
        self.datasets = []
        self.chains = {}
        self.errors = []
        self.skipped_deaccessioned = []

    @staticmethod
    def _dataset_file(pid):
        return f"{re.sub(r'[^0-9A-Za-z.-]', '_', pid)}.json"

    def save(self, raw_dir):
        ds_dir = raw_dir / "datasets"
        ds_dir.mkdir(parents=True, exist_ok=True)
        for stale in ds_dir.glob("*.json"):
            stale.unlink()
        for entry in self.datasets:
            (ds_dir / self._dataset_file(entry["pid"])).write_text(
                json.dumps(entry["data"], ensure_ascii=False), encoding="utf-8")
        manifest = {
            "alias": self.alias,
            "harvested": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "datasets": [{"pid": e["pid"], "dv_alias": e["dv_alias"]} for e in self.datasets],
            "chains": self.chains,
            "errors": self.errors,
            "skipped_deaccessioned": self.skipped_deaccessioned,
        }
        (raw_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")

    @classmethod
    def load(cls, raw_dir):
        manifest = json.loads((raw_dir / "manifest.json").read_text(encoding="utf-8"))
        h = cls(manifest["alias"])
        h.chains = manifest["chains"]
        h.errors = manifest["errors"]
        h.skipped_deaccessioned = manifest["skipped_deaccessioned"]
        for e in manifest["datasets"]:
            data = json.loads((raw_dir / "datasets" / cls._dataset_file(e["pid"])).read_text(encoding="utf-8"))
            h.datasets.append({**e, "data": data})
        return h


def harvest(session, alias, limit=None):
    print(f"Listing datasets under '{alias}' ...")
    listing = list_dataset_pids(session, alias, limit=limit)
    print(f"Found {len(listing)} datasets to harvest.")

    h = Harvest(alias)
    dv_cache = {}
    top_id = get_dataverse_info(session, dv_cache, alias)["id"]
    unique_aliases = sorted({e["dv_alias"] for e in listing if e["dv_alias"]})
    print(f"Resolving collection hierarchy for {len(unique_aliases)} sub-collections ...")
    for sub_alias in unique_aliases:
        try:
            chain = resolve_ancestor_chain(session, dv_cache, sub_alias, top_id)
            h.chains[sub_alias] = [{k: d.get(k) for k in ("id", "alias", "name", "ownerId")} for d in chain]
        except Exception as e:
            print(f"  WARNING: could not resolve hierarchy for '{sub_alias}': {e}", file=sys.stderr)
            h.chains[sub_alias] = []

    for i, entry in enumerate(listing, 1):
        pid = entry["pid"]
        try:
            data = fetch_dataset(session, pid)
            if not data.get("latestVersion"):
                # Deaccessioned datasets are still indexed by search but have
                # no accessible version through this endpoint.
                h.skipped_deaccessioned.append(pid)
            else:
                h.datasets.append({**entry, "data": data})
        except Exception as e:
            print(f"  [{i}/{len(listing)}] ERROR on {pid}: {e}", file=sys.stderr)
            h.errors.append(f"{pid}: {e}")
        if i % 25 == 0 or i == len(listing):
            print(f"  [{i}/{len(listing)}] fetched")
        time.sleep(REQUEST_DELAY)
    return h


# --- Field helpers --------------------------------------------------------

def field(fields, name):
    for f in fields:
        if f["typeName"] == name:
            return f["value"]
    return None


def sub(item, name):
    v = item.get(name)
    return v["value"] if v else None


def normalize_license(license_block):
    if not license_block:
        return None
    rid = license_block.get("rightsIdentifier")
    if rid and rid in CC_LICENSES:
        return CC_LICENSES[rid]
    uri = license_block.get("uri")
    if uri:
        uri = uri.replace("http://", "https://", 1)
        # Dataverse serves CC IRIs without the trailing slash; NDE requires
        # the canonical form, which has one.
        if uri.startswith("https://creativecommons.org/") and not uri.endswith("/"):
            uri += "/"
        return uri
    return None


def content_languages(citation):
    """BCP 47 codes for the dataset's "Language" field, unrecognized values
    dropped. That field describes the dataset's content, not its metadata --
    but it's the only per-dataset language signal available, so the mappers
    use its first code for @lang tagging too."""
    return [
        LANG_TO_BCP47[v.strip().lower()] for v in (field(citation, "language") or [])
        if v.strip().lower() in LANG_TO_BCP47
    ]


# --- Identity (shared by both mappers) -------------------------------------

def dataset_iri(data):
    """The dataset's IRI, minted under iisg.amsterdam from the DOI suffix.
    IISG doesn't control dataverse.nl, so the DOI itself isn't the dataset's
    identity in these graphs -- it's kept only as an identifier/link."""
    pid = data["persistentUrl"]
    if not (data.get("protocol") == "doi" and data.get("authority") and data.get("identifier")):
        raise ValueError(f"non-DOI dataset, can't mint an IISG identifier: {pid}")
    return f"{IISG_ID_BASE}{data['authority']}{data.get('separator', '/')}{data['identifier']}"


def creator_iri(ds_iri, author):
    """(iri, kind) for a Dataverse author entry: kind is "authority" (ORCID/
    ISNI/VIAF/GND IRI), "malformed" (identifier present but unusable, e.g.
    spaces in an ISNI -- to be fixed in Dataverse, the way
    https://doi.org/10.34894/X0D9QQ's ISNI was) or "local" (no identifier,
    fragment IRI off the dataset). There's no safe automated way to match a
    bare name to the right individual, so that isn't attempted."""
    name = sub(author, "authorName")
    scheme = sub(author, "authorIdentifierScheme")
    ident = sub(author, "authorIdentifier")
    template = ID_SCHEME_URI.get(scheme) if scheme else None
    if template and ident and re.fullmatch(r"\S+", ident):
        # some depositors enter the full URL rather than the bare identifier
        return template.format(re.sub(r"^https?://\S+/", "", ident)), "authority"
    slug = hashlib.sha1(name.encode("utf-8")).hexdigest()[:10]
    return f"{ds_iri}#creator-{slug}", "malformed" if template and ident else "local"


def contact_iri(ds_iri, name, email):
    slug = hashlib.sha1((name or email).encode("utf-8")).hexdigest()[:10]
    return f"{ds_iri}#contact-{slug}"


def file_iri(ds_iri, file_id):
    return f"{ds_iri}#file-{file_id}"


def datafile_url(file_id):
    return f"{BASE_URL}/api/access/datafile/{file_id}"
