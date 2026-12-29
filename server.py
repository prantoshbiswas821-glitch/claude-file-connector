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
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import tempfile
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
DEFAULT_MAX_CHARS = int(os.getenv("DEFAULT_MAX_CHARS", "30000"))
MAX_VIDEO_MB = int(os.getenv("MAX_VIDEO_MB", "50"))
MAX_VIDEO_BYTES = MAX_VIDEO_MB * 1024 * 1024
UNKNOWN_LICENSE_MAX_CHARS = 3000
USER_AGENT = "Claude-FileConnector/1.0 (open-license file downloader; respects robots.txt)"

mcp = FastMCP(
    "Claude File Connector",
    instructions=(
        "You can download files from public website URLs and read their text, "
        "view images, and analyse videos frame-by-frame. "
        "Prefer download_file for documents/web pages, download_image for pictures, "
        "inspect_url_license or inspect_media_url to check copyright/licence status "
        "before downloading unknown files, and download_video_frames for video files "
        "(it returns representative frames plus any embedded subtitles — MCP cannot "
        "carry raw video). "
        "Only rely on the full text when license_status shows an open licence "
        "or a trusted open source. If license_status is 'unknown_license', only "
        "a short excerpt was returned: summarise/quote briefly, tell the user "
        "the licence could not be verified, and do not reproduce large amounts. "
        "For images/videos with unknown licence, describe/analyse what you see but "
        "warn the user the licence is unverified before any reuse or republication. "
        "Always credit the source URL and licence you detected. Never use these "
        "tools for pirated or paywalled content — blocked domains will be refused."
    ),
    host="0.0.0.0",
    port=PORT,
    stateless_http=True,
    log_level="INFO",
)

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


def _detect_license(text_lower: str) -> tuple[str, str]:
    """Return (licence_label, evidence_snippet). Label empty if none found."""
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
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = zf.namelist()
                if ext == ".docx":
                    if "word/document.xml" in names:
                        texts.append(_xml_text_nodes(zf.read("word/document.xml"), "docx"))
                elif ext == ".xlsx":
                    if "xl/sharedStrings.xml" in names:
                        texts.append(_xml_text_nodes(zf.read("xl/sharedStrings.xml"), "xlsx"))
                else:  # pptx
                    for name in sorted(n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)):
                        texts.append(_xml_text_nodes(zf.read(name), "pptx"))
            return _clean("\n".join(t for t in texts if t)), "", "office-xml"
        except Exception as exc:
            return "", "", f"office-extraction-failed ({exc})"

    # --- Plain text-ish formats ---------------------------------------------
    if ct.startswith("text/") or ext in (
        ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".xml", ".log",
        ".py", ".js", ".ts", ".html", ".htm", ".ini", ".yaml", ".yml",
    ):
        return _clean(data.decode("utf-8-sig", errors="ignore")), "", "plain-text"

    return "", "", "unsupported-binary"


# --------------------------------------------------------------------------
# Core download routine (shared by all tools)
# --------------------------------------------------------------------------

