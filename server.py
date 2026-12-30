#!/usr/bin/env python3
"""
Claude File Connector — a remote MCP server for claude.ai custom connectors.

Purpose
-------
Lets Claude (e.g. Sonnet) download a file from a public website URL and read
its text content inside the chat. Supports HTML pages, PDFs, plain text,
Markdown, CSV, JSON, XML, DOCX, XLSX and PPTX.

Copyright safety (built in, on purpose)
----------------------------------------
* Known pirated-content / paywall-bypass domains are blocked outright.
* robots.txt is honoured.
* Full text is returned only when an open licence is detected
  (Creative Commons CC0/CC-BY family, public domain, MIT/Apache/BSD/GPL,
  or a trusted open host such as *.gov, Wikipedia/Wikimedia, arXiv, PLOS).
* If no open licence can be detected, only a short excerpt (~3,000 chars)
  is returned for review/summary purposes, with a warning to verify rights
  before any further copying or republication. This keeps the tool from
  being a bulk copier of in-copyright books/articles.
* SSRF protection: private/loopback/link-local IPs are blocked and every
  redirect hop is re-validated.
* Hard caps on download size and returned characters keep Render's free
  tier safe.

Transport
---------
Streamable HTTP (what claude.ai custom connectors expect) on 0.0.0.0:$PORT,
endpoint path: /mcp   |   health check: /health
"""

import asyncio
import base64
import csv
import glob
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import tempfile
import time
import zipfile
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser
from xml.etree import ElementTree as ET

import httpx
from bs4 import BeautifulSoup
from mcp.server.fastmcp import FastMCP
from mcp.types import ImageContent, TextContent
from PIL import Image as PILImage, ImageOps
from starlette.requests import Request
from starlette.responses import JSONResponse

# --------------------------------------------------------------------------
# Config (environment-variable driven, sensible free-tier defaults)
# --------------------------------------------------------------------------

PORT = int(os.getenv("PORT", "8000"))
MAX_DOWNLOAD_MB = int(os.getenv("MAX_DOWNLOAD_MB", "15"))
MAX_DOWNLOAD_BYTES = MAX_DOWNLOAD_MB * 1024 * 1024

# How much text a tool returns unless the caller asks for more.
#
# These defaults are deliberately lean: the connector is called by Claude, so
# every character returned lands in the conversation and costs credits. The
# tools stay fully capable - passing a larger max_chars (or max_results) gets
# more, so a caller that needs the whole document just asks for it.
DEFAULT_MAX_CHARS = int(os.getenv("DEFAULT_MAX_CHARS", "12000"))
WEB_PAGE_MAX_CHARS = int(os.getenv("WEB_PAGE_MAX_CHARS", "10000"))
OPEN_SOURCE_MAX_CHARS = int(os.getenv("OPEN_SOURCE_MAX_CHARS", "2000"))
DEFAULT_RESULTS_PER_SOURCE = int(os.getenv("DEFAULT_RESULTS_PER_SOURCE", "3"))
DEFAULT_IMAGE_DIMENSION = int(os.getenv("DEFAULT_IMAGE_DIMENSION", "1024"))
DEFAULT_FRAME_COUNT = int(os.getenv("DEFAULT_FRAME_COUNT", "3"))
DEFAULT_FRAME_DIMENSION = int(os.getenv("DEFAULT_FRAME_DIMENSION", "768"))

MAX_VIDEO_MB = int(os.getenv("MAX_VIDEO_MB", "50"))
MAX_VIDEO_BYTES = MAX_VIDEO_MB * 1024 * 1024
UNKNOWN_LICENSE_MAX_CHARS = 3000
USER_AGENT = "Claude-FileConnector/1.0 (open-license file downloader; respects robots.txt)"

# How much video around a hit find_video_moment shows, in seconds.
VIDEO_WINDOW_SECONDS = 10.0

# Retry / cache tuning -------------------------------------------------------
FETCH_RETRIES = int(os.getenv("FETCH_RETRIES", "2"))          # extra attempts after the first
FETCH_RETRY_BACKOFF = float(os.getenv("FETCH_RETRY_BACKOFF", "0.6"))
CACHE_TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", "600"))  # 10 minutes
CACHE_MAX_ENTRIES = int(os.getenv("CACHE_MAX_ENTRIES", "64"))

# Test-only escape hatch. The SSRF guard blocks private/loopback addresses,
# which is correct in production but stops the test suite from talking to a
# local mock server. It is OFF unless this variable is explicitly set to "1",
# so a deployed instance is never affected.
ALLOW_PRIVATE_HOSTS = os.getenv("CFC_ALLOW_PRIVATE_HOSTS") == "1"

# In-process cache of downloaded bytes, keyed by URL. A repeat request for the
# same file is then served instantly and does not hit the source again.
_cache: dict[str, tuple[float, bytes, str, str]] = {}
_cache_lock = asyncio.Lock()


def _cache_get(url: str) -> dict | None:
    """Return a cached fetch result for url, or None."""
    entry = _cache.get(url)
    if not entry:
        return None
    created, data, content_type, final_url = entry
    if time.time() - created > CACHE_TTL_SECONDS:
        _cache.pop(url, None)
        return None
    return {"success": True, "data": data, "final_url": final_url,
            "content_type": content_type, "status_code": 200, "cached": True}


def _cache_put(url: str, data: bytes, content_type: str, final_url: str) -> None:
    """Store a fetch result, evicting the oldest entries when full."""
    if len(_cache) >= CACHE_MAX_ENTRIES:
        oldest = min(_cache.items(), key=lambda kv: kv[1][0])[0] if _cache else None
        if oldest is not None:
            _cache.pop(oldest, None)
    _cache[url] = (time.time(), data, content_type, final_url)

mcp = FastMCP(
    "Claude File Connector",
    instructions=(
        "Read files from public URLs: web pages, PDFs, Office docs, "
        "spreadsheets, EPUB, images, and video analysed frame by frame. Also "
        "researches a topic across open-access sources. "
        "TOOL CHOICE: read_web_page for articles and docs (strips menus, ads, "
        "cookie banners); download_file for other documents and data; "
        "download_document for xlsx/csv/EPUB/docx/pptx; download_image for "
        "pictures; download_video_frames for a general video overview; "
        "find_video_moment to locate a moment in a long video (scene cuts, "
        "black gaps, silent stretches); transcribe_audio for speech; "
        "fetch_open_sources to research across Wikipedia/arXiv/Crossref; "
        "inspect_url_license or inspect_media_url for unknown sources. "
        "FORMATS: text, md, csv, json, xml, log, py, js, yml, rtf, latex, "
        "ipynb, jsonl, pdf, html, docx, xlsx, pptx, epub; jpg/png/webp/gif/bmp/"
        "tiff; video and audio via ffmpeg. "
        "LIMITS: 15 MB per file, 50 MB per video. Direct file URLs only - "
        "YouTube/Vimeo page links are not supported. "
        "OUTPUT IS LEAN BY DEFAULT: tools return a short excerpt, a few frames "
        "or a small image so responses stay cheap. When the caller needs more, "
        "pass a larger max_chars, frame_count or max_dimension - the limits "
        "allow far more than the defaults. "
        "COPYRIGHT: full text comes back only for open licences (CC, public "
        "domain, MIT/Apache/BSD/GPL) or trusted open hosts (.gov, Wikipedia, "
        "arXiv, PLOS). With license_status 'unknown_license' only a short "
        "excerpt is returned: summarise or quote briefly, say the licence is "
        "unverified, and do not reproduce large amounts. For images and video "
        "of unknown licence, describe what you see but warn before any reuse. "
        "Always credit the source URL and licence. Pirated and paywalled "
        "sources are refused."
    ),
    host="0.0.0.0",
    port=PORT,
    stateless_http=True,
    log_level="INFO",
)


# --------------------------------------------------------------------------
# Trim the tool schemas
#
# Claude re-receives the full tool list with EVERY request to this connector,
# so the schema text is a fixed per-message cost. Pydantic adds a "title" to
# every argument ("Url", "Max Results Per Source", ...) plus one for the
# arguments model itself; none of it helps the model choose a tool, and across
# eleven tools it is close to a thousand characters of pure noise.
#
# Stripping it keeps the schema valid JSON Schema - the property names and
# types, which are what actually matter, are untouched.
# --------------------------------------------------------------------------

def _strip_schema_titles(schema: dict) -> dict:
    """Remove redundant "title" keys from a JSON schema, recursively."""
    if not isinstance(schema, dict):
        return schema
    cleaned = {k: v for k, v in schema.items() if k != "title"}
    for key, value in cleaned.items():
        if isinstance(value, dict):
            cleaned[key] = _strip_schema_titles(value)
        elif isinstance(value, list):
            cleaned[key] = [
                _strip_schema_titles(v) if isinstance(v, dict) else v for v in value
            ]
    return cleaned


def _slim_tool_schemas() -> None:
    """Apply the schema trim to every registered tool."""
    for tool in mcp._tool_manager.list_tools():
        if isinstance(tool.parameters, dict):
            tool.parameters = _strip_schema_titles(tool.parameters)

# --------------------------------------------------------------------------
# Copyright / safety policy data
# --------------------------------------------------------------------------

# Substrings that mark known pirate / paywall-bypass hosts. Hard-blocked.
BLOCKED_HOST_PARTS = [
    "sci-hub.",
    "libgen.",
    "thepiratebay",
    "1337x.",
    "rarbg",
    "z-library",
    "oceanofpdf",
    "pdfcoffee",
    "vdocuments",
    "dokumen.pub",
]

# Hosts whose content is published under open licences by default.
TRUSTED_OPEN_DOMAINS = [
    "wikipedia.org",
    "wikimedia.org",
    "wikisource.org",
    "wikidata.org",
    "arxiv.org",
    "plos.org",
    "frontiersin.org",
    "mdpi.com",
    "openstreetmap.org",
    "europa.eu",
    "un.org",
    "who.int",
    "worldbank.org",
    # Image CDNs whose content is published under free-to-use licences
    "images.pexels.com",
    "images.unsplash.com",
    "cdn.pixabay.com",
]

# (regex, licence label) — checked against page HTML / extracted text.
LICENSE_PATTERNS = [
    (r"creativecommons\.org/(?:licenses|publicdomain)/", "Creative Commons (CC) licence"),
    (r"\bcc[\s-]?by(?:[\s-](?:sa|nc|nd))?\b", "Creative Commons Attribution (CC BY family)"),
    (r"\bcc0\b", "CC0 / Public Domain Dedication"),
    (r"public domain", "Public Domain"),
    (r"\bmit licence\b|\bmit license\b", "MIT Licence"),
    (r"apache license", "Apache Licence"),
    (r"gnu general public license", "GNU GPL"),
    (r"bsd\s+(?:2|3)-clause", "BSD Licence"),
]

# Extra patterns that only make sense for media files/pages (checked in
# addition to LICENSE_PATTERNS when assessing images and videos).
MEDIA_LICENSE_PATTERNS = [
    (r"unsplash license", "Unsplash Licence (free to use)"),
    (r"pexels license", "Pexels Licence (free to use)"),
    (r"pixabay (?:content )?license", "Pixabay Content Licence (free to use)"),
    (r"free to use", "Source states 'free to use'"),
]

_robots_cache: dict[str, RobotFileParser | None] = {}


def _is_trusted_open_host(host: str) -> bool:
    host = host.lower()
    # Covers .gov, .gov.uk, .gov.au, data.gov, nasa.gov, etc.
    if host.endswith(".gov") or ".gov." in host:
        return True
    return any(host == d or host.endswith("." + d) for d in TRUSTED_OPEN_DOMAINS)


def _detect_license(text: str) -> tuple[str, str]:
    """Return (licence_label, evidence_snippet). Label empty if none found.

    Lower-cases its own input so callers cannot accidentally miss a licence by
    forgetting to normalise case first.
    """
    text_lower = (text or "").lower()
    for pattern, label in LICENSE_PATTERNS:
        m = re.search(pattern, text_lower)
        if m:
            start = max(0, m.start() - 60)
            end = min(len(text_lower), m.end() + 60)
            return label, text_lower[start:end].replace("\n", " ").strip()
    return "", ""


