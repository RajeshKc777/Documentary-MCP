# docmaker-mcp

A reusable, professional MCP server that builds narrated documentary videos end to end:

**script -> Edge TTS narration -> watermark-free footage search/plan (relevance-ranked) -> assets -> contact sheet -> download -> frame-accurate segment render (cards + crossfades) -> original score + ducked loudness-normalized master -> concat/mux -> ffprobe verification**

Works from any MCP client (OpenCode, Claude Desktop, ChatGPT custom connector, or custom clients) over **stdio**, **Streamable HTTP**, or **SSE**. Long-running work returns async `job_id`s with percent/stage/ETA progress polling, cancellation, duplicate/conflict protection, and stale-job recovery. Planning is bounded-concurrent and direct-first: a 135-sentence / 9-minute project (136 planning tasks including intro) planned in **126.5 s cold** and **11.9 s warm** in a fresh process in the 2026-12-28 benchmark, without lowering the `0.30` relevance threshold.

**Parallel execution:** different projects build concurrently (async job pool, default `2` workers); mutating jobs on the same project are intentionally serialized so files never race. Inside each build, planning (default `4` shot workers), provider search (`8`), footage download (`4`) and segment render (`2`) all use bounded thread pools, with cancellation context carried into every worker.

The pipeline is a generalized version of the build used for `C:\Users\LOQ\Projects\singularity-doc` (9000 frames, 24 fps, 375.000 s, 1080p, verified).

---

## Watermark-free footage providers

The AI can pick whichever provider fits a shot. Every adapter returns **direct original / CDN file URLs**, never preview/thumbnail/watermarked streams, and each result carries `watermark_free: true` plus license metadata.

| Provider | Kinds | Auth | Notes |
|---|---|---|---|
| **Pexels** | video | `PEXELS_API_KEY` optional; otherwise REA web client | Official API preferred; keyless fallback uses the `reverse-api-engineer` client in `~/Projects/pexels-rea` |
| **Pixabay** | video | `PIXABAY_API_KEY` | Official API, `large` mp4 |
| **Coverr** | video | `COVERR_API_KEY` | Official API; **premium clips excluded**; free 1080p/720p CDN mp4 |
| **NASA** | video, image | keyless | Public domain; resolves `~orig.mp4` via asset manifest |
| **Wikimedia Commons** | video, image | keyless | Free licenses; metadata license + author extracted |
| **Internet Archive** | video | keyless | Public domain / CC films; picks a reasonable MP4 rendition |
| **Openverse** | image | keyless | CC stills (fallback for sentences with no video) |

- Keys are read from the server environment, `<repo>/.env`, `~/.docmaker-mcp/.env`, or reused from `~/Projects/quote-reels/.env` (only the three provider key names). Values are never logged or returned by tools/resources.
- `list_providers` shows availability and auth mode without leaking secrets.
- Attribution-required items (some Wikimedia/Openverse/Archive) are listed with **title, author, license + source URL** in `out/credits.txt`. These fields survive pinning (`pin_sentence_source`) and appear in `get_plan`.
- `auto_plan` scores candidates by metadata relevance to the sentence/query (title, description, tags, page URL slug). Weak matches below `MIN_RELEVANCE = 0.30` are rejected and become placeholders instead of unrelated generic filler.
- Transient HTTP 429/5xx and provider-busy errors retry with jittered exponential backoff, honoring `Retry-After` for 429s. Pexels accepts orientation `"any"`/`"all"` (REA client maps it to `"all"`; official API omits the orientation filter).
- **Direct-first planning:** shots are planned concurrently (default 4 workers). The fast video wave queries Pixabay, Coverr, NASA, and official Pexels API (when `PEXELS_API_KEY` is set) together; once a relevant clip is found it waits only a short `0.8 s` grace window for peers. Only when no relevant fast clip exists does it run the fallback video wave (Wikimedia, Archive, Pexels REA) and then stills fallback (Wikimedia, NASA, Openverse), with the generated alt query last. Slow or failing providers do not block shots that already have a relevant clip.
- **Bounded provider calls:** per-provider and global semaphores cap concurrency; every provider call has a wall-clock budget (default 7 s, including semaphore queue wait and retries). Timeouts, quota/403/429, rate-limit, and busy errors open a circuit breaker immediately (300 s cooldown by default) so the rest of the plan skips a dead provider instead of retrying it.
- **Shared caches:** normalized search results live in `~/.docmaker-mcp/cache/search/` keyed by provider + canonical token-set query + kind + orientation + per-page count (24 h TTL, atomic writes, in-flight identical searches single-flighted). Downloaded footage is content-cached in `~/.docmaker-mcp/cache/footage/` and copied/hardlinked atomically into project folders, avoiding re-downloads and URL resolution on cache hits.
- **Profiling:** `plan.json` stores search `stats` and per-stage/per-provider timings under `profile`; `build_final` writes `build/profile.json` and returns the profile in the job result. `get_build_status` surfaces plan performance and active jobs.

