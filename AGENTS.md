# AGENTS.md — pipecat-local-tts-server

Operator/agent contract for this repo. Human-facing docs start at
[`README.md`](README.md); detailed backend and operator guidance is indexed in
[`docs/README.md`](docs/README.md), and [`docs/protocol.md`](docs/protocol.md) is
the wire spec. [`docs/clients.md`](docs/clients.md) covers the packaged Python client
and checkout-only Pipecat adapter. This file is the quick command/convention reference. Mirrors the sibling
[`pipecat-local-stt-server`](https://github.com/vr000m/pipecat-local-stt-server).

## What this is

A standalone local WebSocket **text-to-speech** server: text in, int16-LE mono
PCM out over a Unix domain socket or loopback TCP. Wire protocol v0.1
(OpenAI-Realtime-inspired). The base package is lean (`websockets` only); model
backends (Kokoro, via mlx-audio on Apple Silicon) are lazy-imported behind extras
so a client-only consumer never pulls the heavy runtime. Import name: `tts_server`.

## Environment & install

Use `uv` for everything (a bare `python -m tts_server` uses the system interpreter
and fails on the missing `websockets`).

```sh
uv sync --extra client      # lean base (websockets) — client/bot consumer
uv sync --extra kokoro      # Kokoro backend (Apple Silicon; mlx-audio==0.6.13 + misaki[en])
uv sync --extra voxtral_tts # Voxtral TTS — streaming:true (mlx-audio==0.6.13 + mistral-common[audio]); CC-BY-NC weights
uv sync --extra pocket_tts  # Pocket TTS — streaming:true (mlx-audio==0.6.13); CC-BY-4.0 weights
uv sync --extra dia         # dia DIALOGUE — streaming:false, voice_count:0 (mlx-audio==0.6.13); Apache-2.0 weights
uv sync --extra qwen3_tts   # Qwen3-TTS — streaming:true, 9 speakers (mlx-audio==0.6.13); apache-2.0 card tag
uv sync --extra fish_tts    # Fish Audio S2 Pro — streaming:false, voice_count:0 (mlx-audio==0.6.13); Fish Audio Research License (non-commercial)
uv sync --extra phonon      # Phonon — streaming:true, English, `default` + operator-enabled voices (mlx-audio==0.6.13); Apache-2.0 31M weights (default; `phonon-4.5m`/`6.8m`/`13.3m` are gated)
uv sync --extra examples    # reference Pipecat adapter (pins pipecat-ai==1.19.0)
```

## CLI (`python -m tts_server <subcommand>`)

Also installed as the `pipecat-tts` console script (same `main()`). Client endpoint
precedence: **URI > socket > host+port**. The server listener uses socket >
host+port and has no URI flag. `status` resolves client environment variables;
`TTSClient` and `LocalTTSService` require explicit endpoint/token arguments (use
`resolve_endpoint_from_env` in application code when wanted).

| Subcommand | Flags | Notes |
|---|---|---|
| `serve` (default) | `--backend {tone,kokoro,voxtral_tts,pocket_tts,dia,qwen3_tts,fish_tts,phonon}` (default `tone`), `--model <id>`, `--socket-path`, `--host`, `--port`, `--auth-token-file <path>`, `--log-level <LEVEL>` (default `INFO`), `--supervised` | Runs the server. `--supervised` (for the macOS app): stdout carries only JSON lines (`ready` once listening, or `error{code}`, e.g. `EADDRINUSE` before the model load), and stdin EOF stops the server like SIGTERM. `--model` defaults per backend (Kokoro repo for `kokoro`; none for `tone`). `phonon` also accepts the aliases `phonon` (fp), `phonon-q8`, `phonon-q4` (converted once into `$XDG_CACHE_HOME/pipecat-tts-server/phonon/`), and `phonon-6.8m` / `phonon-13.3m` (small gated CC-BY-NC checkpoints, `default` voice only) / `phonon-4.5m` (gated CC-BY-NC, 9 named voices); accept the terms on the HF model page and `hf auth login` first. No `--uri` (the listener is built from socket-path/host+port). |
| `status` | `--socket-path`, `--host`, `--port`, `--uri <ws://…>`, `--auth-token-file`, `--timeout <s>` (default `3.0`), `--json` | Preflight health probe: handshake + `server.status`, prints backend/model/rate/caps/queue-depth/voices/uptime/pid. Exits non-zero if unreachable. `--json` emits raw `hello`+`status`. |
| `voices` | `--backend <name>` (default `phonon`; any other exits non-zero), `--language <code>`, `--json`, `--refresh` | Lists the bundled Phonon voice catalog (slug, language, enabled via `PIPECAT_TTS_PHONON_VOICES`, cached in the HF cache; `cached` is `?`/JSON `null` when `huggingface_hub` is not installed). `--refresh` diffs the live `voices.jsonl` (added/removed/changed, plus duplicate and invalid/reserved slugs) and changes nothing. Never talks to a server. |
| `prefetch` | `--backend <name>` (required), `--model <id>`, `--check`, `--json`, `--log-level` (default `WARNING`) | Downloads what `serve` would fetch (model repo, dia codec, pocket voice embeddings, phonon pin + enabled voices; runs the phonon-q8/q4 conversion) into the standard HF cache. `--check` is offline and reports `cached`. `--json` emits JSON-lines events (`start`/`progress`/`done`/`complete`, `convert` (phonon aliases), `warning` (an optional snapshot failed), `check`/`summary`, `error`; fields in [Server operations](docs/operations.md#prefetching-models)). Per-backend specs live in each backend module's `prefetch_specs(model)`. |

A plaintext `--auth-token` flag is **intentionally unsupported** (`ps` exposure) —
use `--auth-token-file`. `serve` reads that file strictly (`tts_server.env.read_token_file`): an
empty/whitespace-only file, a token with anything outside visible ASCII (0x21-0x7E), or a
non-UTF-8 file exits 1 at startup (`ConfigError` under `--supervised`) instead of silently
disabling auth; `status` stays lenient. The installer (`scripts/install_tts_agent.sh`) runs the
same reader plus a file/directory policy (`check_token_file_policy`: absolute path, not a symlink,
a regular file you own with no group/other mode bits, in directories owned by you or root that no other user can write, group write allowed only on root-owned ones such as macOS's admin-group directories)
before it writes anything.

## Environment variables

| Variable | Side | Purpose |
|---|---|---|
| `TTS_WS_URI` / `TTS_WS_SOCKET` / `TTS_WS_HOST` / `TTS_WS_PORT` | client | Endpoint (precedence URI > socket > host+port). |
| `TTS_WS_TOKEN` | client | Bearer the client/probe sends. **Never** falls back to the server var. |
| `TTS_WS_DEFAULT_SOCKET` | client | Explicit fallback socket for `status` when nothing else is set. |
| `PIPECAT_TTS_AUTH_TOKEN` | server | Bearer the server requires (optional auth). Unset or empty = no auth; a set-but-blank value or one that is not visible ASCII exits 1 at startup (same rules as the token file). |
| `PIPECAT_TTS_KOKORO_EXTRA_LANGS` | server | Comma-separated ISO codes (e.g. `ja,zh`) to re-advertise after installing their extra G2P package. |
| `PIPECAT_TTS_PHONON_VOICES` | server | Comma-separated Phonon catalog slugs (e.g. `zoey,juniper`) to advertise + download; `default` is always advertised, except by `phonon-4.5m`. Unknown/unfetchable slugs are warned and skipped. Ignored for `phonon-6.8m` / `phonon-13.3m` (`default` only) and `phonon-4.5m` (nine named voices; an explicit `default` is rejected and omitting the voice selects `tilly`). Baked into the plist for the `phonon` backend only. |
| `HF_HOME` / `HF_HUB_CACHE` | server | Standard Hugging Face cache location, honoured by both `serve` and `prefetch` (default `~/.cache/huggingface/hub`). |
| `TTS_WS_PING_INTERVAL` / `TTS_WS_PING_TIMEOUT` | server | Keepalive ping period / pong timeout (seconds). Defaults `20` / `120`: ping kept, pong timeout **large but finite** so GIL-holding Metal compute can't trip a `1011` mid-generation *and* a dead idle peer is still reaped (~140s). a disable token (`none`/`off`/`disable`/`disabled` or any zero) disables a knob (disabling the timeout reintroduces the idle-peer leak). Mirror knobs on `TTSClient(ping_interval=, ping_timeout=)`. |

Installer (`scripts/install_tts_agent.sh`, behind the `just tts-*` recipes, which set
them from the canonical port map): `PIPECAT_TTS_LABEL` (launchd label / plist name,
default `pipecat.tts-server`), `PIPECAT_TTS_BACKEND` (default `tone`),
`PIPECAT_TTS_HOST` (default `127.0.0.1`), `PIPECAT_TTS_PORT` (default `8665`),
`PIPECAT_TTS_MODEL` (optional), `PIPECAT_TTS_LOG_DIR` (default
`~/Library/Logs/pipecat-tts`), `PIPECAT_TTS_AUTH_TOKEN_FILE` (required for a
non-loopback host). Toolbar build and installation settings live in the
[standalone app repository](https://github.com/pipecat-ai/pipecat-service-toolbar).

CLI flags and env vars are **trusted** inputs; untrusted input is websocket
traffic. The UDS (default mode `0o600`, parent-dir guarded) is the trust boundary.

## Tests

```sh
uv run pytest                              # full suite (needs an env with extras)
uv run pytest tests/test_kokoro_backend.py # mlx-gated synthesis (Apple Silicon only)
# opt-in: the recorded STT excerpt vs that release's real source (after re-recording it)
PIPECAT_STT_SERVER_SITE=<dir with stt_server/ + its dist-info> uv run pytest tests/test_supervised_contract.py -k verbatim
```

CI splits into a **lean** job (client-only, asserts no mlx/numpy import; runs an
explicit allow-list of lean test files — extend it when adding a lean test), an
**examples** job (pinned pipecat-ai), and a **macOS smoke** job (`--all-extras`;
verifies every backend extra resolves and its module imports — kokoro / voxtral_tts
/ pocket_tts / dia / qwen3_tts / fish_tts / phonon; does not run synthesis).
App CI runs in the [toolbar repository](https://github.com/pipecat-ai/pipecat-service-toolbar). See
`.github/workflows/test.yml`.

A separate **release** workflow (`.github/workflows/release.yml`) runs only when a
GitHub Release is *published*: it builds the sdist + wheel, fails if the release
tag does not match the `pyproject` version, then publishes to PyPI via Trusted
Publishing (OIDC — no token). A plain merge or tag push does not trigger it.

Release notes: `CHANGELOG.md` is hard-wrapped, but GitHub shows each line break in a
release body, so join every wrapped bullet onto one line when composing the notes.

## Dependency updates

Dependabot (`.github/dependabot.yml`) runs on Friday mornings, so a bump can be tried over the
weekend. It opens one `uv.lock` refresh PR per group: the MLX stack (`mlx`, `mlx-metal`,
`mlx-audio`, `mlx-lm`) and the Hugging Face stack (`huggingface-hub`, `transformers`,
`tokenizers`, `sentencepiece`), plus `websockets`, `numpy` and `ruff`, and a PR per outdated
GitHub Action. It uses `lockfile-only`, so it stays inside the ranges in `pyproject.toml` and
never edits them.

Dependabot cannot move an exact pin. The runtime pins are exact on purpose (the TTS API drifts
between mlx-audio releases), so `.github/workflows/pinned-deps.yml` runs
`scripts/check_pinned_deps.py` on Friday and keeps one `pinned-deps` issue listing the `==` pins
PyPI has moved past (`mlx-audio`, `pipecat-ai`); it closes the issue when they match. Raise those
by hand. A bump PR is a prompt to verify, not a merge button: CI runs the unit suite and the
import checks, never synthesis. Before merging an MLX-stack lock PR, or after raising the
`mlx-audio` pin:

1. Diff the new mlx-audio against the pinned one for the modules the backends use
   (`pip download mlx-audio==<new> --no-deps`, then `diff -r` of `mlx_audio/tts/models/<name>`);
   Phonon runs on `pocket_tts`.
2. `uv run pytest` and `uv run python scripts/verify_mlx_tts_api.py`.
3. `just smoke-<backend>` for every backend whose module changed (all of them when unsure;
   `just smoke-phonon --model phonon-4.5m` also covers a small model).
4. Move the "pinned to" / "verified on" comments in `pyproject.toml` and the version strings in
   the docs: Dependabot edits `uv.lock` only, not prose.

## justfile recipes (macOS operator surface)

| Recipe | Action |
|---|---|
| `just tts-list` | List `pipecat.tts-server*` launchd agents (state, pid, backend). |
| `just tts-status [target]` | Wire `status` probe. `target` is a backend name (probes its canonical `_resolve` port), a socket path, or defaults to the canonical socket. |
| `just tts-install <backend>` | Render plist + `launchctl bootstrap` (operator-manual, not CI-verified). |
| `just tts-uninstall <backend>` | `launchctl bootout` + remove plist, teardown-verified (operator-manual). |
| `just tts-enable <backend>` | Re-load from the existing plist + start (`launchctl bootstrap`/`enable`/`kickstart`). |
| `just tts-disable <backend>` | Take down until next login (`launchctl bootout`; plist kept). |
| `just tts-start <backend>` | Ensure running (`launchctl kickstart`; no-op if already up). |
| `just tts-restart <backend>` | Force-restart a loaded agent (`launchctl kickstart -k`). |
| `just tts-stop <backend>` | Send SIGTERM (`launchctl kill`; KeepAlive restarts it). |
| `just tts-logs <backend>` | Tail the agent's stdout+stderr logs. |
| `just smoke-tone` / `smoke-kokoro` / `smoke-multilingual` | Live end-to-end smoke (starts a real server on an isolated socket). |
| `just smoke-voxtral_tts` / `smoke-pocket_tts` / `smoke-dia` / `smoke-qwen3_tts` / `smoke-fish_tts` / `smoke-phonon` | Per-backend live smoke (WAV round-trip + TTFB/cadence, or rate assertion for the non-streaming backends). |
| `just smoke-multiconn` / `smoke-reconnect` | Multi-connection fairness / reconnect smoke. |
| `just smoke-supervised [backend] [args]` / `smoke-supervised-all` | App-path smoke (`tests/smoke/supervised_smoke.py`): the macOS app's exact `prefetch --json --check` → `serve --supervised` on an ephemeral loopback port → `ready` line → TCP synth → busy-port `EADDRINUSE` → stdin-EOF stop, with the app's scrubbed env. Default `tone`; `-all` loops `BACKENDS`. Never downloads unless `--download`; `--python <env>` tests an app-installed env. |
| `just smoke-multiconn-voxtral_tts` / `-pocket_tts` / `-qwen3_tts` / `-fish_tts` / `-phonon` | Per-backend multi-connection fairness smoke. |

Smoke scripts start their own server on a `mktemp` socket and tear it down — they
**never** touch the canonical operator socket.

## Protocol (summary — full spec in `docs/protocol.md`)

JSON text frames with a `type`. Client drives: `session.update` →
`input_text.append`* → `input_text.commit` (the commit is the unit of work). Server
streams `response.audio.delta` (base64 pcm16, gapless `seq` from 0) ending in
`response.audio.done`; `response.cancel` is barge-in (`response.cancelled`,
client-visible in ~1 ms). Per-backend `server.hello.capabilities`; canonical rate is
`server.hello.audio.rate` (Kokoro 24000 Hz), not in capabilities. `voice`/`language`
are validated against the advertised lists (fail-closed); `speed` is clamped to
`[0.5, 2.0]`.

## Conventions

- Keep the lean base import-clean: never import mlx/numpy/torch at module load in
  `tts_server` or its backends — lazy-import inside `start()`/`_get_model`.
- Backends implement the `TTSBackend`/`TTSStream` protocols in `tts_server/backend.py`
  and are registered with **one** `BackendEntry` in `BACKENDS`
  (`tts_server/backends/__init__.py`: module, class, `DEFAULT_*_MODEL` attribute).
  That registry is the only list of backend names: `make_backend`, the CLI
  `--backend` choices (`BACKEND_CHOICES`), the default-model fallback and the
  `prefetch` dispatch derive from it (`tests/test_backend_registry.py` checks it
  against the justfile; the toolbar repository checks its catalog against the pinned server). The server depends only on the
  abstract protocol types.
- Each backend module also exports `prefetch_specs(model) -> list[SnapshotSpec]`
  (the `BackendPrefetch` protocol in `tts_server/backend.py`; optional
  `prefetch_finalize` / `prefetch_check_extra`) naming every HF snapshot its
  `start()` downloads, so `prefetch` and the macOS app stay in sync with `serve`.
- Phonon uses one backend-owned daemon thread for model warmup and synthesis.
  Keep its per-utterance PCM bridge, cancellation, Metal-lock release and shutdown
  behavior when changing the worker. A queued cancelled utterance must never call
  the model.
- Supervised-mode policy (`--supervised` JSON lines, exit codes, stdin EOF, the
  hard exit mid-startup) lives in `tts_server/supervise.py`; `server.serve()` only
  takes the abstract `ServeLifecycle` hook and must not import `supervise` or end
  the process (`tests/test_supervise_lifecycle.py`).
- `language` values are BACKEND-SPECIFIC, not a normalized ISO namespace: each
  backend advertises its model's native vocabulary (`kokoro`/`voxtral_tts` use
  ISO 639-1 codes like `"en"`; `qwen3_tts` uses full words like `"english"`
  plus `"auto"`). Clients must consult `capabilities.languages` before sending
  a `language`; new backends follow their model's own lang vocabulary.
- `ruff format` **and** `ruff check` must be clean before pushing.

## Layout

- `tts_server/` — protocol, backend abstraction, server, async client, CLI.
- `tts_server/backends/` — lazy-imported per-model backends (Kokoro first). A Phonon model dir or quantized-cache path containing `@` or a glob character `[ ] * ?` is refused at start (mlx-audio's loader cannot read it).
- `examples/` — stdlib oracle (`reference_client.py`) + Pipecat adapter (`pipecat_tts_service.py`).
- `tests/`, `tests/smoke/` — unit + live smoke tests.
- `scripts/render_tts_plist.py` — plist renderer for launchd agents (pure `plistlib`, injection-safe, fail-closed auth).
- `scripts/install_tts_agent.sh` — env-keyed `launchctl bootstrap` lifecycle wrapper.
- `scripts/profiling/` — RTF/latency benchmarks (perf baseline for new backends).
- `tts_server/supervise.py` / `tts_server/prefetch.py` — supervised-mode JSON channel and the `prefetch` subcommand (lean; hf imported lazily). Their events and error codes are fixed in `docs/supervised-contract.json`, shared with the macOS app (its TTS and upstream `stt_server` emitters) and drift-tested by `tests/test_supervised_contract.py` — change the contract file with any event/field/code change.
- [Pipecat Service Toolbar](https://github.com/pipecat-ai/pipecat-service-toolbar) — standalone Swift app repository;
  owns app packaging, signing, catalog/consumer compatibility tests and release history.

- `docs/README.md` / `docs/clients.md` / `docs/backends.md` / `docs/operations.md` —
  task-based index, client integration, canonical backend reference, and server operations.
- `docs/protocol.md`, `docs/dev_plans/` — wire spec and historic decision records.
