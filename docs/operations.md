# Server operations

Run, inspect, prefetch, and supervise local TTS servers. For model selection,
licenses, voices, languages, and backend limits, see [Backends](backends.md).
For wire messages and client behavior, see the [protocol](protocol.md).

- [Starting a server](#starting-a-server)
- [Launchd lifecycle](#running-multiple-backends-with-launchd)
- [Environment and authentication](#environment-variables)
- [Health checks](#checking-server-health)
- [Model downloads](#prefetching-models)
- [Process supervision](#supervised-mode)
- [Troubleshooting](#troubleshooting)

## Starting a server

```sh
# Kokoro over a Unix domain socket (recommended for local use)
uv run python -m tts_server serve --backend kokoro \
    --socket-path ~/Library/Caches/pipecat-tts/tts.sock

# pick a specific model (any compatible mlx-community Kokoro repo id)
uv run python -m tts_server serve --backend kokoro \
    --model mlx-community/Kokoro-82M-bf16 \
    --socket-path ~/Library/Caches/pipecat-tts/tts.sock

# loopback TCP instead of a socket (choose any free port)
uv run python -m tts_server serve --backend kokoro --host 127.0.0.1 --port 8765
```

Choose a listener explicitly: `--socket-path` takes precedence over
`--host`/`--port`. Without a socket, supply both host and port. `serve` has no
`--uri` flag and does not read the client `TTS_WS_*` endpoint variables.

## Running multiple backends with launchd

The canonical backend-to-port map remains in the root
[README](../README.md#per-backend-port-convention), where the repository's drift
test compares it with the CLI, `justfile`, plist renderer, and macOS catalog.
Each installed backend runs as one process on its own loopback TCP port.

```sh
# install + start the kokoro agent on 127.0.0.1:8765 (runs at login, KeepAlive)
just tts-install kokoro
just tts-list            # every pipecat.tts-server* agent + live backend probe
just tts-status kokoro   # probe one backend's canonical host:port
```

Each backend has a distinct canonical port, but installation does not reserve
or collision-check it. Another process, including a toolbar-managed server or
an ad-hoc server, may already hold it. Check with `just tts-status kokoro` before
starting another Kokoro instance.

| Command | Effect |
|---|---|
| `just tts-install <backend>` | Write the plist and start a login agent with KeepAlive. |
| `just tts-start <backend>` | Start a loaded agent; leave it alone if already running. |
| `just tts-restart <backend>` | Force-restart a loaded agent. |
| `just tts-stop <backend>` | Send SIGTERM; **KeepAlive restarts it**. |
| `just tts-disable <backend>` | Unload until next login; keep the plist. |
| `just tts-enable <backend>` | Reload and start an agent from its existing plist. |
| `just tts-uninstall <backend>` | Unload the agent and remove its plist. |
| `just tts-logs <backend>` | Tail the agent's stdout and stderr logs. |

Use `tts-disable` to keep an agent down for the current login session, or
`tts-uninstall` to remove automatic startup. These recipes require a source
checkout and `just`; they are macOS operator commands, not package CLI commands.

> **launchd does not inherit your shell environment.** Server-runtime env you set
> for an ad-hoc `serve` is *not* carried into an installed agent, so it is handled
> explicitly at install time: `PIPECAT_TTS_KOKORO_EXTRA_LANGS` is baked into the
> agent's plist, and **auth must use a token file** —
> `PIPECAT_TTS_AUTH_TOKEN_FILE=/path/to/token just tts-install kokoro`. Running
> `PIPECAT_TTS_AUTH_TOKEN=… just tts-install` is **rejected** (the secret must not
> be written into a plaintext plist, and it would otherwise be silently dropped,
> leaving the agent with auth disabled).

The server logs the resolved backend + model at startup, *before* the
(potentially slow) model load, so you can see what is being loaded. The rate is
read from the loaded model, so model load completes before the first
`server.hello` is sent.

`--log-level` (default `INFO`) sets the server's logging verbosity (any standard
Python level name, e.g. `DEBUG`/`WARNING`).

On startup over a Unix socket, the server **auto-clears a stale socket** left by
a previous crash (`SIGKILL` / power loss), so the documented restart works
without manual `rm`. It refuses to start — surfacing a diagnostic instead of
clobbering — if a **non-socket file** exists at the path, or if a **live server**
is already listening there (the socket is genuinely in use).

## Environment variables

Client endpoint precedence is **URI > socket > host+port**. The `status` command
reads `TTS_WS_*` when no endpoint flag is supplied; explicit endpoint flags form
the whole endpoint rather than merging with environment settings. `TTSClient`
and the reference `LocalTTSService` take explicit arguments; applications can
call `resolve_endpoint_from_env` as shown in [Client integration](clients.md#endpoints-and-authentication).
The server listener uses `--socket-path` or `--host`/`--port`, not these client
variables. `TTS_WS_*` mirrors the sibling STT client's naming convention.

| Variable | Side | Purpose |
|---|---|---|
| `TTS_WS_URI` | client | Full `ws://`/`wss://` URI; highest endpoint precedence. |
| `TTS_WS_SOCKET` | client | Unix-socket path (used when no URI). |
| `TTS_WS_HOST` | client | TCP host (used when no URI/socket). |
| `TTS_WS_PORT` | client | TCP port (paired with host). |
| `TTS_WS_TOKEN` | client | Bearer token the client/probe sends. Never falls back to the server var. |
| `TTS_WS_DEFAULT_SOCKET` | client | Explicit fallback socket for `status` when nothing else is set. |
| `PIPECAT_TTS_AUTH_TOKEN` | server | Bearer token the server requires (optional auth). Unset or empty = no auth; a set-but-blank value or one that is not visible ASCII exits 1 at startup. |
| `PIPECAT_TTS_KOKORO_EXTRA_LANGS` | server | Comma-separated ISO codes (e.g. `ja,zh`) to advertise after installing their extra G2P package. See [Kokoro language support](backends.md#kokoro-language-support-advertised--synthesizable). |
| `PIPECAT_TTS_PHONON_VOICES` | server | Comma-separated Phonon catalog slugs (e.g. `zoey,juniper`) to advertise + download; `default` is always advertised, except by `phonon-9v`. Unknown/unfetchable slugs are warned and skipped. Ignored for `phonon-8m` / `phonon-15m` (`default` only) and `phonon-9v` (nine named voices; an explicit `default` is rejected and omitting the voice selects `reuben`). Baked into the plist for the `phonon` backend only. |
| `TTS_WS_PING_INTERVAL` | server | Keepalive ping period in seconds (default `20`). A disable token (`none`/`off`/`disable`/`disabled` or any zero) disables pings. |
| `TTS_WS_PING_TIMEOUT` | server | Seconds to wait for a pong before closing (default `120`). A disable token (`none`/`off`/`disable`/`disabled` or any zero) disables the timeout (keeps pings, never closes on a slow pong — reintroduces the idle-leak below). |
| `HF_HOME` / `HF_HUB_CACHE` | server | Standard Hugging Face cache location, honoured by both `serve` and `prefetch` (default `~/.cache/huggingface/hub`). |

Keepalive notes: the `websockets` library default (`ping_interval=20`,
`ping_timeout=20`) closes a live connection with `1011 keepalive ping timeout`
if a pong is late by 20s. During a heavy or cold-start generation, GIL-holding
Metal compute can starve the asyncio loop past that window and truncate the
in-flight utterance. So the server (and `TTSClient`) keep the periodic ping but
use a **large finite pong timeout (120s) by default** — long enough that a
briefly-starved loop never drops a live connection, yet bounded so a dead *idle*
peer is still reaped within `interval + timeout` (~140s). (Disabling the timeout
entirely with `none` would leak such peers: an idle session has no application
send, so the per-send timeout can't catch it, and TCP only gives up after ~2h.)
`TTSClient(ping_interval=…, ping_timeout=…)` exposes the same knobs so a starved
*server* loop can't trip the *client's* keepalive either.

Auth notes: the server reads `PIPECAT_TTS_AUTH_TOKEN`; the client/probe reads
`TTS_WS_TOKEN` (the two are deliberately separate so a probe can never mask a
client 401 or leak the server secret to a remote host). A plaintext
`--auth-token` flag is intentionally unsupported (`ps` exposure) — use
`--auth-token-file`. `serve` refuses a token file that is empty, holds anything but one
visible-ASCII token, or is not UTF-8 (it would otherwise run with auth silently off) and exits 1;
the installer also requires an owner-only regular file (no symlink) in directories owned by you or
root that nobody else can write (group write only on root-owned ones). A token-less server bound to a non-loopback TCP address logs
a cleartext-remote warning; a Unix socket does not. Sending a bearer over
cleartext `ws://` to a remote host also warns client-side — use `wss://` or a
Unix socket.

## Checking server health

```sh
uv run python -m tts_server status \
    --socket-path ~/Library/Caches/pipecat-tts/tts.sock
```

`status` connects, performs the handshake, requests a `server.status` snapshot,
and prints the backend, model, audio format/rate, capabilities
(streaming / binary_audio / voice_count), session id, synthesis **queue depth**,
the **voice list**, buffered chars, uptime, and pid. It exits non-zero if no
server is reachable.

`status` resolves its endpoint with the same **URI > socket > host+port**
precedence as the client and additionally accepts `--uri ws://…`/`wss://…` (the
serve path has no `--uri`, since it builds its listener from socket-path/host+port).
Two probe-only flags: `--timeout` (overall probe budget in seconds, default `3.0`)
and `--json` (emit the raw `hello`+`status` JSON instead of the text summary).

For day-to-day operation on macOS the [`justfile`](../justfile) carries operator
recipes mirroring the sibling stt server. Read-only probes: `just tts-list` lists every
`pipecat.tts-server*` launchd agent with state, pid, and live backend, and
`just tts-status` runs the wire `status` probe against the canonical socket by
default; pass a backend name to probe its canonical port (`just tts-status
kokoro`) or a socket path to probe a specific socket (`just tts-status
/path/to/tts.sock`). See the [lifecycle table](#running-multiple-backends-with-launchd)
for start, stop, disable, and uninstall semantics. Launchd lifecycle operations
are operator-manual, not CI-verified.

## Prefetching models

`serve` downloads weights inside the backend's startup, silently, before it binds.
`prefetch` does the same Hugging Face downloads up front so the first start is
fast, and `--check` answers "is it cached?" without touching the network:

```sh
uv run python -m tts_server prefetch --backend kokoro            # download
uv run python -m tts_server prefetch --backend kokoro --check    # offline probe
uv run python -m tts_server prefetch --backend phonon --model phonon-q8 --json
```

It fetches exactly what `serve` would: the model repo with mlx-audio's file
patterns, plus dia's DAC codec repo, pocket_tts's predefined voice embeddings,
and phonon's pinned revision and `PIPECAT_TTS_PHONON_VOICES` files. For the
`phonon-q8`/`phonon-q4` aliases it also runs the one-time quantization; for `phonon-8m`,
`phonon-15m` and `phonon-9v` it prebuilds the compat view `serve` loads (silent; `phonon-9v`
imports mlx to split its weights; a failure is a `warning` event, and `serve` builds it
instead; a cache path containing `@` or a glob character `[ ] * ?` is such a failure, and
`serve` refuses to start there). An unpinned local `--model` snapshot gets nothing: each
`serve` builds its own private view. Those three are gated Hugging Face repos: run `hf auth login` (or set
`HF_TOKEN`) for an account that accepted their terms first, or prefetch fails with Hugging
Face's gated-repo error. Weights go
to the standard Hugging Face cache (`HF_HOME` / `HF_HUB_CACHE`), shared with
`serve`. `--check` exits 0 whenever the probe ran; the answer is the `cached`
field. It needs `huggingface_hub`, which every model extra installs.

`--json` prints one JSON object per stdout line:

| Event | Fields |
|---|---|
| `start` | `repo`, `revision`, `kind` (`model` / `codec` / `voice`) |
| `progress` | `repo`, `downloaded_bytes`, `total_bytes`, `files_done`, `files_total`. `total_bytes` counts only files still downloading and grows as they are found. |
| `done` | `repo`, `path`, `size_bytes` |
| `convert` | `repo`, `bits`, `state` (`start` / `done`), `path` (phonon aliases only) |
| `warning` | `repo`, `message` (an optional voice snapshot failed, serve skips it too; or the compat-view prebuild for `phonon-8m` / `phonon-15m` / `phonon-9v` failed or was skipped, e.g. mlx-audio is not installed in the prefetching environment, and serve builds it; or serve would refuse the phonon snapshot, and `complete` then says `cached: false`) |
| `complete` | `backend`, `model`, `cached` (`false` when serve would refuse a downloaded phonon snapshot), `size_bytes` |
| `check` | `repo`, `revision`, `kind`, `required`, `cached`, `path`, `size_bytes` (with `--check`) |
| `summary` | `backend`, `model`, `cached`, `size_bytes`, plus `quantized` for phonon aliases (with `--check`) |
| `error` | `code`, `message`, `repo`; exit status 1 |

Prefetch does not cover Metal kernel warmup, which `serve` still runs before it
reports ready.

## Supervised mode

`serve --supervised` is for a parent process that manages the server, such as the
[macOS menu bar app](https://github.com/pipecat-ai/pipecat-service-toolbar/blob/main/README.md). Logging on stderr is unchanged. In
addition:

- **stdout is reserved for JSON lines.** Once the listener is bound and the model
  is warm, the server prints one `ready` event with `backend`, `model`, `host`,
  `port`, `socket_path`, `rate`, and `pid`. With `--port 0`, `port` is the real port.
- **A fatal error prints an `error` event** with `code`, `message`, and `exc_type`,
  then exits 1. Codes: `EADDRINUSE` (reported before the model loads), `EACCES`,
  `SocketPathConflict`, `ModuleNotFoundError` (backend extra missing),
  `ModelDownloadError`, `ConfigError`, `BackendStartError`.
- **stdin EOF stops the server** exactly like SIGTERM. The parent keeps a pipe
  open and the server exits when the parent closes it or dies. If that happens
  during the model load, the process exits at once; interrupted downloads resume.

```sh
# stdin is the subshell's pipe: it closes after 5 s, so the server exits then.
( sleep 5 ) | uv run python -m tts_server serve --backend tone \
    --host 127.0.0.1 --port 0 --supervised
```

Skip any stdout line that does not parse as JSON: native code writing straight to
file descriptor 1 can bypass the redirect.

## Troubleshooting

Start with a probe against the **same endpoint** the client uses, then inspect
the server's stderr or `just tts-logs <backend>`. For toolbar-managed services,
see the [app's log locations](https://github.com/pipecat-ai/pipecat-service-toolbar/blob/main/README.md#where-things-live).

| Symptom | Check | Remedy |
|---|---|---|
| `EADDRINUSE` or “address already in use” | Probe the intended socket or host/port with `status`; for agents, run `just tts-list`. | Use the matching running server, stop it through its owner, or choose a free endpoint. Do not remove a live socket. |
| `ModuleNotFoundError` at startup | Confirm the backend extra is installed in the environment running `serve`. | In a checkout, run `uv sync --extra <backend>`; in a consumer project, add `pipecat-local-tts-server[<backend>]`. Run through that environment. |
| Server not reachable during first start | Read startup logs; run `prefetch --backend <backend> --check`. | Download with `prefetch` if needed, then allow model load/warmup to finish. A check's exit code 0 means the probe ran; inspect `cached` for its answer. |
| Authentication rejected | Check the client uses the intended endpoint and token. | Supply the matching `TTS_WS_TOKEN` to `status`, `--auth-token-file` to the probe, or explicit `auth_token` to a Python client. Never use the server variable as a client fallback. |
| `ConfigError` with a token file | Read the diagnostic for token contents; for installation, also check ownership, permissions, symlinks, and parent directories. | Correct the file according to the [auth rules](#environment-variables), then restart. Do not bypass the error by dropping authentication. |
| `invalid_config` for a voice or language | Inspect `status` and `server.hello.capabilities`. | Choose an advertised value. Qwen3 language names differ from Kokoro's; Phonon voices must be enabled before server startup. |
| `busy` | Inspect synthesis queue depth with `status`. | Wait for `retry_after_ms` and retry only the commit with bounded retries. Clear abandoned text before a new request; see [client recovery](clients.md#persistent-connections-retries-and-cancellation). |
| Slow first audio or gaps between segments | Check backend streaming support, commit size, cold-start logs, and competing model processes. | Use sentence-sized commits and appropriate playback buffering. Compare with the dated [profiling results](../scripts/profiling/README.md); `response.created` is not an audio-ready signal. |
| Cancel stops audio but the next request waits | Check the backend's [cancellation caveats](backends.md). | Allow the current model segment to finish; use smaller commits next time. Cancellation acknowledgement does not promise immediate GPU release. |
| An agent comes back after `tts-stop` | Inspect the [launchd lifecycle](#running-multiple-backends-with-launchd). | Use `tts-disable` until next login or `tts-uninstall` to remove its plist. |