def _validate_url(url: str) -> dict | None:
    """Validate scheme/host, block pirate domains and SSRF targets.

    Returns an error dict on failure, None when the URL is acceptable.
    """
    if not url or not isinstance(url, str):
        return {"success": False, "error": "A valid URL string is required."}
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        return {"success": False, "error": f"Blocked scheme '{parsed.scheme}'. Only http/https URLs are allowed."}
    host = (parsed.hostname or "").lower()
    if not host:
        return {"success": False, "error": "URL has no host name."}
    if ALLOW_PRIVATE_HOSTS:
        # Test-only mode (see ALLOW_PRIVATE_HOSTS). Still blocks the hosts that
        # matter for copyright safety, but permits loopback/private addresses
        # so the test suite can talk to a local mock server.
        if any(part in host for part in BLOCKED_HOST_PARTS):
            return {
                "success": False,
                "error": f"Blocked domain '{host}': this host is associated with pirated or paywalled content.",
                "license_status": "blocked_pirate_or_paywall_source",
            }
        return None
    if host in ("localhost",) or host.endswith(".local") or host.endswith(".internal"):
        return {"success": False, "error": "Blocked: localhost/internal host names are not allowed (SSRF protection)."}
    if any(part in host for part in BLOCKED_HOST_PARTS):
        return {
            "success": False,
            "error": f"Blocked domain '{host}': this host is associated with pirated or paywall-bypassed content. "
                     "Only download files you have the right to use (open licence / public domain).",
            "license_status": "blocked_pirate_or_paywall_source",
        }
    # SSRF: refuse anything resolving to a non-public address.
    try:
        infos = socket.gethostbyname_ex(host)
        ips = infos[2] or []
    except Exception:
        # DNS failure — let httpx surface its own clearer error later.
        return None
    for ip in ips:
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast:
            return {
                "success": False,
                "error": f"Blocked: '{host}' resolves to a non-public address ({ip}). (SSRF protection.)",
                "license_status": "blocked_ssrf_risk",
            }
    return None


async def _robots_allowed(url: str) -> bool | None:
    """True/False from robots.txt, or None if robots.txt is unavailable."""
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if origin in _robots_cache:
        parser = _robots_cache[origin]
    else:
        parser = None
        robots_url = origin + "/robots.txt"
        try:
            async with httpx.AsyncClient(timeout=5, headers={"User-Agent": USER_AGENT}) as client:
                resp = await client.get(robots_url, follow_redirects=False)
            if resp.status_code == 200 and resp.text:
                parser = RobotFileParser()
                parser.set_url(robots_url)
                parser.parse(resp.text.splitlines())
        except Exception:
            parser = None
        _robots_cache[origin] = parser
    if parser is None:
        return None
    try:
        return parser.can_fetch(USER_AGENT, url) and parser.can_fetch("*", url)
    except Exception:
        return None


# --------------------------------------------------------------------------
# Text extraction
# --------------------------------------------------------------------------

def _clean(text: str) -> str:
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _xml_text_nodes(data: bytes, member: str) -> str:
    try:
        root = ET.fromstring(data)
    except Exception:
        return ""
    parts = [n.text for n in root.iter() if n.tag.endswith("}t") and n.text]
    return " ".join(parts)


def _extract_csv(data: bytes) -> str:
    """Parse CSV/TSV into tab-separated rows so columns stay distinguishable."""
    try:
        text = data.decode("utf-8-sig", errors="ignore")
    except Exception:
        return ""
    sample = text[:8192]
    delimiter = ","
    try:
        delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except Exception:
        if sample.count("\t") > sample.count(","):
            delimiter = "\t"
    rows = []
    for row in csv.reader(io.StringIO(text), delimiter=delimiter):
        if not any(cell.strip() for cell in row):
            continue
        rows.append("\t".join(cell.strip().replace("\t", " ") for cell in row))
    return _clean("\n".join(rows))


def _extract_xlsx(zf: zipfile.ZipFile, names: list[str]) -> str:
    """Extract xlsx keeping row/column boundaries.

    Reads the sheet XML directly (no external dependency) and emits one line
    per row with cells separated by tabs, so a model can tell where a column
    ends instead of seeing every cell glued into one string.
    """
    shared: list[str] = []
    if "xl/sharedStrings.xml" in names:
        try:
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.iter():
                if si.tag.endswith("}si"):
                    shared.append("".join(n.text or "" for n in si.iter() if n.tag.endswith("}t")))
        except Exception:
            shared = []

    sheet_names = sorted(n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
    out: list[str] = []
    for sheet in sheet_names[:5]:  # first few sheets only
        try:
            root = ET.fromstring(zf.read(sheet))
        except Exception:
            continue
        for row in root.iter():
            if not row.tag.endswith("}row"):
                continue
            cells: list[str] = []
            for cell in row:
                if not cell.tag.endswith("}c"):
                    continue
                ctype = cell.get("t", "")
                value = ""
                if ctype == "s":
                    v = cell.find("{*}v")
                    if v is not None and v.text and v.text.isdigit():
                        idx = int(v.text)
                        value = shared[idx] if idx < len(shared) else ""
                elif ctype == "inlineStr":
                    value = "".join(n.text or "" for n in cell.iter() if n.tag.endswith("}t"))
                else:
                    v = cell.find("{*}v")
                    if v is not None:
                        value = v.text or ""
                    else:
                        value = "".join(n.text or "" for n in cell.iter() if n.tag.endswith("}t"))
                cells.append((value or "").strip())
            if any(cells):
                out.append("\t".join(cells))
        if out:
            out.append("")
    return _clean("\n".join(out))


def _extract_epub(zf: zipfile.ZipFile, names: list[str]) -> tuple[str, str]:
    """Extract an EPUB's title and body text. Returns (text, title)."""
    title = ""
    try:
        if "META-INF/container.xml" in names:
            croot = ET.fromstring(zf.read("META-INF/container.xml"))
            opf_path = ""
            for node in croot.iter():
                if node.tag.endswith("}rootfile"):
                    opf_path = node.get("full-path", "")
                    if opf_path:
                        break
            if opf_path and opf_path in names:
                oroot = ET.fromstring(zf.read(opf_path))
                for node in oroot.iter():
                    if node.tag.endswith("}title") and node.text:
                        title = node.text.strip()
                        break
    except Exception:
        title = ""

    doc_names = sorted(
        n for n in names
        if re.search(r"\.(x?html?|htm|xml)$", n, re.I) and "META-INF" not in n
    )
    chunks: list[str] = []
    for name in doc_names[:80]:
        try:
            raw = zf.read(name)
        except Exception:
            continue
        try:
            soup = BeautifulSoup(raw, "html.parser")
            for tag in soup(["script", "style", "noscript"]):
                tag.decompose()
            body = soup.get_text(separator="\n")
        except Exception:
            body = raw.decode("utf-8", errors="ignore")
        body = _clean(body)
        if body:
            chunks.append(body)
    return _clean("\n\n".join(chunks)), title


# --------------------------------------------------------------------------
# Article extraction (readable "just the article" view of a web page)
# --------------------------------------------------------------------------

# Tags whose text is never part of the article body.
_JUNK_TAGS = ("script", "style", "noscript", "template", "svg", "canvas",
              "iframe", "form", "button", "nav", "aside", "footer", "header")

# Class/id fragments that mark boilerplate we want to strip.
_JUNK_MARKERS = (
    "comment", "sidebar", "footer", "header", "nav", "menu", "advert", "advertisement",
    "ad-", "ads-", "adsbygoogle", "promo", "newsletter", "subscribe", "signup",
    "sign-up", "login", "cookie", "consent", "gdpr", "social", "share", "sharing",
    "related", "recommend", "recirc", "trending", "popular", "breadcrumb",
    "pagination", "pager", "toolbar", "widget", "banner", "popup", "modal",
    "skip-link", "screen-reader", "visually-hidden", "copyright", "footer-nav",
    "masthead", "site-header", "site-footer", "article-meta-extra",
)

# Containers that usually hold the real article.
_ARTICLE_SELECTORS = (
    "article", "main", "[role=main]", ".article-body", ".article-content",
    ".post-content", ".entry-content", ".story-body", ".article__body",
    "#article-body", "#content", ".content-body", ".markdown-body",
)


def _looks_like_junk(tag) -> bool:
    """True if this element is navigation/advertising boilerplate."""
    ident = " ".join(filter(None, [
        " ".join(tag.get("class", []) if isinstance(tag.get("class"), list) else [tag.get("class") or ""]),
        tag.get("id") or "",
        tag.get("role") or "",
    ])).lower()
    if not ident:
        return False
    # Only strip when the marker is a distinctive token, not a substring of a
    # real word (e.g. "ad" must not match "reader" or "header" inside "headers").
    for marker in _JUNK_MARKERS:
        if marker in ("ad-", "ads-", "nav", "menu", "header", "footer"):
            continue  # too generic on their own; handled by token matching below
        if marker in ident:
            return True
    for token in re.split(r"[^a-z0-9]+", ident):
        if token in ("nav", "menu", "banner", "advert", "advertisement", "sidebar",
                     "cookie", "newsletter", "subscribe", "signup", "share",
                     "social", "comment", "comments", "promo", "popup", "modal",
                     "breadcrumb", "pagination", "widget", "trending", "related"):
            return True
    return False


def _strip_junk(soup) -> None:
    """Remove scripts, nav bars, adverts and other non-article elements."""
    for tag in soup(list(_JUNK_TAGS)):
        tag.decompose()
    for tag in soup.find_all(True):
        try:
            if tag.decomposed:
                continue
            if _looks_like_junk(tag):
                tag.decompose()
        except Exception:
            continue


def _pick_article_root(soup):
    """Return the element most likely to hold the article body, else None."""
    best = None
    best_len = 0
    for selector in _ARTICLE_SELECTORS:
        try:
            found = soup.select_one(selector)
        except Exception:
            continue
        if not found:
            continue
        try:
            length = len(found.get_text(strip=True))
        except Exception:
            continue
        if length > best_len:
            best, best_len = found, length
    return best


def _extract_article(data: bytes, url: str) -> dict:
    """Extract a clean article (title, body, links) from an HTML page."""
    soup = BeautifulSoup(data, "html.parser")
    title = ""
    for getter in (
        lambda: soup.find("meta", property="og:title"),
        lambda: soup.find("meta", attrs={"name": "twitter:title"}),
    ):
        try:
            tag = getter()
            if tag and tag.get("content"):
                title = tag["content"].strip()
                break
        except Exception:
            continue
    if not title:
        try:
            if soup.title and soup.title.string:
                title = soup.title.string.strip()
        except Exception:
            pass

    root = _pick_article_root(soup)
    scope = root if root is not None else soup
    _strip_junk(scope)

    try:
        text = scope.get_text(separator="\n")
    except Exception:
        text = ""
    lines = [ln.strip() for ln in text.splitlines()]
    kept: list[str] = []
    seen_blank = False
    for ln in lines:
        if not ln:
            if kept and not seen_blank:
                kept.append("")
                seen_blank = True
            continue
        seen_blank = False
        kept.append(ln)
    article_text = _clean("\n".join(kept))

    # Links worth keeping: in-page anchors that look like article content.
    links: list[dict] = []
    try:
        for a in (root if root is not None else soup).find_all("a", href=True):
            href = a["href"].strip()
            label = a.get_text(strip=True)
            if not href or href.startswith(("#", "javascript:", "mailto:")):
                continue
            if not label:
                continue
            absolute = urljoin(url, href)
            links.append({"text": label[:160], "url": absolute})
            if len(links) >= 60:
                break
    except Exception:
        pass

    return {
        "title": title,
        "article_text": article_text,
        "links": links,
        "used_article_container": root is not None,
    }


def _extract_text(data: bytes, content_type: str, url: str) -> tuple[str, str, str]:
    """Return (extracted_text, title, extractor_name)."""
    ext = os.path.splitext(urlparse(url).path)[1].lower()
    ct = (content_type or "").lower()

    # --- PDF ---------------------------------------------------------------
    if ct.startswith("application/pdf") or ext == ".pdf":
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            pages = []
            for page in reader.pages[:50]:  # cap work on huge PDFs
                try:
                    pages.append(page.extract_text() or "")
                except Exception:
                    pages.append("")
            text = _clean("\n\n".join(pages))
            title = ""
            try:
                meta_title = (reader.metadata or {}).title
                if meta_title:
                    title = str(meta_title)
            except Exception:
                pass
            if not title and text:
                title = text.splitlines()[0][:200]
            return text, title, "pypdf"
        except Exception as exc:
            return "", "", f"pdf-extraction-failed ({exc})"

    # --- HTML --------------------------------------------------------------
    if ct.startswith("text/html") or ext in (".html", ".htm"):
        try:
            soup = BeautifulSoup(data, "html.parser")
            title_tag = soup.title
            title = title_tag.get_text(strip=True) if title_tag else ""
            for tag in soup(["script", "style", "noscript"]):
                tag.decompose()
            return _clean(soup.get_text(separator="\n")), title, "beautifulsoup"
        except Exception as exc:
            return "", "", f"html-extraction-failed ({exc})"

    # --- Office Open XML (docx/xlsx/pptx are zip archives) ------------------
    if ext in (".docx", ".xlsx", ".pptx") or "officedocument" in ct:
        try:
            texts: list[str] = []
            title = ""
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = zf.namelist()
                if ext == ".docx":
                    if "word/document.xml" in names:
                        texts.append(_xml_text_nodes(zf.read("word/document.xml"), "docx"))
                    if "docProps/core.xml" in names:
                        try:
                            croot = ET.fromstring(zf.read("docProps/core.xml"))
                            for node in croot.iter():
                                if node.tag.endswith("}title") and node.text:
                                    title = node.text.strip()
                                    break
                        except Exception:
                            pass
                elif ext == ".xlsx":
                    texts.append(_extract_xlsx(zf, names))
                else:  # pptx
                    for name in sorted(n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)):
                        texts.append(_xml_text_nodes(zf.read(name), "pptx"))
            return _clean("\n".join(t for t in texts if t)), title, "office-xml"
        except Exception as exc:
            return "", "", f"office-extraction-failed ({exc})"

    # --- EPUB ---------------------------------------------------------------
    if ext == ".epub" or "epub+zip" in ct:
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = zf.namelist()
                text, title = _extract_epub(zf, names)
            return text, title, "epub"
        except Exception as exc:
            return "", "", f"epub-extraction-failed ({exc})"

    # --- CSV / TSV (delimiter-aware so columns stay separable) -------------
    if ext in (".csv", ".tsv") or "text/csv" in ct or "text/tab-separated" in ct:
        return _extract_csv(data), "", "csv"

    # --- Jupyter notebooks (.ipynb is a JSON container) ---------------------
    if ext == ".ipynb":
        try:
            notebook = json.loads(data.decode("utf-8-sig", errors="ignore"))
            cells = []
            for cell in notebook.get("cells", []) or []:
                source = cell.get("source", [])
                text = "".join(source) if isinstance(source, list) else str(source)
                if not text.strip():
                    continue
                if cell.get("cell_type") == "code":
                    cells.append(f"[code]\n{text}")
                else:
                    cells.append(text)
            return _clean("\n\n".join(cells)), "", "jupyter-notebook"
        except Exception as exc:
            return "", "", f"notebook-extraction-failed ({exc})"

    # --- JSON Lines --------------------------------------------------------
    if ext in (".jsonl", ".ndjson"):
        lines = []
        for line in data.decode("utf-8-sig", errors="ignore").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                lines.append(json.dumps(obj, ensure_ascii=False))
            except Exception:
                lines.append(line)
        return _clean("\n".join(lines)), "", "jsonl"

    # --- LaTeX -------------------------------------------------------------
    if ext in (".tex", ".latex") or "latex" in ct.split(";")[0]:
        raw = data.decode("utf-8-sig", errors="ignore")
        raw = re.sub(r"(?m)%.*$", "", raw)                     # drop comments
        raw = re.sub(r"\\begin\{(figure|table|tabular|equation|align)\*?\}.*?"
                     r"\\end\{\1\*?\}", " ", raw, flags=re.S)  # drop float bodies
        raw = re.sub(r"\\(?:label|ref|cite|usepackage|documentclass|"
                     r"bibliography|bibliographystyle|newcommand|renewcommand)\s*"
                     r"(?:\[[^\]]*\])?\{[^}]*\}", " ", raw)
        raw = re.sub(r"\\[a-zA-Z]+\s*", " ", raw)              # remaining commands
        raw = raw.replace("{", " ").replace("}", " ").replace("$", " ")
        raw = re.sub(r"&[a-zA-Z]+;", " ", raw)                 # &nbsp; style entities
        raw = re.sub(r"\\[|~]", " ", raw)
        raw = re.sub(r"[ \t]{2,}", " ", raw)
        return _clean(raw), "", "latex"

    # --- RTF ---------------------------------------------------------------
    if ext == ".rtf" or "rtf" in ct.split(";")[0]:
        raw = data.decode("utf-8-sig", errors="ignore")
        title = ""
        # RTF titles appear as {\title My Paper} or {\title{My Paper}}.
        m = re.search(r"\{\\title\s*\{?([^{}]*?)\}?\}", raw)
        if m:
            title = m.group(1).strip()
        # Drop the control words we care about, keep the readable text.
        raw = re.sub(r"\\'([0-9a-fA-F]{2})", "", raw)
        raw = re.sub(r"\\par[d]?\b", "\n", raw)
        raw = re.sub(r"\\(?:line|tab)\b", "\n", raw)
        raw = re.sub(r"\\[a-zA-Z]+-?\d*\s?", "", raw)
        raw = raw.replace("{", "").replace("}", "")
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return _clean(raw), title, "rtf"

    # --- Plain text-ish formats ---------------------------------------------
    if ct.startswith("text/") or ext in (
        ".txt", ".md", ".markdown", ".json", ".xml", ".log",
        ".py", ".js", ".ts", ".html", ".htm", ".ini", ".yaml", ".yml",
        ".ipynb", ".jsonl", ".ndjson", ".tex", ".latex", ".rtf",
    ):
        return _clean(data.decode("utf-8-sig", errors="ignore")), "", "plain-text"

    # --- JSON / XML served without a matching file extension ---------------
    # Many APIs (api.github.com, most REST endpoints) return JSON with no
    # ".json" in the path, so the content-type is the only signal we have.
    if ct.startswith("application/json") or ct.startswith("text/json") or "json" in ct.split(";")[0]:
        return _clean(data.decode("utf-8-sig", errors="ignore")), "", "json"
    if ct.startswith("application/xml") or ct.startswith("text/xml") or "xml" in ct.split(";")[0]:
        return _clean(data.decode("utf-8-sig", errors="ignore")), "", "xml"

    # --- CSV served with an odd content-type -------------------------------
    if "csv" in ct.split(";")[0] or "tab-separated" in ct:
        return _extract_csv(data), "", "csv"

    return "", "", "unsupported-binary"


