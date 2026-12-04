# Filter_RSS v12
# RSS_PRIVATE_CONFIG_PATCH_APPLIED
# Builds on v10 with correctness/perf fixes:
#   1. Curated HARD_REJECT_KEYWORDS pre-filter restored (saves Gemini calls).
#   2. postprocess_score_and_tier demotes tier only — never the score —
#      so above-threshold papers stay in RSS (recall preserved) while the
#      A_MUST_READ / briefing list is reserved for direct project hits.
#   3. Title normalization for Gemini response → input matching, so HTML
#      entities (<sub>, &amp; etc.) no longer cause papers to get stuck
#      in the pending queue forever.
#   4. lru_cache on og:image fetcher and a real Chrome User-Agent string,
#      so each article URL is fetched at most once per run and publishers
#      are less likely to 403.
#   5. Synthetic RSS-insert path now supports Atom and RDF feeds, not just
#      RSS 2.0. arXiv pending papers can now make it into the feed.
#   6. ensure_description_prefix uses the correct namespace for RSS 1.0
#      (arXiv) — previously the enrichment was written into a dangling
#      no-namespace <description> that readers ignored.
#   7. Pending queue is preserved across resume runs (was being clobbered
#      on a successful resume that did not re-process all journals).
#   8. Last-author signal is written to all feed bodies/content fields and
#      author metadata, so non-arXiv journals show the last two authors too.
#   9. arXiv entries with a non-arXiv DOI / journal-ref get a title suffix
#      like "(Phys. Rev. B)" to flag already-published papers directly.

import feedparser
import lxml.etree as ET
import requests
from io import BytesIO
from email.utils import formatdate
from calendar import timegm
import sys
import os
import time
import json
import hashlib
from pathlib import Path
import tempfile
from google.genai import types
from reference_read import is_reference_read
from gemini_runtime import (configured_models, create_client, FailureTracker, safe_error_summary,
                            schema_is_unsupported, classification_status,
                            check_classification_health)
import datetime
import re
import math
import html
from functools import lru_cache
from urllib.parse import urljoin, urlsplit

NS_ATOM = 'http://www.w3.org/2005/Atom'
NS_DC = 'http://purl.org/dc/elements/1.1/'
NS_RSS1 = 'http://purl.org/rss/1.0/'
NS_RDF = 'http://www.w3.org/1999/02/22-rdf-syntax-ns#'
NS_CONTENT = 'http://purl.org/rss/1.0/modules/content/'
NS_MEDIA = 'http://search.yahoo.com/mrss/'

ET.register_namespace('dc', NS_DC)
ET.register_namespace('content', NS_CONTENT)

COLOR_GREEN = '\033[92m'
COLOR_RED = '\033[91m'
COLOR_YELLOW = '\033[93m'
COLOR_ORANGE = '\033[38;5;208m'
COLOR_BLUE = '\033[94m'
COLOR_BOLD = '\033[1m'
COLOR_END = '\033[0m'

def load_secret_lines(env_name, default=None):
    raw = (os.getenv(env_name) or "").strip()
    if not raw:
        return list(default or [])
    lines = []
    for piece in re.split(r'[\n;]+', raw):
        item = piece.strip()
        if item and not item.startswith("#"):
            lines.append(item)
    return lines or list(default or [])


def load_secret_combo_rules(env_name, default=None):
    raw = (os.getenv(env_name) or "").strip()
    if not raw:
        return list(default or [])
    try:
        loaded = json.loads(raw)
        rules = []
        if isinstance(loaded, dict):
            loaded = loaded.items()
        for item in loaded:
            if isinstance(item, dict):
                anchor = item.get("anchor")
                partners = item.get("partners", [])
            else:
                anchor, partners = item
            if anchor and isinstance(partners, list):
                rules.append((str(anchor).lower(), [str(p).lower() for p in partners if str(p).strip()]))
        return rules
    except Exception as e:
        print(f"{COLOR_YELLOW}⚠ Could not parse {env_name}; using generic defaults: {e}{COLOR_END}", file=sys.stderr)
        return list(default or [])


NARROW_TITLE_AUTOPASS = load_secret_lines("RSS_NARROW_TITLE_AUTOPASS")
IMPORTANT_AUTHOR_WHITELIST = load_secret_lines("RSS_AUTHOR_WHITELIST")

DIRECT_RELEVANCE_KEYWORDS = load_secret_lines("RSS_DIRECT_RELEVANCE_KEYWORDS", [
    "condensed matter", "quantum materials", "electronic structure", "spectroscopy",
    "Weyl", "Dirac", "Berry curvature", "anomalous Hall", "altermagnet",
    "topological", "superconduct", "quantum Hall", "spin liquid", "van der Waals",
])

A_MUST_TRIGGER_KEYWORDS = load_secret_lines("RSS_A_MUST_TRIGGER_KEYWORDS")

A_MUST_COMBO_RULES = load_secret_combo_rules("RSS_A_MUST_COMBO_RULES_JSON")

THEORY_OVERPROMOTION_HINTS = [
    "krylov", "syk", "tensor network", "holographic", "conformal field theory", "quantum information",
    "measurement-induced", "majorana wire", "majorana zero modes", "surface code", "gottesman",
    "kitaev chain", "non-hermitian", "exceptional point", "higher-dimensional", "abstract",
]

BROAD_CONDMAT_KEYWORDS = [
    "superconduct", "correlated", "Mott", "Hubbard", "moiré", "twisted", "graphene", "topological", "Chern", "flat band",
    "spin liquid", "magnon", "phonon", "quantum critical", "Kondo", "van der Waals", "ferromagnet", "antiferromagnet",
    "quantum geometry", "Hall effect", "transport", "Fermi surface", "band structure", "Landau level"
]

# =============================================================================
# HARD_REJECT_KEYWORDS — papers whose title or abstract contains any of these
# (whole-word, case-insensitive) are dropped BEFORE Gemini classification.
#
# Curated to avoid blocking physics papers:
#   * "neural" REMOVED → matches "neural network", "neural quantum states"
#     used in ML-for-physics work that the user may want to see.
#   * "genetic" REMOVED → matches "genetic algorithm".
#   * "forest" REMOVED → matches "random forest" ML method.
#   * "quark"/"gluon"/"hadron" NOT included → may appear in interdisciplinary
#     high-impact papers (e.g., muon g-2 in Nature).
#   * "dendrite" NOT included → matches "Li dendrite" battery papers.
#   * "axion"/"neutrino"/"holography" NOT included → can be CMP topics.
#   * "oxygen"/"cell" NOT included → "oxygen vacancy", "unit cell".
#
# Plural / adjectival variants are listed explicitly because the matcher
# uses word boundaries (\b...\b) — without these, "genome" would not match
# "genomes" or "genomic".
# =============================================================================
HARD_REJECT_KEYWORDS = [
    # ---- Cancer / oncology ----
    "cancer", "cancers", "carcinoma", "carcinomas", "carcinogen", "carcinogenic",
    "tumor", "tumors", "tumour", "tumours",
    "metastasis", "metastases", "metastatic",
    "leukemia", "leukaemia", "lymphoma",
    "oncology", "oncological", "chemotherapy",

    # ---- Infectious disease ----
    "virus", "viruses", "viral",
    "vaccine", "vaccines", "vaccination",
    "infection", "infections", "infectious",
    "pathogen", "pathogens", "pathogenic",
    "bacteria", "bacterial", "bacterium",
    "antibiotic", "antibiotics",
    "epidemic", "pandemic", "epidemiology", "epidemiological",

    # ---- Molecular biology ----
    "genome", "genomes", "genomic", "genomics",
    "transcriptome", "transcriptomes", "transcriptomic", "transcriptomics",
    "proteome", "proteomic", "proteomics",
    "mRNA", "miRNA", "lncRNA", "ncRNA", "tRNA", "siRNA",
    "CRISPR", "Cas9",
    "phenotype", "phenotypes", "phenotypic",
    "genotype", "genotypes",
    "epigenetic", "epigenetics", "epigenome",
    "methylation",
    "antibody", "antibodies", "antigen", "antigens",
    "cytokine", "cytokines", "interleukin", "chemokine",

    # ---- Cell types / anatomy / tissues ----
    # NB: bare "cell" / "neural" / "dendrite" omitted — would match physics terms.
    "neuron", "neurons", "neuronal",
    "synapse", "synapses", "synaptic",
    "astrocyte", "astrocytes",
    "glia", "glial", "microglia", "microglial",
    "hippocampus", "hippocampal",
    "neocortex", "neocortical",
    "embryo", "embryos", "embryonic",
    "fetus", "fetuses", "fetal",
    "myosin", "actin", "kinase", "cytoskeleton", "cytoskeletal", "ribosome",

    # ---- Organisms ----
    "mouse", "mice", "rat", "rats",
    "zebrafish", "drosophila", "yeast",
    "fungus", "fungi", "fungal",
    "Salmonella", "octopus", "octopuses",

    # ---- Medicine / clinical ----
    "patient", "patients", "clinical", "diagnosis", "diagnostic", "diagnoses",
    "therapy", "therapies", "therapeutic", "therapeutics",
    "drug", "drugs", "pharmacology", "pharmacological", "pharmaceutical",
    "biopsy", "biopsies", "disease", "diseases",
    "in vivo", "in-vivo", "in vitro", "in-vitro", "ex vivo", "ex-vivo",
    "Alzheimer", "Parkinson", "diabetes", "diabetic",
    "obesity", "obese", "asthma",
    "psoriasis", "schizophrenia",
    "cardiovascular", "myocardial", "ischemia", "ischemic", "stroke",

    # ---- Immune system ----
    "immune", "immunity", "immunology", "immunological",
    "autoimmune", "autoimmunity",
    "inflammation", "inflammatory",

    # ---- Cognitive / behavioral / social ----
    "psychology", "psychological", "psychiatric",
    "behavioral", "behavioural",

    # ---- Earth / climate / ecology ----
    "climate", "climatic",
    "ecosystem", "ecosystems",
    "biodiversity", "habitat", "habitats",
    "wildfire", "wildfires", "deforestation",
    "glacier", "glaciers", "glaciation", "permafrost",
    "volcano", "volcanoes", "volcanic",
    "earthquake", "earthquakes", "tsunami", "tectonic",
    "monsoon", "hurricane", "hurricanes", "cyclone", "cyclones",
    "pollinator", "pollinators", "pesticide", "pesticides",
    "agriculture", "agricultural",
    "lava", "archeology", "archaeology", "archaeological", "mummy",
    "fishery", "fisheries",

    # ---- Cosmology / astrophysics ----
    "exoplanet", "exoplanets",
    "galaxy", "galaxies", "galactic",
    "supernova", "supernovae",
    "interstellar", "asteroid", "asteroids", "comet", "comets",
    "dark matter", "dark energy",
    "AdS/CFT",
    "cosmic ray", "cosmic rays", "cosmological", "cosmology",
    "gravitational wave", "gravitational waves",

    # ---- Misc ----
    "microbiome", "microbiomes", "gut",
    "obituary",
]

# Backwards-compatible alias for the Gemini prompt's negative_hints field.
STRONG_NEGATIVE_KEYWORDS = HARD_REJECT_KEYWORDS

# Bio stems that show up as the tail half of compound words and therefore
# don't match the whole-word \b...\b pattern. Use sparingly — substring
# matching has higher false-positive risk than the curated word list above.
# Only include stems where any compound use is reliably bio/medical.
SUBSTRING_REJECT_STEMS = [
    "coronavirus",   # alphacoronavirus, betacoronaviruses, retrovirus-like usage
    "carcinoma",     # adenocarcinoma, hepatocarcinoma
    "sarcoma",       # osteosarcoma
]

JOURNAL_THRESHOLDS = {
    "Nature": 6,
    "Nature_Physics": 6,
    "Nature_Materials": 6,
    "Nature_Communications": 6,
    "npj_QuantumMaterials": 5,
    "Science": 6,
    "Science_Advances": 7,
    "PRL_Recent": 7,
    "PRB_Recent": 7,
    "arXiv_CondMat": 7,
}

from journal_sources import JOURNAL_URLS

# Both classification and slide generation use the same model priority.
MODEL_CANDIDATES = configured_models()

current_model_index = 0
current_model_name = MODEL_CANDIDATES[0]

# =============================================================================
# Gemini API key rotation
# =============================================================================
# The user runs three separate API keys to multiply quota. The retry strategy
# inside a batch is:
#   1. Try every model on the current key.
#   2. If they all fail, switch to the next key (wraparound) and try every
#      model again.
#   3. If all keys × all models fail, defer the batch to the pending queue
#      and reset to API1 for the next batch. Failed pairs are skipped until
#      their cooldown expires; auth/model-failed pairs stay disabled. When
#      every pair is cooling down, the next batch waits for the first one
#      to heal (bounded by GEMINI_COOLDOWN_WAIT_BUDGET seconds per run).
# Keep the last successful key; cooldowns suppress unavailable models.
# =============================================================================
GOOGLE_API_KEYS = []
for _i in (1, 2, 3):
    _k = os.getenv(f"GOOGLE_API_KEY{_i}")
    if _k:
        GOOGLE_API_KEYS.append((f"KEY{_i}", _k))

# Backwards compatibility: if user hasn't migrated yet, still accept the old
# single-key name. Logged loudly so they know to update.
if not GOOGLE_API_KEYS:
    _legacy = os.getenv("GOOGLE_API_KEY")
    if _legacy:
        GOOGLE_API_KEYS.append(("LEGACY", _legacy))
        print(f"{COLOR_YELLOW}⚠ Using legacy GOOGLE_API_KEY. Migrate to GOOGLE_API_KEY1/2/3 for rotation.{COLOR_END}", file=sys.stderr)

gemini_clients = []           # parallel list of (label, genai.Client) tuples
current_api_index = 0          # persists across batches
gemini_failures = FailureTracker()
# Classify with Claude Code headless on the owner's subscription when
# CLAUDE_CODE_OAUTH_TOKEN is set, otherwise with Gemini.
# enhance_slides.py makes the same switch for slide briefings.
if not os.getenv("CLAUDE_CODE_OAUTH_TOKEN"):
    for label, key in GOOGLE_API_KEYS:
        try:
            gemini_clients.append((label, create_client(key)))
        except Exception as e:
            print(f"{COLOR_RED}✗ Failed to init Gemini client for {label}: {safe_error_summary(e)}{COLOR_END}", file=sys.stderr)
    if gemini_clients:
        labels = ",".join(lab for lab, _ in gemini_clients)
        print(f"{COLOR_GREEN}{COLOR_BOLD}✓ AI classifier: Gemini, keys=[{labels}], models={MODEL_CANDIDATES}{COLOR_END}", file=sys.stderr)
    else:
        print(f"{COLOR_YELLOW}⚠ No AI classifier configured (set CLAUDE_CODE_OAUTH_TOKEN or GOOGLE_API_KEY1/2/3). Papers will wait in the pending queue.{COLOR_END}", file=sys.stderr)