### Adding more stock sites with reverse-api-engineer (REA)

Reference: https://github.com/kalil0321/reverse-api-engineer

- The Pexels fallback client was generated with REA (`api_client.search_videos`).
- `rea_generate_provider(site_url, prompt, name)` runs `reverse-api-engineer agent -p <prompt> -u <site_url> --headless --json -o <out_dir>` as an async job, discovers the generated `api_client.py`, and registers it under `~/.docmaker-mcp/rea_clients.json`.
- MCP resources `docmaker://docs/rea` and `docmaker://docs/pexels-rea` carry the references (README is sanitized/redacted).

---

## Install

Python 3.10+ (tested on 3.11) and FFmpeg (`ffmpeg`/`ffprobe` on PATH, or set `FFMPEG_PATH` / `FFPROBE_PATH`).

```powershell
cd C:\Users\LOQ\Projects\docmaker-mcp
pip install -r requirements.txt
```

Dependencies: `mcp`, `edge-tts`, `soundfile`, `numpy`, `Pillow`, `requests`, `uvicorn`, `starlette`, `httpx`.

Optional editable install (adds a `docmaker-mcp` command):

```powershell
pip install -e .
```

---

## Run the server

```powershell
# stdio (default; what OpenCode / Claude Desktop spawn)
python -m docmaker_mcp

# Streamable HTTP (recommended for remote / ChatGPT custom connector)
python -m docmaker_mcp --transport streamable-http --host 127.0.0.1 --port 8765
#   endpoint: http://127.0.0.1:8765/mcp   health: http://127.0.0.1:8765/health

# Legacy SSE
python -m docmaker_mcp --transport sse --host 127.0.0.1 --port 8765
#   endpoint: http://127.0.0.1:8765/sse
```

Environment variables:

| Variable | Purpose |
|---|---|
| `DOCMAKER_HOME` | State dir (default `~/.docmaker-mcp`) |
| `DOCMAKER_PROJECTS_DIR` | Workspaces (default `~/Projects/docmaker-projects`) |
| `DOCMAKER_MCP_TRANSPORT` | `stdio` \| `streamable-http` \| `sse` |
| `DOCMAKER_MCP_HOST` / `DOCMAKER_MCP_PORT` | HTTP bind (default `127.0.0.1:8765`) |
| `DOCMAKER_MCP_AUTH_TOKEN` | **Required for HTTP transports** (startup fails closed if missing). Bearer token for `/mcp`/`/sse` (`Authorization: Bearer ...`) |
| `DOCMAKER_MCP_PLUGIN_KEY` | Optional additional capability query key (`?key=...`) for clients that cannot send headers, e.g. ChatGPT/Gemini custom MCP with Authentication = No authentication. Keep the resulting URL private |
| `DOCMAKER_MCP_ALLOWED_HOSTS` | Comma list for DNS-rebinding host allow-list (for tunnels) |
| `DOCMAKER_MCP_DISABLE_HOST_CHECK` | `1` disables host allow-list check (default when binding `0.0.0.0`) |
| `PEXELS_API_KEY`, `PIXABAY_API_KEY`, `COVERR_API_KEY` | Provider keys (optional/needed as above) |
| `FFMPEG_PATH`, `FFPROBE_PATH` | Tool overrides |
| `PEXELS_REA_SCRIPT_DIR` | Directory of the REA-generated Pexels client |
| `DOCMAKER_SEARCH_CACHE_TTL` | Shared search cache TTL in seconds (default `86400`; `0` disables expiry) |
| `DOCMAKER_PROVIDER_TIMEOUT` | Per-provider wall-clock budget seconds (default `7`; override one with `DOCMAKER_PROVIDER_TIMEOUT_<NAME>`, e.g. `..._ARCHIVE`) |
| `DOCMAKER_PLAN_WORKERS` | Concurrent shot planning workers (default `4`, range 1-16) |
| `DOCMAKER_SEARCH_WORKERS` | Global concurrent provider searches (default `8`, range 1-32) |
| `DOCMAKER_JOB_WORKERS` | Concurrent async jobs across projects (default `2`, range 1-16); one active mutating job per project |
| `DOCMAKER_DOWNLOAD_WORKERS` | Concurrent footage downloads per build (default `4`, range 1-16) |
| `DOCMAKER_RENDER_WORKERS` | Concurrent segment render workers per build (default `2`, range 1-8) |
| `DOCMAKER_JOB_STALE_SECONDS` | Reap running jobs with no progress after this many seconds (default `600`) |
| `DOCMAKER_JOB_QUEUE_TIMEOUT` | Expire queued jobs after this many seconds (default `300`) |
| `DOCMAKER_CIRCUIT_FAILURES` | Consecutive provider failures before circuit opens (default `2`; timeout/busy/quota opens immediately) |
| `DOCMAKER_CIRCUIT_COOLDOWN` | Circuit-breaker cooldown seconds (default `300`) |

---

## Client configuration

### OpenCode V2 (`opencode.json` global, or project `.opencode/opencode.json`)

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "docmaker": {
        "type": "local",
        "command": ["python", "C:\\Users\\LOQ\\Projects\\docmaker-mcp\\run_server.py"],
        "protocol": "legacy" // FastMCP 1.25 speaks classic MCP; skips the 2026-07-28 probe
      }
    }
  }
}
```

Or from a terminal: `opencode mcp add docmaker --global -- python C:\Users\LOQ\Projects\docmaker-mcp\run_server.py`, then add `"protocol": "legacy"` under `mcp.servers.docmaker`. Check with `opencode mcp list` (expect `✓ docmaker connected`). Tools are exposed via Code Mode as `tools.docmaker.<tool>`. Use an absolute Python path if `python` is not on OpenCode's PATH.

### Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "docmaker": {
      "command": "python",
      "args": ["C:\\Users\\LOQ\\Projects\\docmaker-mcp\\run_server.py"]
    }
  }
}
```

### ChatGPT custom connector (Streamable HTTP)

ChatGPT's **Add custom MCP server** form accepts OAuth or **No authentication** only; it has no field for a static `Authorization` header. Use a capability URL containing `DOCMAKER_MCP_PLUGIN_KEY` and choose **No authentication**:

- URL: `https://<your-tunnel-host>/mcp?key=<DOCMAKER_MCP_PLUGIN_KEY>`
- Transport: Streamable HTTP
- Authentication: **No authentication** (the unguessable query key is the credential — treat the URL like a password)
- Set `DOCMAKER_MCP_ALLOWED_HOSTS=<your-tunnel-host>` (or run with `--disable-host-check`) so the server accepts the tunnel's Host header.
- The query key is accepted alongside the normal bearer token; `/mcp` without either still returns 401. Access logging is disabled so query keys are not written to logs.
- Alternatively, upload the plugin archive built with `.codex-plugin/plugin.json` + `.mcp.json`; web custom MCP connector settings still do not accept a static bearer header.