# --------------------------------------------------------------------------
# Core download routine (shared by all tools)
# --------------------------------------------------------------------------

async def _download(url: str, max_chars: int) -> dict:
    max_chars = max(1000, min(int(max_chars or DEFAULT_MAX_CHARS), 50000))

    error = _validate_url(url)
    if error:
        return error

    fetched = await _fetch_raw(url)
    if not fetched.get("success"):
        return fetched

    robots = fetched.get("robots_allowed")

    data = fetched["data"]
    final_url = fetched["final_url"]
    status_code = fetched.get("status_code")
    content_type = fetched.get("content_type") or ""
    ext_hint = os.path.splitext(urlparse(final_url).path)[1].lower()

    text, title, extractor = _extract_text(data, content_type, final_url)
    host = (urlparse(final_url).hostname or "").lower()

    # Licence assessment: HTML/text sources are searched raw; PDFs via text.
    search_blob = text[:200_000].lower()
    if extractor == "beautifulsoup":
        # Also scan the raw HTML for licence links (CC badges etc.)
        search_blob = data.decode("utf-8", errors="ignore")[:500_000].lower() + "\n" + search_blob
    licence_label, evidence = _detect_license(search_blob)

    if _is_trusted_open_host(host):
        license_status = "trusted_open_source"
        licence_label = licence_label or "Open / public source (government, Wikimedia, arXiv, etc.)"
    elif licence_label:
        license_status = "open_license_detected"
    else:
        license_status = "unknown_license"

    result = {
        "success": True,
        "url": final_url,
        "status_code": status_code,
        "content_type": content_type,
        "size_bytes": len(data),
        "title": title,
        "extractor": extractor,
        "license_status": license_status,
        "license_detected": licence_label or None,
        "license_evidence": evidence or None,
        "robots_allowed": robots,
        "cached": bool(fetched.get("cached")),
    }

    if extractor == "unsupported-binary":
        if content_type.startswith("image/"):
            note = ("This is an image file — use the download_image tool instead so Claude can see it.")
        elif content_type.startswith("video/"):
            note = ("This is a video file — use the download_video_frames tool instead "
                    "(returns representative frames + subtitles).")
        elif content_type.startswith("audio/"):
            note = ("This is an audio file. Audio is not transcribed by this connector — ask for the "
                    "page or a transcript that carries the same text instead.")
        elif ext_hint in (".epub",):
            note = ("This looks like an EPUB but it could not be parsed. The file may be corrupt or "
                    "use an unusual structure — try download_document, or a text/PDF edition.")
        else:
            note = ("Binary file type with no text extractor (audio/archives are not parsed). "
                    "Ask the user for a text/PDF/HTML version, or inspect the source page instead.")
        result.update({
            "extracted_text": "",
            "truncated": False,
            "note": note,
        })
        return result

    if license_status == "unknown_license":
        excerpt = text[:UNKNOWN_LICENSE_MAX_CHARS]
        result.update({
            "extracted_text": excerpt,
            "truncated": len(text) > len(excerpt),
            "char_count_returned": len(excerpt),
            "total_chars_available": len(text),
            "copyright_note": "Licence not verified - short excerpt only. Check rights before reusing.",
        })
        return result

    excerpt = text[:max_chars]
    result.update({
        "extracted_text": excerpt,
        "truncated": len(text) > len(excerpt),
        "char_count_returned": len(excerpt),
        "total_chars_available": len(text),
        "copyright_note": "Open licence detected - attribute the source and follow its terms.",
    })
    return result


# --------------------------------------------------------------------------
# Media helpers: images and video frames
# --------------------------------------------------------------------------

def _assess_media_license(host: str, url: str, search_text: str) -> tuple[str, str, str]:
    """Return (license_status, license_label, evidence) for an image/video."""
    blob = (search_text or "").lower() + " " + (url or "").lower()
    label, evidence = "", ""
    for pattern, pat_label in LICENSE_PATTERNS + MEDIA_LICENSE_PATTERNS:
        m = re.search(pattern, blob)
        if m:
            label = pat_label
            start = max(0, m.start() - 60)
            evidence = blob[start:m.end() + 60].replace("\n", " ").strip()
            break
    if _is_trusted_open_host(host):
        return "trusted_open_source", label or "Open / public source (government, Wikimedia, free-stock CDN, etc.)", evidence
    if label:
        return "open_license_detected", label, evidence
    return "unknown_license", "", ""


async def _fetch_bytes(url: str, max_bytes: int, timeout: float = 30) -> dict:
    """Fetch a URL into memory with the same safety checks as _download.

    On success returns {..., "data": bytes}; on failure returns an error dict
    with success=False (same shape as the text tools).

    Robots note: the robots.txt block is waived for trusted open hosts
    (Wikimedia, .gov, free-stock CDNs) when fetching direct media the user
    explicitly linked — those hosts' robots rules target crawlers/indexers
    (e.g. Wikimedia's Special:FilePath redirector), while the media files
    themselves are openly licensed for direct linking/reuse.
    """
    error = _validate_url(url)
    if error:
        return error
    if await _robots_allowed(url) is False and not _is_trusted_open_host((urlparse(url).hostname or "").lower()):
        return {
            "success": False,
            "error": "Blocked by the site's robots.txt rules. This connector respects robots.txt.",
            "license_status": "blocked_by_robots_txt",
        }
    current_url = url.strip()
    async with httpx.AsyncClient(timeout=timeout, headers={"User-Agent": USER_AGENT}) as client:
        for _ in range(6):
            err = _validate_url(current_url)
            if err:
                return err
            async with client.stream("GET", current_url, follow_redirects=False) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        return {"success": False, "error": f"Redirect with no Location header (HTTP {resp.status_code})."}
                    current_url = urljoin(current_url, location)
                    continue
                if resp.status_code >= 400:
                    return {"success": False, "error": f"Download failed: source returned HTTP {resp.status_code}.",
                            "status_code": resp.status_code, "url": current_url}
                content_type = resp.headers.get("content-type", "")
                declared = resp.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    return {"success": False,
                            "error": f"File is too large ({int(declared) / 1024 / 1024:.1f} MB). Limit is {max_bytes // (1024 * 1024)} MB.",
                            "license_status": "file_too_large"}
                chunks, total = [], 0
                async for chunk in resp.aiter_bytes(65_536):
                    total += len(chunk)
                    if total > max_bytes:
                        return {"success": False, "error": "File exceeded the size limit and was aborted.",
                                "license_status": "file_too_large"}
                    chunks.append(chunk)
                return {
                    "success": True,
                    "data": b"".join(chunks),
                    "url": current_url,
                    "status_code": resp.status_code,
                    "content_type": content_type,
                    "size_bytes": total,
                }
    return {"success": False, "error": "Too many redirects (maximum 5 hops).", "license_status": "too_many_redirects"}


