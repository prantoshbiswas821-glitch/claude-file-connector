#!/usr/bin/env python3
"""
Build synthetic test videos for the video tools.

Creates videos with known structure (distinct scenes, black gaps, silent
stretches) so the detection helpers can be checked against ground truth.

Run with:  .venv/bin/python tests/make_videos.py
"""

import os
import subprocess
import sys

FF = None


def ffmpeg() -> str:
    global FF
    if FF is None:
        from imageio_ffmpeg import get_ffmpeg_exe
        FF = get_ffmpeg_exe()
    return FF


def run(args):
    proc = subprocess.run([ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", *args],
                          capture_output=True)
    if proc.returncode != 0:
        print("ffmpeg failed:", proc.stderr.decode()[:500])
        raise SystemExit(1)


def build(out_dir: str):
    os.makedirs(out_dir, exist_ok=True)
    paths = {}

    # 1. Three clearly different scenes (red 0-4s, green 4-8s, blue 8-12s).
    #    The scene cut is at 8s.
    p = os.path.join(out_dir, "scenes.mp4")
    run(["-f", "lavfi", "-i", "color=c=red:s=640x360:d=4:r=25",
         "-f", "lavfi", "-i", "color=c=green:s=640x360:d=4:r=25",
         "-f", "lavfi", "-i", "color=c=blue:s=640x360:d=4:r=25",
         "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
         "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", p])
    paths["scenes"] = p

    # 2. Video with a black gap in the middle (5-7s) and audio that stops at 3s.
    #    The video runs the full 12s; the audio track is only 3s long, so the
    #    remainder is silent. -shortest is deliberately NOT used here.
    p = os.path.join(out_dir, "gaps.mp4")
    run(["-f", "lavfi", "-i", "color=c=white:s=640x360:d=12:r=25",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
         "-filter_complex",
         # Insert a black segment between 5s and 7s.
         "[0:v]trim=0:5,setpts=PTS-STARTPTS[a];"
         "color=c=black:s=640x360:d=2:r=25,trim=0:2,setpts=PTS-STARTPTS[b];"
         "[0:v]trim=7:12,setpts=PTS-STARTPTS[c];"
         "[a][b][c]concat=n=3:v=1:a=0[v]",
         "-map", "[v]", "-map", "1:a",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", p])
    paths["gaps"] = p

    # 3. Longer video with several scenes, for the scene-detection test.
    p = os.path.join(out_dir, "multi.mp4")
    run(["-f", "lavfi", "-i", "testsrc=size=640x360:rate=25:duration=3",
         "-f", "lavfi", "-i", "smptebars=size=640x360:rate=25:duration=3",
         "-f", "lavfi", "-i", "color=c=purple:s=640x360:d=3:r=25",
         "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
         "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", p])
    paths["multi"] = p

    # 4. Video with audio only, no scene changes - tests the fallback path.
    p = os.path.join(out_dir, "flat.mp4")
    run(["-f", "lavfi", "-i", "color=c=teal:s=640x360:d=8:r=25",
         "-f", "lavfi", "-i", "sine=frequency=300:duration=8",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", p])
    paths["flat"] = p

    # 5. Video with a genuine silent stretch in the middle (4-7s): the audio
    #    runs for the full 10s but is silent from 4s to 7s. This is the case
    #    silencedetect is meant to catch - a real pause, not a stream that
    #    simply ends.
    p = os.path.join(out_dir, "speech.mp4")
    run(["-f", "lavfi", "-i", "color=c=teal:s=640x360:d=10:r=25",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
         "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono:d=3",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
         "-filter_complex",
         "[1:a][2:a][3:a]concat=n=3:v=0:a=1[a]",
         "-map", "0:v", "-map", "[a]",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", p])
    paths["speech"] = p

    return paths


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/cfc_videos"
    result = build(out)
    for name, path in result.items():
        size = os.path.getsize(path)
        print(f"  {name:10} {path}  ({size:,} bytes)")
    print(f"\nBuilt {len(result)} test videos in {out}")