else:
    from claude_code_client import ClaudeCodeClient
    gemini_clients = [("CLAUDE", ClaudeCodeClient())]
    MODEL_CANDIDATES = [os.getenv("RSS_CLAUDE_MODEL") or "claude-opus-5-5"]
    current_model_name = MODEL_CANDIDATES[0]
    # Each `claude -p` call carries ~5k tokens of fixed overhead, so use larger
    # batches than Gemini's 15 (40 arXiv abstracts measured at ~26k in / ~6k out).
    os.environ["GEMINI_BATCH_SIZE"] = os.getenv("RSS_CLAUDE_BATCH_SIZE") or "40"
    print(f"{COLOR_GREEN}{COLOR_BOLD}✓ AI classifier: Claude Code, models={MODEL_CANDIDATES}, "
          f"effort={os.getenv('RSS_CLAUDE_EFFORT') or 'high'}, batch size={os.environ['GEMINI_BATCH_SIZE']}{COLOR_END}", file=sys.stderr)

# Marks each AI decision in the audit page, email, logs and slide badges, so the
# reader can tell which provider scored a paper.
AI_PROVIDER, AI_EMOJI = ("Claude", "✴️") if os.getenv("CLAUDE_CODE_OAUTH_TOKEN") else ("Gemini", "🤖")
AI_SOURCE = AI_EMOJI  # pages show the emoji alone; AI_LEGEND explains it
AI_LEGEND = f"AI decisions are marked {AI_EMOJI} = {AI_PROVIDER}."


def strip_html(text):
    if not text:
        return ""
    text = xml_compatible_text(text)
    text = html.unescape(text)
    text = re.sub(r'</?[A-Za-z][^>]*>', ' ', text)
    return xml_compatible_text(re.sub(r'\s+', ' ', text)).strip()


def clean_abstract_text(text):
    """Return the readable abstract, without RSS boilerplate/citation text."""
    raw = html.unescape(xml_compatible_text(text or ""))
    if not raw.strip():
        return ""

    def remove_metadata(match):
        para = strip_html(match[1])
        if re.match(r'^\[[^\]]+\]\s*Published\b', para, re.I):
            return ' '
        if re.match(r'^Author\(s\):', para, re.I) and not re.search(r'\b(?:We|Here|This|Our|Using)\b', para):
            return ' '
        if re.fullmatch(r'[\w .&-]+,\s*Published online:.*?;\s*doi:\s*10\.\S+', para, re.I):
            return ' '
        return match[0]

    raw = re.sub(r'<p\b[^>]*>(.*?)</p\s*>', remove_metadata, raw, flags=re.I | re.S)

    cleaned = strip_html(raw)
    if not cleaned:
        return ""

    # arXiv RSS summaries often start with:
    #   arXiv:2607.05548v1 Announce Type: new Abstract: ...
    had_arxiv_header = bool(re.match(r'^\s*arxiv:\s*\S+', cleaned, flags=re.I))
    cleaned = re.sub(
        r'^\s*(?:arxiv:\s*\S+\s*)?(?:announce\s+type\s*:\s*\S+\s*)?(?:abstract\s*:?\s*)?',
        '',
        cleaned,
        flags=re.I,
    ).strip()

    # Some arXiv-derived summaries append metadata after the abstract.
    if had_arxiv_header:
        cleaned = re.split(
            r'\s+(?:comments?|subjects?|categories?|journal-ref|doi|msc\s+class|acm\s+class)\s*:\s+',
            cleaned,
            maxsplit=1,
            flags=re.I,
        )[0].strip()

    # APS RSS: "Author(s): ... Abstract text [Phys. Rev. B ...] Published ..."
    cleaned = re.sub(r'^\s*Author\(s\)\s*:\s*.+?\s+(?=(?:In|We|Here|This|The|Our|Using|By|A|An)\b)', '', cleaned, flags=re.I)
    cleaned = re.sub(r'\s+\[[^\]]+\]\s+Published\b.*$', '', cleaned, flags=re.I).strip()

    # Nature/Springer RSS content starts with a citation/DOI sentence.
    cleaned = re.sub(
        r'^[A-Za-z0-9 .&-]+,\s*Published online:\s*[^;]+;\s*doi:\s*10\.\S+\s*',
        '',
        cleaned,
        flags=re.I,
    ).strip()

    # Science RSS descriptions can be citation-only. Do not show those as abstracts.
    if re.fullmatch(
        r'[A-Za-z .&-]+,\s*Volume\s+\d+,\s*Issue\s+\d+(?:,\s*Page\s+[\w-]+)?(?:,\s*[A-Za-z]+\s+\d{4})?\.?',
        cleaned,
        flags=re.I,
    ):
        return ""

    cleaned = re.sub(r'^\s*Abstract\s*:?\s*', '', cleaned, flags=re.I).strip()
    return cleaned


def entry_summary_text(entry):
    return clean_abstract_text(entry.get('summary', ''))


def safe_text(text):
    return html.escape(strip_html(text or ""), quote=False)


def xml_compatible_text(text):
    """Remove characters forbidden by XML 1.0 text / CDATA nodes."""
    if text is None:
        return ""
    out = []
    for ch in str(text):
        code = ord(ch)
        if ch in "\t\n\r" or 0x20 <= code <= 0xD7FF or 0xE000 <= code <= 0xFFFD or 0x10000 <= code <= 0x10FFFF:
            out.append(ch)
    return "".join(out)


def get_entry_link(entry):
    if entry.get('link'):
        return entry.get('link')
    for lnk in entry.get('links', []):
        if lnk.get('href'):
            return lnk.get('href')
    return ""


def _split_author_string(raw):
    """Split a single combined-authors string into individual names.

    Handles:
      * "A and B"                              → 2 names
      * "A, B, and C"                          → 3 names (Oxford comma + and)
      * "A; B; C"                              → 3 names (semicolon)
      * "A, B, C"                              → 3 names (plain comma)
      * "Smith, A."  /  "Jones, B.J."          → 1 name (Last, First initials)
      * "Smith, A.; Jones, B."                 → 2 names (Last, First; ...)

    The 'Last, First' detection is heuristic: if every comma-separated piece
    is short (<= 4 chars or a sequence of capital letters with dots), the
    commas are treated as part of name pairs rather than separators.
    """
    raw = raw.strip()
    if not raw:
        return []

    # Semicolons are unambiguous — split first.
    if ';' in raw:
        return [p for piece in raw.split(';') for p in _split_author_string(piece) if p]

    # Detect "Last, First" form: alternating Surname, Given-initials chunks.
    # Heuristic: piece looks like initials if it's <= 6 chars and contains a dot.
    pieces = [p.strip() for p in raw.split(',')]
    looks_like_lastfirst = (
        len(pieces) >= 2
        and len(pieces) % 2 == 0
        and all(re.fullmatch(r"(?:[A-Z]\.?[ -]?){1,4}", p) for p in pieces[1::2])
    )
    if looks_like_lastfirst:
        out = []
        for i in range(0, len(pieces), 2):
            last = pieces[i]
            first = pieces[i+1] if i+1 < len(pieces) else ''
            # Strip leading "and" from the surname half (Oxford-comma case).
            last = re.sub(r'^and\s+', '', last, flags=re.I)
            if first:
                out.append(f"{last}, {first}")
            elif last:
                out.append(last)
        return [x for x in out if x]

    # Default split: comma OR " and ", honoring Oxford comma.
    parts = re.split(r'\s*,?\s+and\s+|\s*,\s*', raw)
    return [p.strip() for p in parts if p.strip()]


def get_authors(entry):
    authors = []
    if entry.get('authors'):
        for a in entry.get('authors', []):
            name = a.get('name') if isinstance(a, dict) else str(a)
            if name:
                authors.append(strip_html(name))
    if not authors and entry.get('author'):
        authors = [strip_html(entry.get('author'))]
    # Some feeds expose dc:creator as dc_creator or creator.
    for key in ['dc_creator', 'creator']:
        if not authors and entry.get(key):
            authors = [strip_html(entry.get(key))]

    # Re-split each author string. Even if feedparser returned a list of N>1
    # entries, each may itself be a multi-author string (APS/arXiv put all
    # names in one dc:creator; Nature usually doesn't but normalizing is
    # safe). The splitter detects 'Last, First' form to avoid breaking
    # Science-style entries.
    expanded = []
    for raw in authors:
        expanded.extend(_split_author_string(raw))
    authors = expanded

    # De-duplicate while preserving order.
    seen, deduped = set(), []
    for a in authors:
        if a not in seen:
            deduped.append(a); seen.add(a)
    return deduped


def compact_authors(authors, front=3, back=2):
    if not authors:
        return "Authors not available in source RSS"
    if len(authors) <= front + back + 1:
        return ", ".join(authors)
    # No more "et al.; last authors:" trailer here — the last-authors line is
    # rendered separately above the author list.
    return ", ".join(authors[:front]) + ", et al."


def last_authors_text(authors):
    """Last 1-2 names from the author list. Plain string, no label.
    Replaces the previous 'corresponding-author proxy' heuristic per user
    request — just take the tail.
    """
    if not authors:
        return ""
    return ", ".join(authors[-2:]) if len(authors) >= 2 else authors[0]


def author_metadata_text(authors):
    """Author string for RSS/Atom metadata fields that readers often show.

    The HTML body has separate Last authors / Authors lines. Some readers,
    however, prefer dc:creator or atom:author over the body preview, so put
    the last-author signal there too for all journals/feed types.
    """
    compact = compact_authors(authors)
    last_authors = last_authors_text(authors)
    return formatted_author_metadata(compact, last_authors)


def formatted_author_metadata(compact, last_authors):
    if not last_authors:
        return compact
    if compact == last_authors:
        return compact
    return f"Last authors: {last_authors}; Authors: {compact}"



def normalize_author_name(name):
    """Stable key for matching author whitelist aliases across feed formats."""
    clean = strip_html(name or "")
    clean = re.sub(r'\([^)]*\)', ' ', clean)
    clean = clean.replace('-', ' ')
    clean = re.sub(r'[^A-Za-z0-9]+', '', clean).lower()
    return clean


def author_name_keys(name):
    """Return keys for both 'First Last' and 'Last, First' author spellings."""
    clean = strip_html(name or "")
    keys = {normalize_author_name(clean)}
    if ',' in clean:
        last, rest = clean.split(',', 1)
        keys.add(normalize_author_name(f"{rest} {last}"))
    return {k for k in keys if k}


@lru_cache(maxsize=1)
def important_author_lookup():
    lookup = {}
    for name in IMPORTANT_AUTHOR_WHITELIST:
        for key in author_name_keys(name):
            lookup[key] = name
        ordered = ' '.join(reversed(name.split(', ', 1))) if ', ' in name else name
        parts = ordered.replace('-', ' ').split()
        if len(parts) >= 3:
            lookup[normalize_author_name(''.join(p[0] for p in parts[:-1]) + parts[-1])] = name
    return lookup


def find_whitelisted_author(authors):
    lookup = important_author_lookup()
    for author in authors:
        for key in author_name_keys(author):
            if key in lookup:
                return author
    return None


def score_to_tier(score):
    try:
        score = int(score)
    except Exception:
        score = 0
    if score >= 9:
        return "A_MUST_READ"
    if score >= 7:
        return "B_IMPORTANT_CONDMAT"
    if score >= 4:
        return "C_MAYBE"
    return "D_ARCHIVE"


def get_threshold(journal_name):
    return JOURNAL_THRESHOLDS.get(journal_name, 6)


def text_for_entry(entry):
    return (strip_html(entry.get('title', '')) + " " + entry_summary_text(entry)).lower()


def has_a_must_trigger(entry):
    text = text_for_entry(entry)
    for kw in A_MUST_TRIGGER_KEYWORDS:
        if kw.lower() in text:
            return True
    for anchor, partners in A_MUST_COMBO_RULES:
        if anchor in text and any(p in text for p in partners):
            return True
    return False


def postprocess_score_and_tier(journal_name, entry, score, tier, reason=''):
    """Demote tier (NOT score) for broad/theory papers without a direct hit
    on the user's project keywords. Score is preserved so the RSS-feed
    threshold check below uses Gemini's raw judgment (recall-oriented),
    while tier — which drives the briefing's A list — is reserved for
    direct project relevance.

    Previous behavior (v10) capped score, which inadvertently turned
    tier demotion into a hard filter (score below threshold = removed).
    """
    text = text_for_entry(entry)
    has_a = has_a_must_trigger(entry)

    # Demote A → B if there is no direct project/material hit.
    if not has_a and tier == "A_MUST_READ":
        tier = "B_IMPORTANT_CONDMAT"
        reason = (reason + "; demoted from A: broad CM, not direct user/project hit").strip('; ')

    # Theory overpromotion: cap A or B → C for formal/abstract theory.
    if any(h in text for h in THEORY_OVERPROMOTION_HINTS) and not has_a:
        if tier in ("A_MUST_READ", "B_IMPORTANT_CONDMAT"):
            tier = "C_MAYBE"
        reason = (reason + "; tier capped to C: formal/generic theory watch").strip('; ')

    # arXiv: never A without a direct hit.
    if journal_name == 'arXiv_CondMat' and not has_a and tier == "A_MUST_READ":
        tier = "B_IMPORTANT_CONDMAT"

    return score, tier, reason[:220]


def tag_keywords(title, summary):
    text = (strip_html(title) + " " + strip_html(summary)).lower()
    tags = []
    for kw in DIRECT_RELEVANCE_KEYWORDS + BROAD_CONDMAT_KEYWORDS:
        if kw.lower() in text:
            clean = re.sub(r'\s+', '', kw)
            clean = re.sub(r'[^A-Za-z0-9_+-]', '', clean)
            if clean and clean not in tags:
                tags.append(clean)
    return tags[:8]


def find_title_autopass(title):
    for kw in NARROW_TITLE_AUTOPASS:
        if re.search(r'\b' + re.escape(kw) + r'\b', title or "", flags=re.IGNORECASE):
            return kw
    return None


def find_negative_hints(title, summary):
    text = (strip_html(title) + " " + strip_html(summary)).lower()
    return [kw for kw in STRONG_NEGATIVE_KEYWORDS if kw.lower() in text][:5]


def coerce_decisions_list(parsed_json):
    """Normalize Gemini's JSON response to a list of decision dicts.

    Gemini sometimes wraps the array in an object even when prompted for an
    array, e.g.:
        {"articles": [{"title": "...", "score": 8}, ...]}
        {"results": [...]}
        {"decisions": [...]}
        {"items": [...]}
        {"data": [...]}
        [{"title": ...}]                      ← already correct
        {"title": "...", "score": 8}          ← single decision (1-item batch)

    Without this helper, iterating a wrapper dict yields its KEYS as strings,
    which then crash on .get() calls and the whole batch gets deferred to
    pending despite Gemini having actually answered correctly.
    """
    if isinstance(parsed_json, list):
        return [d for d in parsed_json if isinstance(d, dict)]
    if isinstance(parsed_json, dict):
        # Look for the most likely array-valued field.
        for key in ('articles', 'results', 'decisions', 'items', 'data', 'papers', 'entries'):
            v = parsed_json.get(key)
            if isinstance(v, list):
                return [d for d in v if isinstance(d, dict)]
        # Fallback: any array-valued field.
        for v in parsed_json.values():
            if isinstance(v, list) and v and isinstance(v[0], dict):
                return [d for d in v if isinstance(d, dict)]
        # Last resort: the dict itself looks like a single decision.
        if 'title' in parsed_json or 'score' in parsed_json:
            return [parsed_json]
    return []