async def _fetch_to_file(url: str, max_bytes: int, timeout: float = 90) -> dict:
    """Stream a (potentially large) file to a temp file. Returns its path.

    Robots policy matches _fetch_bytes: waived for trusted open hosts when
    fetching direct media the user explicitly linked (see there).
    """
    error = _validate_url(url)
    if error:
        return error
    if await _robots_allowed(url) is False and not _is_trusted_open_host((urlparse(url).hostname or "").lower()):
        return {
            "success": False,
            "error": "Blocked by the site's robots.txt rules. This connector respects robots.txt.",
            "license_status": "blocked_by_robots_txt",
        }
    suffix = os.path.splitext(urlparse(url).path)[1].lower()
    if not re.fullmatch(r"\.[a-z0-9]{2,5}", suffix):
        suffix = ".bin"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix, prefix="claude-video-")
    tmp_path = tmp.name
    tmp.close()
    current_url = url.strip()
    total = 0
    try:
        async with httpx.AsyncClient(timeout=timeout, headers={"User-Agent": USER_AGENT}) as client:
            for _ in range(6):
                err = _validate_url(current_url)
                if err:
                    os.unlink(tmp_path)
                    return err
                async with client.stream("GET", current_url, follow_redirects=False) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location")
                        if not location:
                            os.unlink(tmp_path)
                            return {"success": False, "error": f"Redirect with no Location header (HTTP {resp.status_code})."}
                        current_url = urljoin(current_url, location)
                        continue
                    if resp.status_code >= 400:
                        os.unlink(tmp_path)
                        return {"success": False, "error": f"Download failed: source returned HTTP {resp.status_code}.",
                                "status_code": resp.status_code, "url": current_url}
                    content_type = resp.headers.get("content-type", "")
                    declared = resp.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > max_bytes:
                        os.unlink(tmp_path)
                        return {"success": False,
                                "error": f"File is too large ({int(declared) / 1024 / 1024:.1f} MB). Limit is {max_bytes // (1024 * 1024)} MB.",
                                "license_status": "file_too_large"}
                    with open(tmp_path, "wb") as fh:
                        async for chunk in resp.aiter_bytes(262_144):
                            total += len(chunk)
                            if total > max_bytes:
                                fh.close()
                                os.unlink(tmp_path)
                                return {"success": False, "error": "File exceeded the size limit and was aborted.",
                                        "license_status": "file_too_large"}
                            fh.write(chunk)
                    return {
                        "success": True,
                        "path": tmp_path,
                        "url": current_url,
                        "status_code": resp.status_code,
                        "content_type": content_type,
                        "size_bytes": total,
                    }
        os.unlink(tmp_path)
        return {"success": False, "error": "Too many redirects (maximum 5 hops).", "license_status": "too_many_redirects"}
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _prepare_image(data: bytes, max_dimension: int) -> dict:
    """Decode an image, fix orientation, resize, and re-encode for Claude vision."""
    try:
        with PILImage.open(io.BytesIO(data)) as im:
            original_format = (im.format or "unknown").lower()
            try:
                n_frames = getattr(im, "n_frames", 1)
            except Exception:
                n_frames = 1
            if getattr(im, "is_animated", False):
                im.seek(0)
            im = ImageOps.exif_transpose(im)
            orig_w, orig_h = im.size
            if max(im.size) > max_dimension:
                im.thumbnail((max_dimension, max_dimension), PILImage.LANCZOS)
            has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
            out = io.BytesIO()
            if has_alpha:
                im.convert("RGBA").save(out, format="PNG", optimize=True)
                out_format = "png"
            else:
                im.convert("RGB").save(out, format="JPEG", quality=88, optimize=True)
                out_format = "jpeg"
            return {
                "success": True,
                "data": out.getvalue(),
                "format": out_format,
                "original_format": original_format,
                "original_width": orig_w,
                "original_height": orig_h,
                "width": im.size[0],
                "height": im.size[1],
                "frames": int(n_frames or 1),
            }
    except Exception as exc:
        return {"success": False, "error": f"Could not decode this image ({exc}). "
                                           "SVG/HEIC/AVIF may not be supported — try a JPG/PNG/WebP version, "
                                           "or use download_file to read an SVG's markup as text."}


def _image_content(prepared: dict) -> ImageContent:
    return ImageContent(
        type="image",
        data=base64.b64encode(prepared["data"]).decode("ascii"),
        mimeType=f"image/{prepared['format']}",
    )


def _text_content(payload: dict) -> TextContent:
    return TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2))


def _caption(text: str) -> TextContent:
    """A short plain-text label placed before an image so the model knows
    exactly which frame it is looking at."""
    return TextContent(type="text", text=text)


def _format_timestamp(seconds: float) -> str:
    """Seconds -> H:MM:SS.mmm, the form video tools use."""
    seconds = max(0.0, float(seconds))
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = seconds % 60
    return f"{hours}:{minutes:02d}:{secs:06.3f}"


def _parse_timestamp_query(text: str) -> float | None:
    """Interpret a query as a timestamp, or return None if it is prose.

    Accepts "95", "95.5", "1m35s", "2:30" and "1:02:30". Anything else is
    treated as a natural-language description of what to look for.
    """
    raw = (text or "").strip().lower()
    if not raw:
        return None
    # Plain seconds: "95" or "95.5"
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        return float(raw)
    # Clock style: "1:02:30" or "2:30"
    if re.fullmatch(r"(?:\d+:){1,2}\d+(?:\.\d+)?", raw):
        parts = [float(p) for p in raw.split(":")]
        if len(parts) == 2:
            return parts[0] * 60 + parts[1]
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    # Human style: "1m35s", "2m", "45s"
    m = re.fullmatch(r"(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+(?:\.\d+)?)s)?", raw)
    if m and any(m.groups()):
        hours = float(m.group(1) or 0)
        minutes = float(m.group(2) or 0)
        seconds = float(m.group(3) or 0)
        total = hours * 3600 + minutes * 60 + seconds
        return total if total > 0 else None
    return None


_FFMPEG_EXE: str | None = None
_FFMPEG_CHECKED = False


def _get_ffmpeg_exe() -> str | None:
    global _FFMPEG_EXE, _FFMPEG_CHECKED
    if _FFMPEG_CHECKED:
        return _FFMPEG_EXE
    _FFMPEG_CHECKED = True
    try:
        from imageio_ffmpeg import get_ffmpeg_exe

        _FFMPEG_EXE = get_ffmpeg_exe()
    except Exception:
        _FFMPEG_EXE = shutil.which("ffmpeg")
    return _FFMPEG_EXE


async def _run_ffmpeg(args: list[str], timeout: float = 30) -> tuple[int | None, str, str]:
    exe = _get_ffmpeg_exe()
    if not exe:
        return None, "", "ffmpeg binary is not available on this server."
    try:
        proc = await asyncio.create_subprocess_exec(
            exe, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode, out.decode("utf-8", errors="ignore"), err.decode("utf-8", errors="ignore")
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return None, "", "ffmpeg timed out."
    except Exception as exc:
        return None, "", str(exc)


async def _probe_video(path: str) -> tuple[float | None, str]:
    """Duration (seconds) + stream summary from `ffmpeg -i` output."""
    _, _, err = await _run_ffmpeg(["-hide_banner", "-i", path], timeout=20)
    duration = None
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    if m:
        duration = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    info_lines = [ln.strip() for ln in err.splitlines() if "Duration:" in ln or "Stream" in ln]
    return duration, "\n".join(info_lines)[:2500]


def _parse_video_metadata(stream_info: str) -> dict:
    """Pull structured details out of `ffmpeg -i` output.

    ffprobe is not bundled with imageio-ffmpeg, so the fields are parsed from
    the human-readable stream lines instead.
    """
    meta: dict = {
        "width": None, "height": None, "resolution": None, "aspect_ratio": None,
        "fps": None, "video_codec": None, "pix_fmt": None, "bitrate": None,
        "profile": None, "has_audio": False, "audio_codec": None,
        "audio_channels": None, "audio_sample_rate": None, "audio_bitrate": None,
        "rotation": None, "field_order": None,
    }
    if not stream_info:
        return meta

    # --- video stream line -------------------------------------------------
    video_line = ""
    audio_line = ""
    for line in stream_info.splitlines():
        if "Video:" in line and not video_line:
            video_line = line
        if "Audio:" in line and not audio_line:
            audio_line = line

    if video_line:
        m = re.search(r"Video:\s*([a-zA-Z0-9_]+)", video_line)
        if m:
            meta["video_codec"] = m.group(1)
        m = re.search(r"(\d{2,5})x(\d{2,5})", video_line)
        if m:
            meta["width"], meta["height"] = int(m.group(1)), int(m.group(2))
            meta["resolution"] = f"{m.group(1)}x{m.group(2)}"
        m = re.search(r"(\d+)\s*fps", video_line)
        if m:
            meta["fps"] = float(m.group(1))
        m = re.search(r"yuv[a-z0-9]+p?\b", video_line)
        if m:
            meta["pix_fmt"] = m.group(0)
        m = re.search(r"([A-Za-z ]+Profile)", video_line)
        if m:
            meta["profile"] = m.group(1).strip()
        m = re.search(r"([\d.]+)\s*kb/s", video_line)
        if m:
            meta["bitrate"] = f"{m.group(1)} kb/s"
        m = re.search(r"DAR\s*([\d:]+)", video_line)
        if m:
            meta["aspect_ratio"] = m.group(1)
        m = re.search(r"rotation:\s*(-?\d+)", video_line, re.I)
        if m:
            meta["rotation"] = int(m.group(1))
        m = re.search(r"\b(interlaced|progressive|bottom field|top field)\b", video_line, re.I)
        if m:
            meta["field_order"] = m.group(1).lower()

    if audio_line:
        meta["has_audio"] = True
        m = re.search(r"Audio:\s*([a-zA-Z0-9_]+)", audio_line)
        if m:
            meta["audio_codec"] = m.group(1)
        m = re.search(r"(\d+)\s*Hz", audio_line)
        if m:
            meta["audio_sample_rate"] = int(m.group(1))
        m = re.search(r"\b(mono|stereo|quad|(?:\d+\.\d+ channels?))\b", audio_line, re.I)
        if m:
            raw = m.group(1).lower()
            meta["audio_channels"] = {"mono": 1, "stereo": 2, "quad": 4}.get(raw, raw)
        m = re.search(r"([\d.]+)\s*kb/s", audio_line)
        if m:
            meta["audio_bitrate"] = f"{m.group(1)} kb/s"

    return meta


async def _detect_scene_changes(path: str, threshold: float = 0.25,
                                max_scenes: int = 60) -> list[float]:
    """Timestamps (seconds) where the video cuts to a new scene.

    Uses ffmpeg's `select` filter with the `scene` metric, which compares each
    frame against its predecessor. Evenly spaced frames often all land in the
    same shot; this finds the actual cuts instead.
    """
    rc, _out, err = await _run_ffmpeg(
        ["-hide_banner", "-loglevel", "info", "-i", path,
         "-vf", f"select='gt(scene,{threshold})',showinfo", "-fps_mode", "vfr", "-f", "null", "-"],
        timeout=120,
    )
    if rc != 0 and not err:
        return []
    times: list[float] = []
    for match in re.finditer(r"pts_time:([0-9]+(?:\.[0-9]+)?)", err or ""):
        try:
            times.append(float(match.group(1)))
        except ValueError:
            continue
    times.sort()
    return times[:max_scenes]


async def _detect_black_intervals(path: str, min_duration: float = 0.2,
                                  pixel_threshold: float = 0.10) -> list[dict]:
    """Intervals that are (almost) entirely black - fades, gaps, transitions."""
    rc, _out, err = await _run_ffmpeg(
        ["-hide_banner", "-loglevel", "info", "-i", path,
         "-vf", f"blackdetect=d={min_duration}:pix_th={pixel_threshold}", "-f", "null", "-"],
        timeout=120,
    )
    if rc != 0 and not err:
        return []
    out: list[dict] = []
    for match in re.finditer(
        r"black_start:([0-9.]+)\s+black_end:([0-9.]+)\s+black_duration:([0-9.]+)", err or ""
    ):
        out.append({
            "start": float(match.group(1)),
            "end": float(match.group(2)),
            "duration": float(match.group(3)),
        })
    return out


async def _detect_silence(path: str, min_duration: float = 0.6,
                           noise_db: float = -30.0) -> list[dict]:
    """Silent stretches in the audio track - useful for finding pauses."""
    rc, _out, err = await _run_ffmpeg(
        ["-hide_banner", "-loglevel", "info", "-i", path,
         "-af", f"silencedetect=noise={noise_db}dB:d={min_duration}", "-f", "null", "-"],
        timeout=120,
    )
    if rc != 0 and not err:
        return []
    out: list[dict] = []
    pending: float | None = None
    for line in (err or "").splitlines():
        m = re.search(r"silence_start:\s*(-?[0-9.]+)", line)
        if m:
            pending = float(m.group(1))
            continue
        m = re.search(r"silence_end:\s*([0-9.]+)", line)
        if m and pending is not None:
            end = float(m.group(1))
            out.append({"start": pending, "end": end, "duration": round(end - pending, 2)})
            pending = None
    return out


async def _extract_filmstrip(path: str, start: float, duration: float,
                             count: int, max_dimension: int,
                             tmp_dir: str) -> list[dict]:
    """Extract `count` frames spread evenly across a time range.

    Returns a list of {"timestamp", "prepared"} dicts. Seeking with -ss before
    -i is fast but snaps to keyframes, so the exact timestamps are also
    reported for context.
    """
    if count <= 0 or duration <= 0:
        return []
    out: list[dict] = []
    pattern = os.path.join(tmp_dir, "strip-%03d.jpg")
    rc, _out, _err = await _run_ffmpeg(
        ["-hide_banner", "-y", "-loglevel", "error",
         "-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-i", path,
         "-vf", f"fps={count / max(duration, 0.1):.6f},scale={max_dimension}:-2:flags=lanczos",
         "-q:v", "3", pattern],
        timeout=120,
    )
    if rc != 0:
        # Fall back to explicit single-frame extraction.
        for i in range(count):
            ts = start + duration * (i / max(count - 1, 1)) if count > 1 else start
            prepared = await _extract_frame(path, ts, max_dimension)
            if prepared:
                out.append({"timestamp": round(ts, 2), "prepared": prepared})
        return out

    frames = sorted(glob.glob(os.path.join(tmp_dir, "strip-*.jpg")))
    for i, frame_path in enumerate(frames[:count]):
        try:
            with open(frame_path, "rb") as fh:
                prepared = _prepare_image(fh.read(), max_dimension)
        except Exception:
            continue
        if not prepared.get("success"):
            continue
        ts = start + duration * (i / max(count - 1, 1)) if count > 1 else start
        out.append({"timestamp": round(ts, 2), "prepared": prepared})
    return out


async def _extract_frame(path: str, timestamp: float, max_dimension: int) -> dict | None:
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".jpg", prefix="claude-frame-")
    tmp_path = tmp.name
    tmp.close()
    try:
        rc, _, _ = await _run_ffmpeg(
            ["-hide_banner", "-y", "-loglevel", "error", "-ss", f"{timestamp:.3f}", "-i", path,
             "-frames:v", "1", "-q:v", "3", tmp_path],
            timeout=30,
        )
        if rc != 0 or not os.path.exists(tmp_path) or os.path.getsize(tmp_path) == 0:
            return None
        with open(tmp_path, "rb") as fh:
            prepared = _prepare_image(fh.read(), max_dimension)
        return prepared if prepared.get("success") else None
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


