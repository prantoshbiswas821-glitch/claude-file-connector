#!/usr/bin/env python3
"""
Verify the open-source research tool against a local mock server.

The sandbox blocks wikipedia.org, export.arxiv.org and api.crossref.org at the
network layer, so this test stands up a local mock and points the search
helpers at it. It proves the request/response handling and result shaping are
correct; on Render the real hosts are reachable.

Run with:  .venv/bin/python tests/mock_sources.py
"""

import asyncio
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Allow the SSRF guard to permit the local mock server (test-only).
os.environ["CFC_ALLOW_PRIVATE_HOSTS"] = "1"

WIKI_PAYLOAD = {
    "query": {"search": [
        {"title": "Artificial intelligence", "snippet": "<span>Machine intelligence</span> overview"},
        {"title": "Machine learning", "snippet": "Study of algorithms"},
    ]},
}

CROSSREF_PAYLOAD = {
    "message": {"items": [
        {"title": ["A study of CRISPR"], "URL": "https://doi.org/10.1/abc",
         "DOI": "10.1/abc", "issued": {"date-parts": [[2024, 5, 1]]},
         "abstract": "<jats:p>Findings about gene editing.</jats:p>"},
    ]},
}

ARXIV_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2405.01234v1</id>
    <title>Gene editing with CRISPR</title>
    <summary>A preprint abstract about gene editing.</summary>
    <published>2024-05-02T00:00:00Z</published>
  </entry>
</feed>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.path
        # The patch below rewrites the whole origin, so route on the path that
        # survives: /w/api.php, /api/query (arxiv), /works (crossref).
        if "/w/api.php" in path:
            body = json.dumps(WIKI_PAYLOAD).encode()
            ctype = "application/json"
        elif "/works" in path:
            body = json.dumps(CROSSREF_PAYLOAD).encode()
            ctype = "application/json"
        elif "/api/query" in path:
            body = ARXIV_XML.encode()
            ctype = "application/atom+xml"
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start_server():
    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def main():
    import server as S

    server, port = start_server()
    base = f"http://127.0.0.1:{port}"
    print(f"mock source server on {base}\n")

    # Point the search helpers at the mock.
    orig_json, orig_xml = S._fetch_json, S._fetch_xml

    async def patched_json(url, params=None):
        return await orig_json(url.replace("https://en.wikipedia.org", base)
                                     .replace("https://api.crossref.org", base), params)

    async def patched_xml(url, params=None):
        return await orig_xml(url.replace("https://export.arxiv.org", base), params)

    S._fetch_json, S._fetch_xml = patched_json, patched_xml

    failures = 0

    async def run():
        nonlocal failures

        print("=== fetch_open_sources (all three sources) ===")
        result = await S.fetch_open_sources("CRISPR gene editing", max_results_per_source=2)
        print("  success:", result.get("success"))
        print("  sources_queried:", result.get("sources_queried"))
        print("  result_count:", result.get("result_count"))
        print("  sources_failed:", result.get("sources_failed"))

        blocks = {b["source"]: b for b in result.get("results", [])}
        for expected in ("wikipedia", "arxiv", "crossref"):
            block = blocks.get(expected)
            ok = block is not None and not block.get("error") and block.get("items")
            print(f"  {'PASS' if ok else 'FAIL'}  {expected} returned items")
            if not ok:
                failures += 1
            else:
                item = block["items"][0]
                print(f"        title: {item.get('title')[:64]}")
                print(f"        url:   {item.get('url')[:72]}")

        print("\n=== wikipedia snippet is stripped of HTML ===")
        wiki_items = blocks.get("wikipedia", {}).get("items", [])
        if wiki_items:
            snippet = wiki_items[0].get("snippet", "")
            ok = "<span>" not in snippet and "Machine intelligence" in snippet
            print(f"  {'PASS' if ok else 'FAIL'}  snippet={snippet!r}")
            if not ok:
                failures += 1

        print("\n=== arxiv abstract present ===")
        arxiv_items = blocks.get("arxiv", {}).get("items", [])
        if arxiv_items:
            ok = "gene editing" in arxiv_items[0].get("snippet", "").lower()
            print(f"  {'PASS' if ok else 'FAIL'}  {arxiv_items[0].get('snippet')[:70]!r}")
            if not ok:
                failures += 1

        print("\n=== crossref abstract is stripped of XML ===")
        crossref_items = blocks.get("crossref", {}).get("items", [])
        if crossref_items:
            snippet = crossref_items[0].get("snippet", "")
            ok = "<jats:p>" not in snippet and "Findings" in snippet
            print(f"  {'PASS' if ok else 'FAIL'}  snippet={snippet!r}")
            if not ok:
                failures += 1
            ok2 = crossref_items[0].get("doi") == "10.1/abc"
            print(f"  {'PASS' if ok2 else 'FAIL'}  doi={crossref_items[0].get('doi')}")
            if not ok2:
                failures += 1

        print("\n=== error path: unreachable source is reported ===")
        async def failing_json(url, params=None):
            return {"success": False, "error": "Connection refused"}
        S._fetch_json = failing_json
        bad = await S.fetch_open_sources("topic", sources=["wikipedia"])
        ok = (not bad.get("success")) and bad.get("sources_failed") and bad.get("error")
        print(f"  {'PASS' if ok else 'FAIL'}  sources_failed={bad.get('sources_failed')}")
        print(f"        error={str(bad.get('error'))[:100]}")
        if not ok:
            failures += 1

    asyncio.run(run())
    S._fetch_json, S._fetch_xml = orig_json, orig_xml
    server.shutdown()

    print("\n" + "=" * 50)
    print(f"  FAILURES: {failures}")
    print("=" * 50)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
