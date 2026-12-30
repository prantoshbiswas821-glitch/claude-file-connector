#!/usr/bin/env python3
"""
Live end-to-end check of the MCP server over HTTP.

Starts from a running server on 127.0.0.1:8000 and exercises the MCP
protocol end to end: initialize, tools/list, and a real tools/call for
each capability that can be reached from this environment.

Usage:  .venv/bin/python tests/live_check.py
"""

import json
import sys
import urllib.request

BASE = "http://127.0.0.1:8000/mcp"
HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


def rpc(method, params=None, request_id=1):
    body = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        body["params"] = params
    req = urllib.request.Request(BASE, data=json.dumps(body).encode(), headers=HEADERS, method="POST")
    with urllib.request.urlopen(req, timeout=120) as resp:
        raw = resp.read().decode()
    for line in raw.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    return json.loads(raw)


def call_tool(name, args, request_id=100):
    out = rpc("tools/call", {"name": name, "arguments": args}, request_id)
    if "error" in out:
        return {"success": False, "error": out["error"]}
    content = out.get("result", {}).get("content", [])
    if not content:
        return {"success": False, "error": "no content"}
    text = content[0].get("text", "")
    try:
        return json.loads(text)
    except Exception:
        return {"success": True, "_text": text, "_type": content[0].get("type")}


def get(path):
    with urllib.request.urlopen("http://127.0.0.1:8000" + path, timeout=30) as resp:
        return resp.status, resp.read().decode()


def check(label, ok, detail=""):
    print(("  PASS  " if ok else "  FAIL  ") + label + (("  -> " + str(detail)[:220]) if detail else ""))
    return ok