def clean_title_for_display(s):
    """Convert a title with HTML tags / LaTeX markup into plain readable text.

    This is the human-facing version of norm_title. norm_title throws away
    spaces and punctuation to make a fingerprint; this preserves them so
    Reeder can show e.g. 'Ta2CS2' or '(Bi,Sb)2Te3' instead of raw markup.

    Handles:
        Ta$_2$CS$_2$               → Ta2CS2
        KTaO<sub>3</sub>           → KTaO3
        $\\mathrm{Λ}$              → Λ
        ${(\\mathrm{Bi})}_{2}$     → (Bi)2
        $^{58}\\mathrm{Ni}$        → 58Ni
        α-RuCl₃                   → α-RuCl3
        $\\mathcal{N}=4$           → N=4
    """
    if not s:
        return ""
    t = str(s)
    # 1. Strip HTML tags WITHOUT inserting whitespace.
    t = re.sub(r'<[^>]+>', '', t)
    # 2. Decode HTML entities (&lt;, &amp;, etc.).
    t = html.unescape(t)
    # 3. Remove the dollar-wrapping of inline math: $...$ → ...
    #    (Run multiple times to handle nested or adjacent groups.)
    for _ in range(3):
        new_t = re.sub(r'\$([^$]+)\$', r'\1', t)
        if new_t == t:
            break
        t = new_t
    # 4. Replace common font/style LaTeX commands with their content.
    #    \mathrm{Bi} → Bi, \text{ce} → ce, \mathbf{X} → X, etc.
    for _ in range(3):
        new_t = re.sub(
            r'\\(?:mathrm|mathbf|mathit|mathsf|mathtt|mathcal|mathfrak|mathbb|text|textrm|textbf|textit|rm|bf|it|tt|sf|cal|frak|bb)\s*\{([^{}]*)\}',
            r'\1', t,
        )
        if new_t == t:
            break
        t = new_t
    # 5. Convert subscripts/superscripts whose argument is wrapped in braces.
    t = re.sub(r'_\{([^{}]*)\}', r'\1', t)
    t = re.sub(r'\^\{([^{}]*)\}', r'\1', t)
    # 6. Bare subscripts/superscripts on a single token: _2 → 2, ^3 → 3.
    t = re.sub(r'_([A-Za-z0-9])', r'\1', t)
    t = re.sub(r'\^([A-Za-z0-9])', r'\1', t)
    # 7. Drop remaining backslash commands that have no braces (e.g. \alpha,
    #    \prime). Most of these are Greek letters; we strip rather than try
    #    to map to Unicode (titles rarely depend on these for readability).
    t = re.sub(r'\\[a-zA-Z]+\*?', '', t)
    # 8. Drop leftover braces.
    t = t.replace('{', '').replace('}', '')
    # 9. Unicode subscripts/superscripts → ASCII.
    t = t.translate(str.maketrans('₀₁₂₃₄₅₆₇₈₉⁰¹²³⁴⁵⁶⁷⁸⁹', '01234567890123456789'))
    # 10. Collapse runs of whitespace.
    t = re.sub(r'\s+', ' ', t).strip()
    return t


def norm_title(s):
    """Aggressive title fingerprint for round-tripping titles through Gemini.

    Gemini may return any of these surface forms for the same paper:
      KTaO<sub>3</sub>   →  KTaO3   |   KTaO_3   |   KTaO₃   |   KTaO 3
      α-RuCl<sub>3</sub> →  α-RuCl3 |   α-RuCl₃  |   α-RuCl 3
      multi-<b>Q</b>     →  multi-Q |   multiQ   |   multi Q
      ${(\\mathrm{Bi})}_{2}{Te}_{3}$ → (Bi)2Te3   (LaTeX commands stripped)
      Title (arXiv:2605.12345)       → Title       (arXiv ID stripped)

    Fingerprint pipeline:
      1. strip HTML tags WITHOUT inserting whitespace,
      2. unescape HTML entities,
      3. drop arXiv IDs and DOIs that may or may not appear in Gemini's reply,
      4. drop LaTeX command tokens (\\mathrm, \\rm, \\text, \\mathbf, ...),
      5. map unicode sub/superscript digits to plain ASCII,
      6. lowercase,
      7. keep only alphanumerics.

    Collision risk inside a single 25-paper batch is effectively zero.
    """
    if not s:
        return ""
    t = re.sub(r'<[^>]+>', '', str(s))     # strip tags WITHOUT a space
    t = html.unescape(t)
    # Drop trailing/parenthetical arXiv IDs and DOIs that Gemini may omit.
    t = re.sub(r'\(arXiv:\s*\S+?\)', '', t, flags=re.I)
    t = re.sub(r'\barxiv:\s*\S+', '', t, flags=re.I)
    t = re.sub(r'\bdoi:\s*\S+', '', t, flags=re.I)
    # Drop LaTeX command tokens like \mathrm, \rm, \text, \mathbf, \mathit, etc.
    t = re.sub(r'\\[a-zA-Z]+', '', t)
    t = t.translate(str.maketrans('₀₁₂₃₄₅₆₇₈₉⁰¹²³⁴⁵⁶⁷⁸⁹', '01234567890123456789'))
    t = t.lower()
    t = ''.join(ch for ch in t if ch.isalnum())
    return t


def find_hard_reject(title, summary):
    """Decide whether a paper should be hard-rejected without a Gemini call.

    Decision rule tuned against a private relevance library and the monitored journal mix:

      * If TITLE matches any HARD_REJECT_KEYWORDS / SUBSTRING_REJECT_STEMS
        entry → reject. Title hits are unambiguous bio/med/cosmology
        signals; condensed-matter titles never use these terms.

      * Else if ABSTRACT matches **two or more distinct keywords** → reject.
        A single keyword in an abstract is often a metaphor, an offhand
        comparison, or a sentence about an unrelated context (e.g.
        "diagnosis of a phase transition", "the materials ecosystem",
        "cosmic rays" as a comparative reference). Two distinct hits is a
        much stronger signal that the paper is genuinely outside CMP.

      * Otherwise → fall through to Gemini.

    Returns (matched_keyword_label, location) or (None, None).
    """
    title_text = re.sub(r'-', ' ', strip_html(title or ""))
    abstract_text = re.sub(r'-', ' ', strip_html(summary or ""))

    def collect(text):
        hits = set()
        for kw in HARD_REJECT_KEYWORDS:
            if re.search(r'\b' + re.escape(kw) + r'\b', text, re.IGNORECASE):
                hits.add(kw)
        for stem in SUBSTRING_REJECT_STEMS:
            if re.search(re.escape(stem), text, re.IGNORECASE):
                hits.add(stem)
        return hits

    title_hits = collect(title_text)
    if title_hits:
        # Return any one keyword for the log message; sort for stability.
        return sorted(title_hits)[0], "Title"

    abstract_hits = collect(abstract_text)
    if len(abstract_hits) >= 2:
        # Show up to 3 hits in the log so the user can sanity-check the call.
        label = ", ".join(sorted(abstract_hits)[:3])
        return label, "Abstract"

    return None, None


def arxiv_html_url(link):
    if not link:
        return None
    m = re.search(r'arxiv\.org/(?:abs|pdf)/([^?#]+)', link)
    if not m:
        return None
    arxiv_id = m.group(1).replace('.pdf', '')
    return f"https://arxiv.org/html/{arxiv_id}"


def arxiv_abs_url(link):
    if not link:
        return None
    m = re.search(r'arxiv\.org/(?:abs|pdf|html)/([^?#]+)', link)
    if not m:
        return None
    arxiv_id = m.group(1).replace('.pdf', '')
    return f"https://arxiv.org/abs/{arxiv_id}"


_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def normalize_doi(text):
    if not text:
        return ""
    text = html.unescape(strip_html(str(text)))
    m = re.search(r'(10\.\d{4,9}/[^\s<>"\']+)', text, flags=re.I)
    if not m:
        return ""
    doi = m.group(1).strip()
    doi = re.sub(r'^(?:doi:\s*)', '', doi, flags=re.I)
    return doi.rstrip('.,;)]}')


def is_non_arxiv_doi(doi):
    doi = (doi or "").strip()
    if not doi:
        return False
    return not re.match(r'10\.48550/arxiv\.', doi, flags=re.I)


JOURNAL_NAME_OVERRIDES = [
    (r'\bPhysical Review Letters\b|\bPhys\.?\s*Rev\.?\s*Lett\.?', 'Phys. Rev. Lett.'),
    (r'\bPhysical Review B\b|\bPhys\.?\s*Rev\.?\s*B\b', 'Phys. Rev. B'),
    (r'\bPhysical Review Materials\b|\bPhys\.?\s*Rev\.?\s*Mater\.?', 'Phys. Rev. Mater.'),
    (r'\bPhysical Review X\b|\bPhys\.?\s*Rev\.?\s*X\b', 'Phys. Rev. X'),
    (r'\bPhysical Review Research\b|\bPhys\.?\s*Rev\.?\s*Research\b', 'Phys. Rev. Research'),
    (r'\bReview of Scientific Instruments\b|\bRev\.?\s*Sci\.?\s*Instrum\.?', 'Rev. Sci. Instrum.'),
    (r'\bNature Physics\b|\bNat\.?\s*Phys\.?', 'Nat. Phys.'),
    (r'\bNature Materials\b|\bNat\.?\s*Mater\.?', 'Nat. Mater.'),
    (r'\bNature Communications\b|\bNat\.?\s*Commun\.?', 'Nat. Commun.'),
    (r'\bNature\b', 'Nature'),
    (r'\bScience Advances\b|\bSci\.?\s*Adv\.?', 'Sci. Adv.'),
    (r'\bAdvanced Science Instruments\b|\bAdv\.?\s*Sci\.?\s*Instrum\.?', 'Adv. Sci. Instrum.'),
    (r'^\s*Science(?:\s*$|\s*,|\s+\d)', 'Science'),
    (r'\bnpj Quantum Materials\b|\bnpj\s*Quantum\s*Mater\.?', 'npj Quantum Mater.'),
    (r'\bCommunications Physics\b|\bCommun\.?\s*Phys\.?', 'Commun. Phys.'),
    (r'\bProceedings of the National Academy of Sciences\b|\bProc\.?\s*Natl\.?\s*Acad\.?\s*Sci\.?\s*(?:U\.?\s*S\.?\s*A\.?)?|\bPNAS\b', 'PNAS'),
]


DOI_JOURNAL_PATTERNS = [
    (r'10\.1103/physrevlett', 'Phys. Rev. Lett.'),
    (r'10\.1103/physrevb', 'Phys. Rev. B'),
    (r'10\.1103/physrevmaterials', 'Phys. Rev. Mater.'),
    (r'10\.1103/physrevx', 'Phys. Rev. X'),
    (r'10\.1103/physrevresearch', 'Phys. Rev. Research'),
    (r'10\.1038/s41586', 'Nature'),
    (r'10\.1038/s41567', 'Nat. Phys.'),
    (r'10\.1038/s41563', 'Nat. Mater.'),
    (r'10\.1038/s41467', 'Nat. Commun.'),
    (r'10\.1038/s41535', 'npj Quantum Mater.'),
    (r'10\.1038/s42005', 'Commun. Phys.'),
    (r'10\.1016/j\.asi', 'Adv. Sci. Instrum.'),
    (r'10\.1073/pnas', 'PNAS'),
    (r'10\.1126/science\.', 'Science'),
    (r'10\.1126/sciadv\.', 'Sci. Adv.'),
]


def canonical_journal_abbrev(name):
    name = strip_html(name or "")
    name = re.sub(r'\s+', ' ', name).strip(' ,;')
    if not name:
        return ""
    for pattern, abbrev in JOURNAL_NAME_OVERRIDES:
        if re.search(pattern, name, flags=re.I):
            return abbrev
    return name


def journal_abbrev_from_ref(journal_ref):
    ref = strip_html(journal_ref or "")
    ref = re.sub(r'\s+', ' ', ref).strip(' ,;')
    if not ref:
        return ""
    # Keep the journal part and drop volume/page/year tails:
    # "Phys. Rev. B 110, 123456 (2024)" -> "Phys. Rev. B"
    candidate = re.sub(r'\s+(?:vol(?:ume)?\.?\s*)?\d[\w.:-]*.*$', '', ref, flags=re.I).strip(' ,;')
    candidate = canonical_journal_abbrev(candidate)
    return candidate if candidate and len(candidate) >= 3 else ""


def journal_abbrev_from_doi(doi):
    doi = (doi or "").strip()
    if not is_non_arxiv_doi(doi):
        return ""
    for pattern, abbrev in DOI_JOURNAL_PATTERNS:
        if re.search(pattern, doi, flags=re.I):
            return abbrev
    return ""


def _first_text_for_class(html_tree, class_name):
    if html_tree is None:
        return ""
    nodes = html_tree.xpath(
        "//*[contains(concat(' ', normalize-space(@class), ' '), "
        f"' {class_name} ')]"
    )
    if not nodes:
        return ""
    return strip_html(" ".join(nodes[0].itertext()))


@lru_cache(maxsize=512)
def fetch_arxiv_publication_info(link, timeout=15):
    """Return non-arXiv DOI / journal-ref metadata from an arXiv abs page."""
    url = arxiv_abs_url(link)
    info = {"doi": "", "journal_ref": "", "journal_abbrev": ""}
    if not url:
        return info
    try:
        resp = requests.get(url, timeout=timeout, headers=_BROWSER_HEADERS, allow_redirects=True)
        if resp.status_code >= 400:
            return info
        html_text = resp.text
        html_tree = ET.HTML(html_text)

        journal_ref = _first_text_for_class(html_tree, 'jref')
        doi_text = _first_text_for_class(html_tree, 'arxivdoi')
        doi_candidates = [normalize_doi(doi_text)]
        doi_candidates.extend(normalize_doi(m.group(0)) for m in re.finditer(r'10\.\d{4,9}/[^\s<>"\']+', html_text, flags=re.I))
        doi = next((d for d in doi_candidates if is_non_arxiv_doi(d)), "")

        journal_abbrev = journal_abbrev_from_ref(journal_ref) or journal_abbrev_from_doi(doi)
        return {"doi": doi, "journal_ref": journal_ref, "journal_abbrev": journal_abbrev}
    except Exception as e:
        print(f"      {COLOR_YELLOW}arXiv publication lookup skipped for {url}: {e}{COLOR_END}", file=sys.stderr)
        return info


def entry_publication_info(entry, journal_name):
    """Publication metadata used only as a display signal for arXiv papers."""
    if journal_name != "arXiv_CondMat":
        return {"doi": "", "journal_ref": "", "journal_abbrev": ""}

    link = get_entry_link(entry)
    info = dict(fetch_arxiv_publication_info(link))

    # Feedparser may expose these fields directly; prefer them if arXiv's
    # page fetch fails, but still ignore arXiv's own 10.48550 DOI.
    for key in ("arxiv_doi", "doi", "prism_doi", "dc_identifier"):
        doi = normalize_doi(entry.get(key, ""))
        if is_non_arxiv_doi(doi):
            info["doi"] = info.get("doi") or doi
            break
    for key in ("arxiv_journal_ref", "journal_ref", "prism_publicationname"):
        journal_ref = strip_html(entry.get(key, ""))
        if journal_ref:
            info["journal_ref"] = info.get("journal_ref") or journal_ref
            break

    info["journal_abbrev"] = (
        info.get("journal_abbrev")
        or journal_abbrev_from_ref(info.get("journal_ref", ""))
        or journal_abbrev_from_doi(info.get("doi", ""))
    )

    if not is_non_arxiv_doi(info.get("doi", "")):
        info["doi"] = ""
    if not info.get("doi") and not info.get("journal_ref"):
        info["journal_abbrev"] = ""
    return info