### Gemini custom connector (Streamable HTTP)

Gemini's **Customize > Connectors > + Custom** modal takes the same capability URL and no OAuth client credentials:

- URL: `https://<your-tunnel-host>/mcp?key=<DOCMAKER_MCP_PLUGIN_KEY>`
- Leave **Client ID** and **Client secret** empty; click **Next**.
- Server runs Streamable HTTP in JSON response mode, normalizes missing / `*/*` / JSON-only `Accept` headers, returns `405` to `GET /mcp` immediately, and allows CORS origins `gemini.google.com`, `chatgpt.com`, and `chat.openai.com`. No OAuth discovery metadata is required.

```powershell
$env:DOCMAKER_MCP_AUTH_TOKEN = "choose-a-long-random-token"
$env:DOCMAKER_MCP_PLUGIN_KEY = "choose-a-different-long-random-key"
python -m docmaker_mcp --transport streamable-http --port 8765 --allowed-hosts "docmaker.example.com"
```

### Stable named Cloudflare tunnel (recommended for remote connectors)

Quick tunnels (`cloudflared tunnel --url ...` / `*.trycloudflare.com`) are temporary and change hostname on restart. Use a **named tunnel** with a Cloudflare-managed hostname so ChatGPT/Gemini connectors stay stable. Login happens in the user's own browser; this repo never asks for or stores Cloudflare credentials.

```powershell
# One-time setup (user runs interactively):
cloudflared tunnel login
cloudflared tunnel create docmaker-mcp
cloudflared tunnel route dns docmaker-mcp docmaker.example.com

# %USERPROFILE%\.cloudflared\config.yml:
#   tunnel: <TUNNEL_UUID_FROM_CREATE>
#   credentials-file: C:\Users\LOQ\.cloudflared\<TUNNEL_UUID>.json
#   ingress:
#     - hostname: docmaker.example.com
#       service: http://127.0.0.1:8765
#     - service: http_status:404

# Run (keep server and tunnel running):
python -m docmaker_mcp --transport streamable-http --port 8765 --allowed-hosts docmaker.example.com
cloudflared tunnel --config "$env:USERPROFILE\.cloudflared\config.yml" run docmaker-mcp
```

Connector URL: `https://docmaker.example.com/mcp?key=<DOCMAKER_MCP_PLUGIN_KEY>` (or bearer auth for clients that can send headers). If the hostname changes, update `--allowed-hosts` and both ChatGPT/Gemini connectors; a named tunnel avoids that churn. The server refuses to start HTTP/SSE mode without `DOCMAKER_MCP_AUTH_TOKEN`; `/health` and `OPTIONS` remain unauthenticated for probes/preflight, all other routes require auth.

### Stable Tailscale Funnel (no domain required, always-on local host)

If you do not own a Cloudflare domain, Tailscale Funnel gives a stable `https://<device>.<tailnet>.ts.net` URL for free (personal plan). One-time setup: install Tailscale, sign in through your own browser, and run `tailscale funnel --bg 8765` once (approve Funnel/HTTPS when prompted). Tailscale and its Funnel config persist across reboots; the machine still needs to be powered on and awake.

