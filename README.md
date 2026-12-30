# Claude File Connector

A **free remote MCP connector** for **claude.ai** (all Claude models, including Sonnet)
that lets Claude **download files from websites and read them inside the chat** —
web pages (cleaned to just the article), PDFs, text/Markdown/CSV/JSON files,
EPUB books, Word/Excel/PowerPoint documents, RTF/LaTeX papers, Jupyter notebooks,
**images Claude can see**,
**videos analysed frame-by-frame** (with subtitles when present), and
**audio/video transcribed to text**.

It also **researches a topic for you** across open-access sources (Wikipedia,
arXiv, Crossref) in a single call.

It is designed so the downloads are **copyright-safe**: full text is only returned for
openly-licensed or trusted open sources, pirated/paywalled sources are blocked, and
`robots.txt` is respected.

---

## What Claude gets

| Tool | What it does |
|---|---|
| `download_file(url, max_chars)` | Downloads one URL and returns its extracted text + licence verdict. |
| `read_web_page(url, max_chars, include_links)` | Reads a page as a **clean article** — strips nav bars, ads, cookie banners, share buttons; returns the writing, the title, outbound links and "read more" links. |
| `download_document(url, max_chars)` | Structure-aware download for **spreadsheets (xlsx/csv), EPUB, DOCX, PPTX** — keeps row/column boundaries so tables stay readable. |
| `fetch_open_sources(topic, sources, …)` | Searches **Wikipedia, arXiv and Crossref** in parallel (free public APIs, no key) and returns a combined brief with URLs. |
| `transcribe_audio(url, language, max_minutes)` | Transcribes the speech in an **audio or video file** to text. |
| `inspect_url_license(url)` | Checks licence/robots status and content type first — call before downloading unknown sources. |
| `download_multiple_files(urls, max_chars_per_file)` | Downloads up to 10 URLs in one call (small reading lists). |
| `download_image(url, max_dimension)` | Downloads an image (JPG/PNG/WebP/GIF/BMP/TIFF) and returns it as a picture Claude can **see**, plus licence metadata. |
| `inspect_media_url(url)` | HEAD-based check for image/video links: kind, size, licence verdict — before downloading. |
| `download_video_frames(url, frame_count, max_dimension)` | Downloads a direct video file (MP4/WebM/MOV/MKV/AVI, ≤50 MB) and returns evenly-spaced **frames as images** + full video metadata (resolution, fps, codec, audio) + embedded subtitles as text. |
| `find_video_moment(url, query, match, …)` | **Finds the moment** in a long video: detects scene cuts, black/fade gaps and silent stretches, then returns that section as timestamped frames plus a structural outline. `query` accepts plain words, a timestamp (`"95"`, `"1m35s"`) or a mode word (`"scene"`, `"silence"`). |