def display_title_for_entry(entry, journal_name, fallback_title=None):
    title = clean_title_for_display(entry.get('title', '') if entry else '')
    if not title:
        title = clean_title_for_display(fallback_title or 'No title')
    title = re.sub(r'^\[\d{1,2}\]\s*', '', title).strip()

    pub = entry_publication_info(entry or {}, journal_name)
    journal_abbrev = pub.get("journal_abbrev", "")
    if journal_abbrev and not re.search(r'\(' + re.escape(journal_abbrev) + r'\)\s*$', title):
        title = f"{title} ({journal_abbrev})"
    return xml_compatible_text(title)


@lru_cache(maxsize=512)
def fetch_first_image_from_html(url, timeout=15):
    """Fetch og:image (or first content image) from a URL. Memoized per-run
    so a paper that appears in both ensure_description_prefix and
    paper_record only triggers one HTTP fetch.
    """
    if not url:
        return None
    try:
        resp = requests.get(url, timeout=timeout, headers=_BROWSER_HEADERS, allow_redirects=True)
        if resp.status_code >= 400:
            return None
        html_text = resp.text
        m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', html_text, flags=re.I)
        if not m:
            m = re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', html_text, flags=re.I)
        if not m:
            m = re.search(r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']', html_text, flags=re.I)
        if m:
            return urljoin(url, html.unescape(m.group(1)))
        for m in re.finditer(r'<img[^>]+(?:src|data-src)=["\']([^"\']+)["\']', html_text, flags=re.I):
            src = html.unescape(m.group(1))
            if any(skip in src.lower() for skip in ["logo", "icon", "favicon", "avatar", "default-cover", "branding"]):
                continue
            return urljoin(url, src)
    except Exception as e:
        print(f"      {COLOR_YELLOW}Image fetch skipped for {url}: {e}{COLOR_END}", file=sys.stderr)
    return None


def get_article_image(entry, journal_name):
    for key in ["media_thumbnail", "media_content"]:
        vals = entry.get(key)
        if vals:
            for v in vals:
                if isinstance(v, dict) and v.get("url"):
                    return v.get("url")
    link = get_entry_link(entry)
    if journal_name == "arXiv_CondMat":
        img = fetch_first_image_from_html(arxiv_html_url(link))
        if img:
            return img
    return fetch_first_image_from_html(link)

def find_and_highlight_keyword(title, summary, keywords, color_code):
    for keyword in keywords:
        pattern = r'\b' + re.escape(keyword) + r'\b'
        if re.search(pattern, title, re.IGNORECASE):
            highlighted = re.sub(pattern, f"{color_code}{COLOR_BOLD}{keyword}{COLOR_END}", title, flags=re.IGNORECASE, count=1)
            return highlighted, keyword, "Title"
    for keyword in keywords:
        pattern = r'\b' + re.escape(keyword) + r'\b'
        if re.search(pattern, summary, re.IGNORECASE):
            return title, keyword, "Abstract"
    return title, None, None


def keyword_score(entry):
    text = (entry.get('title', '') + ' ' + entry_summary_text(entry)).lower()
    direct = [kw for kw in DIRECT_RELEVANCE_KEYWORDS if kw.lower() in text]
    broad = [kw for kw in BROAD_CONDMAT_KEYWORDS if kw.lower() in text]
    if direct:
        return 3, direct[:5]
    if broad:
        return 2, broad[:5]
    return 0, []


def build_gemini_prompt(journal_name):
    threshold = get_threshold(journal_name)
    classifier_role = (os.getenv("RSS_CLASSIFIER_ROLE") or "You are ranking scientific papers for a researcher reading a scientific RSS feed.").strip()
    user_profile = (os.getenv("RSS_USER_PROFILE") or """
- Prioritize papers that match the private reader profile supplied in repository secrets.
- If no private profile is configured, keep broadly relevant condensed-matter and quantum-materials papers.
- Goal: morning skim feed. Missing a relevant paper is worse than keeping a few extras.
""").strip()
    scoring_policy = (os.getenv("RSS_SCORING_POLICY") or """
10 = direct hit for the private reader profile or current projects.
9 = very direct but not perfect: close to the private profile with clear experimental or materials relevance.
7-8 = important condensed-matter/quantum-materials paper worth keeping. NOT A-level unless directly connected to the private profile.
4-6 = adjacent condensed matter or theory watch; keep if uncertainty is meaningful. Includes: theory of real materials with experimental implications, methodology/instrumentation papers, computational materials discovery.
1-3 = mostly unrelated formal theory, generic quantum information, toy models without material context, soft matter, photonics without CM/materials relevance.
0 = clearly unrelated biology, medicine, climate, astronomy, chemistry synthesis without CM physics, news/editorial/correction.

THEORY POLICY:
- Do not over-score theory just because it says topological, Majorana, Floquet, Krylov, Kitaev, Chern, quantum, or graphene.
- A_MUST_READ requires direct private-profile/project relevance, not merely being a good condensed-matter paper.
- Put broad but interesting condensed-matter papers in B_IMPORTANT_CONDMAT, not A_MUST_READ.
- Theory scores 7-8 only if it is closely tied to a real material system or experimental observable.
- Theory scores 4-6 if it is plausibly relevant to interpreting CM experiments.
- Theory scores 1-3 if it is purely formal.
""").strip()
    if journal_name in ["PRL_Recent", "PRB_Recent", "arXiv_CondMat"]:
        scope = (
            "This source is noisy because it contains many formal theory papers. "
            "Be selective. Generic quantum information, high-energy, cosmology, cold atom, generic Majorana, "
            "abstract Krylov/Floquet/SYK/tensor-network papers should usually score 0-3 unless they connect clearly "
            "to the private reader profile, real condensed-matter materials, experimental observables, or electronic structure."
        )
    else:
        scope = (
            "This source is a broad high-impact journal feed. Remove biology/medicine/climate/astronomy/news, "
            "but keep significant condensed-matter/materials/quantum materials papers."
        )

    return f"""
{classifier_role}

USER PROFILE:
{user_profile}

SOURCE POLICY:
{scope}
Journal/source: {journal_name}
RSS pass threshold for this source: score >= {threshold}/10.

SCORING RUBRIC AND POLICY:
{scoring_policy}

OUTPUT:
Return a JSON array only. One object per article:
{{
  "id": "exact input id",
  "title": "exact input title",
  "score": integer 0-10,
  "decision": "YES" or "NO",
  "tier": "A_MUST_READ" | "B_IMPORTANT_CONDMAT" | "C_MAYBE" | "D_ARCHIVE",
  "reason": "one short phrase under 18 words",
  "tags": ["method", "material", "topic"]
}}
Use decision YES iff score >= {threshold}. If unsure but plausibly relevant, give 4-6 rather than 0-3. Use A_MUST_READ only for direct private-profile/project relevance; otherwise use B_IMPORTANT_CONDMAT even for excellent broad condensed-matter papers.

Articles:
"""



def serialize_entry_for_pending(entry):
    """Store enough metadata to retry a failed Gemini classification in a later run."""
    return {
        "title": entry.get('title', ''),
        "link": get_entry_link(entry),
        "summary": entry_summary_text(entry),
        "authors": get_authors(entry),
        "published": entry.get('published', '') or entry.get('updated', ''),
        "id": entry.get('id', '') or get_entry_link(entry),
    }


def entry_from_pending_record(record):
    """Create a small feedparser-like dict for retrying and, if passed, RSS insertion."""
    authors = record.get('authors') or []
    return {
        "title": record.get('title', ''),
        "link": record.get('link', ''),
        "summary": record.get('summary', ''),
        "authors": [{"name": a} for a in authors],
        "author": "; ".join(authors),
        "published": record.get('published', ''),
        "updated": record.get('published', ''),
        "id": record.get('id', '') or record.get('link', ''),
        "_from_pending_queue": True,
    }


def dedupe_entries_by_link_or_title(entries):
    out = []
    seen = set()
    for e in entries:
        key = entry_identity_key(e)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(e)
    return out


def entry_identity_key(entry):
    """Stable per-entry key used for Gemini coverage accounting."""
    link = get_entry_link(entry)
    if link:
        return f"link:{link.strip()}"
    entry_id = strip_html(entry.get('id', '')).strip()
    if entry_id:
        return f"id:{entry_id}"
    title_norm = norm_title(entry.get('title', '')) or strip_html(entry.get('title', '')).lower()
    return f"title:{title_norm}"


def entry_key_set(entries):
    return {entry_identity_key(e) for e in entries if entry_identity_key(e)}


def extend_unique_entries(target, entries):
    seen = entry_key_set(target)
    for entry in entries:
        key = entry_identity_key(entry)
        if key and key not in seen:
            target.append(entry)
            seen.add(key)


def classify_entries_with_gemini(journal_name, entries, _recheck_depth=0):
    global current_model_name, current_model_index, current_api_index
    passed, removed, pending, metadata = [], [], [], {}
    if not entries:
        return passed, removed, pending, metadata
    if not gemini_clients:
        print(f"      {COLOR_YELLOW}⏸ AI classifier unavailable (no API keys). Holding {len(entries)} items for next run.{COLOR_END}", file=sys.stderr)
        return passed, removed, list(entries), metadata

    threshold = get_threshold(journal_name)
    base_prompt = build_gemini_prompt(journal_name)
    # Default batch size is 15 (was 25). Smaller batches reduce the chance
    # of Gemini truncating its JSON reply, which silently dumps unmatched
    # papers into the pending queue. 15 papers per batch with a 4500-char
    # cap on each abstract fits well under our 8192 max_output_tokens.
    batch_env = "GEMINI_RECHECK_BATCH_SIZE" if _recheck_depth else "GEMINI_BATCH_SIZE"
    batch_default = "1" if _recheck_depth else "15"
    batch_size = max(1, int(os.getenv(batch_env, batch_default)))
    n_apis = len(gemini_clients)
    n_models = len(MODEL_CANDIDATES)

    for start in range(0, len(entries), batch_size):
        batch_entries = entries[start:start+batch_size]
        batch_num = start//batch_size + 1
        total_batches = math.ceil(len(entries) / batch_size)
        batch_label = "AI-based recheck batch" if _recheck_depth else "AI-based scoring batch"
        print(f"    {COLOR_BLUE}📦 {batch_label} {batch_num}/{total_batches}{COLOR_END}", file=sys.stderr)

        payload = []
        id_to_entry = {}
        title_to_entries = {}
        for i, e in enumerate(batch_entries):
            title = e.get('title','')
            summary = entry_summary_text(e)
            input_id = f"B{batch_num:03d}-I{i:03d}"
            id_to_entry[input_id] = e
            title_to_entries.setdefault(norm_title(title), []).append(e)
            payload.append({
                "id": input_id,
                "title": title,
                "summary": summary[:4500],
                "keyword_hints": tag_keywords(title, summary),
                "negative_hints": find_negative_hints(title, summary),
            })
        full_prompt = base_prompt + json.dumps(payload, ensure_ascii=False, indent=2)

        api_success = False
        last_error = None              # (key_label, model_name, exception)
        attempts_log = []              # for visibility when total failure occurs

        # Build the rotation order: start at current API key, wrap around.
        api_attempts = [(current_api_index + i) % n_apis for i in range(n_apis)]
        # Return to the preferred model when its cooldown has elapsed.
        model_attempts = range(n_models)
        gemini_failures.wait_for_cooldown(
            (gemini_clients[i][0], m) for i in api_attempts for m in MODEL_CANDIDATES)

        for api_idx in api_attempts:
            key_label, client = gemini_clients[api_idx]

            for model_idx in model_attempts:
                model_name = MODEL_CANDIDATES[model_idx]
                if not gemini_failures.can_try(key_label, model_name):
                    attempts_log.append(f"{key_label}+{model_name}:cooldown/disabled")
                    continue
                print(f"      {AI_EMOJI} Trying {key_label} + {model_name}", file=sys.stderr)
                # Build config with response_json_schema as best-effort. Some
                # preview models reject schema, so we retry without it on
                # specific schema-related errors below.
                schema = {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "id":       {"type": "STRING"},
                            "title":    {"type": "STRING"},
                            "score":    {"type": "INTEGER"},
                            "decision": {"type": "STRING"},
                            "tier":     {"type": "STRING"},
                            "reason":   {"type": "STRING"},
                            "tags":     {"type": "ARRAY", "items": {"type": "STRING"}},
                        },
                    },
                }
                try:
                    response = None
                    try:
                        response = client.models.generate_content(
                            model=model_name,
                            contents=full_prompt,
                            config=types.GenerateContentConfig(
                                response_mime_type="application/json",
                                response_schema=schema,
                                # Without max_output_tokens explicitly set, the
                                # default may be too small for JSON-array
                                # responses on >15-paper batches, causing the
                                # reply to be truncated mid-array. The truncated
                                # JSON parses but yields fewer decisions than
                                # papers sent, and the missing papers end up
                                # in the pending queue.
                                max_output_tokens=8192,
                            ),
                        )
                    except Exception as schema_err:
                        # Fall back if the model doesn't support response_schema.
                        if schema_is_unsupported(schema_err):
                            print(f"      {COLOR_ORANGE}↳ {model_name} doesn't support schema; retrying without it.{COLOR_END}", file=sys.stderr)
                            response = client.models.generate_content(
                                model=model_name,
                                contents=full_prompt,
                                config=types.GenerateContentConfig(
                                    response_mime_type="application/json",
                                    max_output_tokens=8192,
                                ),
                            )
                        else:
                            raise
                    parsed = json.loads(response.text)
                    decisions = coerce_decisions_list(parsed)
                    if not decisions:
                        # Gemini returned valid JSON but with no parseable
                        # decisions in any expected shape. Treat as a real
                        # failure for this combo so we move to the next.
                        raise ValueError(f"AI returned JSON with no parseable decisions; got top-level type={type(parsed).__name__}, keys={list(parsed)[:5] if isinstance(parsed, dict) else 'N/A'}")
                    # Match by the synthetic input id first. Title matching is
                    # kept only as a fallback for models that omit the id.
                    used_keys = set()
                    for d in decisions:
                        title = d.get('title','')
                        input_id = strip_html(d.get('id', '')).strip()
                        entry = id_to_entry.get(input_id)
                        if entry and entry_identity_key(entry) in used_keys:
                            entry = None
                        if not entry:
                            candidates = title_to_entries.get(norm_title(title), [])
                            entry = next((e for e in candidates if entry_identity_key(e) not in used_keys), None)
                        if not entry:
                            print(f"      {COLOR_YELLOW}⚠ AI returned unmatched item: {title}{COLOR_END}", file=sys.stderr)
                            continue
                        raw_score = d.get('score')
                        if isinstance(raw_score, str) and raw_score.strip() in tuple(map(str, range(11))):
                            raw_score = int(raw_score)
                        if type(raw_score) is not int or not 0 <= raw_score <= 10:
                            continue  # Invalid results remain unanswered, never cached as rejects.
                        score = raw_score
                        used_keys.add(entry_identity_key(entry))
                        tier = d.get('tier') or score_to_tier(score)
                        reason = strip_html(d.get('reason',''))[:180]
                        entry_summary = entry_summary_text(entry)
                        tags = d.get('tags') or tag_keywords(entry.get('title',''), entry_summary)
                        if not isinstance(tags, list):
                            tags = tag_keywords(entry.get('title',''), entry_summary)
                        tags = [strip_html(str(t)).replace(" ", "") for t in tags if strip_html(str(t))][:8]
                        score, tier, reason = postprocess_score_and_tier(journal_name, entry, score, tier, reason)
                        link = get_entry_link(entry)
                        metadata[link] = {"tier": tier, "score": score, "reason": reason, "tags": tags}
                        if score >= threshold:
                            passed.append(entry)
                            print(f"      {AI_EMOJI}✅ [{score}] {title} [{tier}]", file=sys.stderr)
                        else:
                            removed.append(entry)
                            print(f"      {AI_EMOJI}❌ [{score}] {title} [{tier}]", file=sys.stderr)

                    # Detect truncated responses: if Gemini returned valid
                    # JSON but covered far fewer items than we sent, the
                    # reply was likely cut off by max_output_tokens (or the
                    # model just gave up partway). Treat as a failure for
                    # this combo so the next (key, model) gets a chance.
                    # Threshold: at least 60% coverage. Below that, retry.
                    coverage = len(used_keys) / max(1, len(batch_entries))
                    min_coverage = 0.6
                    if coverage < min_coverage:
                        # Don't promote anything from this partial response
                        # — roll back. We'll try next combo.
                        for e_check in batch_entries:
                            metadata.pop(get_entry_link(e_check), None)
                        # Drop any entries we appended this round.
                        # Rebuild passed/removed by stripping batch members we just added.
                        batch_keys = entry_key_set(batch_entries)
                        passed[:] = [p for p in passed if entry_identity_key(p) not in batch_keys]
                        removed[:] = [r for r in removed if entry_identity_key(r) not in batch_keys]
                        raise ValueError(
                            f"truncated response: matched {len(used_keys)}/{len(batch_entries)} "
                            f"items (<{int(min_coverage*100)}% coverage)"
                        )

                    # Successful coverage: immediately recheck any omitted
                    # items once in tiny batches before deferring to pending.
                    missing_entries = [entry for entry in batch_entries if entry_identity_key(entry) not in used_keys]
                    if missing_entries and _recheck_depth < 1:
                        print(f"      {COLOR_ORANGE}🔎 AI omitted {len(missing_entries)} item(s); rechecking individually.{COLOR_END}", file=sys.stderr)
                        rp, rr, rpend, rmeta = classify_entries_with_gemini(journal_name, missing_entries, _recheck_depth=_recheck_depth + 1)
                        extend_unique_entries(passed, rp)
                        extend_unique_entries(removed, rr)
                        extend_unique_entries(pending, rpend)
                        metadata.update(rmeta)
                    else:
                        for entry in missing_entries:
                            pending.append(entry)
                            print(f"      ⏸ AI response missing item after recheck. Pending retry: {entry.get('title','')}", file=sys.stderr)

                    # Success — persist this (key, model) combo for next batches.
                    current_api_index = api_idx
                    current_model_index = model_idx
                    current_model_name = model_name
                    api_success = True
                    print(f"      ✅ AI batch classified using {key_label} + {model_name}", file=sys.stderr)
                    break  # out of model loop

                except Exception as e:
                    last_error = (key_label, model_name, e)
                    cat = gemini_failures.record(key_label, model_name, e)
                    attempts_log.append(f"{key_label}+{model_name}:{cat}")
                    print(f"      {COLOR_RED}✗ {key_label} + {model_name} failed: {safe_error_summary(e)}{COLOR_END}", file=sys.stderr)
                    # Don't retry the same combo — try the next model on this key,
                    # or the next key once all models on this key have been tried.
                    continue

            if api_success:
                break  # out of api loop

            # Done with all models on this key.
            if api_idx != api_attempts[-1]:  # not the last key in rotation
                next_label = gemini_clients[api_attempts[(api_attempts.index(api_idx) + 1) % n_apis]][0]
                print(f"      {COLOR_ORANGE}🔁 All models failed on {key_label}; switching to {next_label}{COLOR_END}", file=sys.stderr)

        if not api_success:
            print(f"      {COLOR_YELLOW}⏸ AI batch failed after trying all keys × models. Deferring {len(batch_entries)} item(s) to pending.{COLOR_END}", file=sys.stderr)
            print(f"      {COLOR_YELLOW}   Attempts: {' → '.join(attempts_log)}{COLOR_END}", file=sys.stderr)
            if last_error:
                lk, lm, le = last_error
                print(f"      {COLOR_YELLOW}   Last error ({lk} + {lm}): {safe_error_summary(le)}{COLOR_END}", file=sys.stderr)
            pending.extend(batch_entries)
            # All keys exhausted — for the next batch, restart rotation from API1.
            # Failed pairs remain disabled or cooling down across batches.
            current_api_index = 0

    return passed, removed, pending, metadata