async def _download(url: str, max_chars: int) -> dict:
    max_chars = max(1000, min(int(max_chars or DEFAULT_MAX_CHARS), 50000))

    error = _validate_url(url)
    if error:
        return error

    robots = await _robots_allowed(url)
    if robots is False:
        return {
            "success": False,
            "error": "Blocked by the site's robots.txt rules. This connector respects robots.txt — "
                     "try the official API/download route for that source instead.",
            "license_status": "blocked_by_robots_txt",
        }

    current_url = url.strip()
    final_url, status_code, content_type = current_url, None, ""
    data = b""

    async with httpx.AsyncClient(timeout=25, headers={"User-Agent": USER_AGENT}) as client:
        for _redirect in range(6):
            err = _validate_url(current_url)  # re-validate every hop (SSRF-safe redirects)
            if err:
                return err
            async with client.stream("GET", current_url, follow_redirects=False) as resp:
                status_code = resp.status_code
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        return {"success": False, "error": f"Redirect with no Location header (HTTP {resp.status_code})."}
                    current_url = urljoin(current_url, location)
                    continue
                if resp.status_code >= 400:
                    return {
                        "success": False,
                        "error": f"Download failed: source returned HTTP {resp.status_code}.",
                        "status_code": resp.status_code,
                        "url": current_url,
                    }
                content_type = resp.headers.get("content-type", "")
                declared_len = resp.headers.get("content-length")
                if declared_len and declared_len.isdigit() and int(declared_len) > MAX_DOWNLOAD_BYTES:
                    return {
                        "success": False,
                        "error": f"File is too large ({int(declared_len) / 1024 / 1024:.1f} MB). "
                                 f"Limit is {MAX_DOWNLOAD_MB} MB — use a smaller file or a direct/text source.",
                        "status_code": resp.status_code,
                        "license_status": "file_too_large",
                    }
                chunks, total = [], 0
                async for chunk in resp.aiter_bytes(65_536):
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        return {
                            "success": False,
                            "error": f"File exceeded the {MAX_DOWNLOAD_MB} MB download limit and was aborted.",
                            "license_status": "file_too_large",
                        }
                    chunks.append(chunk)
                data = b"".join(chunks)
                final_url = current_url
                break
        else:
            return {"success": False, "error": "Too many redirects (maximum 5 hops).", "license_status": "too_many_redirects"}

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
       dict = {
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
    }

    if extractor == "unsupported-binary":
        if content_type.startswith("image/"):
            note = ("This is an image file — use the download_image tool instead so Claude can see it.")
        elif content_type.startswith("video/"):
            note = ("This is a video file — use the download_video_frames tool instead "
                    "(returns representative frames + subtitles).")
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
            "copyright_note": "No clear open licence was detected for this source, so only a short excerpt is "
                              "returned for review/summary. Verify the licence/rights before copying, "
                              "republishing, or using the content beyond brief quotation.",
        })
        return result

    excerpt = text[:max_chars]
    result.update({
        "extracted_text": excerpt,
        "truncated": len(text) > len(excerpt),
        "char_count_returned": len(excerpt),
        "total_chars_available": len(text),
        "copyright_note": "Open licence / trusted open source detected. Still attribute the source and "
                          "follow the licence terms (e.g. CC BY requires attribution; CC BY-SA also "
                          "requires sharing derivatives under the same licence).",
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


# --------------------------------------------------------------------------
# MCP tools exposed to Claude
# --------------------------------------------------------------------------

@mcp.tool()
async def download_file(url: str, max_chars: int = DEFAULT_MAX_CHARS) -> dict:
    """Download a file or web page from a public URL and return its extracted text.

    Use this to read articles, PDFs, plain-text/Markdown/CSV/JSON files and
    Office documents (docx/xlsx/pptx) from the web. For pictures use download_image
    and for video files use download_video_frames instead. Full text is returned
    only when an open licence (Creative Commons, public domain,
    MIT/Apache/BSD/GPL) or a trusted open source (e.g. .gov sites,
    Wikipedia/Wikimedia, arXiv, PLOS) is detected; otherwise only a short
    excerpt is returned with a copyright warning. Pirated/paywalled sources
    and robots.txt-blocked URLs are refused. Max download size is 15 MB
    (configurable) and returned text is capped at max_chars (default 30000).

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
    content type, size and a small preview. Call this first for unfamiliar
    sources, then use download_file for the content.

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
async def download_multiple_files(urls: list[str], max_chars_per_file: int = 8000) -> dict:
    """Download several URLs in one call and return extracted text for each.

    Handy for reading a small reading list (e.g. a few arXiv/Wikipedia/government
    PDFs) in a single step. Each result follows the same licence rules as
    download_file. Keep lists small (free tier, ~4 URLs recommended).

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
async def download_image(url: str, max_dimension: int = 1568) -> list[TextContent | ImageContent]:
    """Download an image from a public URL and show it to Claude (vision).

    Use this whenever the user shares a link to a picture/photo/diagram and
    wants Claude to look at it. Returns a metadata text block (source,
    dimensions, licence verdict) followed by the image itself. Supported:
    JPG, PNG, WebP, GIF (first frame), BMP, TIFF. SVG and HEIC/AVIF may fail
    to decode — for SVG use download_file to read the markup instead.
    Images are resized so the longest side is at most max_dimension pixels
    (default 1568, the sweet spot for model vision) and capped at 15 MB.

    Copyright: open-licence/trusted-open images are marked safe to use with
    attribution. If no open licence can be detected the image is still shown
    for viewing/analysis, but license_status will be 'unknown_license' —
    warn the user not to reuse/republish it until the licence is verified.
    Pirated/paywalled sources and robots.txt-blocked URLs are refused.

    Args:
        url: Direct http(s) URL of the image file.
        max_dimension: Longest side (pixels) after resizing, 512–2048.
    """
    max_dimension = max(512, min(int(max_dimension or 1568), 2048))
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
        copyright_note = ("Open licence / trusted open source detected — safe to use with attribution "
                          "and while following the licence terms (e.g. CC BY / CC BY-SA).")
    else:
        copyright_note = ("Licence could not be verified from the source — image shown for "
                          "viewing/analysis only. Verify the licence before any reuse, "
                          "republication, or commercial use; do not assume it is free to use.")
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
    allows it), robots.txt result and the licence verdict. Call this before
    download_image/download_video_frames for unfamiliar sources.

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
    url: str, frame_count: int = 4, max_dimension: int = 1280
) -> list[TextContent | ImageContent]:
    """Analyse a video file from a public URL by extracting representative frames.

    MCP cannot carry raw video to the model, so this tool downloads the video
    (direct .mp4/.mov/.webm/.mkv/.avi file URLs), extracts frame_count evenly
    spaced frames (default 4, max 8), and returns them as images Claude can
    see — plus the video's duration/streams info and any embedded subtitles
    as text. Use it to describe, summarise or answer questions about a video,
    or to find a specific scene timestamp.

    Limits: files up to MAX_VIDEO_MB (50 MB by default); frame extracts are
    resized to max_dimension (default 1280). Only direct file URLs work —
    YouTube/Vimeo *page* URLs do not (those sites require their own players
    and scraping them is against their terms). For captions/transcripts on
    supported open videos, embedded subtitle tracks are extracted when present.

    Copyright: same policy as download_image — open/trusted sources are
    marked safe with attribution; unknown-licence videos are returned as
    frames for analysis only with a verification warning. Pirated sources
    and robots.txt-blocked URLs are refused.

    Args:
        url: Direct http(s) URL of the video file.
        frame_count: Number of frames to extract (1–8).
        max_dimension: Longest side (pixels) of each returned frame, 512–2048.
    """
    frame_count = max(1, min(int(frame_count or 4), 8))
    max_dimension = max(512, min(int(max_dimension or 1280), 2048))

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
            copyright_note = ("Open licence / trusted open source — frames may be used with attribution "
                              "and while following the licence terms.")
        else:
            copyright_note = ("Licence could not be verified — frames/subtitles are for analysis only. "
                              "Verify the licence before any reuse or republication; do not assume "
                              "the video is free to use.")
        meta = {
            "success": True,
            "kind": "video",
            "url": final_url,
            "content_type": content_type,
            "size_bytes": fetched.get("size_bytes"),
            "duration_seconds": round(duration, 2) if duration else None,
            "frames_extracted": len(contents),
            "frames_at_seconds": extracted_at,
            "frame_dimensions_note": f"Each following image is a frame at the listed timestamp (max {max_dimension}px).",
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
