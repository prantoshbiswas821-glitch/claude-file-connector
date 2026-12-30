#!/usr/bin/env python3
"""
Check that the deployed connector is live and serving the expected tools.

Talks to the running Render service over plain HTTP, so it verifies the
deployed instance rather than the local code. Run it from GitHub Actions
(the development sandbox cannot reach Render directly) or locally against
a local server with CFC_BASE_URL.

Run with:  python tests/verify_deployed.py
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE_URL = os.getenv(
    "CFC_BASE_URL", "https://claude-file-connector-sycy.onrender.com"
).rstrip("/")

EXPECTED_TOOLS = {
    "download_file",
    "download_document",
    "read_web_page",
    "fetch_open_sources",
    "download_multiple_files",
    "inspect_url_license",
    "download_image",
    "inspect_media_url",
    "download_video_frames",
    "find_video_moment",
    "transcribe_audio",
}

MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}

failures = 0


def check(label, ok, detail=""):
    global failures
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + (f"  -> {detail}" if detail else ""))
    if not ok:
        failures += 1
    return ok


def get_json(path):
    """GET a path, returning (status, parsed_body). A 404 is not an error."""
    req = urllib.request.Request(BASE_URL + path, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read().decode("utf-8", errors="ignore")
            status = resp.status
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        status = exc.code
    try:
        return status, json.loads(body)
    except json.JSONDecodeError:
        return status, body


def post_mcp(payload):
    """POST to /mcp and read back the JSON (or SSE) response."""
    req = urllib.request.Request(
        BASE_URL + "/mcp", data=json.dumps(payload).encode(), headers=MCP_HEADERS
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = resp.read().decode("utf-8", errors="ignore")
    # The streamable-HTTP transport may answer with an SSE frame.
    if body.startswith("event:") or body.startswith("data:"):
        for line in body.splitlines():
            if line.startswith("data:"):
                body = line[5:].strip()
                break
    return resp.status, json.loads(body)


def main():
    print("=" * 66)
    print(f"  DEPLOYED SERVICE  {BASE_URL}")
    print("=" * 66)

    # 1. Health endpoint.
    print("\n=== 1. health ===")
    try:
        status, body = get_json("/health")
    except Exception as exc:
        print(f"  FAIL  service unreachable -> {exc}")
        return 1
    check("GET /health -> 200", status == 200, f"status={status}")
    tools = body.get("tools", []) if isinstance(body, dict) else []
    check("health lists all 11 tools", len(tools) == 11, f"{len(tools)} listed")
    missing = EXPECTED_TOOLS - set(tools)
    check("no tool missing", not missing, f"missing={sorted(missing)}" if missing else "")

    # 2. OAuth discovery must answer with JSON so Claude detects "no sign-in".
    print("\n=== 2. sign-in discovery ===")
    for path in ("/.well-known/oauth-protected-resource",
                 "/.well-known/oauth-authorization-server",
                 "/.well-known/openid-configuration",
                 "/register"):
        try:
            status, body = get_json(path)
            ok = status == 404 and isinstance(body, (dict, list))
            check(f"GET {path} -> 404 JSON", ok, f"status={status}")
        except Exception as exc:
            check(f"GET {path} -> 404 JSON", False, str(exc)[:60])

    # 3. The MCP endpoint itself.
    print("\n=== 3. MCP endpoint ===")
    try:
        status, body = post_mcp({
            "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {},
        })
        check("POST /mcp tools/list -> 200", status == 200, f"status={status}")
        listed = body.get("result", {}).get("tools", []) if isinstance(body, dict) else []
        names = {t.get("name") for t in listed}
        check("all 11 tools listed", names == EXPECTED_TOOLS,
              f"got {len(names)}")
        missing = EXPECTED_TOOLS - names
        check("no tool missing", not missing, f"missing={sorted(missing)}" if missing else "")

        # 4. The schemas must still be trimmed - this is the fixed cost that
        #    Claude pays on every message.
        print("\n=== 4. schema size (the fixed per-request cost) ===")
        schema_chars = 0
        titles = []
        for t in listed:
            schema_chars += len(t.get("description") or "") + len(json.dumps(t.get("inputSchema", {})))
            schema = t.get("inputSchema", {})
            if "title" in schema:
                titles.append(f"{t.get('name')} (root)")
            for prop, spec in (schema.get("properties") or {}).items():
                if isinstance(spec, dict) and "title" in spec:
                    titles.append(f"{t.get('name')}.{prop}")
        check("no Pydantic title boilerplate left", not titles,
              f"{len(titles)} found" if titles else "")
        check("schemas stay under 11,500 chars", schema_chars < 11500,
              f"{schema_chars:,} chars")

        # 5. find_video_moment must expose the merged query argument.
        fvm = next((t for t in listed if t.get("name") == "find_video_moment"), None)
        if fvm:
            props = set((fvm.get("inputSchema") or {}).get("properties") or {})
            check("find_video_moment takes a query argument", "query" in props,
                  f"args={sorted(props)}")
            check("find_video_moment has no around_seconds", "around_seconds" not in props)
            check("find_video_moment has no window_seconds", "window_seconds" not in props)
    except Exception as exc:
        check("MCP tools/list", False, str(exc)[:80])

    print("\n" + "=" * 66)
    print(f"  {'ALL CHECKS PASSED' if failures == 0 else f'{failures} CHECK(S) FAILED'}")
    print("=" * 66)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