_DECISION_LIMIT = 15_000


def _decision_cache_key(base, entry):
    title = entry.get('title', '')
    abstract = entry_summary_text(entry)
    payload = [base, entry_identity_key(entry), title, abstract[:4500],
               tag_keywords(title, abstract), find_negative_hints(title, abstract),
               has_a_must_trigger(entry),
               any(h in text_for_entry(entry) for h in THEORY_OVERPROMOTION_HINTS)]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _read_gemini_decisions(path):
    try:
        if path.stat().st_size > 20_000_000:
            return {}
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_gemini_decisions(path, decisions):
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8',
                                         dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            json.dump(dict(list(decisions.items())[-_DECISION_LIMIT:]), f,
                      ensure_ascii=False, separators=(',', ':'))
        os.replace(tmp, path)
    except OSError:
        print("AI decision cache unavailable for writing; continuing.", file=sys.stderr)
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def classify_with_decision_cache(journal_name, entries, _recheck_depth=0):
    """Reuse completed scores, without treating an unanswered request as a rejection."""
    name = os.getenv('RSS_GEMINI_DECISION_CACHE')
    if not name or not entries:
        return classify_entries_with_gemini(journal_name, entries, _recheck_depth=_recheck_depth)
    path = Path(name)
    decisions = _read_gemini_decisions(path)
    policy = [build_gemini_prompt(journal_name), list(MODEL_CANDIDATES),
              (os.getenv('GEMINI_API_VERSION') or '').strip() or 'v1beta',
              hashlib.sha256(Path(__file__).read_bytes()).hexdigest()]
    epoch = hashlib.sha256(json.dumps(policy, ensure_ascii=False).encode()).hexdigest()
    threshold = get_threshold(journal_name)
    keys, metadata = {}, {}
    passed, removed, misses = [], [], []
    reused = 0
    for entry in entries:
        key = _decision_cache_key(epoch, entry)
        link = get_entry_link(entry)
        keys[link] = key
        value = decisions.get(key)
        if (link and isinstance(value, dict) and type(value.get('score')) is int
                and 0 <= value['score'] <= 10 and isinstance(value.get('tier'), str)
                and isinstance(value.get('reason'), str) and isinstance(value.get('tags'), list)
                and all(isinstance(tag, str) for tag in value['tags'])):
            metadata[link] = value
            (passed if value['score'] >= threshold else removed).append(entry)
            decisions.pop(key)
            decisions[key] = value
            reused += 1
        else:
            misses.append(entry)
    print(f"AI-based scoring for {journal_name}: {reused} reused, {len(misses)} require API.", file=sys.stderr)
    fp, fr, pending, fresh = classify_entries_with_gemini(
        journal_name, misses, _recheck_depth=_recheck_depth) if misses else ([], [], [], {})
    for entry in fp + fr:
        link = get_entry_link(entry)
        if link and link in fresh:
            key = keys[link]
            decisions.pop(key, None)
            decisions[key] = fresh[link]
    if reused or fresh:
        _write_gemini_decisions(path, decisions)
    metadata.update(fresh)
    return passed + fp, removed + fr, pending, metadata


def find_xml_items(root):
    namespaces = {
        'atom': 'http://www.w3.org/2005/Atom',
        'rss1': 'http://purl.org/rss/1.0/',
        'rdf': 'http://www.w3.org/1999/02/22-rdf-syntax-ns#',
        'dc': 'http://purl.org/dc/elements/1.1/',
        'content': 'http://purl.org/rss/1.0/modules/content/'
    }
    items = []
    if root.tag == 'rss':
        channel = root.find('channel')
        if channel is not None:
            for item in list(channel.findall('item')):
                link_el = item.find('link')
                link = link_el.text.strip() if link_el is not None and link_el.text else ''
                items.append((item, link, channel, 'rss2'))
    elif root.tag == '{http://www.w3.org/2005/Atom}feed':
        for item in list(root.findall('atom:entry', namespaces=namespaces)):
            link = ''
            link_el = item.find('atom:link', namespaces=namespaces)
            if link_el is not None:
                link = link_el.get('href', '')
            items.append((item, link, root, 'atom'))
    elif root.tag == '{http://www.w3.org/1999/02/22-rdf-syntax-ns#}RDF':
        for item in list(root.findall('rss1:item', namespaces=namespaces)):
            link = item.get(f"{{{namespaces['rdf']}}}about") or ''
            if not link:
                link_el = item.find('rss1:link', namespaces=namespaces)
                link = link_el.text.strip() if link_el is not None and link_el.text else ''
            items.append((item, link, root, 'rss1'))
    return items, namespaces


def entry_by_link(parsed_entries):
    return {get_entry_link(e): e for e in parsed_entries if get_entry_link(e)}


def set_child_text(parent, tag_name, text, cdata=False, attrs=None):
    child = parent.find(tag_name)
    if child is None:
        child = ET.SubElement(parent, tag_name)
    if attrs:
        for key, value in attrs.items():
            child.set(key, value)
    text = xml_compatible_text(text)
    child.text = ET.CDATA(text) if cdata else text
    return child


def article_body_html(author_compact, last_authors, meta, abstract, image_url, publication, tags):
    tier = meta.get('tier', '')
    score = meta.get('score', '')
    reason = meta.get('reason', '')

    tag_html = " ".join([f"<span style='display:inline-block;margin:2px 4px 2px 0;padding:2px 6px;border-radius:999px;background:#eef2ff;color:#3730a3;font-size:12px;'>#{safe_text(t)}</span>" for t in tags])
    score_badge = f"<span style='display:inline-block;padding:4px 9px;border-radius:999px;background:#fee2e2;color:#991b1b;font-weight:700;'>Score {safe_text(str(score))}/10</span>" if score != '' else ""

    # Last authors first (most relevant signal of which group the paper is from),
    # then the full author list. If the full list is short enough that
    # author_compact already equals last_authors verbatim, skip the duplicate.
    prefix_html = ""
    if last_authors:
        prefix_html += f"<p><b>Last authors:</b> {safe_text(last_authors)}</p>"
    if author_compact and author_compact != last_authors:
        prefix_html += f"<p><b>Authors:</b> {safe_text(author_compact)}</p>"
    if publication.get("journal_abbrev"):
        doi = publication.get("doi", "")
        doi_link = f" <a href='https://doi.org/{html.escape(doi, quote=True)}'>DOI</a>" if doi else ""
        prefix_html += f"<p><b>Published as:</b> {safe_text(publication.get('journal_abbrev', ''))}{doi_link}</p>"
    if score_badge:
        prefix_html += f"<p>{score_badge} <b>{safe_text(tier)}</b></p>"
    elif tier:
        prefix_html += f"<p><b>Tier:</b> {safe_text(tier)}</p>"
    if reason:
        prefix_html += f"<p><b>Why:</b> {safe_text(reason)}</p>"
    if tag_html:
        prefix_html += f"<p><b>Tags:</b> {tag_html}</p>"
    if image_url:
        prefix_html += f"<p><img src='{html.escape(image_url, quote=True)}' style='max-width:100%;height:auto;border-radius:10px;' /></p>"
    if abstract:
        prefix_html += f"<hr/><p><b>Abstract:</b> {safe_text(abstract)}</p>"
    return prefix_html


def write_rss2_body(item, body, author):
    set_child_text(item, 'description', body, cdata=True)
    set_child_text(item, f'{{{NS_CONTENT}}}encoded', body, cdata=True)
    if author:
        set_child_text(item, f'{{{NS_DC}}}creator', author)


def ensure_description_prefix(xml_item, feed_type, entry, meta, journal_name):
    authors = get_authors(entry)
    author_metadata = author_metadata_text(authors)
    summary = entry_summary_text(entry)
    score = meta.get('score', '')
    prefix_html = article_body_html(compact_authors(authors), last_authors_text(authors), meta, summary,
                                    get_article_image(entry, journal_name), entry_publication_info(entry, journal_name),
                                    meta.get('tags') or tag_keywords(entry.get('title', ''), summary))

    if feed_type == 'atom':
        set_child_text(xml_item, f'{{{NS_ATOM}}}summary', prefix_html, attrs={'type': 'html'})
        set_child_text(xml_item, f'{{{NS_ATOM}}}content', prefix_html, attrs={'type': 'html'})
        if authors:
            for old in xml_item.findall(f'{{{NS_ATOM}}}author'):
                xml_item.remove(old)
            author_el = ET.SubElement(xml_item, f'{{{NS_ATOM}}}author')
            name_el = ET.SubElement(author_el, f'{{{NS_ATOM}}}name')
            name_el.text = xml_compatible_text(author_metadata)
    elif feed_type == 'rss1':
        # RSS 1.0 (arXiv): description lives in the rss1 default namespace.
        # Without this fix v10 wrote a dangling no-namespace <description>
        # while the original (namespaced) description stayed unchanged,
        # so readers showed the un-enriched abstract.
        set_child_text(xml_item, f'{{{NS_RSS1}}}description', prefix_html)
        set_child_text(xml_item, f'{{{NS_CONTENT}}}encoded', prefix_html, cdata=True)
        if authors:
            set_child_text(xml_item, f'{{{NS_DC}}}creator', author_metadata)
    else:
        # rss2
        write_rss2_body(xml_item, prefix_html, author_metadata if authors else '')

    # Prefix title with score for fast Reeder list triage.
    if score != '':
        if feed_type == 'atom':
            # Some atom feeds (e.g. APS Physical Review series) include
            # multiple <title> nodes per entry, or set type='html' which
            # makes some readers ignore prefix-as-text. We rewrite EVERY
            # atom:title for the entry and force type='text'.
            title_els = xml_item.findall(f'{{{NS_ATOM}}}title')
            for title_el in title_els:
                if title_el.text and not re.match(r'^\[\d{1,2}\]', clean_title_for_display(title_el.text)):
                    title_el.text = xml_compatible_text(f"[{score}] {display_title_for_entry(entry, journal_name, title_el.text)}")
                    title_el.set('type', 'text')
        elif feed_type == 'rss1':
            # APS PRB exposes both <title> and <dc:title>. Reeder and some
            # other readers prefer <dc:title> for display, so prefix BOTH.
            for title_el in xml_item.findall(f'{{{NS_RSS1}}}title') + xml_item.findall(f'{{{NS_DC}}}title'):
                if title_el.text and not re.match(r'^\[\d{1,2}\]', clean_title_for_display(title_el.text)):
                    title_el.text = xml_compatible_text(f"[{score}] {display_title_for_entry(entry, journal_name, title_el.text)}")
        else:
            title_el = xml_item.find('title')
            if title_el is not None and title_el.text and not re.match(r'^\[\d{1,2}\]', clean_title_for_display(title_el.text)):
                title_el.text = xml_compatible_text(f"[{score}] {display_title_for_entry(entry, journal_name, title_el.text)}")