- `scripts/watchdog.ps1` keeps the Streamable HTTP server on `127.0.0.1:8765` and the Funnel mapping healthy, refreshing the connector URL file when the Tailscale DNS name changes.
- `scripts/start-watchdog.ps1` registers a per-user logon entry (dev/manual use). For always-on startup even at the Windows login screen, register `scripts/watchdog.ps1` as a `SYSTEM` Task Scheduler task at startup with `-HomeDir` / `-ProjectsDir` pointing at the user's folders and `ExecutionTimeLimit = PT0S`.
- The watchdog sets `USERPROFILE`, `DOCMAKER_HOME` and `DOCMAKER_PROJECTS_DIR` for its child process, so it works whether launched as the user or as `SYSTEM`.
- Verify: `/health` local and via public URL return `200`, and the MCP endpoint requires either the bearer token or `?key=<DOCMAKER_MCP_PLUGIN_KEY>`. Do not commit `.env` or the capability URL.

---

## Workflow (tools)

1. `list_voices` – curated Edge TTS narrator voices (any Edge voice name works).
2. `create_project(title, script, subtitle, orientation, ...)` – workspaces live at `~/Projects/docmaker-projects/<slug>/`. Markdown `#`/`##` headings become chapters; sentences are split automatically and get an auto footage query. Also accepts scene objects.
3. `synthesize_narration(project)` – async job (`job_id`), cached per sentence in `cache/voice/`.
4. `compute_timeline(project)` / `get_timeline(project)` – exact frame budget (`intro`, `title`, speech, gaps, `tail`).
5. `search_footage(query, kind, orientation, providers?)` – parallel watermark-free search across all providers; AI can choose.
6. `pin_sentence_source(project, sentence_id, ...)` / `clear_sentence_source(...)` – lock or unpin a clip for a sentence (or `"intro"`). Title, author, license and page URL are stored and carried into plan/credits.
7. `auto_plan(project)` – async job; plans shots concurrently against fast direct providers first, then keyless/REA fallback and stills only when needed, ranks unused watermark-free clips per sentence by metadata relevance (videos first, high-res stills fallback, placeholder if nothing clears `0.30`), respects pins, and records stats/profile in `plan.json`.
8. `make_assets(project)` – distinct animated title/chapter/tail cards (different palettes, layouts and motion profiles).
9. `make_contact_sheet(project)` – paginated thumbnail contact sheets (`build/contact_sheet/contact_sheet_XX.png`, 4×5 tiles) from planned previews for review before rendering. Review-only; thumbnails are never used as footage. Runs automatically in `build_final` after assets.
10. `build_final(project, plan_mode="auto"|"existing")` – async full build: narration, timeline, plan, assets, contact_sheet, footage, render, audio, concat, credits, verify.
11. `run_step(project, step)` – redo one step (`narration|timeline|plan|assets|contact_sheet|footage|render|audio|concat|credits|verify`).
12. `get_job(job_id)` / `wait_job(job_id, timeout)` / `list_jobs()` – job polling with status, percent, stage, ETA, queue position, progress tail, elapsed time and output.
13. `cancel_job(job_id="")` or `cancel_job(project="")` – cancel a queued/running job cooperatively; statuses are `queued`, `running`, `cancelling`, `done`, `error`, `cancelled`, `timed_out`, `interrupted`.
14. `get_build_status(project)`, `get_plan(project)`, `verify_video(project|path)`, `get_credits(project)`.
15. `list_providers()`, `rea_status()`, `rea_list_runs()`, `rea_show_run(run_id)`, `rea_generate_provider(site_url, prompt, name)`.

Submitting an identical job while one is active returns the existing job with `duplicate: true`; a conflicting active job for the same project returns `active_job` instead of starting a second build. Server restart marks orphaned active jobs `interrupted`; a janitor reaps stale queued/running jobs to `timed_out`.

### Resources

- `docmaker://guide` – full usage/layout/timing guide
- `docmaker://docs/providers` – provider table + watermark policy
- `docmaker://docs/rea` – reverse-api-engineer reference
- `docmaker://docs/pexels-rea` – sanitized README + functions of the REA Pexels client
- `docmaker://docs/singularity-example` – reference build specs and file paths
- `docmaker://projects` – existing projects JSON

### Prompt

- `documentary_workflow(topic, duration_seconds, orientation, style)` – step-by-step production plan for the assistant.