### Media notes
- **Images** are auto-oriented (EXIF), resized to ≤1024 px on the longest side by default (up to 2048 px on request), and returned in Claude's vision format. Animated GIFs return their first frame. SVG/HEIC may not decode — for SVG, `download_file` can read the markup.
- **Video:** MCP has no raw-video type, so Claude receives frames (each one labelled with its timestamp) and any subtitle track. Ask it e.g. *"What's happening in this video?"* or *"Find the frame where the title appears."* Direct file URLs only — YouTube/Vimeo **page** links aren't supported (use the direct .mp4/.webm link from open sources such as Wikimedia Commons or the Internet Archive).
- **Finding a moment:** `find_video_moment` is the tool for long videos. It maps the structure of the video first — **scene cuts** (via ffmpeg's scene-change detection), **black/fade gaps** and **silent stretches** — then returns the interesting section as a short filmstrip of timestamped frames, together with a timestamped outline of the whole video. Match modes: `scene`, `black`, `silence`, `speech` (the parts where someone is talking) or `any`. The `query` argument does double duty: pass plain words to describe what you're after, a timestamp (`"95"`, `"1m35s"`, `"1:02:30"`) to jump straight there, or a bare mode word (`"scene"`, `"black"`, `"silence"`, `"speech"`) to pick a match mode.
- **Video metadata:** both video tools report resolution, aspect ratio, fps, codec, pixel format, bitrate, and audio codec/channels/sample rate — so Claude can tell 4K from 480p and judge whether the source is good enough to edit.
- **Audio:** `transcribe_audio` accepts audio *and* video files (the audio track is extracted first with ffmpeg). It needs a speech-to-text key — see [Speech to text](#speech-to-text-optional) below.
- The same copyright policy applies: open-licence/trusted media is marked safe with attribution; unknown-licence media is shown for **analysis only** with a warning to verify rights before reuse.

### Media notes
- **Images** are auto-oriented (EXIF), resized to ≤1024 px on the longest side by default (up to 2048 px on request), and returned in Claude's vision format. Animated GIFs return their first frame. SVG/HEIC may not decode — for SVG, `download_file` can read the markup.
- **Video:** MCP has no raw-video type, so Claude receives frames (timestamps listed in the metadata) and any subtitle track. Ask it e.g. *"What's happening in this video?"* or *"Find the frame where the title appears."* Direct file URLs only — YouTube/Vimeo **page** links aren't supported (use the direct .mp4/.webm link from open sources such as Wikimedia Commons or the Internet Archive).
- The same copyright policy applies: open-licence/trusted media is marked safe with attribution; unknown-licence media is shown for **analysis only** with a warning to verify rights before reuse.

Example prompts in Claude after connecting:

> Use `read_web_page` on https://en.wikipedia.org/wiki/Photosynthesis and summarise it.
>
> Check `inspect_url_license` for https://arxiv.org/pdf/1706.03762 and then download it and explain the Transformer paper.
>
> Use `fetch_open_sources` to research "CRISPR gene editing" and give me a brief with sources.
>
> Download these three URLs with `download_multiple_files` and compare them: …
>
> Use `download_image` to look at https://commons.wikimedia.org/wiki/Special:FilePath/NGC_4414_(NASA-med).jpg?width=512 and describe the galaxy.
>
> Use `download_video_frames` on this direct MP4 link and tell me what happens over time: https://…/some-open-video.mp4
>
> Use `find_video_moment` on this lecture recording to find where they show the results slide: https://…/lecture.mp4
>
> Use `transcribe_audio` on this podcast MP3 and summarise the interview: https://…/episode.mp3

## Copyright safeguards (built in)

1. **Open licence required for full text** — Creative Commons (CC0 / CC-BY family),
   public domain, MIT / Apache / BSD / GPL, or trusted open hosts
   (`.gov` sites, Wikipedia/Wikimedia, arXiv, PLOS, Frontiers, MDPI, OpenStreetMap, EU/UN/WHO…).
2. **Unknown licence → short excerpt only** (~3,000 chars) with a warning to verify
   rights before copying or republishing. Claude is instructed to quote briefly, not reproduce large amounts.
3. **Pirate/paywall domains blocked** (Sci-Hub, Library Genesis, The Pirate Bay, Z-Library, etc.).
4. **`robots.txt` honoured** for pages/documents (direct media on trusted open hosts such as Wikimedia/.gov is exempt — their robots rules target crawlers, while the files are openly licensed for direct linking), redirects re-validated, private/localhost addresses blocked (SSRF protection).
5. **Size caps** — 15 MB per file, text truncated to 50,000 chars max — keeps the free tier safe.

## Deploy on Render (free) — about 5 minutes

### 1. Put the code on GitHub
Create a new GitHub repository, upload everything in this folder
(`server.py`, `requirements.txt`, `render.yaml`, `README.md`, `LICENSE`, `.gitignore`),
and commit to the `main` branch.

### 2. Create the Render service
1. Sign up / log in at <https://render.com> with GitHub.
2. **Dashboard → New → Web Service** → connect the repo.
   *(Or Dashboard → New → Blueprint if you want Render to read `render.yaml` automatically.)*
3. Settings:
   - **Name:** pick something unique, e.g. `claude-file-connector` — your URL becomes
     `https://claude-file-connector.onrender.com` (if taken, Render adds a suffix).
   - **Runtime:** Python 3
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `python server.py`
   - **Instance type:** Free
4. Click **Create Web Service** and wait for the first deploy to go **Live**.

### 3. Verify it works
Open `https://YOUR-SERVICE.onrender.com/health` in a browser.
You should see JSON like `{"status":"ok", …}`.

> On the free plan the service sleeps after inactivity — the first Claude
> request after a break can take ~30–60 seconds to wake it. That's normal.

### 4. Connect it to Claude (claude.ai)
1. In Claude: **Settings → Connectors → Add custom connector**.
2. **Name:** `File Downloader`
3. **Remote MCP server URL:** `https://YOUR-SERVICE.onrender.com/mcp`
   ← note the trailing `/mcp` — that is the connector endpoint.
4. Click **Add**. If asked about authentication, choose **No authentication**
   (this connector is designed to be used without an API key; anyone with the
   URL could use it, so keep the URL private and pick a non-obvious service name).

   > The server answers the standard OAuth discovery paths
   > (`/.well-known/oauth-protected-resource`, `/.well-known/oauth-authorization-server`,
   > `/.well-known/openid-configuration`, `/register`) with a JSON `404` that
   > says no authentication is required. That is what lets Claude's connector
   > dialog show **No sign-in** instead of *"Couldn't detect the sign-in
   > method. Change this if the server uses an API key."* Don't remove those
   > routes.
5. Start a chat, make sure the connector is enabled, and try:
   *"Use download_file to download https://en.wikipedia.org/wiki/Artificial_intelligence and summarise the history section."*

## Run it locally (optional, for Claude Desktop)

```bash
pip install -r requirements.txt
python server.py            # listens on http://localhost:8000/mcp
```

For **Claude Desktop** (stdio servers), wrap it with `mcp-remote` or run the
`download_file` logic via a local stdio shim — for **claude.ai** the hosted
Render URL above is all you need, no API keys anywhere.

## Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `PORT` | `8000` | Set automatically by Render; for local runs. |
| `MAX_DOWNLOAD_MB` | `15` | Hard cap per file download. |
| `DEFAULT_MAX_CHARS` | `12000` | Default text returned per file. |
| `WEB_PAGE_MAX_CHARS` | `10000` | Default article text returned by `read_web_page`. |
| `OPEN_SOURCE_MAX_CHARS` | `2000` | Default length of each search-result snippet. |
| `DEFAULT_RESULTS_PER_SOURCE` | `3` | Default results per source in `fetch_open_sources`. |
| `DEFAULT_IMAGE_DIMENSION` | `1024` | Default longest side of a returned image, in pixels. |
| `DEFAULT_FRAME_COUNT` | `3` | Default number of video frames returned. |
| `DEFAULT_FRAME_DIMENSION` | `768` | Default longest side of a returned frame, in pixels. |
| `MAX_VIDEO_MB` | `50` | Hard cap per video download (frames are extracted server-side; the video itself is never sent to Claude). |
| `FETCH_RETRIES` | `2` | Extra attempts after a transient failure (429 / 5xx / network blip). |
| `FETCH_RETRY_BACKOFF` | `0.6` | Seconds between retries, multiplied by the attempt number. |
| `CACHE_TTL_SECONDS` | `600` | How long a downloaded file stays in the in-process cache. |
| `CACHE_MAX_ENTRIES` | `64` | Maximum number of cached files (oldest evicted first). |
| `TRANSCRIBE_API_KEY` | *(unset)* | Speech-to-text key. Without it, `transcribe_audio` explains how to enable it. |
| `TRANSCRIBE_API_URL` | `https://api.openai.com/v1/audio/transcriptions` | Any OpenAI-compatible speech-to-text endpoint. |
| `TRANSCRIBE_MODEL` | `whisper-1` | Model name sent to that endpoint. |

## Lean by default, more on request

Claude re-reads this connector's tool list on **every** message, so the tool
schemas are a fixed cost per message, and whatever the tools return is added
on top. Both are kept small so a conversation stays cheap:

- **Fixed cost** — the tool schemas are trimmed (Pydantic's redundant
  `title` fields are stripped) and the shared format/limit/copyright rules
  live once in the server instructions rather than being repeated in every
  tool description. `tests/measure_tokens.py` prints the current figure.
- **Variable cost** — the tools return a short excerpt, a few small frames or
  a modest image by default.

Nothing is capped below what the tools can do. Claude can always ask for more
by passing a larger `max_chars`, `max_results_per_source`, `frame_count` or
`max_dimension`, and the limits allow far more than the defaults.

Run the measurement harness to see the current numbers:

```bash
python tests/measure_tokens.py
```

## Speech to text (optional)

`transcribe_audio` needs a speech-to-text service. Whisper cannot run locally here —
Render's free tier has 512 MB of RAM and even the smallest Whisper model needs
about 273 MB plus its runtime — so the connector calls an API instead.

To enable it:

1. Get a speech-to-text key (any OpenAI-compatible provider works).
2. In Render: **Dashboard → your service → Environment → Add**:
   - Key `TRANSCRIBE_API_KEY` — value is your key (marked *Secret*).
3. Redeploy. `/health` will then show `"transcription_configured": true`.

Without a key the tool stays available and explains what is missing, so nothing breaks.

## Limits & troubleshooting

- **"Too large"** — files over 15 MB are refused. Prefer the PDF/text version of a source.
- **Binary files** (`.zip`, archives) are reported but not parsed — ask Claude to fetch the source page instead. (Images, video and audio are handled by the dedicated media tools.)
- **Video page links (YouTube etc.)** — paste the direct `.mp4`/`.webm` file URL instead; page scraping is against those sites' terms.
- **Image returns text but no picture?** — make sure you're using a vision-capable Claude model/chat (all current Sonnet models are); the image is delivered as MCP image content.
- **"Couldn't detect the sign-in method"** — Claude probes `/.well-known/oauth-*` to work out how to sign in. This server has no auth and answers those paths with a JSON `404`; make sure the deployed build is current (`git log` on Render, or check the Live logs for the latest commit). If the dialog still can't detect it, pick **No sign-in** manually and continue.
- **Connector shows as disconnected in Claude** — open your Render URL `/health`; if it responds, re-add the connector with the exact `https://….onrender.com/mcp` URL (no trailing spaces, HTTPS required).
- **First message is slow** — free-tier wake-up; subsequent calls are fast.
- **Licence shows `unknown_license`** — the excerpt is for review only. If the content is genuinely open (e.g. a university PDF with a CC notice), the detector looks for CC/public-domain/MIT/Apache/BSD/GPL wording in the page or document.
- **`transcribe_audio` says it is not configured** — set `TRANSCRIBE_API_KEY` (see above).

## Running the tests

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python tests/test_server.py      # 60 unit tests, no network needed
.venv/bin/python tests/test_video.py       # 20 video tests (builds its own test videos)
.venv/bin/python tests/live_check.py       # 25 checks against a running server
.venv/bin/python tests/mock_sources.py     # research + speech-to-text against local mocks
```

`tests/live_check.py` expects the server to be running on port 8000
(`python server.py`). The mock test starts its own local servers.
`tests/test_video.py` synthesises videos with known structure (scene cuts, a
black gap, a silent stretch) and checks the detection helpers find them —
`tests/make_videos.py` builds them and can be run on its own.

## Files

- `server.py` — the MCP server (FastMCP, Streamable HTTP).
- `requirements.txt` — Python dependencies (all free/open-source).
- `render.yaml` — one-click Render Blueprint config.
- `LICENSE` — MIT, for this connector's own code.
- `tests/test_server.py` — unit tests (extractors, validation, licence, caching, metadata).
- `tests/test_video.py` — video analysis tests.
- `tests/make_videos.py` — builds the synthetic test videos.
- `tests/live_check.py` — end-to-end MCP protocol checks.
- `tests/mock_sources.py` — mock-server tests for the research and speech-to-text tools.

*Licence note: this project only helps retrieve content that its publisher has
made available under open terms. You are still responsible for following each
source's licence (attribution, share-alike, etc.) when you reuse the material.*
