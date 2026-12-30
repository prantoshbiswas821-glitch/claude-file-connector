#!/usr/bin/env python3
"""
Measure the token cost of what this MCP server sends to Claude.

Two kinds of cost:
  * FIXED  - the tool schemas and the server instructions, which Claude
             re-receives with every single request to the connector.
  * VARIABLE - the actual content returned by a tool call.

Run with:  .venv/bin/python tests/measure_tokens.py
"""

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import server as S  # noqa: E402

CHARS_PER_TOKEN = 4  # standard rough estimate for English text


def tokens(text) -> float:
    """Rough token count for English text (~4 characters per token)."""
    if isinstance(text, str):
        text = len(text)
    return text / CHARS_PER_TOKEN


def image_tokens(width: int, height: int) -> int:
    """Claude's image token count is roughly (w * h) / 750."""
    return (width * height) // 750


async def measure():
    tools = await S.mcp.list_tools()
    rows = []
    for t in tools:
        schema = json.dumps({
            "name": t.name,
            "description": t.description or "",
            "inputSchema": t.inputSchema,
        })
        rows.append((len(schema), t.name))

    schema_chars = sum(r[0] for r in rows)
    instr_chars = len(S.mcp.instructions or "")

    print("=" * 66)
    print("  FIXED COST - sent with every request to this connector")
    print("=" * 66)
    print()
    print("  Per-tool schema (description + input schema):")
    for size, name in sorted(rows, reverse=True):
        print(f"    {size:6,} chars  {name}")
    print()
    print(f"    {'-' * 46}")
    print(f"    {schema_chars:6,} chars  TOTAL tool schemas")
    print(f"    {instr_chars:6,} chars  server instructions")
    print(f"    {schema_chars + instr_chars:6,} chars  TOTAL  "
          f"(~{tokens(schema_chars + instr_chars):,.0f} tokens per request)")
    print()

    print("=" * 66)
    print("  VARIABLE COST - what a typical call returns")
    print("=" * 66)
    print()
    print("  Text (defaults are lean; the max is still available on request):")
    for label, chars in [
        ("download_file default", S.DEFAULT_MAX_CHARS),
        ("download_file max", 50000),
        ("read_web_page default", S.WEB_PAGE_MAX_CHARS),
        ("download_multiple_files (10 files)", 3000 * 10),
        ("unknown-licence excerpt", S.UNKNOWN_LICENSE_MAX_CHARS),
        ("search snippet per result", S.OPEN_SOURCE_MAX_CHARS),
    ]:
        print(f"    {chars:7,} chars  ~{chars / CHARS_PER_TOKEN:7,.0f} tokens   {label}")
    print()
    print("  Images (default vs. the largest size still allowed):")
    for label, dim in [("download_image default", S.DEFAULT_IMAGE_DIMENSION),
                       ("download_image max", 2048),
                       ("video frame default", S.DEFAULT_FRAME_DIMENSION),
                       ("video frame max", 2048)]:
        w, h = dim, int(dim * 9 / 16)
        print(f"    {w}x{h:<6}      ~{image_tokens(w, h):7,} tokens   {label}")
    print()
    frames = S.DEFAULT_FRAME_COUNT
    print(f"  find_video_moment (one call, {frames} frames + outline):")
    outline = 40 * 45
    other = 510 + 360 + 900 + 900 + 800 + 400 + 600
    frame_w = S.DEFAULT_FRAME_DIMENSION
    frame_h = int(frame_w * 9 / 16)
    print(f"    text fields ~{outline + other:,} chars  ~{tokens(outline + other):,.0f} tokens")
    print(f"    {frames} frames               ~{frames * image_tokens(frame_w, frame_h):,} tokens")
    print(f"    TOTAL                   ~{tokens(outline + other) + frames * image_tokens(frame_w, frame_h):,.0f} tokens")
    print()

    return {
        "schema_chars": schema_chars,
        "instructions_chars": instr_chars,
        "fixed_total": schema_chars + instr_chars,
        "fixed_tokens": tokens(schema_chars + instr_chars),
    }


if __name__ == "__main__":
    result = asyncio.run(measure())
    print("=" * 66)
    print(f"  FIXED OVERHEAD: {result['fixed_tokens']:,.0f} tokens per request")
    print("=" * 66)