async def _extract_subtitles(path: str) -> str:
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".srt", prefix="claude-subs-")
    tmp_path = tmp.name
    tmp.close()
    try:
        rc, _, _ = await _run_ffmpeg(
            ["-hide_banner", "-y", "-loglevel", "error", "-i", path, "-map", "0:s:0", "-f", "srt", tmp_path],
            timeout=30,
        )
        if rc != 0 or not os.path.exists(tmp_path):
            return ""
        with open(tmp_path, "r", encoding="utf-8", errors="ignore") as fh:
            raw = fh.read()
        cleaned = []
        for line in raw.splitlines():
            line = line.strip()
            if not line or re.fullmatch(r"\d+", line):
                continue
            if re.match(r"\d{2}:\d{2}:\d{2}", line):
                continue
            cleaned.append(re.sub(r"<[^>]+>", "", line))
        text = _clean("\n".join(cleaned))
        return text[:15000]
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


async def _extract_audio(path: str, max_seconds: int = 1800) -> tuple[str | None, str]:
    """Convert a media file to 16 kHz mono WAV for speech-to-text.

    Returns (wav_path, error_message). The caller owns the returned file.
    """
    exe = _get_ffmpeg_exe()
    if not exe:
        return None, "ffmpeg is not available on this server, so audio cannot be extracted."
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".wav", prefix="claude-audio-")
    tmp_path = tmp.name
    tmp.close()
    rc, _out, err = await _run_ffmpeg(
        ["-hide_banner", "-y", "-loglevel", "error",
         "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-t", str(max_seconds), tmp_path],
        timeout=180,
    )
    if rc != 0 or not os.path.exists(tmp_path) or os.path.getsize(tmp_path) == 0:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return None, f"Could not extract audio from this file: {(err or '').strip()[:300]}"
    return tmp_path, ""


async def _transcribe_audio(wav_path: str, language: str | None = None) -> dict:
    """Send a WAV file to a speech-to-text API.

    Uses the OPENAI_API_KEY / TRANSCRIBE_API_KEY environment variable when set.
    Without a key this returns a clear, actionable error rather than failing
    silently - Whisper cannot run locally on Render's 512 MB free tier.
    """
    api_key = os.getenv("TRANSCRIBE_API_KEY") or os.getenv("OPENAI_API_KEY") or ""
    base_url = os.getenv("TRANSCRIBE_API_URL", "https://api.openai.com/v1/audio/transcriptions").rstrip("/")
    model = os.getenv("TRANSCRIBE_MODEL", "whisper-1")
    if not api_key:
        return {
            "success": False,
            "error": "Speech-to-text is not configured on this server. The deployment owner needs to "
                     "set the TRANSCRIBE_API_KEY environment variable (any OpenAI-compatible "
                     "speech-to-text key works). Meanwhile, use download_video_frames for video "
                     "(it returns embedded subtitles when the file has them) or download_file for "
                     "a page that carries the transcript.",
        }
    try:
        # Read the audio into memory: the file handle must stay open until the
        # upload finishes, so it cannot live in a `with` block that closes
        # before the awaited request is sent.
        with open(wav_path, "rb") as fh:
            audio_bytes = fh.read()
        files = {"file": ("audio.wav", audio_bytes, "audio/wav")}
        data = {"model": model, "response_format": "text"}
        if language:
            data["language"] = language
        async with httpx.AsyncClient(timeout=300) as client:
            resp = await client.post(
                base_url, headers={"Authorization": f"Bearer {api_key}"},
                files=files, data=data,
            )
        if resp.status_code >= 400:
            return {"success": False,
                    "error": f"Speech-to-text API returned HTTP {resp.status_code}: {resp.text[:300]}"}
        text = resp.text.strip()
        try:
            payload = resp.json()
            if isinstance(payload, dict):
                text = (payload.get("text") or payload.get("transcript") or text).strip()
        except Exception:
            pass
        return {"success": True, "transcript": text}
    except Exception as exc:
        return {"success": False, "error": f"Transcription failed: {exc}"}


# --------------------------------------------------------------------------
# MCP tools exposed to Claude
# --------------------------------------------------------------------------

async def _fetch_raw(url: str, max_bytes: int | None = None, use_cache: bool = True) -> dict:
    """Fetch a URL's bytes with SSRF checks, robots.txt, caching and retries.

    Returns {"success": True, "data", "final_url", "content_type", "status_code"}
    or {"success": False, "error", ...}. Shared by the tools that need the
    raw bytes rather than the standard extracted-text result.
    """
    error = _validate_url(url)
    if error:
        return error

    if use_cache:
        cached = _cache_get(url)
        if cached:
            return cached

    robots = await _robots_allowed(url)
    if robots is False:
        return {
            "success": False,
            "error": "Blocked by the site's robots.txt rules. This connector respects robots.txt — "
                     "try the official API/download route for that source instead.",
            "license_status": "blocked_by_robots_txt",
        }

    limit = max_bytes if max_bytes is not None else MAX_DOWNLOAD_BYTES
    current_url = url.strip()
    last_error = "Download failed."
    attempts = max(1, FETCH_RETRIES + 1)

    async with httpx.AsyncClient(timeout=25, headers={"User-Agent": USER_AGENT}) as client:
        for attempt in range(attempts):
            current_url = url.strip()
            retryable = False
            for _hop in range(6):
                err = _validate_url(current_url)
                if err:
                    return err
                try:
                    async with client.stream("GET", current_url, follow_redirects=False) as resp:
                        if resp.status_code in (301, 302, 303, 307, 308):
                            location = resp.headers.get("location")
                            if not location:
                                return {"success": False,
                                        "error": f"Redirect with no Location header (HTTP {resp.status_code})."}
                            current_url = urljoin(current_url, location)
                            continue
                        if resp.status_code >= 400:
                            # 429/5xx are transient - worth another try.
                            if resp.status_code == 429 or resp.status_code >= 500:
                                retryable = True
                                last_error = f"Download failed: source returned HTTP {resp.status_code}."
                                break
                            return {"success": False,
                                    "error": _friendly_http_error(resp.status_code),
                                    "status_code": resp.status_code, "url": current_url}
                        content_type = resp.headers.get("content-type", "")
                        declared = resp.headers.get("content-length")
                        if declared and declared.isdigit() and int(declared) > limit:
                            return {"success": False,
                                    "error": f"File is too large ({int(declared) / 1024 / 1024:.1f} MB). "
                                             f"Limit is {limit / 1024 / 1024:.0f} MB — use a smaller file, "
                                             "or ask the source for a text/summary version.",
                                    "license_status": "file_too_large"}
                        chunks, total = [], 0
                        async for chunk in resp.aiter_bytes(65_536):
                            total += len(chunk)
                            if total > limit:
                                return {"success": False,
                                        "error": f"File exceeded the {limit / 1024 / 1024:.0f} MB limit and was aborted.",
                                        "license_status": "file_too_large"}
                            chunks.append(chunk)
                        data = b"".join(chunks)
                        if use_cache:
                            _cache_put(url, data, content_type, current_url)
                        return {"success": True, "data": data, "final_url": current_url,
                                "content_type": content_type, "status_code": resp.status_code,
                                "robots_allowed": robots}
                except httpx.TooManyRedirects:
                    return {"success": False, "error": "Too many redirects (maximum 5 hops).",
                            "license_status": "too_many_redirects"}
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    retryable = True
                    last_error = f"Download failed: {exc.__class__.__name__} — {exc}"
                    break
                except httpx.HTTPError as exc:
                    return {"success": False, "error": f"Download failed: {exc}", "url": current_url}

            if not retryable or attempt == attempts - 1:
                break
            await asyncio.sleep(FETCH_RETRY_BACKOFF * (attempt + 1))

    return {"success": False, "error": last_error, "url": url}


def _friendly_http_error(status: int) -> str:
    """Turn an HTTP status into an actionable message."""
    hints = {
        400: "The source rejected the request (HTTP 400). The URL may be malformed.",
        401: "The source requires a login or API key (HTTP 401). This connector only reads public pages — "
             "look for an open-access version of this document.",
        403: "The source refused the request (HTTP 403). The site may block bots, or the file may need "
             "authentication. Try an official API or download link.",
        404: "The URL returned HTTP 404 — the file may have moved. Check the link, or try the page's "
             "parent directory.",
        410: "The URL is gone (HTTP 410). The resource was permanently removed.",
        429: "The source is rate-limiting us (HTTP 429). Wait a moment and try again.",
        451: "The source returned HTTP 451 — blocked for legal reasons. This connector will not bypass that.",
        500: "The source's server error (HTTP 500). It may be a temporary fault — try again shortly.",
        502: "The source's server is unavailable (HTTP 502). It may be a temporary fault — try again shortly.",
        503: "The source is temporarily unavailable (HTTP 503). Try again shortly.",
        504: "The source timed out (HTTP 504). The page may be very heavy — try a lighter source.",
    }
    base = f"Download failed: source returned HTTP {status}."
    return hints.get(status, base) + ("" if status in hints else "")


@mcp.tool()
async def download_file(url: str, max_chars: int = DEFAULT_MAX_CHARS) -> dict:
    """Download a file or web page from a public URL and return its extracted text.

    Use this to read articles, PDFs, plain-text/Markdown/CSV/JSON files and
    Office documents (docx/xlsx/pptx) from the web. For pictures use
    download_image and for video files use download_video_frames instead.

    Args:
        url: The http(s) URL of the file/page to download.
        max_chars: Maximum characters of extracted text to return (1000–50000).
    """
    try:
        return await _download(url, max_chars)
    except Exception as exc:  # never crash the connector on a bad source
        return {"success": False, "error": f"Download failed: {exc}", "url": url}


@mcp.tool()
async def inspect_url_license(url: str) -> dict:
    """Check whether a URL is safe to download under an open licence, WITHOUT
    dumping its full content. Returns licence status, robots.txt result,
    content type, size and a small preview.

    Args:
        url: The http(s) URL to inspect.
    """
    try:
        result = await _download(url, max_chars=2000)
        if not result.get("success"):
            return result
        return {
            "success": True,
            "url": result["url"],
            "title": result.get("title"),
            "content_type": result.get("content_type"),
            "size_bytes": result.get("size_bytes"),
            "license_status": result.get("license_status"),
            "license_detected": result.get("license_detected"),
            "license_evidence": result.get("license_evidence"),
            "robots_allowed": result.get("robots_allowed"),
            "extractor": result.get("extractor"),
            "preview": (result.get("extracted_text") or "")[:500],
            "advice": (
                "Safe to download and use with attribution/following the licence terms."
                if result.get("license_status") in ("open_license_detected", "trusted_open_source")
                else "No open licence confirmed. Only a short excerpt may be quoted; "
                     "check the source's terms before any further use."
            ),
        }
    except Exception as exc:
        return {"success": False, "error": f"Inspection failed: {exc}", "url": url}


@mcp.tool()
async def download_multiple_files(urls: list[str], max_chars_per_file: int = 3000) -> dict:
    """Download several URLs in one call and return extracted text for each.

    Handy for reading a small reading list (e.g. a few arXiv/Wikipedia/
    government PDFs) in a single step. Keep lists small (~4 URLs recommended).

    The default is a short excerpt per file so a long list stays cheap; pass a
    larger max_chars_per_file for the full text of any one document.

    Args:
        urls: List of http(s) URLs to download.
        max_chars_per_file: Max characters returned per file (1000–50000).
    """
    if not urls or not isinstance(urls, list):
        return {"success": False, "error": "Provide a non-empty list of URLs."}
    if len(urls) > 10:
        return {"success": False, "error": "Maximum 10 URLs per call. Split larger lists across calls."}
    results = []
    for u in urls:
        try:
            results.append(await _download(str(u), max_chars_per_file))
        except Exception as exc:
            results.append({"success": False, "error": f"Download failed: {exc}", "url": str(u)})
    ok = sum(1 for r in results if r.get("success"))
    return {"success": ok > 0, "downloaded": ok, "requested": len(urls), "results": results}