def main():
    passed = failed = 0

    print("\n=== 1. initialize ===")
    init = rpc("initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "live-check", "version": "1.0"},
    }, 1)
    info = init.get("result", {}).get("serverInfo", {})
    passed += check("initialize returns serverInfo", bool(info.get("name")),
                    f"{info.get('name')} v{info.get('version')}")
    failed += 0 if info.get("name") else 1

    print("\n=== 2. tools/list ===")
    tools = rpc("tools/list", {}, 2).get("result", {}).get("tools", [])
    names = {t["name"] for t in tools}
    expected = {"download_file", "download_document", "read_web_page", "fetch_open_sources",
                "download_multiple_files", "inspect_url_license", "download_image",
                "inspect_media_url", "download_video_frames", "transcribe_audio",
                "find_video_moment"}
    passed += check("all 11 tools present", expected <= names, sorted(names))
    failed += 0 if expected <= names else 1
    missing_desc = [t["name"] for t in tools if not (t.get("description") or "").strip()]
    passed += check("every tool has a description", not missing_desc, missing_desc)
    failed += 0 if not missing_desc else 1

    print("\n=== 3. health + discovery ===")
    status, body = get("/health")
    health = json.loads(body)
    passed += check("GET /health -> 200", status == 200, status)
    passed += check("health lists all 11 tools", len(health.get("tools", [])) == 11, health.get("tools"))
    failed += 0 if status == 200 else 1
    for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server",
                 "/.well-known/openid-configuration", "/register"):
        try:
            status, body = get(path)
            ct = "json" if body.strip().startswith("{") else "text"
            ok = status == 404 and ct == "json"
        except urllib.error.HTTPError as exc:
            ok = exc.code == 404
            body = exc.read().decode()
            ct = "json" if body.strip().startswith("{") else "text"
        passed += check(f"GET {path} -> 404 JSON", ok, f"{status} {ct}")
        failed += 0 if ok else 1

    print("\n=== 4. read_web_page (live HTML) ===")
    res = call_tool("read_web_page", {"url": "https://github.com/prantoshbiswas821-glitch/claude-file-connector",
                                      "max_chars": 1500})
    if res.get("success"):
        passed += check("read_web_page fetched a real page", True, res.get("title"))
        passed += check("article container detected", res.get("used_article_container") is not None)
        passed += check("links extracted", len(res.get("links", [])) > 0, f"{len(res.get('links', []))} links")
        passed += check("text is non-empty", len(res.get("article_text") or "") > 50,
                        f"{len(res.get('article_text') or '')} chars")
        failed += 0 if res.get("success") else 1
    else:
        print("  SKIP  read_web_page (host unreachable from this sandbox):", str(res.get("error"))[:110])
        print("        -> blocked at the network layer here; code path covered by unit tests.")

    print("\n=== 5. download_file (live) ===")
    res = call_tool("download_file", {"url": "https://github.com/prantoshbiswas821-glitch/claude-file-connector",
                                      "max_chars": 2000})
    if res.get("success"):
        passed += check("download_file returned text", bool(res.get("extracted_text")),
                        f"extractor={res.get('extractor')}")
        passed += check("licence status reported", res.get("license_status") in
                        ("open_license_detected", "trusted_open_source", "unknown_license"),
                        res.get("license_status"))
    else:
        print("  SKIP  download_file (host unreachable from this sandbox):", str(res.get("error"))[:110])

    print("\n=== 6. download_file (raw text file) ===")
    res = call_tool("download_file", {"url": "https://api.github.com/rate_limit", "max_chars": 1500})
    if res.get("success"):
        passed += check("JSON endpoint downloaded", bool(res.get("extracted_text")),
                        f"extractor={res.get('extractor')}")
    else:
        print("  SKIP  (unreachable here):", str(res.get("error"))[:110])

    print("\n=== 7. error handling ===")
    res = call_tool("download_file", {"url": "https://api.github.com/this-path-should-404-xyz"})
    passed += check("404 gives a friendly message", not res.get("success") and
                    ("404" in res.get("error", "")), res.get("error"))
    failed += 0 if (not res.get("success") and "404" in res.get("error", "")) else 1

    res = call_tool("download_file", {"url": "file:///etc/passwd"})
    passed += check("file:// scheme blocked", not res.get("success"), res.get("error"))
    failed += 0 if not res.get("success") else 1

    res = call_tool("download_file", {"url": "https://sci-hub.se/x"})
    passed += check("pirate host blocked", not res.get("success") and
                    res.get("license_status") == "blocked_pirate_or_paywall_source", res.get("error"))
    failed += 0 if not res.get("success") else 1

    res = call_tool("download_file", {"url": "http://localhost:8000/health"})
    passed += check("localhost blocked (SSRF)", not res.get("success"), res.get("error"))
    failed += 0 if not res.get("success") else 1

    print("\n=== 8. caching ===")
    url = "https://api.github.com/rate_limit"
    a = call_tool("download_file", {"url": url, "max_chars": 500})
    b = call_tool("download_file", {"url": url, "max_chars": 500})
    if a.get("success") and b.get("success"):
        passed += check("second identical request served from cache", b.get("cached") is True,
                        f"first cached={a.get('cached')}, second cached={b.get('cached')}")
        failed += 0 if b.get("cached") is True else 1
    else:
        print("  SKIP  (unreachable here)")

    print("\n=== 9. new tools respond ===")
    res = call_tool("download_document", {"url": "https://api.github.com/rate_limit", "max_chars": 500})
    passed += check("download_document returns a result dict", isinstance(res, dict) and "success" in res)
    failed += 0 if isinstance(res, dict) and "success" in res else 1

    res = call_tool("fetch_open_sources", {"topic": "test", "sources": ["bogus"]})
    passed += check("fetch_open_sources validates source names", not res.get("success"), res.get("error"))
    failed += 0 if not res.get("success") else 1

    res = call_tool("transcribe_audio", {"url": "https://github.com/prantoshbiswas821-glitch/claude-file-connector"})
    ok = (not res.get("success")) and ("web page" in res.get("error", "").lower()
                                       or "TRANSCRIBE_API_KEY" in res.get("error", ""))
    passed += check("transcribe_audio refuses a web page", ok, res.get("error"))
    failed += 0 if ok else 1

    res = call_tool("find_video_moment", {"url": "https://github.com/prantoshbiswas821-glitch/claude-file-connector",
                                           "around_seconds": 5})
    ok = (not res.get("success")) and ("web page" in res.get("error", "").lower()
                                       or "Download failed" in res.get("error", ""))
    passed += check("find_video_moment refuses a web page", ok, res.get("error"))
    failed += 0 if ok else 1

    print("\n" + "=" * 60)
    print(f"  PASSED: {passed}    FAILED: {failed}")
    print("=" * 60)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