def append_synthetic_rss_item(root, entry, meta, journal_name):
    """Append a passed entry to the output XML when it is no longer in the
    source feed (typical for items that were pending in a previous run and
    Gemini classified successfully this run). Supports rss2, atom, and rss1.
    """
    tag = root.tag
    title_text = display_title_for_entry(entry, journal_name)
    score = meta.get('score', '')
    titled = xml_compatible_text(f"[{score}] {title_text}" if score != '' else title_text)
    link = xml_compatible_text(get_entry_link(entry))
    pub = xml_compatible_text(entry.get('published', '') or entry.get('updated', ''))

    if tag == 'rss':
        channel = root.find('channel')
        if channel is None:
            return False
        item = ET.SubElement(channel, 'item')
        ET.SubElement(item, 'title').text = titled
        ET.SubElement(item, 'link').text = link
        guid = ET.SubElement(item, 'guid')
        guid.set('isPermaLink', 'true')
        guid.text = xml_compatible_text(link or entry.get('id', '') or title_text)
        if pub:
            ET.SubElement(item, 'pubDate').text = pub
        ensure_description_prefix(item, 'rss2', entry, meta, journal_name)
        return True

    if tag == '{http://www.w3.org/2005/Atom}feed':
        ns_atom = 'http://www.w3.org/2005/Atom'
        new_entry = ET.SubElement(root, f'{{{ns_atom}}}entry')
        title_el = ET.SubElement(new_entry, f'{{{ns_atom}}}title')
        title_el.text = titled
        link_el = ET.SubElement(new_entry, f'{{{ns_atom}}}link')
        if link:
            link_el.set('href', link)
        id_el = ET.SubElement(new_entry, f'{{{ns_atom}}}id')
        id_el.text = xml_compatible_text(entry.get('id', '') or link or title_text)
        if pub:
            pub_el = ET.SubElement(new_entry, f'{{{ns_atom}}}published')
            pub_el.text = pub
            upd_el = ET.SubElement(new_entry, f'{{{ns_atom}}}updated')
            upd_el.text = pub
        ensure_description_prefix(new_entry, 'atom', entry, meta, journal_name)
        return True

    if tag == '{http://www.w3.org/1999/02/22-rdf-syntax-ns#}RDF':
        ns_rss1 = 'http://purl.org/rss/1.0/'
        ns_rdf = 'http://www.w3.org/1999/02/22-rdf-syntax-ns#'
        item = ET.SubElement(root, f'{{{ns_rss1}}}item')
        if link:
            item.set(f'{{{ns_rdf}}}about', link)
        title_el = ET.SubElement(item, f'{{{ns_rss1}}}title')
        title_el.text = titled
        link_el = ET.SubElement(item, f'{{{ns_rss1}}}link')
        link_el.text = link
        ensure_description_prefix(item, 'rss1', entry, meta, journal_name)
        # Keep the rdf:Seq listing in sync for arXiv readers that iterate it.
        for channel in root.findall(f'{{{ns_rss1}}}channel'):
            items_el = channel.find(f'{{{ns_rss1}}}items')
            if items_el is not None:
                seq = items_el.find(f'{{{ns_rdf}}}Seq')
                if seq is not None and link:
                    li = ET.SubElement(seq, f'{{{ns_rdf}}}li')
                    li.set(f'{{{ns_rdf}}}resource', link)
        return True

    return False


def add_full_abstracts(entries):
    """Replace teaser-length RSS summaries with the full abstract from OpenAlex.

    APS and Science pages answer 403 to scripts; this open index returns the
    abstract by DOI. Any failure leaves the RSS summary as it was.
    """
    wanted = {}
    for entry in entries:
        link = get_entry_link(entry) or ''
        match = re.search(r'10\.\d{4,9}/[^?#\s]+', entry.get('prism_doi') or link)
        doi = match[0] if match else ('10.1038/' + link.rsplit('/', 1)[-1] if 'nature.com/articles/' in link else '')
        if doi and len(entry_summary_text(entry)) < 400:
            wanted.setdefault(doi.lower().rstrip('.'), []).append(entry)
    if not wanted:
        return
    dois, added = sorted(wanted), 0
    # Without a (free) key OpenAlex allows only a small daily budget per IP,
    # which shared CI runners can exhaust.
    key = {'api_key': os.environ['OPENALEX_API_KEY']} if os.getenv('OPENALEX_API_KEY') else {}
    try:
        for start in range(0, len(dois), 40):
            response = requests.get('https://api.openalex.org/works', timeout=30, params={
                'filter': 'doi:' + '|'.join(dois[start:start + 40]), 'per-page': 50,
                'select': 'doi,abstract_inverted_index', **key})
            response.raise_for_status()
            for work in response.json().get('results', []):
                index = work.get('abstract_inverted_index') or {}
                words = sorted((position, word) for word, positions in index.items() for position in positions)
                abstract = re.sub(r'^Abstract\s+', '', ' '.join(word for _, word in words))
                for entry in wanted.get((work.get('doi') or '').lower().replace('https://doi.org/', ''), []):
                    if len(abstract) > len(entry_summary_text(entry)) + 100:
                        entry['summary'] = abstract
                        added += 1
        # The index lags a few days behind new Nature-family papers, whose pages
        # are readable and carry the abstract in a meta tag (s4… = research IDs).
        for entry in (entry for group in wanted.values() for entry in group):
            link = get_entry_link(entry) or ''
            if 'nature.com/articles/s4' in link and len(entry_summary_text(entry)) < 400:
                page = requests.get(link, timeout=20, headers=_BROWSER_HEADERS).text
                match = re.search(r'<meta name="dc\.description" content="([^"]*)"', page)
                abstract = html.unescape(match[1]) if match else ''
                if len(abstract) > len(entry_summary_text(entry)) + 100:
                    entry['summary'] = abstract
                    added += 1
    except (requests.exceptions.RequestException, ValueError) as error:
        print(f"  ⚠ Abstract lookup stopped early: {type(error).__name__}", file=sys.stderr)
    print(f"  📄 Full abstract added for {added} of {len(wanted)} papers with a short RSS summary", file=sys.stderr)


def filter_rss_for_journal(journal_name, feed_url, pending_records=None):
    target_url = feed_url.strip('<> ')
    print(f"\n{'='*80}\n{COLOR_BOLD}{COLOR_BLUE}📚 {journal_name}{COLOR_END}\n{target_url}\n{'='*80}", file=sys.stderr)
    response = requests.get(target_url, timeout=30)
    response.raise_for_status()
    raw_xml = response.content
    parsed_feed = feedparser.parse(raw_xml)
    source_entries = list(parsed_feed.entries)
    retry_entries = [entry_from_pending_record(r) for r in (pending_records or [])]
    if retry_entries:
        print(f"  ⏸ Retrying {len(retry_entries)} pending papers from previous runs", file=sys.stderr)
    entries_to_classify = dedupe_entries_by_link_or_title(retry_entries + source_entries)
    add_full_abstracts(entries_to_classify)

    threshold = get_threshold(journal_name)

    keyword_passed_entries, gemini_pending_entries = [], []
    keyword_removed_entries = []
    meta_by_link = {}

    for entry in entries_to_classify:
        title = entry.get('title', '')
        summary = entry_summary_text(entry)
        link = get_entry_link(entry)
        autopass_kw = find_title_autopass(title)
        if autopass_kw:
            tags = tag_keywords(title, summary)
            score = 10 if any(k in autopass_kw.lower() for k in ["arpes", "csv3sb5", "rbv3sb5", "v3sb5"]) else 9
            keyword_passed_entries.append(entry)
            meta_by_link[link] = {
                "tier": score_to_tier(score),
                "score": score,
                "reason": f"title strong match: {autopass_kw}",
                "tags": tags or [autopass_kw.replace(" ", "")],
            }
            print(f"  ✅ [{score}] {title} (title strong match: {autopass_kw})", file=sys.stderr)
            continue


        whitelisted_author = find_whitelisted_author(get_authors(entry))
        if whitelisted_author:
            tags = tag_keywords(title, summary)
            score = 10 if has_a_must_trigger(entry) else 9
            keyword_passed_entries.append(entry)
            meta_by_link[link] = {
                "tier": score_to_tier(score),
                "score": score,
                "reason": f"author whitelist: {whitelisted_author}",
                "tags": tags or ["authorWhitelist"],
            }
            print(f"  ✅ [{score}] {title} (author whitelist: {whitelisted_author})", file=sys.stderr)
            continue

        # Hard pre-filter: kill biology/medicine/climate/cosmology before
        # spending Gemini API calls on them. This list is curated to avoid
        # blocking physics terms — see HARD_REJECT_KEYWORDS comment.
        reject_kw, reject_loc = find_hard_reject(title, summary)
        if reject_kw:
            keyword_removed_entries.append(entry)
            meta_by_link[link] = {
                "tier": "D_ARCHIVE",
                "score": 0,
                "reason": f"hard reject: '{reject_kw}' in {reject_loc}",
                "tags": [],
            }
            print(f"  ❌ {title}  ('{COLOR_RED}{COLOR_BOLD}{reject_kw}{COLOR_END}' in {reject_loc})", file=sys.stderr)
            continue

        gemini_pending_entries.append(entry)

    gemini_passed_entries, gemini_removed_entries, gemini_retry_entries, gemini_meta = classify_with_decision_cache(journal_name, gemini_pending_entries)
    meta_by_link.update(gemini_meta)

    classified_keys = entry_key_set(
        keyword_passed_entries
        + keyword_removed_entries
        + gemini_passed_entries
        + gemini_removed_entries
        + gemini_retry_entries
    )
    missing_after_first_pass = [e for e in entries_to_classify if entry_identity_key(e) not in classified_keys]
    if missing_after_first_pass:
        print(
            f"  {COLOR_ORANGE}🔎 Coverage audit found {len(missing_after_first_pass)} unclassified paper(s); rechecking with AI.{COLOR_END}",
            file=sys.stderr,
        )
        retry_passed, retry_removed, retry_pending, retry_meta = classify_with_decision_cache(
            journal_name,
            missing_after_first_pass,
            _recheck_depth=1,
        )
        extend_unique_entries(gemini_passed_entries, retry_passed)
        extend_unique_entries(gemini_removed_entries, retry_removed)
        extend_unique_entries(gemini_retry_entries, retry_pending)
        meta_by_link.update(retry_meta)

    final_classified_keys = entry_key_set(
        keyword_passed_entries
        + keyword_removed_entries
        + gemini_passed_entries
        + gemini_removed_entries
        + gemini_retry_entries
    )
    still_missing = [e for e in entries_to_classify if entry_identity_key(e) not in final_classified_keys]
    for entry in still_missing:
        gemini_retry_entries.append(entry)
        print(f"  {COLOR_YELLOW}⏸ Coverage audit forced pending retry: {entry.get('title', '')}{COLOR_END}", file=sys.stderr)

    passed_entries = keyword_passed_entries + gemini_passed_entries
    passed_links = set(get_entry_link(e) for e in passed_entries)

    root = ET.fromstring(raw_xml)
    xml_items, namespaces = find_xml_items(root)
    parsed_map = entry_by_link(entries_to_classify)

    if root.tag == 'rss':
        channel = root.find('channel')
        for item, link, parent, feed_type in xml_items:
            if link not in passed_links:
                channel.remove(item)
            else:
                ensure_description_prefix(item, feed_type, parsed_map.get(link, {}), meta_by_link.get(link, {}), journal_name)
    elif root.tag == '{http://www.w3.org/2005/Atom}feed':
        for item, link, parent, feed_type in xml_items:
            if link not in passed_links:
                root.remove(item)
            else:
                ensure_description_prefix(item, feed_type, parsed_map.get(link, {}), meta_by_link.get(link, {}), journal_name)
    elif root.tag == '{http://www.w3.org/1999/02/22-rdf-syntax-ns#}RDF':
        for item, link, parent, feed_type in xml_items:
            if link not in passed_links:
                root.remove(item)
            else:
                ensure_description_prefix(item, feed_type, parsed_map.get(link, {}), meta_by_link.get(link, {}), journal_name)
        for channel in root.findall('rss1:channel', namespaces=namespaces):
            items = channel.find('rss1:items', namespaces=namespaces)
            if items is not None:
                rdf_seq = items.find('rdf:Seq', namespaces=namespaces)
                if rdf_seq is not None:
                    for li in list(rdf_seq.findall('rdf:li', namespaces=namespaces)):
                        if li.get(f"{{{namespaces['rdf']}}}resource") not in passed_links:
                            rdf_seq.remove(li)

    existing_links = {link for _, link, _, _ in xml_items}
    for entry in passed_entries:
        link = get_entry_link(entry)
        if link and link not in existing_links:
            appended = append_synthetic_rss_item(root, entry, meta_by_link.get(link, {}), journal_name)
            if appended:
                print(f"  ✅ Added previously pending paper to RSS: {entry.get('title','')}", file=sys.stderr)
            else:
                print(f"  ⏸ Passed pending paper could not be inserted into non-RSS feed: {entry.get('title','')}", file=sys.stderr)

    buffer = BytesIO()
    ET.ElementTree(root).write(buffer, encoding='utf-8', xml_declaration=True, pretty_print=True)
    from rss_publication import stabilize_feed
    published_xml = stabilize_feed(buffer.getvalue(), journal_name, pending_records or [],
                                   f'filtered_feed_{journal_name}.xml')
    return published_xml, keyword_passed_entries, gemini_passed_entries, keyword_removed_entries, gemini_removed_entries, gemini_retry_entries, meta_by_link


def paper_record(entry, journal, source, meta):
    authors = get_authors(entry)
    date = entry.get('published_parsed') or entry.get('updated_parsed')
    m = meta.get(get_entry_link(entry), {})
    return {
        "journal": journal,
        "source": source,
        "title": display_title_for_entry(entry, journal),
        "link": get_entry_link(entry),
        "authors": compact_authors(authors),
        "last_authors": last_authors_text(authors),
        "summary": entry_summary_text(entry),
        "tier": m.get('tier', ''),
        "score": m.get('score', ''),
        "reason": m.get('reason', ''),
        "tags": m.get('tags', []),
        "image": get_article_image(entry, journal),
        "publication": entry_publication_info(entry, journal),
        "rss_date": formatdate(timegm(date), usegmt=True) if date else '',
    }


def rescued_reference_records(removed, journal, meta):
    for entry in removed:
        if is_reference_read(entry.get('title'), entry_summary_text(entry)):
            record = paper_record(entry, journal, AI_SOURCE, meta)
            record['reference_only'] = True
            yield record


def create_email_body_file(content):
    with open('filtered_titles.txt', 'w', encoding='utf-8') as f:
        f.write(content)