@mcp.tool()
async def read_web_page(url: str, max_chars: int = WEB_PAGE_MAX_CHARS, include_links: bool = True) -> dict:
    """Read a web page as a clean article — just the writing, no menus or ads.

    Prefer this over download_file for news articles, blog posts and
    documentation pages: it strips navigation bars, cookie banners, adverts,
    newsletter prompts, share buttons and "related articles" blocks, and
    returns the article body, its title and (optionally) the outbound links.
    Also returns "next page" links when a page looks truncated.

    Args:
        url: The http(s) URL of the page to read.
        max_chars: Maximum characters of article text to return (1000–50000).
        include_links: Whether to include outbound links found in the article.
    """
    try:
        fetched = await _fetch_raw(url)
        if not fetched.get("success"):
            return fetched

        final_url = fetched["final_url"]
        content_type = (fetched.get("content_type") or "").lower()
        if content_type and not (content_type.startswith("text/html") or "xhtml" in content_type):
            return {"success": False,
                    "error": f"This URL is not an HTML page (content-type: {content_type}). "
                             "Use download_file for documents and data files.",
                    "url": final_url}

        parsed = _extract_article(fetched["data"], final_url)
        article_text = parsed["article_text"]
        host = (urlparse(final_url).hostname or "").lower()

        # Licence assessment on the raw HTML (CC badges live in markup).
        blob = fetched["data"].decode("utf-8", errors="ignore")[:500_000].lower()
        licence_label, evidence = _detect_license(blob)
        if _is_trusted_open_host(host):
            license_status = "trusted_open_source"
            licence_label = licence_label or "Open / public source (government, Wikimedia, arXiv, etc.)"
        elif licence_label:
            license_status = "open_license_detected"
        else:
            license_status = "unknown_license"

        links = parsed["links"]
        if not include_links:
            links = []

        # "Continue reading" style links worth trying next.
        continue_links = []
        for link in links:
            label = link["text"].lower()
            if any(k in label for k in ("read more", "read full", "continue reading",
                                        "full article", "next page", "more", "view full")):
                continue_links.append(link)
            if len(continue_links) >= 5:
                break

        if license_status == "unknown_license":
            excerpt = article_text[:UNKNOWN_LICENSE_MAX_CHARS]
            return {
                "success": True,
                "url": final_url,
                "title": parsed["title"],
                "article_text": excerpt,
                "truncated": len(article_text) > len(excerpt),
                "total_chars_available": len(article_text),
                "license_status": license_status,
                "license_detected": None,
                "license_evidence": None,
                "robots_allowed": fetched.get("robots_allowed"),
                "links": links,
                "continue_links": continue_links,
                "copyright_note": "Licence not verified - short excerpt only. Check rights before reusing.",
            }

        excerpt = article_text[:max_chars]
        return {
            "success": True,
            "url": final_url,
            "title": parsed["title"],
            "article_text": excerpt,
            "truncated": len(article_text) > len(excerpt),
            "total_chars_available": len(article_text),
            "char_count_returned": len(excerpt),
            "license_status": license_status,
            "license_detected": licence_label,
            "license_evidence": evidence,
            "robots_allowed": fetched.get("robots_allowed"),
            "links": links,
            "continue_links": continue_links,
            "used_article_container": parsed["used_article_container"],
            "copyright_note": "Open licence detected - attribute the source and follow its terms.",
        }
    except Exception as exc:
        return {"success": False, "error": f"Could not read page: {exc}", "url": url}


@mcp.tool()
async def download_document(url: str, max_chars: int = DEFAULT_MAX_CHARS) -> dict:
    """Download a document and return its text, with the best format for its type.

    Like download_file, but smarter about structure: spreadsheets (xlsx/csv)
    come back as tab-separated rows so columns stay separate, EPUB books are
    parsed chapter by chapter, and DOCX/PPTX titles are preserved.

    Args:
        url: The http(s) URL of the document.
        max_chars: Maximum characters of text to return (1000–50000).
    """
    try:
        result = await _download(url, max_chars)
        if not result.get("success"):
            return result
        result["tool_hint"] = {
            "csv": "Rows are tab-separated.",
            "office-xml": "Rows/cells are tab-separated where applicable.",
            "epub": "Book text extracted chapter by chapter.",
        }.get(result.get("extractor", ""), None)
        return result
    except Exception as exc:
        return {"success": False, "error": f"Download failed: {exc}", "url": url}


# --------------------------------------------------------------------------
# Open-source research helpers (no API keys required)
# --------------------------------------------------------------------------

async def _fetch_json(url: str, params: dict | None = None) -> dict:
    """GET a JSON endpoint with SSRF protection. Returns parsed JSON or error."""
    error = _validate_url(url)
    if error:
        return error
    try:
        async with httpx.AsyncClient(timeout=20, headers={"User-Agent": USER_AGENT}) as client:
            resp = await client.get(url, params=params, follow_redirects=True)
            if resp.status_code >= 400:
                return {"success": False, "error": f"HTTP {resp.status_code} from source."}
            return {"success": True, "data": resp.json()}
    except Exception as exc:
        return {"success": False, "error": f"Request failed: {exc}"}


async def _search_wikipedia(query: str, limit: int) -> list[dict]:
    """Search Wikipedia for open-licensed article summaries.

    Returns a list of results; on failure returns a single entry carrying an
    "error" key so the caller can report why the source came back empty.
    """
    search = await _fetch_json(
        "https://en.wikipedia.org/w/api.php",
        {"action": "query", "list": "search", "srsearch": query,
         "srlimit": str(limit), "format": "json", "srprop": "snippet"},
    )
    if not search.get("success"):
        return [{"error": search.get("error", "Wikipedia search failed.")}]
    out = []
    for item in (search.get("data", {}).get("query", {}).get("search", []) or []):
        title = item.get("title", "")
        snippet = re.sub(r"<[^>]+>", "", item.get("snippet", "") or "")
        out.append({
            "source": "Wikipedia",
            "title": title,
            "snippet": snippet,
            "url": f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}",
        })
    return out


async def _search_arxiv(query: str, limit: int) -> list[dict]:
    """Search arXiv for open-access paper abstracts."""
    feed = await _fetch_xml(
        "https://export.arxiv.org/api/query",
        {"search_query": f"all:{query}", "start": "0", "max_results": str(limit)},
    )
    if not feed.get("success"):
        return [{"error": feed.get("error", "arXiv search failed.")}]
    out = []
    try:
        root = ET.fromstring(feed["data"])
    except Exception as exc:
        return [{"error": f"Could not parse the arXiv response: {exc}"}]
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for entry in root.findall("a:entry", ns):
        title_el = entry.find("a:title", ns)
        summary_el = entry.find("a:summary", ns)
        link_el = entry.find("a:id", ns)
        published = entry.find("a:published", ns)
        out.append({
            "source": "arXiv",
            "title": _clean(title_el.text or "") if title_el is not None else "",
            "snippet": _clean(summary_el.text or "") if summary_el is not None else "",
            "url": (link_el.text or "").strip() if link_el is not None else "",
            "published": published.text[:10] if published is not None and published.text else None,
        })
    return out


async def _search_crossref(query: str, limit: int) -> list[dict]:
    """Search Crossref for scholarly works (metadata only, no full text)."""
    result = await _fetch_json(
        "https://api.crossref.org/works",
        {"query": query, "rows": str(limit), "select": "title,URL,DOI,issued,container-title,abstract"},
    )
    if not result.get("success"):
        return [{"error": result.get("error", "Crossref search failed.")}]
    out = []
    items = (result.get("data") or {}).get("message", {}).get("items", []) or []
    for item in items:
        titles = item.get("title") or []
        snippet = re.sub(r"<[^>]+>", " ", item.get("abstract", "") or "").strip()
        issued = (item.get("issued", {}) or {}).get("date-parts", [[]])[0]
        out.append({
            "source": "Crossref",
            "title": titles[0] if titles else "",
            "snippet": snippet[:1200],
            "url": item.get("URL", ""),
            "doi": item.get("DOI"),
            "published": "-".join(str(p) for p in issued) if issued else None,
        })
    return out


async def _fetch_xml(url: str, params: dict | None = None) -> dict:
    """GET an XML endpoint with SSRF protection."""
    error = _validate_url(url)
    if error:
        return error
    try:
        async with httpx.AsyncClient(timeout=20, headers={"User-Agent": USER_AGENT}) as client:
            resp = await client.get(url, params=params, follow_redirects=True)
            if resp.status_code >= 400:
                return {"success": False, "error": f"HTTP {resp.status_code} from source."}
            return {"success": True, "data": resp.content}
    except Exception as exc:
        return {"success": False, "error": f"Request failed: {exc}"}


@mcp.tool()
async def fetch_open_sources(topic: str, sources: list[str] | None = None,
                             max_results_per_source: int = DEFAULT_RESULTS_PER_SOURCE,
                             fetch_full_text: bool = False) -> dict:
    """Search several open-access sources at once and return a combined brief.

    Uses free public APIs that need no account or API key: "wikipedia",
    "arxiv" and "crossref". Every result carries a URL so you can download
    the full document afterwards with download_file or read_web_page.

    Args:
        topic: What to search for, in plain words (e.g. "CRISPR gene editing").
        sources: Which sources to query. Defaults to all three.
        max_results_per_source: How many results per source (1–10).
        fetch_full_text: Also download and include Wikipedia article text.
    """
    if not topic or not str(topic).strip():
        return {"success": False, "error": "Provide a topic to search for."}
    topic = str(topic).strip()[:300]
    wanted = [s.strip().lower() for s in (sources or ["wikipedia", "arxiv", "crossref"]) if str(s).strip()]
    allowed = {"wikipedia", "arxiv", "crossref"}
    unknown = [s for s in wanted if s not in allowed]
    if unknown:
        return {"success": False,
                "error": f"Unknown source(s): {', '.join(unknown)}. Choose from: wikipedia, arxiv, crossref."}
    limit = max(1, min(int(max_results_per_source or DEFAULT_RESULTS_PER_SOURCE), 10))

    fetchers = {
        "wikipedia": lambda: _search_wikipedia(topic, limit),
        "arxiv": lambda: _search_arxiv(topic, limit),
        "crossref": lambda: _search_crossref(topic, limit),
    }

    names = list(dict.fromkeys(wanted))
    gathered = await asyncio.gather(*[fetchers[n]() for n in names], return_exceptions=True)

    results: list[dict] = []
    source_errors: list[str] = []
    for name, outcome in zip(names, gathered):
        if isinstance(outcome, Exception):
            results.append({"source": name, "error": f"Search failed: {outcome}"})
            source_errors.append(f"{name}: {outcome}")
            continue
        items = list(outcome or [])
        # The search helpers return a single {"error": ...} entry on failure.
        if len(items) == 1 and isinstance(items[0], dict) and items[0].get("error"):
            results.append({"source": name, "error": items[0]["error"], "items": []})
            source_errors.append(f"{name}: {items[0]['error']}")
            continue
        results.append({"source": name, "items": items})

    flat: list[dict] = []
    for block in results:
        for item in block.get("items", []) or []:
            flat.append(item)

    if fetch_full_text:
        wiki_pages = [i for i in flat if i.get("source") == "Wikipedia"][:limit]
        if wiki_pages:
            fetched = await asyncio.gather(
                *[read_web_page(i["url"], max_chars=8000) for i in wiki_pages],
                return_exceptions=True,
            )
            for item, outcome in zip(wiki_pages, fetched):
                if isinstance(outcome, Exception):
                    continue
                if outcome.get("success"):
                    item["full_text"] = outcome.get("article_text", "")[:8000]

    # Trim the abstracts so a search across three sources stays small; the
    # caller can pull the full document with download_file / read_web_page.
    for item in flat:
        snippet = item.get("snippet") or item.get("summary") or ""
        if isinstance(snippet, str) and len(snippet) > OPEN_SOURCE_MAX_CHARS:
            item["snippet"] = snippet[:OPEN_SOURCE_MAX_CHARS]
            item["snippet_truncated"] = True

    return {
        "success": bool(flat),
        "topic": topic,
        "sources_queried": names,
        "sources_failed": source_errors,
        "result_count": len(flat),
        # "items" is the flat list of every result; "results" only repeats the
        # per-source grouping, so only the flat list is returned.
        "items": flat,
        "note": ("Open-access sources. Cite each item's URL; use download_file or read_web_page "
                 "for the full document."),
        "error": (None if flat else
                  "No results came back. " + ("Sources that failed: " + "; ".join(source_errors)
                                              if source_errors else
                                              "The topic may be too narrow - try broader wording.")),
    }


