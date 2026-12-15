# Backends

Choose a backend by latency, language, voice, model license, and text-control needs.
The root [README](../README.md) keeps the shortest install path; this guide is the
canonical reference for shipped backend behavior.

> Model licenses are third-party terms, not this package's license. The wording
> below preserves the repository's documented snapshot and qualifiers; it is not
> legal advice or a fresh legal review. Re-check upstream terms before deployment.

## Choose a backend

Kokoro is the starting point used in the quickstart. Compare the controls and
limits below before choosing another backend; consult the licence table before
using its weights. `streaming` means sub-segment generation, not a guaranteed
cadence. Non-streaming backends still emit completed segments over WebSocket.

| Backend | Streaming | Languages | Voice selection | Text cap | Main caveat |
|---|---|---|---|---:|---|
| `tone` | No | Synthetic test signal | Test voice | 2000 | Tests the protocol, not speech quality. |
| [Kokoro](#kokoro-capabilities-as-shipped) | No | `en`, `es`, `fr`, `hi`, `it`, `pt`; opt-in `ja`/`zh` | Named voices | 2000 | Chunk at sentence/newline boundaries; extra G2P needed for `ja`/`zh`. |
| [Phonon](#phonon-capabilities-and-voice-selection) | Yes | `en` | `default` plus operator-enabled voices | 2000 | Long individual sentences can hit the model's audio ceiling. |
| [Pocket](#pocket-tts-capabilities-as-shipped) | Yes | `en` | Eight named voices | 2000 | No reference-audio cloning transport. |
| [Voxtral](#voxtral-tts-capabilities-as-shipped) | Yes | Nine advertised languages | Twenty voice presets choose language | 2000 | Language selection follows the voice preset. |
| [Qwen3](#qwen3-tts-capabilities-as-shipped) | Yes | Model-native names, e.g. `english`, plus `auto` | Nine CustomVoice speakers; none on Base | 800 | Use the advertised language vocabulary; generation has a token ceiling. |
| [Dia](#dia-capabilities-as-shipped) | No | `en` verified | In-text `[S1]`/`[S2]`, not a voice parameter | 2000 | Dialogue context resets between commits; generation can be slower than playback. |
| [Fish](#fish_tts-capabilities-as-shipped) | No | 38 advertised; request language ignored | In-text speaker tags, not a voice parameter | 500 | Rejects untagged lead-ins before speaker tags; generation has a token ceiling. |

Text caps count characters per commit. Query the running server's capabilities
and `status` voice list; loaded model variants and operator settings can change
what is available. Measurements below retain their original dates/runtime
context. Compare latency and memory using the hardware-labelled
[profiling results](../scripts/profiling/README.md), not a universal speed ranking.

## Contents

- [Install a backend](#install-a-backend)
- [Backends and licences](#backends--licenses)
- [Kokoro](#kokoro-capabilities-as-shipped), [languages](#kokoro-language-support-advertised--synthesizable), and [cancellation](#kokoro-cancellation-caveat)
- [Phonon and voices](#phonon-capabilities-and-voice-selection)
- [Voxtral](#voxtral-tts-capabilities-as-shipped)
- [Pocket](#pocket-tts-capabilities-as-shipped)
- [Dia](#dia-capabilities-as-shipped) and [cancellation](#dia-cancellation-caveat)
- [Qwen3](#qwen3-tts-capabilities-as-shipped)
- [Fish](#fish_tts-capabilities-as-shipped)

## Install a backend

Choose the extra that matches the backend name:

```sh
# PyPI consumer
uv add "pipecat-local-tts-server[kokoro]"
uv add "pipecat-local-tts-server[voxtral_tts]"
uv add "pipecat-local-tts-server[pocket_tts]"
uv add "pipecat-local-tts-server[dia]"
uv add "pipecat-local-tts-server[qwen3_tts]"
uv add "pipecat-local-tts-server[fish_tts]"
uv add "pipecat-local-tts-server[phonon]"

# Source checkout: use the same extra name
uv sync --extra kokoro
```

The base package is the lean client install. From a checkout,
`uv sync --extra examples` installs the reference Pipecat adapter's pinned
framework dependency; the adapter itself remains a source file. See
[Client integration](clients.md#use-the-pipecat-adapter). Model extras are
Apple-Silicon MLX runtimes; `tone` stays dependency-free for protocol testing.
Every model extra pins `mlx-audio==0.6.11`. Kokoro also installs `misaki[en]`,
whose G2P stack brings heavier packages such as spaCy, num2words, and Torch;
Voxtral TTS additionally installs `mistral-common[audio]`. These dependencies
remain isolated from the lean base by design.

## Backends & licenses

Each backend is its own extra; weights have their own licenses — **the package
ships only runtime code, never weights** (they download on first `serve`).
Operators are responsible for honouring each model's license.

| Backend | Extra | `streaming` | Model | Weights license |
|---|---|---|---|---|
| `tone` | (base) | `false` | none (synthetic sine) | — |
| `kokoro` | `kokoro` | `false` | mlx-community/Kokoro-82M-bf16 | Apache-2.0 (commercial-safe) |
| `voxtral_tts` | `voxtral_tts` | `true` | mlx-community/Voxtral-4B-TTS-2603-mlx-bf16 | **CC-BY-NC (non-commercial)** |
| `pocket_tts` | `pocket_tts` | `true` | mlx-community/pocket-tts | CC-BY-4.0 (commercial OK w/ attribution) |
| `dia` | `dia` | `false` | mlx-community/Dia-1.6B-fp16 | Apache-2.0 (commercial-safe) |
| `qwen3_tts` | `qwen3_tts` | `true` | mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-bf16 | apache-2.0 (HF card tag; no LICENSE file in the repo) |
| `fish_tts` | `fish_tts` | `false` | mlx-community/fish-audio-s2-pro | **Fish Audio Research License (non-commercial; commercial requires separate agreement)** |
| `phonon` | `phonon` | `true` | gradium/phonon-31m-en | Apache-2.0 (weights, tokenizer and voices; commercial use allowed) |

> **Kokoro is the default commercial-safe backend.** `voxtral_tts` weights are
> **CC-BY-NC** — do not use them in a commercial deployment. `pocket_tts`
> (CC-BY-4.0), `dia` (Apache-2.0), and Kokoro (Apache-2.0) are commercial-safe
> (pocket needs attribution). The choice of backend (and thus of model license)
> is the operator's. `fish_tts` is the **second** backend under restrictive
> terms (`voxtral_tts`'s CC-BY-NC being the first) and the first under a
> *research-only* license: free for research and non-commercial use, royalty-
> free, worldwide, non-exclusive, non-transferable, non-sublicensable, and
> revocable — **no commercial rights are granted** without a separate written
> license agreement from Fish Audio (contact: `business@fish.audio`). See
> *fish_tts capabilities* below.

> **Phonon**: the model card for `gradium/phonon-31m-en` states the weights,
> tokenizer and voices are released under Apache-2.0, which allows commercial
> use. The larger `gradium/phonon-40m-*` siblings are **CC-BY-NC-4.0 and gated**
> (their Hugging Face card metadata as of 2026-10-21, recorded in the Phonon dev plan's
> Phase 0 findings; re-check the cards before relying on it); they are not supported
> here. The backend serves the 31M English model plus the gated small checkpoints
> `phonon-8m`, `phonon-15m` and `phonon-9v` (see Small models below).

> Capability/latency figures in the per-backend sections below were measured on
> mlx-audio 0.4.4; the pin is now 0.6.11. In the A/B re-runs (0.4.4 -> 0.6.1, 0.6.1 -> 0.6.11)
> no backend got slower in steady-state TTFB/RTF (`qwen3_tts` 0.55 -> 0.47 RTF, 0.24 -> 0.21 s
> TTFB; `kokoro` RTF 0.04 -> 0.03) except `dia`, ~1.4x slower RTF on 0.6.11. `voxtral_tts` and `fish_tts` were measured on
> 0.6.11 only (see the [profiling results](../scripts/profiling/README.md)).

## Kokoro capabilities (as shipped)

Built per-backend (`server.hello.capabilities`). Verified against
mlx-community/Kokoro-82M-bf16 (mlx-audio 0.4.4):

| Field | Value | Note |
|---|---|---|
| rate | **24000** | from `server.hello.audio.rate`, not capabilities |
| `streaming` | `false` | no sub-segment streaming; segments still stream per `\n+` |
| `binary_audio` | `false` | base64-in-JSON for v1 |
| `text_formats` | `["plain"]` | ssml/ipa not supported |
| `languages` | `["en","es","fr","hi","it","pt"]` | from voice prefixes, minus languages needing extra G2P — **`ja`/`zh` are off by default** (opt-in, see below) |
| `voice_count` | `54` | full list via `status` |
| `extras` | `["speed"]` | Kokoro's only effective `generate()` kwarg |
| `ideal_words` | `40` | soft target; client rounds up to a sentence boundary |
| `max_text_chars` | `2000` | hard server cap |

<a id="kokoro-language-support-advertised--synthesizable"></a>

## Kokoro language support (advertised = synthesizable)

The advertised `languages` list reflects what this deployment can actually
synthesize, not just what voices the model ships. The default `kokoro` extra
pins `misaki[en]` only; verified live against mlx-community/Kokoro-82M-bf16:

- **`en`** uses misaki[en]; **`es`/`fr`/`it`/`pt`/`hi`** route through the
  espeak-ng G2P bundled with misaki[en] — all synthesize fine and are advertised.
  (`hi`'s first call loads its G2P lazily and can exceed a 60 s client timeout.)
- **`ja` and `zh` need an extra G2P package** — `misaki[ja]` (`pyopenjtalk`) and
  `misaki[zh]` (`ordered_set`) respectively, which the `kokoro` extra does not
  install. Because synthesis would fail at runtime (`response.failed`,
  `code=backend_error`) without them, **they are not advertised by default** and
  a request for them is rejected up front with `invalid_config` (before a
  synthesis slot is consumed) rather than failing mid-response.

**Enabling `ja` / `zh`** is a two-step, build-time decision:

1. Install the G2P package(s):
   `uv pip install "misaki[ja]" "misaki[zh]"`
2. Opt the language(s) back into the advertised set:
   `export PIPECAT_TTS_KOKORO_EXTRA_LANGS=ja,zh`

The server logs its advertised language set at startup (including a reminder of
any languages left disabled). The opt-in only *re-adds* a language the model
already ships voices for; it cannot advertise one the model lacks. If you set the
env var without installing the package, that language is advertised again and
will fail at synthesis — install first.

See [`tests/smoke/`](../tests/smoke/) for the live end-to-end smoke scripts that
verify this (`just smoke-tone` / `just smoke-kokoro` / `just smoke-multilingual`).

## Kokoro cancellation caveat

Kokoro yields one segment per `\n+` boundary and the cancel flag is only checked
at a segment boundary. The **client-visible** cancel is prompt regardless: a
`response.cancel` is acknowledged with `response.cancelled` in ~1 ms (measured on
Apple Silicon), and no audio follows it. What runs to the segment boundary is the
backend worker / Metal lock: a **long single-segment** commit keeps the lock
until its `generate()` reaches the yield (≈ the full single-segment synthesis
time — a few seconds for a ~1700-char segment, bounded by `drain_timeout_seconds`),
so the *next* commit can't start synthesizing until then. To free the lock sooner
for back-to-back commits, **clients should chunk at sentence/newline boundaries**
for Kokoro. The server's hard guarantee is "no more audio after
`response.cancelled`". (See the dev plan's *Phase 2 measured results* for the full
re-measurement; the earlier "≈ tens of seconds" figure was a bridge-bug artifact.)

## Phonon capabilities and voice selection

`phonon` is `streaming:true`, 24 kHz, `languages: ["en"]`, `max_text_chars: 2000`,
with `default` (the model's own shipped voice) always advertised, except for `phonon-9v`
(nine named voices, no `default`); `voice_count` is
`default` plus the enabled voices that resolved (1 when `PIPECAT_TTS_PHONON_VOICES` is
unset), except `phonon-8m` / `phonon-15m` (always 1) and `phonon-9v` (always 9, whatever
`PIPECAT_TTS_PHONON_VOICES` says). Latency/RTF: see the [profiling results](../scripts/profiling/README.md).

**Keep sentences short.** mlx-audio generates per sentence and never splits inside
one, and the model ends a sentence chunk at about 45 s of audio. Rather than return a
clipped response as a clean completion, the server fails it: a run-on sentence of ~200+
words ends in `response.failed` (`BACKEND_ERROR`, with the generic client message
"backend synthesis failed"; the "a sentence chunk hit the model's ~45 s limit" detail is
in the server log only), after the first ~45 s of audio has already streamed. Measured 2026-10-22 on the
full-precision weights (default voice), one-sentence run-ons of 100 / 160 / 200 / 400 words
returned 24.8 / 36.6 / 45.1 / 45.1 s of audio, so roughly 160 words fit (approximate; it
depends on the words). Punctuated text is unaffected: in the Phase 0 gate
([`phonon_phase0_gate.py`](../tests/smoke/phonon_phase0_gate.py), recorded in the Phonon dev plan's findings) a
2008-character, 376-word commit returned the full 112.4 s.
`max_text_chars` does not guard this, so chunk text at sentence boundaries. The guard is
on only for a pinned model revision with a measured ceiling (the default repo id, the `phonon` /
`phonon-q8` / `phonon-q4` aliases and the small `phonon-8m` / `phonon-15m` / `phonon-9v`
aliases). It starts OFF, with a warning, for an unpinned `--model` (another
repo id or a local path), for a pinned repo or revision without a measured ceiling, and
when the installed mlx-audio lacks the chunk method; the ~45 s ceiling was measured only
on the pinned weights, so such a model can still return a clipped sentence as a clean
completion.

**Quantized weights.** `--model` also accepts three aliases: `phonon` (the pinned
`gradium/phonon-31m-en`, full precision, same as the default), `phonon-q8` and
`phonon-q4`. The quantized aliases convert the same pinned snapshot once (about a
second) and load the result. This lowers memory, disk and load time only; TTFB and RTF
are unchanged. The quality of `phonon-q4` has not been judged by ear; full precision
stays the default. The converted weights are cached under
`$XDG_CACHE_HOME/pipecat-tts-server/phonon/` (default `~/.cache/...`), keyed by pin,
bit width and mlx-audio version, so a pin or mlx-audio change re-converts. A convert
killed mid-run (`kill -9`, power loss) strands a `.<name>.tmp-<pid>-<tid>` sibling
directory; the next start of a quantized alias removes such directories once they are
more than ten minutes old. The server reports the alias you passed as its `model`.

```sh
uv run python -m tts_server serve --backend phonon --model phonon-q8
```

**Small models.** `--model phonon-8m`, `phonon-15m` and `phonon-9v` serve smaller Gradium
checkpoints
([`gradium/phonon-c39ba90f.50`](https://huggingface.co/gradium/phonon-c39ba90f.50), 10.8M
parameters; [`gradium/phonon-e73abf82.50`](https://huggingface.co/gradium/phonon-e73abf82.50),
17.3M; [`gradium/phonon-hda192pw.15`](https://huggingface.co/gradium/phonon-hda192pw.15), 8.3M),
pinned like the 31M and fp only. Things to know:

- **Gated and non-commercial.** All three repos are gated (accept the terms on the model page,
  then `hf auth login` or set `HF_TOKEN` for the account that accepted them; `serve` fails
  with that hint otherwise, and `prefetch` shows Hugging Face's own gated-repo error). The 8m and
  15m weights are CC-BY-NC-4.0; the 9v repo declares no license, so check its terms before
  commercial use. The server logs a warning at start for each.
- **`default` voice only (8m / 15m).** Each of those two repos ships one
  `default-voice.safetensors` (`phonon-9v` ships none: the compat build writes an empty
  placeholder, and it advertises nine named voices instead, below); the 31M voice
  catalog was built for a different speaker space and is not verified against these models, so
  `PIPECAT_TTS_PHONON_VOICES` is ignored for all three. This is a deliberately conservative
  rule, not a model limit: a catalog voice is a speaker latent projected by the model's own
  speaker projection, so advertising one on a model it was not built for would promise audio
  nobody has checked. Enabling them is a decision to take once a catalog voice has been
  verified (intelligibility and speaker identity) against that model. The checkpoints have no speaker encoder, so
  they cannot clone from audio; a precomputed speaker latent in the same format
  (`speaker_wavs`, `[1, 512, 125]`) is the shape a future custom-voice hook would take.
- **Compat shim.** The 8m and 15m configs carry `mimi.decoder_dimension`, which mlx-audio 0.6.x
  cannot load. The 9v config has no `mimi.decoder_dimension` (verified against the pinned
  config, 2026-12): its `voice_name` conditioner, which mlx-audio does not implement, is what
  triggers the shim, and the Mimi section is left flat. `tts_server/backends/phonon_compat.py`
  rewrites the config into a view of the snapshot: the rewritten `config.json` (and, for
  `phonon-9v`, the generated files below) plus a symlink to every other snapshot entry. The
  build patches two mlx-audio spots only while the model loads, and the weight load stays
  strict, so a future mlx-audio change fails loudly instead of loading wrong. Remove the shim
  once mlx-audio supports the config.
  - **Pinned aliases** (`phonon-8m` / `15m` / `9v`) get a cached view at
    `$XDG_CACHE_HOME/pipecat-tts-server/phonon/compat-<sha12>-mlxaudio<ver>-f<format>`
    (`<sha12>` is the first 12 characters of the pinned sha). A Hugging Face snapshot at a
    revision never changes, so the view depends only on the pin, the mlx-audio version and
    the compat format: it is built once, into an empty temp dir, and renamed into place under
    one lock file per cache dir (`.compat.lock`, kept). The build refuses a partial snapshot
    (no weights, no tokenizer, or for 8m / 15m no `default-voice.safetensors`), as Hugging Face
    can return one offline. A snapshot without `config.json` is incomplete too. The check
    names the files mlx-audio 0.6.11 opens, in its order. The tokenizer is the first file
    found of `tokenizer.json` (the lookup table's path for these configs), the config's
    `tokenizer_name`, `tokenizer.model` and `tokenizer.json`. That name must be a relative
    path in normal form inside the snapshot (no `.`, `..` or `//` part). The loader joins it
    as written, so any other form is refused. A tokenizer that would resolve to a file the
    build writes, such as `default-voice.safetensors` in a 9v view, is refused. The default
    voice is a `default.safetensors` in `voices/` or `embeddings/` if one exists, else
    `default-voice.safetensors`. `serve`, `prefetch` and `prefetch --check` run the same
    test, and both prefetch modes report such a snapshot as `cached: false`. The build flushes every file and directory of the view to disk before the
    rename. An error while scanning or flushing fails the build, for example `EIO` or
    `ENOSPC`. Only `EINVAL`, `ENOTSUP`, `EOPNOTSUPP`, `ENOSYS`, `ENOTTY` and `ENODEV` are let through: they mean
    the filesystem cannot flush. After the rename the parent directory is flushed too, best
    effort; a failure there is ignored. A directory at that name is therefore complete and
    is reused as is; a failed or interrupted build publishes nothing. Nothing ever
    deletes, moves or rebuilds a published view (a running server re-reads
    `default-voice.safetensors` through it on every utterance). A superseded view can only come
    from a pin bump, an mlx-audio upgrade or a compat-format bump; it is never deleted
    automatically and is safe to remove by hand (`rm -rf` the old `compat-*` dir under the
    phonon cache dir) while no `phonon-8m` / `phonon-15m` / `phonon-9v` server is running (a
    `phonon-9v` view is about 25 MB). Two Hugging Face caches holding the same pin share the
    one view, which links into the cache that built it by absolute path. If that cache is
    moved or deleted, every later start of that alias fails to load, and nothing rebuilds the
    view. To fix it, delete that one `compat-*` dir; the next start rebuilds it.
  - **An unpinned local `--model <dir>`** holding one of these checkpoints (a leading `~` is
    expanded first, as mlx-audio does) may be edited at any time, so its view is never cached:
    each `serve` process builds a private view in a hidden `.compat-local.tmp-<pid>-<ns>` dir,
    uses it while it runs and removes it on shutdown, at exit, or when its start fails or is
    cancelled. If the supervisor quits while a start is loading, the process exits at once and
    the dir stays until a later start sweeps it. A start cancelled mid-build, mid-load or mid-warmup removes the dir once
    the last startup thread using it ends; no further `close()` is needed. A second start
    without `close()` removes the first start's view. Every dir a view build or a
    quantization creates has mode `0700`, whatever the umask. `prefetch` builds nothing for it. Editing a linked file in place while a server runs is the operator's
    responsibility: the server reads the edited file.
  - **Build safety.** The build writes all of its own files into the empty dir before linking
    any snapshot entry, and a link never overwrites, so it never writes through a snapshot
    symlink or into the Hugging Face blobs. A hostile or ambiguous snapshot fails the build
    (`ValueError`, so `serve` fails loudly): a dangling link, a `weights_name` that is not a
    plain `*.safetensors` basename or collides with a generated file, a snapshot entry whose
    name equals a generated one ignoring case and Unicode normalisation
    (`Default-Voice.safetensors`, `cond`, ...), or, for `phonon-9v`, any top-level
    `*.safetensors` besides the weights file (mlx-audio merges every one in the dir, which would
    bring the `voice_name` tensors back). For `phonon-9v` a snapshot's `voices/` and
    `embeddings/` directories (any case) are not linked: mlx-audio looks a `default` voice up
    there before the generated `default-voice.safetensors`, so one would replace the empty
    prompt for all nine voices. `serve` reads the voice ids from `cond/voice_ids.json`, written
    in the view when its vectors were split, never from the live snapshot config. It reads them
    only from a `cond` dir the build itself wrote. An 8m / 15m view links the snapshot's own
    `cond` entry, if any, and never reads it.
  - **Unusable paths.** A cache root whose path contains `@` or a glob character (`[`, `]`,
    `*`, `?`; `XDG_CACHE_HOME=/Volumes/x@y/cache`) fails `serve` at start with a message naming
    `XDG_CACHE_HOME`, and so does the quantized-model dir under it and an unpinned local
    `--model` path (the message names the path); `prefetch` reports a compat-view path like
    that as a `warning` event, and a quantized-model path like that as an `error`. A voice
    file whose path contains `@` is skipped with a warning (glob characters are fine there:
    mlx-audio opens a voice file as given). mlx-audio 0.6.11 decides whether a voice or the
    view's `default-voice.safetensors` is a `.safetensors` file by looking before the first
    `@`, so every utterance would otherwise fail while warmup only logs, and it finds a model
    dir's weights with `glob` on the unescaped path, so `serve` would report missing weights.
    A snapshot `config.json` that is not a regular file (a FIFO or a directory) fails `serve`
    at start and `prefetch` for a local `--model`. mlx-audio would otherwise open it blocking
    and hang.
  - **Temp dirs.** The stale-temp sweep that covers quantize builds also removes abandoned
    compat build dirs (`.compat-*.tmp-*`) and a crashed server's private view, but skips a dir
    whose process (the pid in its name) is still alive and a dir whose newest entry changed
    within the last 10 minutes (600 s, a chosen value). It checks that pid on its own host
    only, so keep the phonon cache dir host-local. On a cache shared between hosts (e.g.
    NFS), one host can remove a private view that a server on another host still uses.
- **`phonon-9v` has 9 built-in voices instead.** Its voice is a lookup table (not a speaker
  latent), advertised as `reuben`, `sterling`, `russell`, `toby` (male) and `harper`, `tilly`,
  `marlowe`, `brooklyn`, `freya` (female), with no `default`; a client that names no voice gets
  `reuben`. The card declares no license (the server warns at start; check the terms before
  commercial use). Its lookup is a constant vector, so the compat view drops it from the weights,
  precomputes one vector per voice and the backend selects it per utterance under the Metal
  lock. Checked 2026-12-14: male voices measure F0 116-132 Hz, female 171-194 Hz, matching the
  card; four voices transcribe back at word similarity 1.00. It cannot import custom voices.
- **Same 45 s chunk ceiling** as the 31M (measured 564 frames for both, 2026-12-14), so the
  truncation guard is on, with the same chunk-at-sentence-boundaries advice.
- **Measured 2026-12-14** (M4 Max, mlx-audio 0.6.11, one 5-6 s utterance through the server;
  transcribed back with parakeet): 8m RTF ~0.13 / 15m ~0.06 / 31M ~0.06, all three
  intelligible (word similarity 1.00 for 15m and 31M, 0.94 for 8m, which misheard "Phonon").
  Not judged by ear; a first-call figure, not a benchmark.

Extra voices are chosen **ahead of time by the operator** with the server env var
`PIPECAT_TTS_PHONON_VOICES` (comma-separated catalog slugs, e.g.
`zoey,juniper`; no CLI flag). Only listed voices are downloaded (one file
each) and advertised; an unknown or unfetchable slug is warned about and skipped,
and a client asking for a skipped voice gets `invalid_config`. A resolved voice file
must be an absolute, existing `.safetensors` path (no `@`) or it is skipped the same
way. For a launchd agent,
export it when running `just tts-install phonon` (it is validated and baked into
the plist). The catalog is 102 voices (en/fr/de/es/pt; the model is English, so
non-English voices log a warning):

```sh
uv run python -m tts_server voices                  # slug, lang, enabled, cached (? = unknown, no huggingface_hub)
uv run python -m tts_server voices --language en
uv run python -m tts_server voices --refresh        # diff live voices.jsonl (added/removed/changed, duplicate/invalid slugs); changes nothing
PIPECAT_TTS_PHONON_VOICES=zoey,juniper just smoke-phonon
```

## Voxtral TTS capabilities (as shipped)

`streaming:true` sub-segment streamer (native `stream`/`streaming_interval`,
locked to 0.3 s — measured TTFB 0.395 s, see the dev-plan Findings). Verified
against mlx-community/Voxtral-4B-TTS-2603-mlx-bf16 (mlx-audio 0.4.4):

| Field | Value | Note |
|---|---|---|
| rate | **24000** | from `server.hello.audio.rate`, read from `model.sample_rate` |
| `streaming` | `true` | genuine sub-segment streaming; client MAY pass larger text |
| `binary_audio` | `false` | base64-in-JSON for v1 |
| `text_formats` | `["plain"]` | ssml/ipa not supported |
| `languages` | `["en","fr","es","de","it","pt","nl","ar","hi"]` | from the 20 voice presets; language is selected by the voice preset (no `lang_code` kwarg) |
| `voice_count` | `20` | full list via `status` (e.g. `casual_male`, `fr_female`) |
| `extras` | `["temperature","top_k","top_p"]` | Voxtral's effective sampling kwargs (`ref_audio` is absent → no cloning; `streaming_interval` is backend config, not advertised) |
| `ideal_words` | `40` | soft target; client rounds up to a sentence boundary |
| `max_text_chars` | `2000` | hard server cap |

## Pocket TTS capabilities (as shipped)

`streaming:true` sub-segment streamer and **fast** (RTF ≈ 0.05–0.13× on-host).
The voice-cloning channel (`ref_audio`) and undocumented `frames_after_eos` are
**deliberately unwired** (decision #2 — no cloning in v1). Verified against
mlx-community/pocket-tts (mlx-audio 0.4.4):

| Field | Value | Note |
|---|---|---|
| rate | **24000** | from `server.hello.audio.rate`, read from `model.sample_rate` |
| `streaming` | `true` | genuine sub-segment streaming |
| `binary_audio` | `false` | base64-in-JSON for v1 |
| `text_formats` | `["plain"]` | ssml/ipa not supported |
| `languages` | `["en"]` | English verified on-host (Pocket has no `lang_code` kwarg) |
| `voice_count` | `8` | `alba`, `marius`, `javert`, `jean`, `fantine`, `cosette`, `eponine`, `azelma` (via `status`) |
| `extras` | `["temperature"]` | Pocket's only effective sampling kwarg (`ref_audio`/`frames_after_eos` never advertised; `streaming_interval` is backend config) |
| `ideal_words` | `40` | soft target; client rounds up to a sentence boundary |
| `max_text_chars` | `2000` | hard server cap |

## dia capabilities (as shipped)

A multi-speaker **dialogue** backend, `streaming:false` and segment-level
(`split_pattern='\n'`, like Kokoro). Speakers are addressed **purely in-text** via
`[S1]`/`[S2]` tags inside an ordinary `plain` payload — the server forwards the
buffer untouched and never parses the tags. There is **no voice concept**
(`voice_count: 0`): a supplied `voice` is accepted by the server and structurally
ignored by the backend. No voice cloning (`ref_audio`/`ref_text` left unwired,
decision #2). Verified against mlx-community/Dia-1.6B-fp16 (mlx-audio 0.4.4):

| Field | Value | Note |
|---|---|---|
| rate | **44100** | from `server.hello.audio.rate`, read from `model.sample_rate` (NOT 24000) |
| `streaming` | `false` | no sub-segment streaming; each `\n`-separated turn streams as it completes |
| `binary_audio` | `false` | base64-in-JSON for v1 |
| `text_formats` | `["plain"]` | dialogue `[S1]`/`[S2]` tags ride **inside** plain text (see [in-text tag dialects](protocol.md#in-text-tag-dialects)) |
| `languages` | `["en"]` | English verified on-host |
| `voice_count` | `0` | no enumerable voices; speakers are in-text `[S1]`/`[S2]` tags |
| `extras` | `["temperature","top_p"]` | dia's effective sampling kwargs (`ref_audio`/`ref_text` never advertised — no cloning) |
| `ideal_words` | `40` | soft target; client rounds up to a sentence boundary |
| `max_text_chars` | `2000` | hard server cap |

> **A commit is the unit of coherence.** dia is autoregressive *within* a single
> commit (every turn conditions on the others) but **stateless across commits**
> (context resets at the boundary). Committing the whole dialogue at once maximises
> cross-turn coherence; incremental commits lower latency at the cost of a coherence
> reset per commit (both are supported). Never split a single `[S1]…` turn across
> two commits. See the dev plan's *Resolved design decisions* #3.

## dia cancellation caveat

dia (like Kokoro) yields one segment per `\n` boundary and the cancel flag is
only checked at a segment boundary. The **client-visible** cancel is prompt
regardless: a `response.cancel` is acknowledged with `response.cancelled` in
~1 ms and no audio follows it. What runs to the segment boundary is the backend
worker / Metal lock: because dia decodes at **RTF ≈ 2.0** (≈ 2× slower than real
time — a model floor, not server overhead), a **long single-segment** commit
holds the lock until its `generate()` reaches the yield (which can be tens of
seconds for a full turn, bounded by `drain_timeout_seconds`), so the *next*
commit can't start synthesizing until then. To free the lock sooner for
back-to-back commits, **chunk at sentence/newline boundaries** — incremental
commits also shorten the first-segment generate that dominates TTFB. The
server's hard guarantee is "no more audio after `response.cancelled`". (See
the [profiling results](../scripts/profiling/README.md) for measured RTF and per-segment latency.)

## Qwen3-TTS capabilities (as shipped)

A genuine sub-segment streamer (native `stream=True`, ~0.4 s of audio per chunk).
The default model is the **CustomVoice** variant, which REQUIRES a speaker: when
the client sends no `voice`, the backend injects **`ryan`**. The `Base` variant
(`--model mlx-community/Qwen3-TTS-12Hz-0.6B-Base-bf16`) has no speakers
(`voice_count: 0`); any supplied `voice` is accepted by the server and discarded
by the backend (speaker-unconditioned output, dia-style). No voice cloning or
`instruct` styling (never wired). Verified against
mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-bf16 (mlx-audio 0.4.4):

| Field | Value | Note |
|---|---|---|
| rate | **24000** | from `server.hello.audio.rate`, read from `model.sample_rate` |
| `streaming` | `true` | native sub-segment streaming (~5 codec tokens ≈ 0.4 s per chunk; TTFB ~0.13 s) |
| `binary_audio` | `false` | base64-in-JSON for v1 |
| `text_formats` | `["plain"]` | |
| `languages` | dynamic | model-native FULL-WORD codes (`"english"`, `"chinese"`, …, plus `"auto"`) — NOT ISO 639-1; consult `capabilities.languages` before sending `language` |
| `voice_count` | `9` | CustomVoice speakers, all-lowercase (`ryan`, `aiden`, `serena`, …); `0` on Base |
| `extras` | `["temperature","top_k","top_p"]` | cloning/style/control kwargs are actively filtered, never advertised |
| `ideal_words` | `40` | soft target; client rounds up to a sentence boundary |
| `max_text_chars` | **`800`** | hard server cap — LOWER than the siblings' 2000 (see below) |

> **A whole commit renders as ONE generation** — `generate_custom_voice()` has no
> `\n` splitting, and mlx-audio's `max_tokens=4096` single-generation ceiling
> (≈328 s of audio) truncates SILENTLY when hit. Degenerate/repetitive text can
> pace as badly as ~0.19 s of audio per character, so the 800-char cap keeps the
> worst case at ~2x margin under the ceiling; the backend also counts codec
> tokens per generation segment and, if the ceiling is ever reached, FAILS the
> response (`response.failed` with `BACKEND_ERROR`) rather than completing with
> silently missing audio. Commit shorter chunks for long content.

## fish_tts capabilities (as shipped)

A `streaming:false`, segment-level backend (mirrors the `dia` template). The server
calls `generate(stream=False)`, so every commit's batches drain through the same
non-streaming bridge. mlx-audio 0.6.11's `generate(stream=True)` does yield chunks,
but this backend has not adopted it; only `batch_generate(stream=True)` still raises. There is **no voice
concept** (`voice_count: 0`): Fish's `generate()` deletes its `voice` parameter
unconditionally, so a supplied `voice` is accepted by the server and structurally
discarded by the backend — even more absolute than `dia`'s discard, since Fish
never even inspects the value. No voice cloning (`ref_audio`/`ref_text` left
unwired, decision #2 — the **"Option A accepted cost"**: the WS protocol has no
reference-audio transport, so this is out of scope, not merely unwired by
convenience). Verified against mlx-community/fish-audio-s2-pro (mlx-audio 0.4.4,
Phase 0 gate):

| Field | Value | Note |
|---|---|---|
| rate | **44100** | from `server.hello.audio.rate`, read from `model.sample_rate` (NOT 24000, matches `dia`) |
| `streaming` | `false` | segment-level; one `GenerationResult` per text batch |
| `binary_audio` | `false` | base64-in-JSON for v1 |
| `text_formats` | `["plain"]` | `<\|speaker:N\|>` and `[tag]` markup ride **inside** plain text (see [in-text tag dialects](protocol.md#in-text-tag-dialects)) |
| `languages` | 38-language static list (`en`, `zh`, `ja`, `ko`, `es`, …) | from the upstream model card (Phase 0 Q6); no `language` kwarg exists in `generate()`'s signature |
| `voice_count` | `0` | no enumerable voices; speakers (if any) are addressed via in-text `<|speaker:N|>` tags |
| `extras` | `["temperature","top_k","top_p","instruct"]` | fish's effective sampling kwargs, plus `instruct` — the first backend to advertise a string-typed style-control extra (`ref_audio`/`ref_text` never advertised — no cloning) |
| `ideal_words` | `40` | soft target; client rounds up to a sentence boundary |
| `max_text_chars` | **`500`** | hard server cap — well below kokoro/voxtral_tts/pocket_tts/dia's 2000 (qwen3_tts has an 800-character cap); derived from Phase 0's per-batch token-ceiling calibration, not from license class — a truncation tripwire (`FishTruncationError` → `response.failed`/`BACKEND_ERROR`) also guards the real per-batch token ceiling (see the dev plan Findings for the calibration) |

**Multi-speaker tag syntax — `<|speaker:N|>` — is NOT `dia`'s `[S1]`/`[S2]`
syntax.** A caller must pick the right dialect for the backend it targets; the
server cannot disambiguate or reject a wrong-dialect tag (same "Option A
accepted cost" as `dia` — e.g. a fish `<|speaker:1|>` tag sent to Kokoro would be
read aloud literally, not interpreted). Example:

```text
<|speaker:0|>Hello, how are you today?
<|speaker:1|>I'm doing well, thanks for asking!
```

**Mixed-input rejection:** untagged prose preceding the *first* `<|speaker:N|>` tag
would otherwise be silently dropped by the model's own text-splitting logic. The
server rejects it at commit time instead, with `error {code: "invalid_config"}` —
don't mix an untagged lead-in with tagged turns in the same commit; the commit
will fail with a clear error rather than silently losing the lead-in.

**Cross-batch context sharing:** consecutive `<|speaker:N|>`-tagged turns within
one committed utterance share generation context — each batch's prompt includes
the previous batch's audio codes, so a caller composing multi-turn tagged text
should expect that context-sharing, not independent per-turn generation
(Phase 0 gate Q1, confirmed on this machine).

**Inline `[tag]` emotion/expression markup** is free-form bracketed text,
accepted anywhere in the payload without server-side validation. The example
vocabulary below is the same 34 example tags from the installed mlx-audio
package's `fish_qwen3_omni/README.md` ("Fine-Grained Inline Control" section,
regrouped thematically here rather than kept in upstream's original order) — the source
itself frames these as *"Examples include"* free-form textual descriptions for
open-ended expression control, i.e. the mechanism is open-ended and other
bracketed descriptions may also work, untested:

`[pause]` `[short pause]` `[emphasis]` `[laughing]` `[laughing tone]`
`[chuckle]` `[chuckling]` `[tsk]` `[singing]` `[excited]` `[excited tone]`
`[interrupting]` `[volume up]` `[volume down]` `[loud]` `[low volume]`
`[low voice]` `[echo]` `[angry]` `[sigh]` `[whisper]` `[screaming]`
`[shouting]` `[surprised]` `[shocked]` `[delight]` `[sad]` `[moaning]`
`[exhale]` `[inhale]` `[panting]` `[audience laughter]` `[with strong accent]`
`[clearing throat]`

For the authoritative, potentially-more-current reference (Fish Audio may add
more tags upstream), see the
[`mlx-community/fish-audio-s2-pro` model card](https://huggingface.co/mlx-community/fish-audio-s2-pro)
and Fish Audio's own S2 Pro documentation. As with `dia`'s `[S1]`/`[S2]` tags,
these are plain substrings the server never parses (**"Option A accepted
cost"**): a fish-dialect tag sent to a non-fish backend is read aloud literally,
not interpreted.

**`instruct` is a separate style-control surface**, not an in-text tag — it is
a plain string request extra (see the `extras` table row above), validated to
be a non-oversized `str`; an oversized or non-`str` `instruct` is **rejected**,
never silently clamped or truncated (unlike `temperature`/`top_p`/`top_k`,
where any in-range value is still a valid sample knob — a truncated
instruction would silently change what the model is told to do). An
empty-or-whitespace-only `instruct` is **valid**, not rejected — it is
silently coerced to `None` and omitted from the forwarded extras, the same
"unset extra" convention as leaving `instruct` out entirely. **The precedence
between `instruct` and an in-text
`[tag]` when they conflict is undefined and model-determined** — the server
performs no arbitration and forwards both unmodified apart from
whitespace-stripping of `instruct`; this is untested, do not assume one
overrides the other without observing actual model output.