---

## Project layout

```
<projects-dir>/<slug>/
  project.json          settings (title, size, fps, voice, timing, music, lufs)
  storyboard.json       scenes -> sentences (id, text, query)
  sources.json          pinned overrides per sentence id / "intro"
  cache/voice/          sentence WAVs + manifest.json
  cache/thumbs/         contact-sheet preview thumbnails (review only)
  plan.json             per-shot sources (provider, clip id, url, title, author, license, local path), stats, profile
  footage/              downloaded videos
  archival/             downloaded stills
  assets/               title/chapter/tail/placeholder PNGs
  build/
    timeline.json, shots.json, profile.json, segments/<index>_<type>_<id>_<signature>.mp4
    contact_sheet/contact_sheet_XX.png
    voice.wav, score.wav, master.wav, video_only.mp4, concat.txt
  out/<slug>.mp4, out/credits.txt

~/.docmaker-mcp/
  jobs/                 persisted job records/progress
  cache/search/         shared normalized provider-search cache (24h TTL)
  cache/footage/        shared downloaded-footage cache
  rea_clients.json, rea_runs/
```

Audio: narration is placed on the frame timeline, an original multi-section synthesized score (chord pads, low drone, 84 bpm cinematic pulse, arpeggio, chapter risers/booms, piano motif and outro) is ducked under the voice with `sidechaincompress` (voice is `asplit=2` because it feeds both the sidechain and the mix), then mastered with a **measured linear gain** to `lufs` (default -14) plus a true-peak limiter (`alimiter`). This replaces single-pass dynamic `loudnorm`, which pumped quiet intro/tail music up to near voice level. Final AAC is 48 kHz stereo. `build_audio` returns `master_lufs`, `master_tp` and `gain_db` so the mix can be checked objectively.

Video: each timeline segment is rendered to H.264 at exact frame count (`-frames:v`), then concat-demuxed; if the joined frame count drifts, the final mux re-encodes with `-frames:v <total> -r <fps>` (the fix that produced exactly 9000 frames for singularity-doc). Verification checks codec, resolution, fps, frames, duration and audio. Editing motion alternates slow push-in and pull-out per shot; `EDIT_VERSION` in the segment cache signature invalidates old renders when edit rules change.

- **Distinct cards:** title, chapter and tail cards have separate palettes/layouts and separate zoom/pan/fade motion (`title`, `chapter`, `tail` profiles).
- **Crossfades without timing drift:** sentence-gap segments (already budgeted in the timeline) are rendered as a blend from the previous shot's last frame into the next shot's first frame over the exact gap frame count; narration timing is untouched. Chapter breaks get a chapter card instead of a black gap.
- **Cache invalidation:** rendered segment filenames include a content signature (timeline type/kind/frames, source provider/id/URL/metadata, grade, and local/card file size+mtime). Changing a shot's source changes its segment path and adjacent gap signature, so stale cached segments are removed/re-rendered; unchanged shots stay cached.
- **Concat fix:** the concat list includes each video segment exactly once (no repeated-last-file convention for image lists and no duration directives), so a final tail segment is not appended twice. Previously a 120-frame tail appended twice produced exactly 120 extra frames.
- **Credits:** `out/credits.txt` includes title, author, license and source URL for every non-generated source, including pinned sources.

## Performance and resilience (2026-12-28)

Measured on a temporary copy of the 135-sentence, 9-minute AI documentary with a synthetic 540 s narration manifest (136 planning tasks including intro), live providers, `per_sentence_results=6`, `MIN_RELEVANCE=0.30` unchanged:

| Run | Wall time | Notes |
|---|---:|---|
| Cold shared cache | **126.5 s** | 420 successful provider calls; Pixabay avg 0.35 s; Pexels REA avg 4.25 s; NASA avg 0.79 s; Archive slow/timeouts handled by budgets; Coverr/Wikimedia/Openverse opened circuits instead of retry-storming |
| Warm shared cache (fresh process) | **11.9 s** | Most provider queries served from cache; 4 live calls for uncached errors; same relevance outcome |

