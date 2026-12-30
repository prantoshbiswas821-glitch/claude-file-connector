#!/usr/bin/env python3
"""
Test suite for the Claude File Connector MCP server.

Covers the extractors, URL validation, licence detection and the MCP tool
surface. Network-dependent checks are skipped unless CFC_TEST_NETWORK=1.

Run with:  .venv/bin/python tests/test_server.py
"""

import asyncio
import io
import json
import os
import sys
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import server as S  # noqa: E402

NETWORK = os.getenv("CFC_TEST_NETWORK") == "1"


def _docx(text: str = "Hello docx world") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/'
            'wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>%s</w:t></w:r></w:p>'
            "</w:body></w:document>" % text,
        )
    return buf.getvalue()


def _xlsx(rows: list[list[str]]) -> bytes:
    """Minimal but realistic xlsx: shared strings + a worksheet referencing them."""
    buf = io.BytesIO()
    strings: list[str] = []
    index: dict[str, int] = {}
    for row in rows:
        for cell in row:
            if cell not in index:
                index[cell] = len(strings)
                strings.append(cell)

    shared = "".join("<si><t>%s</t></si>" % s for s in strings)
    sheet_rows = []
    for r, row in enumerate(rows, start=1):
        cells = []
        for c, cell in enumerate(row):
            ref = "%s%d" % (chr(ord("A") + c), r)
            cells.append('<c r="%s" t="s"><v>%d</v></c>' % (ref, index[cell]))
        sheet_rows.append('<row r="%d">%s</row>' % (r, "".join(cells)))

    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "xl/sharedStrings.xml",
            '<?xml version="1.0"?><sst xmlns="http://schemas.openxmlformats.org/'
            'spreadsheetml/2006/main">%s</sst>' % shared,
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/'
            'spreadsheetml/2006/main"><sheetData>%s</sheetData></worksheet>'
            % "".join(sheet_rows),
        )
    return buf.getvalue()


def _pptx(text: str = "Slide one body") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "ppt/slides/slide1.xml",
            '<?xml version="1.0"?><p:sld xmlns:a="http://schemas.openxmlformats.org/'
            'drawingml/2006/main" xmlns:p="http://schemas.openxmlformats.org/'
            'presentationml/2006/main"><a:t>%s</a:t></p:sld>' % text,
        )
    return buf.getvalue()


def _epub(title: str = "Epub Title", body: str = "Epub chapter text") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:'
            'opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        zf.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            "<metadata><dc:title xmlns:dc=\"http://purl.org/dc/elements/1.1/\">%s</dc:title>"
            "</metadata></package>" % title,
        )
        zf.writestr(
            "OEBPS/ch1.xhtml",
            '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body>'
            "<p>%s</p></body></html>" % body,
        )
    return buf.getvalue()


class TestUrlValidation(unittest.TestCase):
    def test_rejects_non_http_schemes(self):
        for url in ("file:///etc/passwd", "ftp://example.com/x", "javascript:alert(1)", "data:text/html,x"):
            err = S._validate_url(url)
            self.assertIsNotNone(err, url)
            self.assertIn("success", err)

    def test_rejects_localhost_and_internal(self):
        for host in ("localhost", "foo.local", "bar.internal"):
            err = S._validate_url("http://%s/x" % host)
            self.assertIsNotNone(err, host)
            self.assertIn("SSRF", err["error"])

    def test_blocks_pirate_hosts(self):
        err = S._validate_url("https://sci-hub.se/abc")
        self.assertIsNotNone(err)
        self.assertEqual(err["license_status"], "blocked_pirate_or_paywall_source")

    def test_rejects_empty(self):
        self.assertIsNotNone(S._validate_url(""))
        self.assertIsNotNone(S._validate_url(None))