@mcp.tool()
async def download_image(url: str, max_dimension: int = DEFAULT_IMAGE_DIMENSION) -> list[TextContent | ImageContent]:
    """Download an image from a public URL and show it to Claude (vision).

    Use this whenever the user shares a link to a picture/photo/diagram and
    wants Claude to look at it. Returns a metadata text block (source,
    dimensions, licence verdict) followed by the image itself. Resized so the
    longest side is at most max_dimension pixels.

    Args:
        url: Direct http(s) URL of the image file.
        max_dimension: Longest side (pixels) after resizing, 512–2048.
    """
    max_dimension = max(512, min(int(max_dimension or DEFAULT_IMAGE_DIMENSION), 2048))
    try:
        fetched = await _fetch_bytes(url, MAX_DOWNLOAD_BYTES, timeout=30)
    except Exception as exc:
        return [_text_content({"success": False, "error": f"Download failed: {exc}", "url": url})]
    if not fetched.get("success"):
        return [_text_content({k: v for k, v in fetched.items() if k != "data"})]

    final_url = fetched["url"]
    content_type = fetched.get("content_type", "")
    ext = os.path.splitext(urlparse(final_url).path)[1].lower()

    if content_type.startswith("video/") or ext in (".mp4", ".mov", ".webm", ".mkv", ".avi"):
        return [_text_content({
            "success": False,
            "error": "That URL is a video file, not an image. Use download_video_frames instead.",
            "url": final_url,
        })]
    if content_type.startswith("text/html"):
        return [_text_content({
            "success": False,
            "error": "That URL is a web page, not a direct image file. Open the page, find the "
                     "image's direct URL (usually ending .jpg/.png/.webp), and retry — or use "
                     "download_file to read the page text.",
            "url": final_url,
        })]

    host = (urlparse(final_url).hostname or "").lower()
    search_blob = fetched["data"][:300_000].decode("utf-8", errors="ignore")
    license_status, licence_label, evidence = _assess_media_license(host, final_url, search_blob)

    prepared = _prepare_image(fetched["data"], max_dimension)
    if not prepared.get("success"):
        return [_text_content({
            "success": False,
            "error": prepared.get("error"),
            "url": final_url,
            "content_type": content_type,
            "license_status": license_status,
            "license_detected": licence_label or None,
        })]

    if license_status in ("open_license_detected", "trusted_open_source"):
        copyright_note = "Open licence detected - safe to use with attribution."
    else:
        copyright_note = "Licence not verified - shown for analysis only; check rights before reuse."
    meta = {
        "success": True,
        "kind": "image",
        "url": final_url,
        "content_type": content_type,
        "size_bytes": fetched.get("size_bytes"),
        "original_format": prepared.get("original_format"),
        "original_dimensions": f'{prepared.get("original_width")}x{prepared.get("original_height")}',
        "returned_dimensions": f'{prepared.get("width")}x{prepared.get("height")}',
        "returned_format": prepared.get("format"),
        "animation_frames": prepared.get("frames"),
        "license_status": license_status,
        "license_detected": licence_label or None,
        "license_evidence": evidence or None,
        "copyright_note": copyright_note,
    }
    return [_text_content(meta), _image_content(prepared)]


@mcp.tool()
async def inspect_media_url(url: str) -> dict:
    """Inspect an image/video URL WITHOUT downloading its content: reports
    media kind, content type/length (via a HEAD request when the server
    allows it), robots.txt result and the licence verdict.

    Args:
        url: The http(s) URL to inspect.
    """
    error = _validate_url(url)
    if error:
        return error
    try:
        robots = await _robots_allowed(url)
        current_url = url.strip()
        ext = os.path.splitext(urlparse(current_url).path)[1].lower()
        status_code, content_type, content_length = None, "", None
        head_ok = True
        async with httpx.AsyncClient(timeout=20, headers={"User-Agent": USER_AGENT}) as client:
            for _ in range(6):
                err = _validate_url(current_url)
                if err:
                    return err
                async with client.stream("HEAD", current_url, follow_redirects=False) as resp:
                    status_code = resp.status_code
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location")
                        if not location:
                            break
                        current_url = urljoin(current_url, location)
                        continue
                    if resp.status_code in (405, 501):
                        head_ok = False  # server refuses HEAD; metadata below is from the URL only
                        break
                    content_type = resp.headers.get("content-type", "")
                    clen = resp.headers.get("content-length", "")
                    content_length = int(clen) if clen.isdigit() else None
                    break
        host = (urlparse(current_url).hostname or "").lower()
        license_status, licence_label, evidence = _assess_media_license(host, current_url, current_url)
        image_exts = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".svg", ".avif")
        video_exts = (".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v")
        if content_type.startswith("image/") or ext in image_exts:
            kind = "image"
            advice_tool = "download_image"
        elif content_type.startswith("video/") or ext in video_exts:
            kind = "video"
            advice_tool = "download_video_frames"
        elif content_type.startswith("text/") or ext in (".html", ".htm", ".pdf", ".txt"):
            kind = "document/web page"
            advice_tool = "download_file"
        else:
            kind = "unknown"
            advice_tool = "download_file (documents) / download_image / download_video_frames"
        return {
            "success": True,
            "url": current_url,
            "kind": kind,
            "status_code": status_code,
            "content_type": content_type or None,
            "content_length_bytes": content_length,
            "head_request_ok": head_ok,
            "robots_allowed": robots,
            "license_status": license_status,
            "license_detected": licence_label or None,
            "license_evidence": evidence or None,
            "recommended_tool": advice_tool,
            "advice": (
                "Open licence/trusted source — proceed with the recommended tool."
                if license_status in ("open_license_detected", "trusted_open_source")
                else "No open licence confirmed from the URL/host alone. You may still "
                     "view/analyse it, but verify rights before reusing or republishing."
            ),
        }
    except Exception as exc:
        return {"success": False, "error": f"Inspection failed: {exc}", "url": url}


@mcp.tool()
async def download_video_frames(
    url: str, frame_count: int = DEFAULT_FRAME_COUNT, max_dimension: int = DEFAULT_FRAME_DIMENSION
) -> list[TextContent | ImageContent]:
    """Analyse a video file by extracting representative frames.

    Downloads the video and returns frame_count evenly spaced frames as images
    Claude can see, plus the video's metadata (resolution, fps, codec) and any
    embedded subtitles as text. Use it to describe, summarise or answer
    questions about a video.

    To find a specific moment, use find_video_moment instead.

    Args:
        url: Direct http(s) URL of the video file.
        frame_count: Number of frames to extract (1–8).
        max_dimension: Longest side (pixels) of each returned frame, 512–2048.
    """
    frame_count = max(1, min(int(frame_count or DEFAULT_FRAME_COUNT), 8))
    max_dimension = max(512, min(int(max_dimension or DEFAULT_FRAME_DIMENSION), 2048))

    def _fail(payload: dict) -> list[TextContent | ImageContent]:
        return [_text_content(payload)]

    fetched: dict | None = None
    try:
        fetched = await _fetch_to_file(url, MAX_VIDEO_BYTES, timeout=90)
        if not fetched.get("success"):
            return [_text_content({k: v for k, v in fetched.items() if k not in ("data", "path")})]

        path = fetched["path"]
        final_url = fetched["url"]
        content_type = fetched.get("content_type", "")
        ext = os.path.splitext(urlparse(final_url).path)[1].lower()

        if content_type.startswith("image/") or ext in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
            return _fail({"success": False,
                          "error": "That URL is an image, not a video. Use download_image instead.",
                          "url": final_url})
        if content_type.startswith("text/html"):
            return _fail({"success": False,
                          "error": "That URL is a web page, not a direct video file. Find the direct "
                                   "video file URL (.mp4/.webm/...) on the page, or use download_file "
                                   "to read the page. YouTube/Vimeo page URLs are not supported.",
                          "url": final_url})

        host = (urlparse(final_url).hostname or "").lower()
        with open(path, "rb") as fh:
            head_blob = fh.read(300_000).decode("utf-8", errors="ignore")
        license_status, licence_label, evidence = _assess_media_license(host, final_url, head_blob)

        duration, stream_info = await _probe_video(path)
        if duration:
            if frame_count == 1:
                fractions = [0.1]
            else:
                fractions = [0.05 + 0.9 * (i / (frame_count - 1)) for i in range(frame_count)]
            timestamps = [round(duration * f, 2) for f in fractions]
        else:
            timestamps = [0.0, 2.0, 5.0, 10.0, 20.0, 40.0, 80.0, 160.0][:frame_count]

        contents: list[TextContent | ImageContent] = []
        extracted_at: list[float] = []
        for ts in timestamps:
            prepared = await _extract_frame(path, ts, max_dimension)
            if prepared:
                contents.append(_caption(f"Frame at {_format_timestamp(ts)}"))
                contents.append(_image_content(prepared))
                extracted_at.append(ts)
        subtitles = await _extract_subtitles(path)

        if not contents:
            return _fail({
                "success": False,
                "error": "Could not extract any frames — the file may not be a supported video "
                         "codec, or the download was incomplete. Tried FFmpeg extraction.",
                "url": final_url,
                "content_type": content_type,
                "size_bytes": fetched.get("size_bytes"),
                "stream_info": stream_info or None,
                "license_status": license_status,
            })

        if license_status in ("open_license_detected", "trusted_open_source"):
            copyright_note = "Open licence detected - frames may be used with attribution."
        else:
            copyright_note = ("Licence not verified - frames/subtitles are for analysis only. "
                              "Verify the licence before any reuse or republication; do not assume "
                              "the video is free to use.")
        meta = {
            "success": True,
            "kind": "video",
            "url": final_url,
            "content_type": content_type,
            "size_bytes": fetched.get("size_bytes"),
            "duration_seconds": round(duration, 2) if duration else None,
            "video": _parse_video_metadata(stream_info),
            "frames_extracted": len(extracted_at),
            "frames_at_seconds": extracted_at,
            "frame_timestamps_hms": [_format_timestamp(t) for t in extracted_at],
            "frame_dimensions_note": f"Each image below is labelled with its timestamp (max {max_dimension}px).",
            "stream_info": stream_info or None,
            "has_embedded_subtitles": bool(subtitles),
            "subtitles_text": subtitles or None,
            "license_status": license_status,
            "license_detected": licence_label or None,
            "license_evidence": evidence or None,
            "copyright_note": copyright_note,
        }
        return [_text_content(meta), *contents]
    except Exception as exc:
        return _fail({"success": False, "error": f"Video analysis failed: {exc}", "url": url})
    finally:
        if fetched and fetched.get("path"):
            try:
                os.unlink(fetched["path"])
            except OSError:
                pass