- **No relevance relaxation:** all candidates still go through the existing relevance scorer (`MIN_RELEVANCE = 0.30`) and duplicate-clip avoidance. In the benchmark 65 shots picked Pixabay, 2 NASA, 1 Pexels REA, and 68 abstract shots with no qualifying stock result used the designed placeholder card; counts/profile are saved in `plan.json`.
- **Cancellation:** `runtime.py` carries a per-job cancel event via contextvars into planning, TTS loops, footage downloads and segment rendering. `cancel_job` marks queued jobs cancelled immediately; running jobs stop at the next cooperative checkpoint.
- **Progress/ETA:** planner, TTS, footage and render emit fraction/ETA/stage updates; `full_build` maps per-step progress onto weighted overall build progress with global ETA and records every stage in `build/profile.json`.
- **Duplicate/exclusive jobs:** each project can have at most one active mutating job; identical requests reuse the active job, conflicting requests return `active_job`. Different projects run concurrently. Startup marks orphaned active jobs `interrupted`, and stale queued/running jobs are reaped to `timed_out`.
- **Parallel downloads/renders (2026-12-29):** `render.download_footage` and `render.render_segments` run bounded thread pools (`DOCMAKER_DOWNLOAD_WORKERS=4`, `DOCMAKER_RENDER_WORKERS=2` by default); crossfade gaps still render only after their neighbor segments exist. In the AI documentary rebuild, 5 new clips downloaded in 9.7 s and all 136 segments re-rendered in 214.9 s with 3 workers.
- **Provider failures:** per-call search budget covers semaphore queue wait + HTTP retries; timeout, 401/403, 408/429, quota, rate-limit and busy errors open a circuit (immediate for timeout/busy/quota), and per-provider success/error timings are recorded in `plan.json` -> `profile.providers`.

## Tests

```powershell
python -m unittest discover -s tests -v
```

The smoke build can be run via `python tests/smoke_e2e.py` (creates a short project under `~/Projects/docmaker-projects/smoke-test-doc`, ~80 s, needs network + FFmpeg). **44 unit tests pass** (2026-12-29): cache invalidation on source change, exact concat framing with a 120-frame tail, pin metadata/credits preservation, Pexels `any` orientation, 429/busy retry/backoff ordering, canonical cache keys/shared reuse/in-flight single-flight, search budget capping, circuit opening/fallback skip, concurrent planner waves with relevance preserved, planned fallback when fast results are irrelevant, parallel jobs across different projects, same-project conflict rejection, parallel footage downloads, parallel segment rendering with crossfade second pass, job cancel/progress-ETA/stale/restart-interrupted transitions, stage profiler, entity photo lookup/composition, and full-build profile/progress mapping.

## Security

- No secrets are embedded. API keys/auth tokens/plugin keys are read from env/.env at runtime and never returned by tools or resources or printed in logs.
- **HTTP auth is mandatory and fail-closed:** Streamable HTTP/SSE startup aborts if `DOCMAKER_MCP_AUTH_TOKEN` is empty. Bearer auth is always enforced on `/mcp` and `/sse`; `DOCMAKER_MCP_PLUGIN_KEY` is additive (`?key=...`) for header-limited connectors. Access logging is disabled so query keys never hit logs. `/health` and `OPTIONS` are the only unauthenticated routes.
- Default bind is localhost. For remote connectors use a **stable named Cloudflare tunnel** plus `--allowed-hosts <hostname>` (not an ephemeral quick tunnel). Treat capability URLs and `.env` files as private; never print or commit them.
- `rea_generate_provider` runs the local REA CLI; treat generated clients and their `.env` files as private (under `~/.docmaker-mcp/rea_runs/`).