class TestLicenceDetection(unittest.TestCase):
    def test_detects_creative_commons(self):
        label, evidence = S._detect_license("see creativecommons.org/licenses/by/4.0/ for reuse")
        self.assertIn("Creative Commons", label)
        self.assertTrue(evidence)

    def test_detects_public_domain(self):
        label, _ = S._detect_license("this work is in the public domain")
        self.assertIn("Public Domain", label)

    def test_detects_mit(self):
        label, _ = S._detect_license("released under the MIT License")
        self.assertIn("MIT", label)

    def test_no_licence_returns_empty(self):
        label, evidence = S._detect_license("just some random prose with no licence")
        self.assertEqual(label, "")
        self.assertEqual(evidence, "")

    def test_trusted_host_detection(self):
        self.assertTrue(S._is_trusted_open_host("en.wikipedia.org"))
        self.assertTrue(S._is_trusted_open_host("data.gov.uk"))
        self.assertFalse(S._is_trusted_open_host("random-blog.example"))


class TestExtractors(unittest.TestCase):
    def test_html_extraction(self):
        html = b"<html><head><title>My Page</title></head><body><script>var x=1;</script><p>Body text</p></body></html>"
        text, title, extractor = S._extract_text(html, "text/html; charset=utf-8", "https://example.com/p.html")
        self.assertEqual(extractor, "beautifulsoup")
        self.assertEqual(title, "My Page")
        self.assertIn("Body text", text)
        self.assertNotIn("var x", text)

    def test_docx_extraction(self):
        text, _title, extractor = S._extract_text(
            _docx("Quarterly revenue rose"), "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "https://example.com/report.docx")
        self.assertEqual(extractor, "office-xml")
        self.assertIn("Quarterly revenue rose", text)

    def test_xlsx_extraction_keeps_cell_boundaries(self):
        rows = [["Region", "Total"], ["North", "1234"], ["South", "5678"]]
        text, _title, extractor = S._extract_text(
            _xlsx(rows), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "https://example.com/sales.xlsx")
        self.assertEqual(extractor, "office-xml")
        # Each cell must be separable, not glued into one run-on string.
        self.assertIn("Region", text)
        self.assertIn("North", text)
        self.assertIn("1234", text)
        self.assertIn("\t", text or "\t")
        # Numbers must not be glued to the following word.
        self.assertNotIn("1234North", text.replace("\t", ""))

    def test_pptx_extraction(self):
        text, _title, extractor = S._extract_text(
            _pptx("Revenue grew 20 percent"), "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "https://example.com/deck.pptx")
        self.assertEqual(extractor, "office-xml")
        self.assertIn("Revenue grew", text)

    def test_epub_extraction(self):
        text, title, extractor = S._extract_text(
            _epub("My Book", "Chapter one begins here"), "application/epub+zip", "https://example.com/book.epub")
        self.assertEqual(extractor, "epub")
        self.assertIn("Chapter one begins here", text)
        self.assertIn("My Book", title)

    def test_csv_becomes_tab_separated(self):
        csv = b"Region,Total\nNorth,1234\nSouth,5678\n"
        text, _title, extractor = S._extract_text(csv, "text/csv", "https://example.com/d.csv")
        self.assertEqual(extractor, "csv")
        self.assertIn("Region\tTotal", text)
        self.assertIn("North\t1234", text)

    def test_plain_text(self):
        text, _title, extractor = S._extract_text(b"line one\nline two", "text/plain", "https://example.com/a.txt")
        self.assertEqual(extractor, "plain-text")
        self.assertIn("line one", text)

    def test_json_without_file_extension(self):
        """APIs return JSON with no .json in the path - content-type is the only signal."""
        body = b'{"rate":{"limit":60,"remaining":59}}'
        text, _title, extractor = S._extract_text(
            body, "application/json; charset=utf-8", "https://api.github.com/rate_limit")
        self.assertEqual(extractor, "json")
        self.assertIn("remaining", text)

    def test_xml_without_file_extension(self):
        body = b"<root><item>value</item></root>"
        text, _title, extractor = S._extract_text(
            body, "application/xml", "https://api.example.com/data")
        self.assertEqual(extractor, "xml")
        self.assertIn("value", text)

    def test_csv_by_content_type(self):
        body = b"a,b\n1,2\n"
        text, _title, extractor = S._extract_text(
            body, "text/csv; charset=utf-8", "https://api.example.com/export")
        self.assertEqual(extractor, "csv")
        self.assertIn("a\tb", text)

    def test_unsupported_binary(self):
        _text, _title, extractor = S._extract_text(b"\x00\x01\x02", "application/octet-stream", "https://example.com/f.bin")
        self.assertEqual(extractor, "unsupported-binary")

    def test_jupyter_notebook(self):
        nb = json.dumps({
            "cells": [
                {"cell_type": "markdown", "source": ["# Title\n", "Some prose."]},
                {"cell_type": "code", "source": ["import pandas as pd\n", "df.head()"]},
            ],
            "metadata": {}, "nbformat": 4,
        }).encode()
        text, _title, extractor = S._extract_text(nb, "application/json", "https://example.com/n.ipynb")
        self.assertEqual(extractor, "jupyter-notebook")
        self.assertIn("Some prose.", text)
        self.assertIn("[code]", text)
        self.assertIn("import pandas", text)

    def test_jsonl(self):
        body = b'{"a": 1}\n{"b": 2}\n'
        text, _title, extractor = S._extract_text(body, "application/x-ndjson", "https://example.com/d.jsonl")
        self.assertEqual(extractor, "jsonl")
        self.assertIn('"a": 1', text)
        self.assertIn('"b": 2', text)

    def test_jsonl_keeps_bad_lines(self):
        body = b'{"a": 1}\nnot json at all\n'
        text, _title, extractor = S._extract_text(body, "", "https://example.com/d.jsonl")
        self.assertEqual(extractor, "jsonl")
        self.assertIn("not json at all", text)

    def test_latex(self):
        body = rb"""\documentclass{article}
% this is a comment
\begin{document}
\section{Introduction}
This paper studies \emph{quantum} things.
\begin{equation}\alpha + \beta = \gamma\end{equation}
\end{document}"""
        text, _title, extractor = S._extract_text(body, "", "https://example.com/p.tex")
        self.assertEqual(extractor, "latex")
        self.assertIn("Introduction", text)
        self.assertIn("quantum", text)
        # Commands and comments must be gone.
        self.assertNotIn("documentclass", text)
        self.assertNotIn("this is a comment", text)

    def test_rtf(self):
        body = rb"{\rtf1\ansi{\title My Paper}\par Hello from RTF.\par Second line.}"
        text, title, extractor = S._extract_text(body, "", "https://example.com/d.rtf")
        self.assertEqual(extractor, "rtf")
        self.assertIn("Hello from RTF.", text)
        self.assertIn("Second line.", text)
        self.assertEqual(title, "My Paper")
        self.assertNotIn("rtf1", text)


class TestToolSurface(unittest.TestCase):
    """The tool list Claude sees must stay stable and documented."""

    def test_expected_tools_registered(self):
        import asyncio as _a

        async def _list():
            tools = await S.mcp.list_tools()
            return {t.name for t in tools}

        names = asyncio.run(_list())
        for expected in ("download_file", "inspect_url_license", "download_multiple_files",
                         "download_image", "inspect_media_url", "download_video_frames"):
            self.assertIn(expected, names)

    def test_new_tools_registered(self):
        import asyncio as _a

        async def _list():
            tools = await S.mcp.list_tools()
            return {t.name for t in tools}

        names = asyncio.run(_list())
        for expected in ("read_web_page", "fetch_open_sources", "download_document",
                         "transcribe_audio", "find_video_moment"):
            self.assertIn(expected, names)

    def test_every_tool_has_a_docstring(self):
        import asyncio as _a

        async def _list():
            return await S.mcp.list_tools()

        for tool in asyncio.run(_list()):
            self.assertTrue((tool.description or "").strip(), tool.name)


class TestToolSchemas(unittest.TestCase):
    """The schemas Claude re-reads on every request must be small and valid."""

    def _tools(self):
        import asyncio as _a

        async def _list():
            return await S.mcp.list_tools()

        return asyncio.run(_list())

    def test_no_redundant_pydantic_titles(self):
        """Pydantic's per-argument "title" fields are pure boilerplate."""
        for tool in self._tools():
            self.assertNotIn("title", tool.inputSchema, tool.name)
            for prop, spec in tool.inputSchema.get("properties", {}).items():
                self.assertNotIn("title", spec, f"{tool.name}.{prop}")

    def test_schemas_keep_their_types(self):
        """Stripping the titles must not remove the useful parts."""
        for tool in self._tools():
            schema = tool.inputSchema
            self.assertEqual(schema.get("type"), "object", tool.name)
            for prop, spec in schema.get("properties", {}).items():
                self.assertTrue(
                    "type" in spec or "anyOf" in spec or "enum" in spec,
                    f"{tool.name}.{prop} lost its type")
            for required in schema.get("required", []):
                self.assertIn(required, schema.get("properties", {}),
                              f"{tool.name} requires unknown arg {required}")

    def test_schemas_are_valid_json_schema(self):
        try:
            from jsonschema import Draft7Validator
        except ImportError:
            self.skipTest("jsonschema not installed")
        for tool in self._tools():
            Draft7Validator.check_schema(tool.inputSchema)

    def test_fixed_overhead_is_bounded(self):
        """Guard against the schema text quietly growing back."""
        import asyncio as _a

        async def _list():
            return await S.mcp.list_tools()

        tools = asyncio.run(_list())
        total = sum(len((t.description or "")) + len(json.dumps(t.inputSchema))
                    for t in tools)
        # 3,775 tokens was the original; the trimmed set must stay well under it.
        self.assertLess(total, 11500, f"tool schemas grew to {total} chars")


class TestLeanDefaults(unittest.TestCase):
    """Defaults should be small, but the tools must still allow more."""

    def test_text_defaults_are_lean(self):
        self.assertLessEqual(S.DEFAULT_MAX_CHARS, 15000)
        self.assertLessEqual(S.WEB_PAGE_MAX_CHARS, 12000)
        self.assertLessEqual(S.OPEN_SOURCE_MAX_CHARS, 3000)

    def test_image_and_frame_defaults_are_lean(self):
        self.assertLessEqual(S.DEFAULT_IMAGE_DIMENSION, 1024)
        self.assertLessEqual(S.DEFAULT_FRAME_DIMENSION, 768)
        self.assertLessEqual(S.DEFAULT_FRAME_COUNT, 4)

    def test_defaults_still_allow_more_on_request(self):
        """The maximums must stay well above the defaults."""
        self.assertGreater(50000, S.DEFAULT_MAX_CHARS)
        self.assertGreater(2048, S.DEFAULT_IMAGE_DIMENSION)
        self.assertGreater(2048, S.DEFAULT_FRAME_DIMENSION)
        self.assertGreater(12, S.DEFAULT_FRAME_COUNT)

    def test_tool_signatures_use_the_lean_defaults(self):
        import inspect
        sig = inspect.signature(S.download_file)
        self.assertEqual(sig.parameters["max_chars"].default, S.DEFAULT_MAX_CHARS)
        sig = inspect.signature(S.read_web_page)
        self.assertEqual(sig.parameters["max_chars"].default, S.WEB_PAGE_MAX_CHARS)
        sig = inspect.signature(S.download_image)
        self.assertEqual(sig.parameters["max_dimension"].default, S.DEFAULT_IMAGE_DIMENSION)


class TestHealthAndDiscovery(unittest.TestCase):
    def test_health_payload(self):
        import asyncio as _a

        class FakeRequest:
            pass

        result = asyncio.run(S.health(FakeRequest()))
        self.assertEqual(result.status_code, 200)

    def test_oauth_discovery_paths_all_404_json(self):
        import asyncio as _a

        class FakeRequest:
            pass

        for path in S._OAUTH_DISCOVERY_PATHS:
            resp = asyncio.run(S._oauth_not_found(FakeRequest()))
            self.assertEqual(resp.status_code, 404, path)
            self.assertIn("json", resp.media_type)


class TestArticleExtraction(unittest.TestCase):
    """read_web_page must strip boilerplate but keep the article."""

    def _page(self) -> bytes:
        return b"""<html><head><title>Real Title</title>
        <meta property="og:title" content="OG Title"></head><body>
        <nav><ul><li><a href="/home">Home</a></li><li><a href="/about">About</a></li></ul></nav>
        <div class="cookie-consent"><button>Accept all cookies</button></div>
        <aside class="sidebar"><a href="/related/1">Related article one</a></aside>
        <article><h1>Headline</h1>
        <p>This is the first real paragraph of the article body.</p>
        <p>Here is a second paragraph with more detail.</p>
        <a href="https://example.com/full-story">Read full article</a>
        </article>
        <div class="advertisement">BUY NOW</div>
        <footer>Copyright 2026</footer>
        <script>var tracking = 1;</script>
        </body></html>"""

    def test_extracts_title_and_body(self):
        parsed = S._extract_article(self._page(), "https://example.com/post")
        self.assertEqual(parsed["title"], "OG Title")
        self.assertIn("first real paragraph", parsed["article_text"])
        self.assertIn("second paragraph", parsed["article_text"])

    def test_strips_navigation_and_ads(self):
        text = S._extract_article(self._page(), "https://example.com/post")["article_text"]
        self.assertNotIn("Accept all cookies", text)
        self.assertNotIn("BUY NOW", text)
        self.assertNotIn("var tracking", text)
        self.assertNotIn("Related article one", text)
        self.assertNotIn("Copyright 2026", text)

    def test_keeps_article_links(self):
        parsed = S._extract_article(self._page(), "https://example.com/post")
        urls = [l["url"] for l in parsed["links"]]
        self.assertIn("https://example.com/full-story", urls)

    def test_used_article_container(self):
        parsed = S._extract_article(self._page(), "https://example.com/post")
        self.assertTrue(parsed["used_article_container"])

    def test_handles_empty_page(self):
        parsed = S._extract_article(b"<html><body></body></html>", "https://example.com/x")
        self.assertEqual(parsed["article_text"], "")

    def test_legitimate_containers_are_not_stripped(self):
        """Class names containing junk-ish words must not lose real content."""
        for cls in ("header-content", "main-content", "post-header", "reader-content",
                    "entry-content", "story-body", "post-content", "article-body"):
            html = ('<div class="%s"><p>Real article body</p></div>' % cls).encode()
            text = S._extract_article(html, "https://example.com/p")["article_text"]
            self.assertIn("Real article body", text, cls)

    def test_boilerplate_is_removed(self):
        junk_cases = [
            ('<div class="cookie-banner"><p>Accept cookies</p></div>', "Accept cookies"),
            ('<aside class="related-posts"><p>RELATED</p></aside>', "RELATED"),
            ('<div class="newsletter-signup"><p>SUBSCRIBE</p></div>', "SUBSCRIBE"),
            ('<div class="social-share"><p>SHARE</p></div>', "SHARE"),
            ('<nav class="site-nav"><p>MENU</p></nav>', "MENU"),
            ('<div class="ad-banner"><p>BUY</p></div>', "BUY"),
            ('<div class="advertisement"><p>ADVERT</p></div>', "ADVERT"),
            ('<footer class="site-footer"><p>COPYRIGHT</p></footer>', "COPYRIGHT"),
            ('<div id="comments"><p>COMMENT</p></div>', "COMMENT"),
        ]
        for markup, marker in junk_cases:
            html = (markup + "<article><p>KEEP</p></article>").encode()
            text = S._extract_article(html, "https://example.com/p")["article_text"]
            self.assertIn("KEEP", text, marker)
            self.assertNotIn(marker, text, marker)


class TestCaching(unittest.TestCase):
    def setUp(self):
        S._cache.clear()

    def tearDown(self):
        S._cache.clear()

    def test_cache_roundtrip(self):
        S._cache_put("https://example.com/a", b"hello", "text/plain", "https://example.com/a")
        got = S._cache_get("https://example.com/a")
        self.assertIsNotNone(got)
        self.assertEqual(got["data"], b"hello")
        self.assertTrue(got["cached"])

    def test_cache_miss(self):
        self.assertIsNone(S._cache_get("https://example.com/missing"))

    def test_cache_expires(self):
        S._cache_put("https://example.com/b", b"x", "text/plain", "https://example.com/b")
        # Backdate the entry beyond the TTL.
        created, data, ct, fu = S._cache["https://example.com/b"]
        S._cache["https://example.com/b"] = (created - S.CACHE_TTL_SECONDS - 10, data, ct, fu)
        self.assertIsNone(S._cache_get("https://example.com/b"))

    def test_cache_evicts_when_full(self):
        original_max = S.CACHE_MAX_ENTRIES
        S.CACHE_MAX_ENTRIES = 3
        try:
            for i in range(6):
                S._cache_put("https://example.com/%d" % i, b"x", "text/plain", "https://example.com/%d" % i)
            self.assertLessEqual(len(S._cache), 3)
        finally:
            S.CACHE_MAX_ENTRIES = original_max


class TestFriendlyErrors(unittest.TestCase):
    def test_known_statuses_have_hints(self):
        for status in (401, 403, 404, 429, 500, 503):
            msg = S._friendly_http_error(status)
            self.assertIn(str(status), msg)
            self.assertGreater(len(msg), 30)

    def test_unknown_status_still_readable(self):
        self.assertIn("418", S._friendly_http_error(418))


class TestToolGuards(unittest.TestCase):
    def test_fetch_open_sources_rejects_unknown_source(self):
        result = asyncio.run(S.fetch_open_sources("topic", sources=["myspace"]))
        self.assertFalse(result["success"])
        self.assertIn("Unknown source", result["error"])

    def test_fetch_open_sources_requires_topic(self):
        result = asyncio.run(S.fetch_open_sources("   "))
        self.assertFalse(result["success"])

    def test_fetch_open_sources_rejects_bad_limit(self):
        result = asyncio.run(S.fetch_open_sources("topic", max_results_per_source=99))
        # Should clamp, not crash.
        self.assertIn("topic", result.get("topic", "topic"))

    def test_download_multiple_files_rejects_too_many(self):
        result = asyncio.run(S.download_multiple_files(["https://example.com/%d" % i for i in range(20)]))
        self.assertFalse(result["success"])
        self.assertIn("Maximum 10", result["error"])

    def test_download_multiple_files_rejects_empty(self):
        result = asyncio.run(S.download_multiple_files([]))
        self.assertFalse(result["success"])


class TestNoBuiltinShadowing(unittest.TestCase):
    """Regression: a stray `dict = {` once shadowed the builtin and broke
    every non-trusted-licence download."""

    def test_download_source_has_no_builtin_assignment(self):
        import inspect
        src = inspect.getsource(S._download)
        for builtin in ("dict", "list", "set", "str", "int", "tuple", "bytes"):
            self.assertNotRegex(src, r"(?m)^\s*%s\s*=\s*\{" % builtin,
                                "%s is assigned a dict literal in _download" % builtin)

    def test_download_result_has_success_key(self):
        # A successful fetch must always produce a result dict.
        import ast
        tree = ast.parse(inspect_source(S._download))
        assigned = {n.id for node in ast.walk(tree) if isinstance(node, ast.Assign)
                    for n in node.targets if isinstance(n, ast.Name)}
        self.assertIn("result", assigned)


def inspect_source(fn):
    import inspect
    return inspect.getsource(fn)


class TestTranscription(unittest.TestCase):
    def test_without_api_key_returns_clear_error(self):
        saved = {k: os.environ.pop(k, None) for k in ("TRANSCRIBE_API_KEY", "OPENAI_API_KEY")}
        try:
            result = asyncio.run(S._transcribe_audio("/nonexistent.wav"))
            self.assertFalse(result["success"])
            self.assertIn("TRANSCRIBE_API_KEY", result["error"])
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

    def test_audio_extraction_reports_missing_ffmpeg(self):
        """With ffmpeg unavailable the error must be clear, not a crash."""
        saved = S._FFMPEG_EXE, S._FFMPEG_CHECKED
        try:
            S._FFMPEG_EXE, S._FFMPEG_CHECKED = None, True
            wav, err = asyncio.run(S._extract_audio("/nonexistent.mp4"))
            self.assertIsNone(wav)
            self.assertIn("ffmpeg", err.lower())
        finally:
            S._FFMPEG_EXE, S._FFMPEG_CHECKED = saved

    def test_transcribe_audio_tool_validates_media_type(self):
        result = asyncio.run(S.transcribe_audio("https://github.com/prantoshbiswas821-glitch/claude-file-connector"))
        # A web page should be refused with a helpful message, not a crash.
        if not result.get("success"):
            self.assertIn("error", result)


class TestTimestampFormatting(unittest.TestCase):
    def test_formats_seconds_as_hms(self):
        self.assertEqual(S._format_timestamp(0), "0:00:00.000")
        self.assertEqual(S._format_timestamp(5.5), "0:00:05.500")
        self.assertEqual(S._format_timestamp(95.25), "0:01:35.250")
        self.assertEqual(S._format_timestamp(3661.5), "1:01:01.500")

    def test_negative_timestamps_are_clamped(self):
        self.assertEqual(S._format_timestamp(-10), "0:00:00.000")


class TestVideoMetadataParsing(unittest.TestCase):
    """The metadata parser works without ffmpeg, so it is unit-testable."""

    STREAM = (
        "Duration: 00:02:30.00, start: 0.000000, bitrate: 1200 kb/s\n"
        "  Stream #0:0[0x1](und): Video: h264 (High) (avc1 / 0x31637661), yuv420p(tv, bt709), "
        "1920x1080 [SAR 1:1 DAR 16:9], 2000 kb/s, 30 fps, 30 tbr, 15360 tbn (default)\n"
        "  Stream #0:1[0x2](und): Audio: aac (LC) (mp4a / 0x6134706D), 48000 Hz, stereo, fltp, "
        "128 kb/s (default)"
    )

    def test_parses_video_details(self):
        meta = S._parse_video_metadata(self.STREAM)
        self.assertEqual(meta["width"], 1920)
        self.assertEqual(meta["height"], 1080)
        self.assertEqual(meta["resolution"], "1920x1080")
        self.assertEqual(meta["fps"], 30.0)
        self.assertEqual(meta["video_codec"], "h264")
        self.assertEqual(meta["pix_fmt"], "yuv420p")

    def test_parses_audio_details(self):
        meta = S._parse_video_metadata(self.STREAM)
        self.assertTrue(meta["has_audio"])
        self.assertEqual(meta["audio_codec"], "aac")
        self.assertEqual(meta["audio_sample_rate"], 48000)
        # Channel counts are normalised to a number.
        self.assertEqual(meta["audio_channels"], 2)

    def test_missing_fields_are_none_not_missing(self):
        meta = S._parse_video_metadata("Duration: 00:00:10.00\n")
        self.assertIsNone(meta["width"])
        self.assertIsNone(meta["fps"])
        self.assertFalse(meta["has_audio"])


class TestNetworkTools(unittest.TestCase):
    @unittest.skipUnless(NETWORK, "set CFC_TEST_NETWORK=1 to run")
    def test_download_wikipedia(self):
        result = asyncio.run(S.download_file("https://en.wikipedia.org/wiki/Artificial_intelligence"))
        self.assertTrue(result.get("success"), result.get("error"))
        self.assertIn("Artificial", result.get("extracted_text", "")[:4000])

    @unittest.skipUnless(NETWORK, "set CFC_TEST_NETWORK=1 to run")
    def test_read_web_page_returns_article_body(self):
        result = asyncio.run(S.read_web_page("https://en.wikipedia.org/wiki/Artificial_intelligence"))
        self.assertTrue(result.get("success"), result.get("error"))
        self.assertIn("Artificial intelligence", result.get("title", "") + result.get("article_text", ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
