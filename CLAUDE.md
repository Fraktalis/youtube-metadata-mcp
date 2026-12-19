# CLAUDE.md

Guidance for Claude Code when working in this repository.

## Project overview

`youtube-metadata-mcp` is an MCP server (MCPServer from the `mcp` SDK + Starlette) that exposes two tools
over Streamable HTTP on `/mcp` — `get_transcript` and `get_metadata` — backed by `yt-dlp`. It runs as a
Docker container with its own built-in OAuth authorization server (dynamic client registration, PKCE,
consent page with one Authorize button). Consumer: the Claude.ai connector at `https://<domain>/mcp`.

## Architecture

```
youtube_mcp/
  __init__.py    # __version__ — bump this together with pyproject.toml on release
  __main__.py    # entrypoint: uvicorn serving `server.app` on 0.0.0.0:${PORT:-5000}
  transcript.py  # PURE functions only, no I/O: VTT parsing, dedup, paragraph/segment
                 # formatting, pagination. This is the module with the interesting logic
                 # and the one with the most test coverage — keep it side-effect-free so
                 # it stays trivially testable without mocking subprocess or the network.
  ytdlp.py       # subprocess wrappers around yt-dlp: fetch_subtitles(video_id, lang) ->
                 # (vtt_text, actual_lang), fetch_metadata(video_id) -> dict. All I/O and
                 # subprocess handling lives here, isolated from transcript.py.
  oauth.py       # SimpleOAuthProvider (OAuthAuthorizationServerProvider): clients, codes, access and
                 # hashed refresh tokens, persisted to OAUTH_STATE_PATH; consent_response() for the
                 # /consent page. The only file that does auth I/O.
  server.py      # MCPServer @mcp.tool() definitions, the /consent and /health custom routes, and the
                 # Starlette `app` = mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True)
tests/
  fixtures/rolling_autosub_excerpt.fr.vtt   # REAL data (first 3 min of xjaqUJ_48k0) — do not modify
  ...
```

The old root-level `server.py`, `api_keys.json` and `GEMINI.md` are gone; there is no n8n compatibility
layer anymore. The legacy SSE transport (`/sse`, `/messages/`) is gone too: Claude only sends Streamable
HTTP now.

### OAuth flow

The SDK serves `/authorize`, `/token`, `/register`, `/.well-known/oauth-authorization-server`
and `/.well-known/oauth-protected-resource/mcp`; do not reimplement them. `oauth.py` supplies the provider
behind them and the consent page at `/consent?session=...`: the client is redirected there, the user clicks
Authorize, the approval produces a single-use code and a 302 back to the client's redirect URI. Lifetimes
(`oauth.py` constants): access token 3600 s (memory only), refresh token 90 days (persisted), code 300 s,
pending consent 600 s. The state file holds clients and refresh tokens keyed by SHA-256; it is written
atomically with mode 0600. Mirrors `azazel/anki-generator/app/oauth.py` in homelab-infra.

### Transcript pipeline

1. `ytdlp.fetch_subtitles`: extract the video ID from the URL (supports `watch?v=`, `youtu.be/`,
   `embed/`, `shorts/`, `live/`, and raw 11-char IDs), run `yt-dlp` (one `--dump-json` extraction to list available languages, then one download of the best available language of the fallback order: real tracks, i.e. manual subs or `<lang>-orig`, before machine translations, which YouTube rate-limits; one retry on HTTP 429) in a per-call
   `tempfile.TemporaryDirectory()` with `--write-sub --write-auto-sub --skip-download
   --extractor-args youtube:player_client=default`, 30s timeout, off the event loop via
   `anyio.to_thread.run_sync`. Success = a `.vtt` file exists in that tempdir; the returncode is
   ignored (yt-dlp can exit non-zero on partial success). Manual subs win over auto-subs when both
   flags produce a match. Language fallback order: `en` → `en, fr, es, de, pt, ja, ko`; `fr` → `fr,
   fr-orig, en, es, de`; anything else → `lang, en, fr, es`.
2. `transcript.dedup_cues`: YouTube's rolling auto-subs repeat the previous cue's line(s) and add one new
   line per cue. Dedup walks cues in order, keeping the last-emitted line per track; a cue whose lines
   are all already emitted only extends the previous segment's `end_s` and produces no new segment.
   Manual/non-rolling subtitles (no repeated lines) must pass through as one segment per cue/line,
   unchanged.
3. `transcript.build_paragraph_units` / `build_segment_units`: bucket segments into 60s windows (`[mm:ss]`, or
   `[h:mm:ss]` once `video_duration >= 3600`) or return them as `{start, end, text}` records.
4. `transcript.select_segments` + `paginate_units` (driven by `build_transcript_payload`): filter by `start`/`end`, accumulate rendered units until `max_chars` would be
   exceeded (always return at least one unit even if it alone exceeds the budget), and compute
   `coverage` (`range_start`, `range_end`, `video_duration`, `complete`, `next_start`).

### Invariants the tests protect — do not regress these

- **Dedup correctness**: on the real fixture, each spoken sentence appears exactly once in the
  deduplicated output, and total deduplicated chars are ≤ ~1/3 of the raw cue text chars.
- **Dedup idempotence / robustness**: empty cues, HTML entities (`&amp;` → `&`), and `[Musique]`-style
  tags must not break dedup or duplicate/drop lines.
- **Pagination continuity**: calling `get_transcript` again with `start=coverage.next_start` must
  resume exactly where the previous call left off — no gap, no repeated unit.