def create_results_html_file(email_body_content):
    lines = email_body_content.strip().split('\n')
    html_parts = ["""<!DOCTYPE html><html lang='en'><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width, initial-scale=1.0'><title>Filtered Paper Results</title><script src='https://cdn.tailwindcss.com'></script></head><body class='bg-gray-100 p-8'><div class='mb-6'><a href='index.html' class='inline-flex items-center px-4 py-2 bg-indigo-600 text-white font-semibold rounded hover:bg-indigo-700'>← To Main</a></div><div class='max-w-7xl mx-auto bg-white rounded-xl shadow-2xl p-8'><h1 class='text-3xl font-bold text-gray-800 mb-6 text-center'>Filtered Paper Results</h1><div class='space-y-2'>"""]
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if line.startswith('---'):
            html_parts.append(f"<h2 class='text-xl font-bold text-indigo-700 mt-6 mb-2'>{html.escape(line.replace('---','').strip())}</h2>")
        elif line.endswith(':'):
            html_parts.append(f"<p class='text-lg font-semibold text-gray-800 mt-4'>{html.escape(line)}</p>")
        else:
            m = re.match(r'^(.*?)\s(.+)\s\((http[s]?://.+)\)$', line)
            if m:
                emoticon, title, link = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
                html_parts.append(f"<div class='p-2 bg-gray-50 rounded-lg shadow-sm hover:bg-gray-100'><p class='text-gray-700 text-sm font-medium'>{html.escape(emoticon)} <a href='{html.escape(link)}' target='_blank' class='text-blue-600 hover:underline'>{html.escape(strip_html(title))}</a></p></div>")
            else:
                html_parts.append(f"<p class='text-gray-600 ml-6'>{html.escape(line)}</p>")
    html_parts.append("</div></div></body></html>")
    with open('filtered_results.html', 'w', encoding='utf-8') as f:
        f.write('\n'.join(html_parts))


def create_slideshow_html(records):
    """Create a slide-by-slide reading view for today's passed papers."""
    def score_value(r):
        try:
            return float(r.get('score', 0) or 0)
        except Exception:
            return 0

    sorted_records = sorted(
        (r for r in records if not r.get('reference_only')),
        key=lambda r: (tier_rank(r.get('tier', '')), -score_value(r), r.get('journal', ''), r.get('title', '')),
    )
    slides = []
    for r in sorted_records:
        slides.append({
            "title": strip_html(r.get('title', 'No title')),
            "journal": strip_html(r.get('journal', '')),
            "source": strip_html(r.get('source', '')),
            "link": r.get('link', ''),
            "authors": strip_html(r.get('authors', '')),
            "last_authors": strip_html(r.get('last_authors', '')),
            "summary": strip_html(r.get('summary', '')),
            "tier": strip_html(r.get('tier', '')),
            "score": str(r.get('score', '')),
            "reason": strip_html(r.get('reason') or 'keyword/AI passed'),
            "tags": [strip_html(str(t)) for t in (r.get('tags') or [])[:8]],
        })
    slides_json = json.dumps(slides, ensure_ascii=False).replace('</', '<\\/')

    html_doc = f"""<!DOCTYPE html>
<html lang='en'>
<head>
<meta charset='UTF-8'>
<meta name='viewport' content='width=device-width, initial-scale=1.0'>
<title>Daily Paper Slideshow</title>
<style>
  :root {{
    color-scheme: light;
    --bg: #eef2f7;
    --paper: #ffffff;
    --ink: #111827;
    --muted: #64748b;
    --line: #dbe3ef;
    --accent: #2563eb;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    min-height: 100vh;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    background: var(--bg);
    color: var(--ink);
  }}
  .shell {{ max-width: 1180px; margin: 0 auto; padding: 24px; }}
  .topbar {{ display: flex; align-items: center; justify-content: space-between; gap: 16px; margin-bottom: 16px; }}
  .topbar a, button {{
    border: 1px solid var(--line);
    border-radius: 8px;
    background: var(--paper);
    color: var(--ink);
    padding: 10px 14px;
    font-weight: 700;
    text-decoration: none;
    cursor: pointer;
  }}
  button.primary {{ background: var(--accent); border-color: var(--accent); color: white; }}
  button:disabled {{ opacity: 0.45; cursor: not-allowed; }}
  .counter {{ color: var(--muted); font-weight: 700; }}
  .slide {{
    min-height: calc(100vh - 154px);
    background: var(--paper);
    border: 1px solid var(--line);
    border-radius: 12px;
    padding: clamp(22px, 4vw, 48px);
    box-shadow: 0 20px 50px rgba(15, 23, 42, 0.10);
    display: flex;
    flex-direction: column;
    gap: 18px;
  }}
  .badges {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
  .badge {{ border-radius: 999px; padding: 6px 10px; background: #eef2ff; color: #3730a3; font-size: 13px; font-weight: 800; }}
  .score {{ background: #fee2e2; color: #991b1b; }}
  h1 {{ margin: 0; font-size: clamp(30px, 5vw, 58px); line-height: 1.05; letter-spacing: 0; max-width: 18ch; }}
  .meta, .authors, .why, .abstract {{ font-size: clamp(15px, 1.8vw, 19px); line-height: 1.55; }}
  .meta, .authors {{ color: var(--muted); }}
  .why strong, .abstract strong, .authors strong {{ color: var(--ink); }}
  .abstract {{
    border-top: 1px solid var(--line);
    padding-top: 18px;
    max-width: 88ch;
  }}
  .tags {{ display: flex; flex-wrap: wrap; gap: 8px; }}
  .tag {{ border-radius: 999px; padding: 5px 9px; background: #f1f5f9; color: #475569; font-size: 13px; font-weight: 700; }}
  .link {{ color: var(--accent); font-weight: 800; text-decoration: none; }}
  .controls {{ display: flex; justify-content: space-between; gap: 12px; margin-top: 16px; }}
  .empty {{ padding: 48px; background: var(--paper); border: 1px solid var(--line); border-radius: 12px; color: var(--muted); }}
  @media (max-width: 720px) {{
    .shell {{ padding: 14px; }}
    .topbar, .controls {{ align-items: stretch; flex-direction: column; }}
    h1 {{ max-width: none; }}
    .slide {{ min-height: auto; }}
  }}
</style>
</head>
<body>
<main class='shell'>
  <div class='topbar'>
    <a href='briefing.html'>Back to Briefing</a>
    <div class='counter' id='counter'></div>
  </div>
  <section class='slide' id='slide' aria-live='polite'></section>
  <div class='controls'>
    <button id='prev'>Prev</button>
    <button class='primary' id='next'>Next</button>
  </div>
</main>
<script>
const slides = {slides_json};
let index = 0;
const slideEl = document.getElementById('slide');
const counterEl = document.getElementById('counter');
const prevBtn = document.getElementById('prev');
const nextBtn = document.getElementById('next');

function textEl(tag, className, text) {{
  const el = document.createElement(tag);
  if (className) el.className = className;
  el.textContent = text || '';
  return el;
}}

function render() {{
  slideEl.replaceChildren();
  if (!slides.length) {{
    slideEl.className = 'empty';
    slideEl.textContent = 'No papers passed the filters in this run.';
    counterEl.textContent = '0 / 0';
    prevBtn.disabled = true;
    nextBtn.disabled = true;
    return;
  }}
  slideEl.className = 'slide';
  const r = slides[index];
  const badges = document.createElement('div');
  badges.className = 'badges';
  if (r.score) badges.appendChild(textEl('span', 'badge score', `${{r.score}}/10`));
  if (r.tier) badges.appendChild(textEl('span', 'badge', r.tier));
  if (r.journal) badges.appendChild(textEl('span', 'badge', r.journal));
  slideEl.appendChild(badges);

  slideEl.appendChild(textEl('h1', '', r.title));
  slideEl.appendChild(textEl('p', 'meta', [r.journal, r.source && 'Filter: ' + r.source].filter(Boolean).join(' | ')));

  if (r.last_authors || r.authors) {{
    const authors = document.createElement('p');
    authors.className = 'authors';
    authors.textContent = '';
    if (r.last_authors) authors.append('Last authors: ' + r.last_authors);
    if (r.authors) authors.append((r.last_authors ? ' | ' : '') + 'Authors: ' + r.authors);
    slideEl.appendChild(authors);
  }}

  if (r.reason) {{
    const why = document.createElement('p');
    why.className = 'why';
    const strong = textEl('strong', '', 'Why: ');
    why.appendChild(strong);
    why.append(r.reason);
    slideEl.appendChild(why);
  }}

  if (r.tags && r.tags.length) {{
    const tags = document.createElement('div');
    tags.className = 'tags';
    r.tags.forEach(tag => tags.appendChild(textEl('span', 'tag', '#' + tag)));
    slideEl.appendChild(tags);
  }}

  if (r.summary) {{
    const abstract = document.createElement('p');
    abstract.className = 'abstract';
    const strong = textEl('strong', '', 'Abstract: ');
    abstract.appendChild(strong);
    abstract.append(r.summary);
    slideEl.appendChild(abstract);
  }}

  if (r.link) {{
    const link = document.createElement('a');
    link.className = 'link';
    link.href = r.link;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.textContent = 'Open paper';
    slideEl.appendChild(link);
  }}

  counterEl.textContent = `${{index + 1}} / ${{slides.length}}`;
  prevBtn.disabled = index === 0;
  nextBtn.disabled = index === slides.length - 1;
}}

prevBtn.addEventListener('click', () => {{ index = Math.max(0, index - 1); render(); }});
nextBtn.addEventListener('click', () => {{ index = Math.min(slides.length - 1, index + 1); render(); }});
document.addEventListener('keydown', event => {{
  if (event.key === 'ArrowLeft') prevBtn.click();
  if (event.key === 'ArrowRight') nextBtn.click();
}});
render();
</script>
</body>
</html>"""
    with open('slides.html', 'w', encoding='utf-8') as f:
        f.write(html_doc)

def tier_rank(tier):
    order = {'A_MUST_READ': 0, 'B_IMPORTANT_CONDMAT': 1, 'C_MAYBE': 2, 'C_MAYBE_UNCLASSIFIED': 3, '': 4}
    return order.get(tier, 4)


MUST_READ_FILE = 'must_read.xml'
REFERENCE_READ_FILE = 'reference_read.xml'


def add_list_thumbnail(item, article_url, image_url):
    if not image_url:
        return
    try:
        url = urljoin(article_url, image_url.strip())
        parts = urlsplit(url)
        if parts.scheme not in ('http', 'https') or not parts.hostname:
            return
    except ValueError:
        return
    ET.SubElement(item, f'{{{NS_MEDIA}}}thumbnail', url=xml_compatible_text(url))
    ET.SubElement(item, f'{{{NS_MEDIA}}}content', url=xml_compatible_text(url), medium='image')


def write_must_read_feed(records):
    write_briefing_feed(records, MUST_READ_FILE, 'Must Read', 'A. MUST READ from the morning paper briefing.')


def write_briefing_feed(records, filename, label, description):
    channel = ET.Element("channel")
    root = ET.Element("rss", version="2.0", nsmap={'media': NS_MEDIA})
    root.append(channel)
    def field(parent, name, value):
        ET.SubElement(parent, name).text = xml_compatible_text(str(value or ''))
    field(channel, 'title', f'Morning Paper Briefing: {label}')
    field(channel, 'link', 'https://hoonica7.github.io/rss-filter/briefing.html')
    field(channel, 'description', description)
    for record in records:
        item = ET.SubElement(channel, 'item')
        score = record.get('score', '')
        title = record['title']
        if score != '' and not re.match(r'^\[\d{1,2}\]', title):
            title = f"[{score}] {title}"
        field(item, 'title', title)
        field(item, 'link', record['link'])
        field(item, 'guid', record['link'])
        field(item, 'category', record.get('journal'))
        if record.get('rss_date'):
            field(item, 'pubDate', record['rss_date'])
        compact = record.get('authors', '')
        last = record.get('last_authors', '')
        summary = record.get('summary', '')
        body = article_body_html(compact, last, record, summary, record.get('image'),
                                 record.get('publication') or {},
                                 record.get('tags') or tag_keywords(record['title'], summary))
        author = formatted_author_metadata(compact, last) if last else ''
        write_rss2_body(item, body, author)
        add_list_thumbnail(item, record['link'], record.get('image'))
    ET.ElementTree(root).write(filename, encoding='UTF-8', xml_declaration=True)