@mcp.tool()
async def find_video_moment(
    url: str,
    query: str | None = None,
    match: str = "any",
    frame_count: int = DEFAULT_FRAME_COUNT,
    max_dimension: int = DEFAULT_FRAME_DIMENSION,
) -> list[TextContent | ImageContent]:
    """Find the moment in a video where something happens and show that section.

    Pass `query` to describe what to look for ("the title slide"), a timestamp
    ("95" or "1m35s") to jump straight there, or a bare mode word ("scene",
    "silence", "black", "speech"). Returns a filmstrip of timestamped frames
    plus an outline of the video's structure (scene cuts, black gaps, silent
    stretches).

    Use this to locate something specific in a long video; use
    download_video_frames for a general overview.

    Args:
        url: Direct http(s) URL of the video file.
        query: What to look for, in plain words, a timestamp, or a mode word.
        match: "any", "scene" (cut points), "black" (dark/fade gaps),
               "silence" (quiet stretches) or "speech" (where audio is).
        frame_count: Frames to return (2–12).
        max_dimension: Longest side (pixels) of each frame, 512–2048.
    """
    # A query may be plain text ("the title slide"), a timestamp ("95",
    # "1m35s"), or a bare mode word ("scene", "silence"). Split those cases
    # here so the caller needs one argument.
    around_seconds: float | None = None
    if query:
        parsed = _parse_timestamp_query(query)
        if parsed is not None:
            around_seconds = parsed
            query = None
        else:
            word = query.strip().lower().split()[0] if query.strip() else ""
            mode = {
                "scene": "scene", "scenes": "scene", "cut": "scene", "cuts": "scene",
                "change": "scene", "changes": "scene",
                "black": "black", "fade": "black", "fades": "black", "dark": "black",
                "silence": "silence", "silent": "silence", "quiet": "silence",
                "speech": "speech", "talking": "speech", "voice": "speech",
                "talk": "speech",
            }.get(word)
            if mode and match == "any":
                match = mode
                query = None
    frame_count = max(2, min(int(frame_count or DEFAULT_FRAME_COUNT), 12))
    max_dimension = max(512, min(int(max_dimension or DEFAULT_FRAME_DIMENSION), 2048))
    window_seconds = VIDEO_WINDOW_SECONDS
    match = (match or "any").strip().lower()
    if match not in ("any", "scene", "black", "silence", "speech"):
        return [_text_content({
            "success": False,
            "error": f"Unknown match mode '{match}'. Choose from: any, scene, black, silence, speech.",
            "url": url,
        })]

    fetched: dict | None = None
    tmp_dir = tempfile.mkdtemp(prefix="claude-vmom-")
    try:
        fetched = await _fetch_to_file(url, MAX_VIDEO_BYTES, timeout=90)
        if not fetched.get("success"):
            return [_text_content({k: v for k, v in fetched.items() if k not in ("data", "path")})]

        path = fetched["path"]
        final_url = fetched["url"]
        content_type = fetched.get("content_type", "")

        if content_type.startswith("text/html"):
            return [_text_content({
                "success": False,
                "error": "That URL is a web page, not a direct video file. Find the direct video "
                         "file URL (.mp4/.webm/...) on the page. YouTube/Vimeo page URLs are not supported.",
                "url": final_url,
            })]

        host = (urlparse(final_url).hostname or "").lower()
        with open(path, "rb") as fh:
            head_blob = fh.read(300_000).decode("utf-8", errors="ignore")
        license_status, licence_label, evidence = _assess_media_license(host, final_url, head_blob)

        duration, stream_info = await _probe_video(path)
        meta = _parse_video_metadata(stream_info)

        # --- Build the structural outline ---------------------------------
        scenes = await _detect_scene_changes(path)
        blacks = await _detect_black_intervals(path)
        silences = await _detect_silence(path)
        subtitles = await _extract_subtitles(path)

        outline: list[dict] = []
        for ts in scenes:
            outline.append({"t": round(ts, 2), "kind": "scene_change"})
        for b in blacks:
            outline.append({"t": round(b["start"], 2), "kind": "black",
                            "end": round(b["end"], 2)})
        for s in silences:
            outline.append({"t": round(s["start"], 2), "kind": "silence",
                            "end": round(s["end"], 2)})
        outline.sort(key=lambda x: x["t"])

        # --- Choose where to look ------------------------------------------
        hits: list[dict] = []
        if around_seconds is not None:
            hits = [{"reason": "requested timestamp", "start": max(0.0, around_seconds - window_seconds / 2),
                     "end": around_seconds + window_seconds / 2}]
        elif match == "scene":
            hits = [{"reason": "scene cut", "start": max(0.0, ts - 1.0), "end": ts + window_seconds}
                    for ts in scenes[:8]]
        elif match == "black":
            hits = [{"reason": "black/fade interval", "start": b["start"], "end": b["end"] + 2.0}
                    for b in blacks[:8]]
        elif match == "silence":
            hits = [{"reason": "silent stretch", "start": s["start"], "end": s["end"] + 2.0}
                    for s in silences[:8]]
        elif match == "speech":
            # The parts of the video that are NOT silent.
            if duration and silences:
                cursor = 0.0
                speech_spans = []
                for s in sorted(silences, key=lambda x: x["start"]):
                    if s["start"] - cursor > 1.0:
                        speech_spans.append((cursor, s["start"]))
                    cursor = max(cursor, s["end"])
                if duration - cursor > 1.0:
                    speech_spans.append((cursor, duration))
                hits = [{"reason": "speech segment", "start": a, "end": b}
                        for a, b in speech_spans[:8]]
            elif duration:
                hits = [{"reason": "whole video (no silence detected)", "start": 0.0, "end": duration}]
            else:
                hits = [{"reason": "start of video", "start": 0.0, "end": window_seconds}]
        elif query:
            # A text query cannot be matched against pixels here, so use the
            # structural signals: prefer scene cuts (each is a new visual) and
            # fall back to black gaps and silence as "interesting" moments.
            hits = [{"reason": "scene cut", "start": max(0.0, ts - 1.0), "end": ts + window_seconds}
                    for ts in scenes[:8]]
            if not hits:
                hits = [{"reason": "black/fade interval", "start": b["start"], "end": b["end"] + 2.0}
                        for b in blacks[:8]]
            if not hits:
                hits = [{"reason": "silent stretch", "start": s["start"], "end": s["end"] + 2.0}
                        for s in silences[:8]]
            if not hits and duration:
                hits = [{"reason": "no structure detected - showing the opening",
                         "start": 0.0, "end": min(window_seconds, duration)}]
        else:
            if duration:
                hits = [{"reason": "start of video (no query given)",
                         "start": 0.0, "end": min(window_seconds, duration)}]
            else:
                hits = [{"reason": "start of video", "start": 0.0, "end": window_seconds}]

        # --- Extract the frames -------------------------------------------
        contents: list[TextContent | ImageContent] = []
        returned: list[dict] = []
        for hit in hits[:3]:
            start = max(0.0, float(hit["start"]))
            end = float(hit["end"])
            if duration:
                end = min(end, duration)
            span = max(0.5, end - start)
            frames = await _extract_filmstrip(path, start, span, frame_count, max_dimension, tmp_dir)
            if not frames:
                continue
            returned.append({
                "reason": hit["reason"],
                "start_seconds": round(start, 2),
                "end_seconds": round(end, 2),
                "frame_timestamps": [f["timestamp"] for f in frames],
            })
            contents.append(_caption(
                f"Section {len(returned)} ({hit['reason']}) — "
                f"{_format_timestamp(start)} to {_format_timestamp(end)}. "
                f"The next {len(frames)} frame(s) are from this section."
            ))
            for f in frames:
                contents.append(_caption(f"Frame at {_format_timestamp(f['timestamp'])}"))
                contents.append(_image_content(f["prepared"]))

        summary = {
            "success": bool(returned),
            "url": final_url,
            "query": query,
            "match_mode": match,
            "duration_seconds": round(duration, 2) if duration else None,
            "video": meta,
            # The outline already lists every scene change, so the separate
            # timestamp list would just repeat it.
            "outline": outline[:40],
            "scene_change_count": len(scenes),
            "black_intervals": [{k: round(v, 2) if isinstance(v, float) else v
                                 for k, v in b.items()} for b in blacks[:8]],
            "silence_intervals": [{k: round(v, 2) if isinstance(v, float) else v
                                   for k, v in s.items()} for s in silences[:8]],
            "has_embedded_subtitles": bool(subtitles),
            "subtitles_preview": (subtitles[:800] or None),
            "sections_found": returned,
            "license_status": license_status,
            "license_detected": licence_label or None,
            "copyright_note": ("Open licence / trusted open source — frames may be used with attribution. "
                               if license_status in ("open_license_detected", "trusted_open_source") else
                               "Licence could not be verified — frames are for analysis only. Verify "
                               "rights before any reuse or republication."),
        }
        if not returned:
            summary["success"] = False
            summary["error"] = ("Could not extract any frames from the matching section. The file may use "
                                "an unsupported codec, or the download may be incomplete.")
        return [_text_content(summary), *contents]
    except Exception as exc:
        return [_text_content({"success": False, "error": f"Moment search failed: {exc}", "url": url})]
    finally:
        if fetched and fetched.get("path"):
            try:
                os.unlink(fetched["path"])
            except OSError:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


@mcp.tool()
async def transcribe_audio(url: str, language: str | None = None, max_minutes: int = 20) -> dict:
    """Transcribe the speech in an audio or video file and return the text.

    Accepts direct URLs to audio files (mp3, m4a, wav, ogg, flac) or video
    files (mp4, webm, mov) - for a video the audio track is extracted first.
    Returns the transcript as plain text.

    For videos with embedded captions, download_video_frames is cheaper - it
    needs no API key.

    Args:
        url: Direct http(s) URL of the audio or video file.
        language: Optional language hint (e.g. "en", "es") to improve accuracy.
        max_minutes: Maximum audio length to transcribe (1–60 minutes).
    """
    max_seconds = max(60, min(int(max_minutes or 20) * 60, 3600))
    fetched: dict | None = None
    wav_path: str | None = None
    try:
        fetched = await _fetch_to_file(url, MAX_VIDEO_BYTES, timeout=90)
        if not fetched.get("success"):
            return {k: v for k, v in fetched.items() if k not in ("data", "path")}

        path = fetched["path"]
        final_url = fetched["url"]
        content_type = fetched.get("content_type", "")
        ext = os.path.splitext(urlparse(final_url).path)[1].lower()

        if content_type.startswith("text/html"):
            return {"success": False,
                    "error": "That URL is a web page, not a media file. Find the direct audio/video "
                             "file URL, or use download_file to read the page (a podcast page often "
                             "links to its transcript).",
                    "url": final_url}
        if content_type.startswith("image/"):
            return {"success": False, "error": "That URL is an image, not audio or video.",
                    "url": final_url}

        # Licence assessment on the file header (same policy as the media tools).
        host = (urlparse(final_url).hostname or "").lower()
        with open(path, "rb") as fh:
            head_blob = fh.read(300_000).decode("utf-8", errors="ignore")
        license_status, licence_label, evidence = _assess_media_license(host, final_url, head_blob)

        wav_path, err = await _extract_audio(path, max_seconds=max_seconds)
        if not wav_path:
            return {"success": False, "error": err, "url": final_url}

        result = await _transcribe_audio(wav_path, language)
        if not result.get("success"):
            result.update({"url": final_url, "license_status": license_status})
            return result

        transcript = result.get("transcript", "")
        audio_bytes = os.path.getsize(wav_path)
        return {
            "success": True,
            "url": final_url,
            "transcript": transcript,
            "char_count": len(transcript),
            "media_type": "video" if (content_type.startswith("video/") or ext in
                                       (".mp4", ".webm", ".mov", ".mkv", ".avi")) else "audio",
            "max_minutes": max_minutes,
            "license_status": license_status,
            "license_detected": licence_label or None,
            "license_evidence": evidence or None,
            "copyright_note": ("Open licence / trusted open source detected. Still attribute the source. "
                               "A transcript is still the copyrighted work - quote it, don't republish it "
                               "as your own."
                               if license_status in ("open_license_detected", "trusted_open_source") else
                               "No clear open licence was detected for this source. The transcript is "
                               "provided for review/summary only - verify rights before republishing."),
        }
    except Exception as exc:
        return {"success": False, "error": f"Transcription failed: {exc}", "url": url}
    finally:
        if fetched and fetched.get("path"):
            try:
                os.unlink(fetched["path"])
            except OSError:
                pass
        if wav_path:
            try:
                os.unlink(wav_path)
            except OSError:
                pass


# Every tool is registered by now, so the schema trim can run.
_slim_tool_schemas()


# --------------------------------------------------------------------------
# Health/info routes (used by Render health checks and browser visits)
# --------------------------------------------------------------------------

@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    return JSONResponse({
        "status": "ok",
        "service": "claude-file-connector",
        "mcp_endpoint": "/mcp",
        "transport": "streamable-http",
        "max_download_mb": MAX_DOWNLOAD_MB,
        "max_video_mb": MAX_VIDEO_MB,
        "tools": ["download_file", "download_document", "read_web_page",
                  "fetch_open_sources", "download_multiple_files",
                  "inspect_url_license", "download_image",
                  "inspect_media_url", "download_video_frames",
                  "find_video_moment", "transcribe_audio"],
        "cache_entries": len(_cache),
        "transcription_configured": bool(
            os.getenv("TRANSCRIBE_API_KEY") or os.getenv("OPENAI_API_KEY")),
        "version": "2.0.0",
    })


# --------------------------------------------------------------------------
# OAuth discovery endpoints
#
# This server has NO authentication. Claude's custom-connector dialog probes
# these standard addresses to work out the sign-in method. If they fall through
# to a default HTML/text error page, Claude concludes the server has a broken
# sign-in setup and shows "Couldn't detect the sign-in method. Change this if
# the server uses an API key." Returning a clean JSON 404 tells Claude there is
# simply no sign-in service here, so the connector can be set to "No sign-in".
# --------------------------------------------------------------------------

_OAUTH_DISCOVERY_PATHS = [
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-authorization-server/mcp",
    "/.well-known/openid-configuration",
    "/.well-known/openid-configuration/mcp",
    "/.well-known/mcp-server",
    "/register",
]


async def _oauth_not_found(request: Request) -> JSONResponse:
    return JSONResponse(
        {"error": "not_found",
         "error_description": "This MCP server does not use OAuth; it requires no authentication."},
        status_code=404,
        headers={"Cache-Control": "no-store"},
    )


for _path in _OAUTH_DISCOVERY_PATHS:
    mcp.custom_route(_path, methods=["GET", "POST"])(_oauth_not_found)


@mcp.custom_route("/", methods=["GET"])
async def root(request: Request) -> JSONResponse:
    return JSONResponse({
        "service": "Claude File Connector",
        "what": "Remote MCP server that lets Claude download open-licence files from the web and read their text.",
        "mcp_endpoint": "/mcp",
        "tools": ["download_file", "inspect_url_license", "download_multiple_files",
                  "download_image", "inspect_media_url", "download_video_frames"],
        "copyright_policy": "Open licences / trusted open sources only for full text; pirated sources blocked; robots.txt respected.",
    })


if __name__ == "__main__":
    # Render (and most PaaS hosts) inject $PORT; FastMCP was constructed with it.
    mcp.run(transport="streamable-http")