- **`coverage.complete`**: `false` iff at least one unit inside the requested `[start, end)` window was
  left out of this response; `next_start` is `null` exactly when `complete` is `true`.
- **At-least-one-unit guarantee**: pagination always returns at least one unit, even a single one
  larger than `max_chars`, rather than an empty response.
- **Resume token is exact**: `coverage.next_start` is never rounded (rounding 52.039 up to 52.04 once
  dropped segments). Tests page through `build_transcript_payload` on the real fixture with the token
  round-tripped through JSON.
- **Works behind a reverse proxy**: `streamable_http_app()` defaults to localhost-only Host checking
  (421 on any public Host header). `server.transport_security_from_env()` disables it unless
  `ALLOWED_HOSTS` is set; a test posts to `/mcp` with a public Host header.
- **Hashed refresh tokens**: raw refresh tokens are never written to `OAUTH_STATE_PATH`, only their
  SHA-256 digests. A test reads the state file and checks that the raw token is absent.
- **Single-use codes**: an authorization code is consumed on first exchange (`pop`); a second exchange
  raises `invalid_grant`. Refresh tokens are not rotated: the same value is returned, with its expiry
  pushed back.
- **No CSP `form-action` on the consent page**: browsers apply `form-action` to the redirect after the
  POST, which would block the return to Claude. Do not add it to the consent page headers.
- **`transcript.py` has no I/O**: any test for it should run with no filesystem or subprocess access.
  If a change needs I/O in there, it belongs in `ytdlp.py` instead.
- **Tempdir isolation**: concurrent transcript requests must not be able to delete or clobber each
  other's `.vtt` files (this is why each call gets its own `tempfile.TemporaryDirectory()`, not the
  CWD).

## Commands

```bash
uv sync --frozen              # install locked runtime + dev deps
uv run python -m youtube_mcp  # run the server locally
uv run pytest                 # tests, network tests deselected by default (marked @pytest.mark.network)
uv run ruff check .           # lint
uv run ruff format --check .  # format check
docker build -t youtube-metadata-mcp .
docker compose up -d --build  # local container
```

## Conventions

- Python 3.12, managed with `uv`; `pyproject.toml` + `uv.lock` are both committed and `uv sync --frozen`
  must not need to re-resolve.
- All runtime dependencies are pinned exactly (`==`) in `pyproject.toml`. Never relax a pin to a range
  without a reason recorded in the commit message.
- yt-dlp is a pinned Python dependency, invoked as `sys.executable -m yt_dlp` (the interpreter's own
  environment, not PATH) — never a `latest` binary download.
- yt-dlp is installed with the `default,deno,pin-curl-cffi` extras: `default` pulls `yt-dlp-ejs` and `deno` pulls the
  Deno JS runtime, both required since yt-dlp 2025.11.12 to solve YouTube's player challenge;
  `pin-curl-cffi` pulls an exactly-pinned `curl-cffi`, which yt-dlp needs to impersonate a browser on
  subtitle (`timedtext`) downloads. Dropping the extras silently breaks YouTube extraction in production
  (HTTP 429 on subtitles) while unit tests stay green; CI checks `--list-impersonate-targets`.
- Docker base image and the `uv` image are pinned to exact tags. `:latest` is never used anywhere — images, GHCR release tags,
  Docker Hub pulls, none of it.
- Default `pytest` run has no network access; anything hitting real YouTube is marked
  `@pytest.mark.network` and excluded by `addopts = "-m 'not network'"`.
- Fixtures are real data excerpts (e.g. `tests/fixtures/rolling_autosub_excerpt.fr.vtt`), not
  hand-written stand-ins — don't replace them with synthetic VTT unless a synthetic case is what's
  actually being tested.
- ruff config: line-length 100, `select = ["E", "F", "I", "UP", "B", "SIM"]`.
- No n8n compatibility, no API-key auth, no `AUTH_ENABLED`. Auth is the built-in OAuth flow; the consent
  page has no login, so anyone who can reach the URL can approve; restrict access at the reverse proxy
  if that matters (see README).
- Config env vars: `MCP_BASE_URL` (public URL, no path; OAuth issuer and resource URL) and
  `OAUTH_STATE_PATH` (state file; `/data/oauth.json` in the image, `/data` writable by uid 1000).

## Release flow

1. Bump `__version__` in `youtube_mcp/__init__.py` and the version in `pyproject.toml` together.
2. Add a `CHANGELOG.md` entry.
3. `git tag vX.Y.Z && git push origin vX.Y.Z`.
4. `.github/workflows/release.yml` re-runs lint + tests, builds the amd64 image, pushes it to
   `ghcr.io/<owner>/youtube-metadata-mcp` tagged `X.Y.Z`, `X.Y`, and the commit SHA (no `:latest`), and
   publishes a GitHub Release with auto-generated notes.

## CI

`.github/workflows/ci.yml` runs on every PR and push to `main`: lint + test, then a Docker build with
smoke tests: the container starts and `/health` returns 200; `python -m yt_dlp --version`, `deno --version`
and the Chrome impersonation target all work inside the image; with `MCP_BASE_URL=https://mcp.example.org`
and a proxied `Host` header, POST `/mcp` without a token gives 401, `/.well-known/oauth-protected-resource/mcp`
gives 200, `POST /register` gives 201, and `/data/oauth.json` exists in the container. All third-party
Actions are pinned to a commit SHA with a version comment; Dependabot keeps `github-actions`, `docker`,
and `uv` (daily, because of yt-dlp) current.