def create_briefing_html(records, email_body_content=''):
    """Create a fast morning briefing, not a full journal-by-journal browser.

    A/B are listed as papers; C/D are summarized as counts with audit links.
    """
    now_utc = datetime.datetime.utcnow()
    now_texas = now_utc - datetime.timedelta(hours=5)
    now_korea = now_utc + datetime.timedelta(hours=9)

    def score_value(r):
        try:
            return float(r.get('score', 0) or 0)
        except Exception:
            return 0

    # Keep the fast briefing clean: A requires both A tier and a direct trigger.
    def record_has_a_trigger(r):
        fake_entry = {'title': r.get('title', ''), 'summary': r.get('summary', '')}
        return has_a_must_trigger(fake_entry)

    reference_by_link = {}
    for record in records:
        if record.get('link') and (record.get('reference_only') or is_reference_read(record.get('title'), record.get('summary'))):
            reference_by_link.setdefault(record['link'], record)
    reference_items = sorted(reference_by_link.values(), key=lambda r: (-score_value(r), r.get('title', '')))
    write_briefing_feed(reference_items, REFERENCE_READ_FILE, 'Reference Read', 'Reviews, perspectives and tutorials from the morning paper briefing.')
    records = [r for r in records if not r.get('reference_only')]
    a_items = sorted([r for r in records if r.get('tier') == 'A_MUST_READ' and record_has_a_trigger(r)], key=lambda r: (-score_value(r), r.get('journal', ''), r.get('title', '')))
    b_items = sorted([r for r in records if r.get('tier') == 'B_IMPORTANT_CONDMAT' or (r.get('tier') == 'A_MUST_READ' and not record_has_a_trigger(r))], key=lambda r: (-score_value(r), r.get('journal', ''), r.get('title', '')))
    c_items = [r for r in records if str(r.get('tier', '')).startswith('C_') or not r.get('tier')]

    write_must_read_feed(a_items)
    archived_count = sum(1 for line in email_body_content.splitlines() if '❌' in line) if email_body_content else 0

    journal_c_counts = {}
    for r in c_items:
        journal = r.get('journal', 'Unknown')
        journal_c_counts[journal] = journal_c_counts.get(journal, 0) + 1

    def render_paper_list(items, empty_text):
        if not items:
            return f"<p class='text-slate-500'>{html.escape(empty_text)}</p>"
        chunks = ["<ol class='space-y-4 list-decimal list-inside'>"]
        for r in items:
            tags = r.get('tags') or []
            tag_html = ' '.join(f"<span class='text-xs px-2 py-0.5 rounded-full bg-slate-100 text-slate-600'>#{html.escape(str(t))}</span>" for t in tags[:6])
            score = r.get('score', '')
            score_badge = f"<span class='text-xs px-2 py-1 rounded-full bg-rose-100 text-rose-800 font-semibold'>{html.escape(str(score))}/10</span>" if score != '' else ''
            chunks.append(f"""
<li class='pl-1'>
  <div class='inline-block w-full align-top p-4 rounded-xl border bg-white hover:bg-slate-50'>
    <div class='flex flex-wrap items-center gap-2 mb-1'>{score_badge}<span class='text-xs px-2 py-1 rounded-full bg-indigo-50 text-indigo-700'>{html.escape(r.get('journal', ''))}</span><span class='text-xs text-slate-500'>{html.escape(r.get('source', ''))}</span></div>
    <a href='{html.escape(r.get('link', ''))}' target='_blank' class='text-lg font-semibold text-blue-700 hover:underline'>{html.escape(strip_html(r.get('title', 'No title')))}</a>
    {("<p class='text-sm text-slate-700 mt-1'><b>Last authors:</b> " + html.escape(r.get('last_authors', '')) + "</p>") if r.get('last_authors') else ""}
    <p class='text-sm text-slate-700'><b>{html.escape(r.get('journal', ''))}</b> | {html.escape(r.get('authors', ''))}</p>
    <p class='text-sm text-slate-600 mt-1'><b>Why:</b> {html.escape(r.get('reason') or 'keyword/AI passed')}</p>
    <div class='flex flex-wrap gap-1 mt-2'>{tag_html}</div>
    <p class='mt-2'><a href='{html.escape(r.get('link', ''))}' target='_blank' class='text-sm text-blue-600 hover:underline'>Link →</a></p>
  </div>
</li>""")
        chunks.append("</ol>")
        return '\n'.join(chunks)

    if journal_c_counts:
        rows = ''.join(f"<li><span class='font-medium'>{html.escape(journal)}</span>: {count}</li>" for journal, count in sorted(journal_c_counts.items()))
        c_summary = f"<ul class='text-sm text-slate-600 mt-2 grid grid-cols-1 md:grid-cols-2 gap-x-6 gap-y-1'>{rows}</ul>"
    else:
        c_summary = "<p class='text-sm text-slate-500 mt-2'>No Maybe / Theory Watch papers in this run.</p>"

    html_doc = f"""<!DOCTYPE html><html lang='en'><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width, initial-scale=1.0'><title>Morning Paper Briefing</title><script src='https://cdn.tailwindcss.com'></script></head>
<body class='bg-slate-100 p-6'>
<div class='max-w-5xl mx-auto'>
  <div class='mb-6'><a href='index.html' class='inline-flex items-center px-4 py-2 bg-indigo-600 text-white font-semibold rounded hover:bg-indigo-700'>← To Main</a></div>
  <div class='bg-white rounded-2xl shadow-xl p-8'>
    <h1 class='text-3xl font-bold text-slate-900'>[hoonica RSS] Morning Paper Briefing</h1>
    <p class='text-slate-600 mt-2'>Fast skim page: A/B papers are listed; C/D are summarized. Full pass/fail archive remains in the audit page.</p>
    <div class='flex flex-wrap gap-3 mt-4'>
      <a href='slides.html' target='_blank' class='inline-flex items-center px-4 py-2 bg-blue-600 text-white font-semibold rounded hover:bg-blue-700'>Open Slideshow</a>
      <a href='filtered_results.html' target='_blank' class='inline-flex items-center px-4 py-2 bg-slate-700 text-white font-semibold rounded hover:bg-slate-800'>Audit Page</a>
    </div>
    <div class='grid grid-cols-1 md:grid-cols-4 gap-4 my-6'>
      <div class='p-4 rounded-xl bg-red-50'><div class='text-2xl font-bold'>{len(a_items)}</div><div class='text-sm text-slate-600'>A Must Read</div></div>
      <div class='p-4 rounded-xl bg-amber-50'><div class='text-2xl font-bold'>{len(b_items)}</div><div class='text-sm text-slate-600'>B Important CM</div></div>
      <div class='p-4 rounded-xl bg-slate-50'><div class='text-2xl font-bold'>{len(c_items)}</div><div class='text-sm text-slate-600'>C Maybe / Theory Watch</div></div>
      <div class='p-4 rounded-xl bg-gray-50'><div class='text-2xl font-bold'>{archived_count}</div><div class='text-sm text-slate-600'>D Archived / Removed</div></div>
    </div>
    <p class='text-xs text-slate-500 mb-8'>Last updated: {now_texas.strftime('%Y-%m-%d %H:%M')} Texas / {now_korea.strftime('%Y-%m-%d %H:%M')} Korea</p>

    <section class='mt-8'>
      <h2 class='text-2xl font-bold text-red-700 border-b pb-2'>A. MUST READ</h2>
      <div class='mt-4'>{render_paper_list(a_items, 'No A-level papers in this run.')}</div>
    </section>

    <section class='mt-10'>
      <h2 class='text-2xl font-bold text-amber-700 border-b pb-2'>B. IMPORTANT CONDENSED MATTER</h2>
      <div class='mt-4'>{render_paper_list(b_items, 'No B-level papers in this run.')}</div>
    </section>

    <section class='mt-10 p-5 rounded-xl bg-slate-50 border'>
      <h2 class='text-xl font-bold text-slate-800'>C. MAYBE / THEORY WATCH</h2>
      <p class='text-slate-700 mt-2'>{len(c_items)} papers moved to Maybe / Theory Watch. They are kept in the journal-specific RSS feeds and audit page, but hidden from this fast briefing list.</p>
      {c_summary}
    </section>

    <section class='mt-6 p-5 rounded-xl bg-gray-50 border'>
      <h2 class='text-xl font-bold text-slate-800'>D. ARCHIVED</h2>
      <p class='text-slate-700 mt-2'>{archived_count} clearly unrelated or below-threshold papers archived/removed from the filtered RSS feeds.</p>
      <p class='mt-2'><a href='filtered_results.html' target='_blank' class='text-blue-600 hover:underline'>Audit page →</a></p>
    </section>
    <section id='reference-read' class='mt-10'>
      <h2 class='text-2xl font-bold text-teal-800 border-b pb-2'>Reference Read</h2>
      <a href='{REFERENCE_READ_FILE}' type='application/rss+xml' class='text-blue-600 hover:underline'>Reference Read RSS</a>
      <div class='mt-4'>{render_paper_list(reference_items, 'No reference papers in this run.')}</div>
    </section>
  </div>
</div>
</body></html>"""
    with open('briefing.html', 'w', encoding='utf-8') as f:
        f.write(html_doc)

def create_index_html(journal_urls, rss_base_filename):
    now_utc = datetime.datetime.utcnow()
    now_korea = now_utc + datetime.timedelta(hours=9)
    now_texas = now_utc - datetime.timedelta(hours=5)
    html_content = f"""
<!DOCTYPE html><html lang='en'><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width, initial-scale=1.0'><title>Filtered Paper RSS Feeds</title><script src='https://cdn.tailwindcss.com'></script></head>
<body class='bg-gray-100 flex items-center justify-center min-h-screen p-4'><div class='bg-white rounded-xl shadow-2xl p-8 max-w-lg w-full text-center'>
<h1 class='text-3xl font-bold text-gray-800 mb-2'>Filtered Paper RSS Feeds</h1>
<p class='text-gray-600 mb-8'>Journal-specific RSS feeds filtered for private research relevance.</p>
<div class='space-y-4'>
<a href='briefing.html' target='_blank' class='block w-full px-6 py-4 bg-rose-600 text-white font-semibold rounded-lg shadow-md hover:bg-rose-700'>Daily Briefing</a>
<a href='{MUST_READ_FILE}' type='application/rss+xml' class='block w-full px-6 py-4 bg-indigo-600 text-white font-semibold rounded-lg'>Must Read RSS</a>
<a href='{REFERENCE_READ_FILE}' type='application/rss+xml' class='block w-full px-6 py-4 bg-teal-700 text-white font-semibold rounded-lg'>Reference Read RSS</a>
<a href='slides.html' target='_blank' class='block w-full px-6 py-4 bg-blue-600 text-white font-semibold rounded-lg shadow-md hover:bg-blue-700'>Daily Slideshow</a>
"""
    for journal_name in journal_urls.keys():
        filename = f"{rss_base_filename}_{journal_name}.xml"
        html_content += f"<a href='{filename}' target='_blank' class='block w-full px-6 py-4 bg-indigo-600 text-white font-semibold rounded-lg shadow-md hover:bg-indigo-700'>{journal_name} RSS Feed</a>\n"
    html_content += f"""
<a href='filtered_results.html' target='_blank' class='block w-full px-6 py-4 bg-green-600 text-white font-semibold rounded-lg shadow-md hover:bg-green-700'>Passed / Filtered Audit List</a>
</div><div class='mt-8 text-sm text-gray-500'><p>Last Updated (Korea): {now_korea.strftime('%Y-%m-%d %H:%M:%S')} KST</p><p>Last Updated (Texas): {now_texas.strftime('%Y-%m-%d %H:%M:%S')} CDT</p><p>Updates daily at 08:00 and 19:00 CDT</p></div>
<div class='mt-8 text-center text-sm text-gray-500'><a href='https://yilab.rice.edu/people/' target='_blank' class='text-gray-500 hover:text-gray-700 hover:underline'>Created by Jounghoon Hyun</a></div>
</div></body></html>
"""
    with open('index.html', 'w', encoding='utf-8') as f:
        f.write(html_content)


def load_json_file(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def save_json_file(path, obj):
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def restore_classified_count(email_content):
    count = load_json_file('partial_classification_count.json', None)
    if isinstance(count, int) and count >= 0:
        return count
    # Migrate checkpoints written before decision totals were persisted. The
    # audit includes passed AND removed Gemini decisions; briefing records don't.
    return len(re.findall(r'^  (?:🤖|✴️)[✅❌] ', email_content, flags=re.M))


def clear_partial_state():
    for path in ['partial_briefing_records.json', 'partial_email_content.txt',
                 'partial_classification_count.json']:
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass


if __name__ == '__main__':
    OUTPUT_FILE_BASE = 'filtered_feed'
    STATE_FILE = 'last_failed_journal.txt'
    email_content = ''
    briefing_records = []
    classified_count = 0
    PENDING_FILE = 'pending_classification_queue.json'
    pending_queue = load_json_file(PENDING_FILE, {})
    new_pending_queue = {}
    journals_to_process = list(JOURNAL_URLS.items())
    start_index = 0
    resume_mode = False

    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, 'r', encoding='utf-8') as f:
            last_failed = f.read().strip()
        if last_failed and last_failed != 'SUCCESS':
            names = list(JOURNAL_URLS.keys())
            if last_failed in names:
                start_index = names.index(last_failed)
                resume_mode = True

    # If we are resuming after a failed run, restore already processed audit/briefing state.
    # The workflow restores these files from cache before running this script.
    if resume_mode:
        if os.path.exists('partial_email_content.txt'):
            with open('partial_email_content.txt', 'r', encoding='utf-8') as f:
                email_content = f.read()
        briefing_records = load_json_file('partial_briefing_records.json', [])
        classified_count = restore_classified_count(email_content)
        email_content += f"\n\n--- RESUME ---\nResuming from journal: {journals_to_process[start_index][0]}\n\n"
    else:
        clear_partial_state()

    try:
        for journal_name, feed_url in journals_to_process[start_index:]:
            try:
                pending_records_for_journal = pending_queue.get(journal_name, [])
                filtered_xml, keyword_passed, gemini_passed, keyword_removed, gemini_removed, gemini_pending, meta = filter_rss_for_journal(journal_name, feed_url, pending_records_for_journal)
                classified_count += len(gemini_passed) + len(gemini_removed)
                if gemini_pending:
                    new_pending_queue[journal_name] = [serialize_entry_for_pending(e) for e in gemini_pending]
                output_filename = f"{OUTPUT_FILE_BASE}_{journal_name}.xml"
                with open(output_filename, 'wb') as f:
                    f.write(filtered_xml)

                email_content += f"--- {journal_name} ---\n\nPASSED PAPERS:\n"
                if not keyword_passed and not gemini_passed:
                    email_content += 'No papers found matching your filters.\n\n'
                else:
                    for entry in keyword_passed:
                        email_content += f"  ✅ {display_title_for_entry(entry, journal_name)} ({get_entry_link(entry) or 'No link'})\n"
                        reason = (meta.get(get_entry_link(entry), {}) or {}).get('reason', '')
                        source = 'author whitelist' if reason.startswith('author whitelist:') else 'keyword'
                        briefing_records.append(paper_record(entry, journal_name, source, meta))
                    for entry in gemini_passed:
                        email_content += f"  {AI_EMOJI}✅ {display_title_for_entry(entry, journal_name)} ({get_entry_link(entry) or 'No link'})\n"
                        briefing_records.append(paper_record(entry, journal_name, AI_SOURCE, meta))
                    email_content += '\n'

                briefing_records.extend(rescued_reference_records(gemini_removed, journal_name, meta))
                email_content += 'REMOVED PAPERS:\n'
                if not keyword_removed and not gemini_removed:
                    email_content += 'No papers were filtered out.\n\n'
                else:
                    for entry in keyword_removed:
                        email_content += f"  ❌ {entry.get('title', 'No title')} ({get_entry_link(entry) or 'No link'})\n"
                    for entry in gemini_removed:
                        email_content += f"  {AI_EMOJI}❌ {entry.get('title', 'No title')} ({get_entry_link(entry) or 'No link'})\n"
                    email_content += '\n'

                email_content += 'PENDING RETRY PAPERS:\n'
                if not gemini_pending:
                    email_content += 'No papers pending retry.\n\n'
                else:
                    for entry in gemini_pending:
                        email_content += f"  ⏸ {entry.get('title', 'No title')} ({get_entry_link(entry) or 'No link'})\n"
                    email_content += '\n'

                # Persist partial progress after each successful journal. If a later journal fails,
                # the next workflow run can resume without losing already processed results.
                with open('partial_email_content.txt', 'w', encoding='utf-8') as f:
                    f.write(email_content)
                save_json_file('partial_briefing_records.json', briefing_records)
                save_json_file('partial_classification_count.json', classified_count)
                # Preserve unprocessed old pending journals plus newly pending items.
                merged_pending = dict(pending_queue)
                for done_journal in list(JOURNAL_URLS.keys())[:list(JOURNAL_URLS.keys()).index(journal_name)+1]:
                    merged_pending.pop(done_journal, None)
                merged_pending.update(new_pending_queue)
                save_json_file(PENDING_FILE, merged_pending)
            except Exception as e:
                with open(STATE_FILE, 'w', encoding='utf-8') as f:
                    f.write(journal_name)
                email_content += f"\n\nAn error occurred while running the filter script for '{journal_name}':\n{e}\nPlease check workflow logs.\n"
                raise

        with open(STATE_FILE, 'w', encoding='utf-8') as f:
            f.write('SUCCESS')
        # Keep pending items from journals NOT processed in this run (i.e.
        # journals before start_index on a resume run) plus this run's
        # newly-pending items. Without this, a successful resume drops
        # pending items that were saved in a previous partial run.
        final_pending = dict(pending_queue)
        processed_journals = list(JOURNAL_URLS.keys())[start_index:]
        for j in processed_journals:
            final_pending.pop(j, None)
        final_pending.update(new_pending_queue)
        save_json_file(PENDING_FILE, final_pending)
        pending_count = sum(len(items) for items in final_pending.values())
        email_content = classification_status(classified_count, pending_count) + "\n" + AI_LEGEND + "\n\n" + email_content
        create_index_html(JOURNAL_URLS, OUTPUT_FILE_BASE)
        create_results_html_file(email_content)
        create_briefing_html(briefing_records, email_content)
        create_slideshow_html(briefing_records)
        clear_partial_state()
        check_classification_health(classified_count, pending_count)
    finally:
        github_server_url = os.getenv('GITHUB_SERVER_URL')
        github_repository = os.getenv('GITHUB_REPOSITORY')
        github_run_id = os.getenv('GITHUB_RUN_ID')
        if github_server_url and github_repository and github_run_id:
            email_content += f"\n\n---\n\nCheck GitHub Actions run for details:\n{github_server_url}/{github_repository}/actions/runs/{github_run_id}\n"
        create_email_body_file(email_content)
