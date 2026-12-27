"""Phonon TTS backend (Gradium ``phonon-31m-en`` via mlx-audio's ``pocket_tts``).

Phonon has no mlx-audio module of its own: its checkpoint (``flow_lm`` + ``mimi``
keys, no ``model_type``) routes to ``mlx_audio.tts.models.pocket_tts``. Like Pocket
it is a genuine ``streaming:true`` sub-segment streamer, and its ``generate()``
carries ``ref_audio`` / ``frames_after_eos`` which this backend leaves UNWIRED
(decision #2: no cloning; the 31M has no speaker encoder anyway).

Lazy-imports ``mlx_audio`` / ``huggingface_hub`` INSIDE the module-level seams
(``_snapshot_download`` / ``_load_model`` / ``_download_voice``) — never at module
load (the lean-base invariant). Lean tests patch those seams to exercise
``start()`` without mlx.

Revision pin: HF HEAD of the model repo sets ``model_type: gradium_phonon_tts``,
which mlx-audio 0.6.1 could not load (0.6.12 can; the pin stays because the chunk ceiling
was measured on it). A repo in ``_REVISION_PINS`` is therefore
fetched with ``snapshot_download(revision=<sha>)`` and loaded from the returned
local path; there is NO fallback to HEAD (an unreachable pin is a startup error).
A model with no pin entry (another repo id, or an absolute local snapshot path --
also the recovery path if the sha disappears) loads as given with a warning, and
without the ~45 s chunk tripwire (its ceiling is measured only for the pinned model).

Quantized weights: ``--model phonon`` (fp, same as the default), ``phonon-q8`` and
``phonon-q4`` are aliases (``_MODEL_ALIASES``). A quantized alias fetches the same
pinned snapshot, then converts it ONCE with mlx-audio's ``pocket_tts`` ``convert()``
into a cache dir keyed by pin sha / bits / group size / mlx-audio version
(``_quantized_dir``) and loads that. Saves memory / disk / load time, not TTFB/RTF.
The reported ``model`` stays the alias string the operator passed.

Small checkpoints: ``--model phonon-6.8m`` / ``phonon-13.3m`` (``gradium/phonon-6.8m-en`` /
``phonon-13.3m-en``; gated, CC-BY-NC-4.0, fp only, ``default`` voice only) and
``phonon-4.5m`` (``gradium/phonon-4.5m-en-9voices``; gated, CC-BY-NC-4.0, fp only, nine named
voices from the model's own lookup table). All three load natively from pinned
snapshot paths, like the 31M.

Voices: ``default`` (the model's shipped voice; ``voice`` kwarg omitted) plus the
operator-enabled catalog voices (``PIPECAT_TTS_PHONON_VOICES``, comma-separated
slugs), except the small checkpoints (above), which advertise their own voices only.
Only enabled voices are downloaded (one file each, pinned voices sha) and
advertised; an unknown or unfetchable enabled voice is warned about and skipped
(Kokoro-style soft failure), never substituted. ``generate(voice=...)`` only ever
receives an absolute local ``.safetensors`` path resolved here -- no client
string, ``hf://`` URL or bare name reaches it. The one exception is a model with a built-in
voice table (``phonon-4.5m``): ``generate(voice=<name>)`` receives one of that table's own
names, taken from the loaded model, never from the client.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from ..backend import TTSStream
from . import phonon_voices
from ._bridge_stream import BridgedStream
from ._extras_util import (
    TEMPERATURE_MAX,
    TEMPERATURE_MIN,
    coerce_temperature,
    merge_extras,
    validate_extras,
)
from ._introspect_util import verify_generate_signature
from ._stream_util import SynthesisWorker

logger = logging.getLogger("tts_server.backends.phonon")

DEFAULT_PHONON_MODEL = "gradium/phonon-31m-en"

# Repo ids of the small checkpoints (see "Small checkpoints" above).
PHONON_4_5M_MODEL = "gradium/phonon-4.5m-en-9voices"
PHONON_6_8M_MODEL = "gradium/phonon-6.8m-en"
PHONON_13_3M_MODEL = "gradium/phonon-13.3m-en"

# Per-repo revision pin table {repo_id: full 40-char sha} (Phase 0 Q1/Q2).
_REVISION_PINS: dict[str, str] = {
    DEFAULT_PHONON_MODEL: "52433c46975bfa13144c56204c9f4ee1c5b148aa",
    PHONON_4_5M_MODEL: "36894c6cb669fb9ee6cd6c733a019f0263dd7962",
    PHONON_6_8M_MODEL: "eaeeb489e98d5e6f22cff7cfd5c6d47ca3589b7f",
    PHONON_13_3M_MODEL: "69ad221909af44d07c33103d381fa853b632d3d7",
}

# Small checkpoints: gated on the Hub (accept the terms with the HF account whose token the
# server uses) and CC-BY-NC-4.0 (non-commercial). A pinned small repo never advertises the
# 31M voice catalog (built for another speaker space, not verified against them; rationale:
# docs/backends.md, "Small models"): ``phonon-6.8m`` / ``phonon-13.3m`` advertise ``default``
# only, ``phonon-4.5m`` the nine voices of its own lookup table.
_SMALL_REPOS = frozenset({PHONON_4_5M_MODEL, PHONON_6_8M_MODEL, PHONON_13_3M_MODEL})


def _pin_for(model_id: str) -> tuple[str, str] | None:
    """``(canonical_repo_id, sha)`` for a pinned repo, else ``None``. The key is
    normalised (strip, trailing slashes, casefold) for this lookup ONLY, so
    ``Gradium/phonon-31m-en`` / ``gradium/phonon-31m-en/`` cannot bypass the pin;
    local paths and unknown repos still miss and load as given."""
    key = model_id.strip().rstrip("/").casefold()
    for repo, sha in _REVISION_PINS.items():
        if repo.casefold() == key:
            return repo, sha
    return None


# Operator-facing ``--model`` aliases: alias -> (repo_id, quantization bits | None).
# A small explicit table on purpose; arbitrary ``-qN`` suffixes are NOT parsed.
_MODEL_ALIASES: dict[str, tuple[str, int | None]] = {
    "phonon": (DEFAULT_PHONON_MODEL, None),
    "phonon-q8": (DEFAULT_PHONON_MODEL, 8),
    "phonon-q4": (DEFAULT_PHONON_MODEL, 4),
    "phonon-4.5m": (PHONON_4_5M_MODEL, None),
    "phonon-6.8m": (PHONON_6_8M_MODEL, None),
    "phonon-13.3m": (PHONON_13_3M_MODEL, None),
}

# Quantization group size handed to convert() (part of the quantized-dir key).
Q_GROUP_SIZE = 32


def _alias_for(model_id: str) -> tuple[str, int | None] | None:
    """``(repo_id, bits)`` for a Phonon alias (strip + casefold), else ``None``."""
    return _MODEL_ALIASES.get(model_id.strip().casefold())


def _resolve_pin(model_id: str) -> tuple[tuple[str, str] | None, int | None]:
    """``(pin, bits)`` for ``model_id``: an alias maps to its repo's pin plus its
    quantization bits; anything else is looked up directly. Shared by ``start()``
    and ``prefetch`` so both fetch exactly the same revision."""
    alias = _alias_for(model_id)
    if alias is not None:
        repo_id, bits = alias
        return _pin_for(repo_id), bits
    return _pin_for(model_id), None


def _cache_root() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME")
    return Path(xdg) if xdg else Path.home() / ".cache"


def _mlx_audio_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("mlx-audio")
    except PackageNotFoundError:
        return "unknown"


def _phonon_cache() -> Path:
    """The dir holding quantized models and their temp dirs."""
    return _cache_root() / "pipecat-tts-server" / "phonon"


def _quantized_dir(sha: str, bits: int) -> Path:
    """Cache dir for one (pin, bits, group size, mlx-audio version) combination, so
    a pin bump or an mlx-audio upgrade lands in a fresh dir instead of stale weights."""
    key = f"{sha[:12]}-q{bits}-g{Q_GROUP_SIZE}-mlxaudio{_mlx_audio_version()}"
    return _phonon_cache() / key


# Mirrors mlx_audio.utils.DEFAULT_ALLOW_PATTERNS (verified in Phase 0 Q2); skips
# the two ``.gguf`` files MLX cannot load.
ALLOW_PATTERNS = [
    "*.json",
    "*.safetensors",
    "*.py",
    "*.model",
    "*.tiktoken",
    "*.txt",
    "*.jinja",
    "*.jsonl",
    "*.yaml",
    "*.npz",
    "*.pth",
]

VOICES_ENV = "PIPECAT_TTS_PHONON_VOICES"

# Params generate() accepts that this backend MUST NEVER forward (no cloning).
_FORBIDDEN_GENERATE_KWARGS = ("ref_audio", "frames_after_eos")

# Locked at 0.3 s (Phase 0 Q5: lowest TTFB, zero continuity violations).
_STREAMING_INTERVAL = 0.3
_BRIDGE_MAXSIZE = 32

# Chosen defaults, not model facts (pocket_tts values; Phase 0 Q8 saw no
# truncation to 5161 chars of PUNCTUATED text). mlx-audio generates per sentence chunk
# and never splits inside a sentence, and the model ends a chunk at ~45 s of audio
# (measured 2026-10-22: run-on sentences of 200/300/400 words all stop at 564 frames,
# EOS at step 562, with no error and a normal completion; ~160 words still fit at
# 36.6 s). ``max_text_chars`` does not protect against it; the chunk tripwire below does
# (pinned model with a measured ceiling).
_IDEAL_WORDS = 40
_MAX_TEXT_CHARS = 2000

# Chunk tripwire: a chunk that yields this many 80 ms frames (560 = 44.8 s at the model's
# 12.5 Hz) ended at the model's ~45 s limit rather than on its own sentence end, so its
# tail audio was cut. Measured 564 frames for fp/q8/q4 x default/zoey (2026-10-22).
# Keyed by the exact ``(repo, sha)`` it was measured on, separately from ``_REVISION_PINS``
# (a loader table): ``start()`` installs the tripwire only when the pin it resolved
# ALSO has a measured ceiling here, so pinning a new repo for loader reasons, or bumping
# an existing repo's pin sha, never switches on an unmeasured ceiling. A new repo or a
# new revision needs its own measurement before it gets an entry.
# The sha is spelled out (not read from ``_REVISION_PINS``) on purpose: a pin bump must
# not silently carry the old revision's measurement.
_DEFAULT_CEILING_KEY = (DEFAULT_PHONON_MODEL, "52433c46975bfa13144c56204c9f4ee1c5b148aa")
# phonon-4.5m / 6.8m / 13.3m: run-on sentences of 200 and 400 words both stop at 564 frames
# (45.1 s), same as the 31M (measured 2026-12-15 on mlx-audio 0.6.12).
_CHUNK_FRAMES_CEILINGS: dict[tuple[str, str], int] = {
    _DEFAULT_CEILING_KEY: 560,
    (PHONON_4_5M_MODEL, "36894c6cb669fb9ee6cd6c733a019f0263dd7962"): 560,
    (PHONON_6_8M_MODEL, "eaeeb489e98d5e6f22cff7cfd5c6d47ca3589b7f"): 560,
    (PHONON_13_3M_MODEL, "69ad221909af44d07c33103d381fa853b632d3d7"): 560,
}
_CHUNK_FRAMES_CEILING = _CHUNK_FRAMES_CEILINGS[_DEFAULT_CEILING_KEY]

_TEMPERATURE_MIN = TEMPERATURE_MIN
_TEMPERATURE_MAX = TEMPERATURE_MAX
_coerce_temperature = coerce_temperature

_EXTRA_COERCERS = {"temperature": _coerce_temperature}
_PHONON_EXTRAS = list(_EXTRA_COERCERS)

_STATIC_LANGUAGES = ["en"]


# --- Module-level patchable seams (lazy heavy imports inside each) -------------


def _snapshot_download(repo_id: str, revision: str) -> str:
    """Fetch ``repo_id`` at exactly ``revision`` and return the local snapshot dir."""
    from huggingface_hub import snapshot_download  # type: ignore

    try:
        return str(snapshot_download(repo_id, revision=revision, allow_patterns=ALLOW_PATTERNS))
    except Exception as exc:  # noqa: BLE001 - re-raised with a hint for gated repos
        if any(cls.__name__ == "GatedRepoError" for cls in type(exc).__mro__):
            raise RuntimeError(
                f"phonon: {repo_id} is a gated Hugging Face repo: accept its terms on the "
                "model page and log in with that account (`hf auth login`, or set HF_TOKEN) "
                f"before starting the server ({exc})"
            ) from exc
        raise


def _quantize(snapshot_path: str, dest: str, bits: int) -> None:
    """Quantize the snapshot at ``snapshot_path`` into ``dest`` (mlx-audio's
    pocket_tts converter; the repo's prebuilt ``.gguf`` files do not load in MLX)."""
    from mlx_audio.tts.models.pocket_tts.convert import convert  # type: ignore

    convert(snapshot_path, dest, quantize=True, q_bits=bits, q_group_size=Q_GROUP_SIZE)


# ``_ensure_quantized`` builds into ``.<final>.tmp-<pid>-<tid>`` and renames it into place, so a
# crash (kill -9, power loss) mid-build strands only that sibling dir.
# A dir whose embedded pid is still alive is never swept (a Mac asleep for minutes in the middle
# of a convert leaves a live build looking old). Otherwise age decides. 600 s is a chosen value,
# not a measured one: a convert takes seconds (a few minutes at worst), so a 10-minute-old dir of
# a dead pid is taken to belong to no live build. The pid is not trusted further: across hosts
# sharing a home directory it looks dead (age decides) and after pid reuse it looks alive (the
# dir waits for the reused pid to exit). Kept short because a convert that is killed on every
# start (launchd restarts it every 10 s) strands one ~60 MB dir per start, and this age bounds
# how many pile up.
_STALE_TMP_RE = re.compile(r"\..+\.tmp-(\d+)-\d+")  # ``.<final>.tmp-<pid>-<tid>``
_STALE_TMP_AGE_S = 600.0


def _newest_mtime(path: str) -> float:
    newest = os.stat(path).st_mtime
    with os.scandir(path) as it:
        for entry in it:
            newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
    return newest


def _pid_alive(pid: int) -> bool:
    """Whether process ``pid`` exists on this host (``kill(pid, 0)``; a process we may not
    signal still counts as alive)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (ProcessLookupError, OverflowError, OSError):
        return False
    return True


def _sweep_stale_tmp(parent: Path, max_age_s: float = _STALE_TMP_AGE_S) -> None:
    """Best-effort removal of orphaned quantize temp dirs under ``parent``. Only real (non-symlink) directories named exactly
    ``.<name>.tmp-<int>-<int>`` whose pid is not alive and whose newest mtime is older than
    ``max_age_s`` go; any error leaves the entry in place."""
    try:
        entries = list(os.scandir(parent))
    except OSError:
        return
    now = time.time()
    for entry in entries:
        try:
            match = _STALE_TMP_RE.fullmatch(entry.name)
            if not match or entry.is_symlink():
                continue
            if not entry.is_dir(follow_symlinks=False):
                continue
            if _pid_alive(int(match.group(1))):
                continue
            if now - _newest_mtime(entry.path) <= max_age_s:
                continue
            logger.info("phonon: removing stale quantize temp dir %s", entry.path)
            shutil.rmtree(entry.path, ignore_errors=True)
        except OSError:
            continue


def _ensure_quantized(snapshot_path: str, sha: str, bits: int) -> str:
    """Return a complete quantized dir, building it if absent. Crash-safe: convert
    into a sibling temp dir, then atomically rename; a dir that already exists (a
    prior run or a concurrent start) is reused without converting. Any failure
    removes the temp dir, leaves no final dir and propagates (no fp fallback)."""
    final = _quantized_dir(sha, bits)
    _require_loader_path(str(final), "the quantized model path", _FIX_XDG)
    _sweep_stale_tmp(final.parent)
    if final.is_dir():
        return str(final)
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = final.parent / f".{final.name}.tmp-{os.getpid()}-{threading.get_ident()}"
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        _quantize(snapshot_path, str(tmp), bits)
        try:
            os.rename(tmp, final)
        except OSError:
            if not final.is_dir():  # not a lost race: a real failure
                raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return str(final)


def _load_model(path: str) -> Any:
    from mlx_audio.tts.utils import load  # type: ignore

    return load(path, lazy=False, strict=True)


def _local_model_path(model_id: str) -> str:
    """``model_id`` with a leading ``~`` expanded, as mlx-audio's ``get_model_path`` does
    before it looks for a local snapshot. The ONE place a model id becomes a local snapshot
    path here, so ``start()`` and the prefetch hooks all see the path mlx-audio would load. An HF
    repo id is returned unchanged."""
    return os.path.expanduser(model_id)


# Characters mlx-audio's weight discovery (``glob.glob(str(model_path / "*.safetensors"))``,
# mlx_audio/utils.py) would read as a pattern instead of as part of the directory name. Only a
# model dir is globbed; a voice file path is opened as given.
_GLOB_CHARS = "[]*?"

# The "fix" half of the refusal message, by where the path comes from.
_FIX_XDG = "point XDG_CACHE_HOME (or HOME) at"
_FIX_HF = "point HF_HUB_CACHE (or HF_HOME) at"
_FIX_LOCAL = "move the model to"


def _loader_path_problem(path: str, *, model_dir: bool = True) -> str | None:
    """Why mlx-audio cannot load a model dir (``model_dir``) or a voice file from ``path``, or
    ``None`` if it can. Two ways: an ``@``, for both (pocket_tts decides whether a voice path is
    a ``.safetensors`` file with ``str(path).split("@")[0].endswith(".safetensors")`` and reads
    the model dir's ``default-voice.safetensors`` that way, so with '@' anywhere in the path it
    decodes the file as audio and EVERY utterance fails; warmup only logs), and, for a model dir
    only, a glob character, which breaks the unescaped ``glob`` over the weights (``serve``
    reports missing weights although ``prefetch`` built the view)."""
    if "@" in path:
        return "contains '@', which mlx-audio's default-voice loader cannot handle"
    bad = sorted({c for c in path if c in _GLOB_CHARS}) if model_dir else []
    if bad:
        return (
            f"contains the glob character(s) {' '.join(bad)}, which break mlx-audio's weight "
            "discovery"
        )
    return None


def _path_fix(fix: str, *, model_dir: bool = True) -> str:
    """The remedy half of a ``_loader_path_problem`` message: ``fix`` plus the characters to
    avoid, derived from the same rule."""
    avoid = f"'@' or any of {' '.join(_GLOB_CHARS)}" if model_dir else "'@'"
    return f"{fix} a path without {avoid}"


def _require_loader_path(path: str, what: str, fix: str) -> None:
    """``RuntimeError`` naming ``what`` (and the ``_FIX_*`` remedy) if mlx-audio cannot load a
    model from the dir ``path``: refuse at start, not at the first request."""
    problem = _loader_path_problem(path)
    if problem is not None:
        raise RuntimeError(f"phonon: {what} {path!r} {problem}; {_path_fix(fix)}")


def _download_voice(
    repo_id: str,
    filename: str,
    revision: str,
    *,
    local_files_only: bool,
    cache_dir: str | None = None,
) -> str:
    """Fetch one voice file; with ``local_files_only`` a cache miss raises.
    ``cache_dir`` redirects the fetch away from the shared HF cache (used by
    ``voices --refresh`` so a live look never writes into the operator's cache)."""
    from huggingface_hub import hf_hub_download  # type: ignore

    return str(
        hf_hub_download(
            repo_id,
            filename,
            revision=revision,
            local_files_only=local_files_only,
            cache_dir=cache_dir,
        )
    )


class PhononTruncationError(RuntimeError):
    """One sentence chunk hit the model's ~45 s limit and its audio was cut off."""


def _make_truncation_error(frames: int) -> PhononTruncationError:
    return PhononTruncationError(
        f"phonon: a sentence chunk hit the model's ~45 s limit ({frames} frames, "
        f"{frames / 12.5:.1f} s) — its audio was silently truncated; failing the "
        "response instead of reporting a clean completion (split the text into "
        "shorter sentences)"
    )


def _cap_chunk_frames(chunk_fn, ceiling: int, make_error):
    """Wrap a per-chunk generator function: pass every frame through unchanged, and once
    the chunk is exhausted raise ``make_error(frames)`` if it yielded ``ceiling`` or more.
    Counted PER CALL (one call per sentence chunk), never summed across chunks. Frames
    already yielded stay yielded; an early close (barge-in) never raises."""

    def wrapped(*args, **kwargs):
        frames = 0
        # The accelerated decoder drains pending work when its iterator closes.
        with closing(chunk_fn(*args, **kwargs)) as decoder:
            for frame in decoder:
                frames += 1
                yield frame
        if frames >= ceiling:
            raise make_error(frames)

    wrapped._phonon_tripwire = True  # type: ignore[attr-defined]
    return wrapped


def _install_chunk_tripwire(model: Any, ceiling: int) -> bool:
    """Wrap the decoder that yields individual codec frames for one sentence.

    MLX-Audio 0.6.13 routes both accelerated and fallback decoding through
    ``_decode_sentence``. The earlier decoder used ``_generate_audio_stream_short_text``.
    """
    for name in ("_decode_sentence", "_generate_audio_stream_short_text"):
        decode = getattr(model, name, None)
        if decode is not None:
            if not getattr(decode, "_phonon_tripwire", False):
                setattr(model, name, _cap_chunk_frames(decode, ceiling, _make_truncation_error))
            return True
    return False


class _PhononStream(BridgedStream):
    """Adapts one Phonon utterance to ``TTSStream``. ``voice`` is either ``None``
    (default voice -> kwarg omitted), an absolute local ``.safetensors`` path resolved by the
    backend, or (a model with a built-in voice table) one of that table's own names;
    ``ref_audio``/``frames_after_eos`` are never added."""

    def __init__(
        self,
        *,
        model: Any,
        voice: str | None,
        extras: dict[str, Any],
        metal_lock: threading.Lock,
        worker: SynthesisWorker,
    ) -> None:
        super().__init__(metal_lock=metal_lock, bridge_maxsize=_BRIDGE_MAXSIZE, worker=worker)
        self._model = model
        self._voice = voice
        self._extras = extras

    def _gen_factory(self):
        kwargs: dict[str, Any] = {}
        if self._voice is not None:
            kwargs["voice"] = self._voice
        kwargs.update(self._extras)
        return self._model.generate(
            self._text,
            stream=True,
            streaming_interval=_STREAMING_INTERVAL,
            **kwargs,
        )


def _enabled_from_env() -> list[str]:
    """Enabled slugs from ``PIPECAT_TTS_PHONON_VOICES`` in the operator's order:
    stripped, lowercased, blanks and duplicates dropped (same normalisation as
    ``env_str_set``, but ordered, which a set cannot be)."""
    ordered: list[str] = []
    for tok in os.environ.get(VOICES_ENV, "").split(","):
        tok = tok.strip().lower()
        if tok and tok not in ordered:
            ordered.append(tok)
    return ordered


def voice_catalog_rows() -> list[dict]:
    """Rows for ``voices``: ``slug``/``language``/``enabled``/``cached`` per catalog voice.

    ``cached`` is probed through ``_download_voice(..., local_files_only=True)``
    (the download seam; a cache miss raises and counts as not cached). If
    ``huggingface_hub`` is not installed the probe cannot tell, so ``cached`` is
    ``None`` (unknown), not ``False``. The seam is looked up as a module global
    at call time so tests can patch it.
    """
    enabled = set(_enabled_from_env())
    rows = []
    for slug, _vid, lang in phonon_voices.VOICE_CATALOG:
        try:
            _download_voice(
                phonon_voices.VOICES_REPO,
                phonon_voices.voice_filename(slug),
                phonon_voices.VOICES_REPO_SHA,
                local_files_only=True,
            )
            cached: bool | None = True
        except ImportError:
            cached = None  # no huggingface_hub: unknown, not "not cached"
        except Exception:
            cached = False
        rows.append({"slug": slug, "language": lang, "enabled": slug in enabled, "cached": cached})
    return rows


def fetch_live_voice_catalog() -> list[dict]:
    """Fetch the current ``voices.jsonl`` (revision ``main``, via the
    ``_download_voice`` seam) as parsed rows. Read-only: the fetch goes to a
    throwaway cache dir so the operator's HF cache is untouched. Diff the result
    with ``phonon_voices.voice_catalog_drift`` (pure catalog logic, no seam)."""
    import json
    import tempfile

    with tempfile.TemporaryDirectory(prefix="phonon-voices-refresh-") as tmp:
        path = _download_voice(
            phonon_voices.VOICES_REPO,
            "voices.jsonl",
            "main",
            local_files_only=False,
            cache_dir=tmp,
        )
        text = Path(path).read_text()
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _builtin_voices(model: Any) -> dict[str, str] | None:
    """``slug -> voice name`` for a model with a built-in voice lookup table (``phonon-4.5m``),
    the default voice first, or ``None`` for a model without one. The names are the loaded
    model's own (``flow_lm.voice_name.names``), so what is advertised is what the model accepts;
    a name the model's lookup does not resolve is a startup error."""
    table = getattr(getattr(model, "flow_lm", None), "voice_name", None)
    if table is None:
        return None
    names = [str(n) for n in table.names]
    indices = getattr(table, "_indices", None)
    default = indices.get("default", 0) if isinstance(indices, dict) else 0
    if not 0 <= default < len(names):
        default = 0
    ordered = [names[default]] + [n for i, n in enumerate(names) if i != default]
    voices = {name.lower(): name for name in ordered}
    if len(voices) != len(ordered):
        raise RuntimeError(f"phonon: the model's voice table has duplicate names: {ordered}")
    if isinstance(indices, dict):
        missing = [slug for slug in voices if slug not in indices]
        if missing:
            raise RuntimeError(
                f"phonon: voices {missing} are not resolvable by the model (mlx-audio changed?)"
            )
    return voices


class PhononBackend:
    """mlx-audio Phonon backend (Apple Silicon). Lazy-imports ``mlx_audio``.

    Lifecycle: ``start()`` / ``close()`` are not meant to overlap. ``start()`` works on locals
    and assigns the backend's state once, after its last await, so one that raises or is
    cancelled leaves the backend as it was."""

    backend_name = "phonon"

    def __init__(
        self,
        *,
        model: str = DEFAULT_PHONON_MODEL,
        enabled_voices: list[str] | None = None,
    ) -> None:
        self._model_id = model
        self.model = model
        self._enabled_voices = list(
            dict.fromkeys(enabled_voices) if enabled_voices is not None else _enabled_from_env()
        )
        self._metal_lock = threading.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._worker: SynthesisWorker | None = None
        self._reset_model_state()
        self._languages: list[str] = list(_STATIC_LANGUAGES)

    def _reset_model_state(self) -> None:
        """Every per-model field, as a new backend has it: a later ``start()`` of this backend
        may load a different model."""
        self._loaded_model: Any = None
        self.sample_rate = 0
        # Advertised name -> what ``generate(voice=...)`` receives: an absolute local
        # .safetensors path, a built-in voice name, or None (default voice, kwarg omitted).
        self._voice_paths: dict[str, str | None] = {phonon_voices.DEFAULT_VOICE: None}

    # -- startup ----------------------------------------------------------------

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self._worker is not None:
                return
            model, rate, voice_paths = await self._start()
            worker = SynthesisWorker("tts-phonon")
            try:
                await asyncio.wrap_future(
                    worker.submit(lambda: self._warmup(model), threading.Event())
                )
            except BaseException:
                await worker.close()
                raise
            self._worker = worker
            self._loaded_model, self.sample_rate = model, rate
            self._voice_paths = voice_paths

    async def _start(self) -> tuple[Any, int, dict[str, str | None]]:
        """Load the model; returns ``(model, rate, voice paths)`` and writes no backend state."""
        loop = asyncio.get_running_loop()

        pin, bits = _resolve_pin(self._model_id)
        if pin is not None:
            repo, sha = pin
            # An unreachable/unknown pinned sha raises here: startup error, no HEAD fallback.
            local_path = await loop.run_in_executor(None, lambda: _snapshot_download(repo, sha))
            if bits is not None:
                snapshot = local_path
                local_path = await loop.run_in_executor(
                    None, lambda: _ensure_quantized(snapshot, sha, bits)
                )
            logger.info(
                "phonon: repo=%s revision=%s bits=%s path=%s",
                repo,
                sha,
                bits if bits is not None else "fp",
                local_path,
            )
        else:
            local_path = _local_model_path(self._model_id)
            logger.warning(
                "phonon: model %r has no revision pin; loading as given (the pinned "
                "default is %s@%s)",
                self._model_id,
                DEFAULT_PHONON_MODEL,
                _REVISION_PINS[DEFAULT_PHONON_MODEL],
            )

        small = pin is not None and pin[0] in _SMALL_REPOS
        if small:
            logger.warning("phonon: %s weights are CC-BY-NC-4.0 (non-commercial use only)", pin[0])
        if pin is None:  # a user-supplied path loaded as given
            _require_loader_path(local_path, "the model path", _FIX_LOCAL)
        elif bits is None:  # the fp snapshot dir, inside the Hugging Face cache
            _require_loader_path(local_path, "the model snapshot path", _FIX_HF)
        model = await loop.run_in_executor(None, lambda: _load_model(local_path))
        rate = getattr(model, "sample_rate", None)
        if not rate:
            raise RuntimeError(
                "phonon: model.sample_rate is missing after load() — cannot advertise "
                "the rate contract"
            )
        ceiling = _CHUNK_FRAMES_CEILINGS.get(pin) if pin is not None else None
        if pin is None:
            # The 560-frame / 12.5 Hz ceiling was measured only on the pinned models
            # (fp/q8/q4); another model could end valid chunks past it.
            logger.warning(
                "phonon: model %r has no revision pin; the ~45 s sentence-chunk truncation "
                "guard is OFF (its ceiling is measured only for the pinned models)",
                self._model_id,
            )
        elif ceiling is None:
            logger.warning(
                "phonon: pinned repo %s@%s has no measured chunk-frame ceiling; the ~45 s "
                "sentence-chunk truncation guard is OFF",
                pin[0],
                pin[1],
            )
        elif not _install_chunk_tripwire(model, ceiling):
            logger.warning(
                "phonon: model has no supported per-sentence decoder hook; "
                "the ~45 s sentence-chunk truncation guard is OFF"
            )

        voice_paths = await loop.run_in_executor(None, lambda: self._resolve_voices(model, small))

        verify_generate_signature(model, list(_PHONON_EXTRAS), "phonon", logger=logger)
        logger.info(
            "phonon: voices voices_revision=%s advertised=%s",
            phonon_voices.VOICES_REPO_SHA,
            list(voice_paths),
        )

        return model, int(rate), voice_paths

    def _resolve_voices(self, model: Any, small: bool) -> dict[str, str | None]:
        """What to advertise. A model with a built-in voice table advertises exactly that table
        (``_builtin_voices``); a pinned small checkpoint without one advertises ``default`` only;
        any other model ``default`` first, then each enabled catalog voice that resolved to an
        existing absolute local ``.safetensors`` file whose path mlx-audio can use.
        Unknown / unfetchable / unusable names are skipped with a warning (never
        fatal, never substituted)."""
        paths: dict[str, str | None] = {phonon_voices.DEFAULT_VOICE: None}
        builtin = _builtin_voices(model)
        if (builtin is not None or small) and self._enabled_voices:
            logger.info(
                "phonon: %s ignored for %s (only the model's own voices are advertised)",
                VOICES_ENV,
                self._model_id,
            )
        if builtin is not None:
            return dict(builtin)
        if small:
            return paths
        resolved, unknown = phonon_voices.resolve_enabled(self._enabled_voices)
        for name in unknown:
            if name == phonon_voices.DEFAULT_VOICE:
                continue  # always advertised; listing it explicitly is harmless
            logger.warning(
                "phonon: %s: unknown voice %r skipped (not in catalog)", VOICES_ENV, name
            )
        for slug in resolved:
            filename = phonon_voices.voice_filename(slug)
            path = self._fetch_voice(slug, filename)
            if path is None:
                continue
            if not os.path.isabs(path) or not os.path.isfile(path):
                logger.warning(
                    "phonon: voice %r resolved to %r which is not an absolute existing file; skipped",
                    slug,
                    path,
                )
                continue
            if not path.endswith(".safetensors"):
                # generate(voice=...) only ever gets a voice-embedding file; mlx-audio's
                # check is the same case-sensitive suffix test, anything else it would
                # try to decode as audio.
                logger.warning(
                    "phonon: voice %r resolved to %r which is not a .safetensors file; skipped",
                    slug,
                    path,
                )
                continue
            problem = _loader_path_problem(path, model_dir=False)
            if problem is not None:
                # pocket_tts splits a voice path at '@': skip it here, at start, instead of
                # failing at synthesis time.
                logger.warning(
                    "phonon: voice %r resolved to %r which %s; skipped (%s)",
                    slug,
                    path,
                    problem,
                    _path_fix(_FIX_HF, model_dir=False),
                )
                continue
            if phonon_voices.voice_language(slug) != "en":
                logger.warning(
                    "phonon: voice %r is %r but the model is -en; output may not be intelligible",
                    slug,
                    phonon_voices.voice_language(slug),
                )
            paths[slug] = path
        return paths

    def _fetch_voice(self, slug: str, filename: str) -> str | None:
        repo, rev = phonon_voices.VOICES_REPO, phonon_voices.VOICES_REPO_SHA
        try:
            # Warm cache first: no network call.
            return _download_voice(repo, filename, rev, local_files_only=True)
        except Exception:  # noqa: BLE001 - cache miss; try the network
            pass
        try:
            return _download_voice(repo, filename, rev, local_files_only=False)
        except Exception as exc:  # noqa: BLE001 - soft failure
            logger.warning("phonon: voice %r could not be fetched (%s); skipped", slug, exc)
            return None

    def _warmup(self, model: Any) -> None:
        try:
            with self._metal_lock:
                for _ in model.generate(
                    "Hello there.",
                    stream=True,
                    streaming_interval=_STREAMING_INTERVAL,
                ):
                    pass
        except Exception as exc:  # noqa: BLE001 - warmup is non-critical
            logger.warning("phonon: warmup generate failed (non-fatal): %s", exc)

    # -- TTSBackend surface -----------------------------------------------------

    def capabilities(self) -> dict:
        return {
            "streaming": True,
            "binary_audio": False,
            "text_formats": ["plain"],
            "languages": list(self._languages),
            "voice_count": len(self._voice_paths),
            "extras": list(_PHONON_EXTRAS),
            "ideal_words": _IDEAL_WORDS,
            "max_text_chars": _MAX_TEXT_CHARS,
        }

    def voices(self) -> list[str]:
        return list(self._voice_paths)

    def validate_extras(self, extras: dict) -> str | None:
        return validate_extras(_EXTRA_COERCERS, extras)

    async def open_stream(
        self,
        *,
        voice: str | None = None,
        language: str | None = None,
        extras: dict | None = None,
    ) -> TTSStream:
        model = self._loaded_model
        worker = self._worker
        if model is None or worker is None:
            raise RuntimeError("phonon: open_stream() called before start()")
        # Only advertised names map; anything else (hf:// URL, path, bare/unknown
        # name, a catalog slug that was not enabled) is rejected here as defence in
        # depth behind ``server._validate_voice``. ``None`` is the model's default voice.
        if voice is None:
            voice_arg: str | None = None
        elif voice in self._voice_paths:
            voice_arg = self._voice_paths[voice]
        else:
            raise ValueError(f"phonon: unknown voice {voice!r}")
        effective = merge_extras(_EXTRA_COERCERS, extras)
        return _PhononStream(
            model=model,
            voice=voice_arg,
            extras=effective,
            metal_lock=self._metal_lock,
            worker=worker,
        )

    async def close(self) -> None:
        async with self._lifecycle_lock:
            worker, self._worker = self._worker, None
            self._reset_model_state()
            if worker is not None:
                await worker.close()


# --- prefetch hooks (``python -m tts_server prefetch --backend phonon``) -----------


def prefetch_specs(model: str | None) -> list:
    """The pinned model snapshot (same resolution as ``start()``) plus the voice files
    enabled via ``PIPECAT_TTS_PHONON_VOICES`` (optional, as at startup)."""
    from ..prefetch import SnapshotSpec, model_specs

    model_id = model or DEFAULT_PHONON_MODEL
    pin, _bits = _resolve_pin(model_id)
    if pin is not None:
        repo, sha = pin
        specs = [SnapshotSpec(repo, revision=sha, allow_patterns=tuple(ALLOW_PATTERNS))]
    else:
        # Unpinned: ``start()`` hands the id straight to mlx-audio's ``load()``.
        specs = model_specs(model_id, DEFAULT_PHONON_MODEL)
    resolved, _unknown = phonon_voices.resolve_enabled(_enabled_from_env())
    if pin is not None and pin[0] in _SMALL_REPOS:
        # The model's own voices only (shipped in the model repo), as ``start()`` advertises
        # for a pinned small checkpoint.
        resolved = []
    if resolved:
        specs.append(
            SnapshotSpec(
                phonon_voices.VOICES_REPO,
                revision=phonon_voices.VOICES_REPO_SHA,
                allow_patterns=tuple(phonon_voices.voice_filename(s) for s in resolved),
                kind="voice",
                required=False,
            )
        )
    return specs


def _cached_pinned_snapshot(repo: str, sha: str) -> str:
    """The cached snapshot of ``repo`` at ``sha`` (raises if it is not fully cached)."""
    from .. import prefetch

    return prefetch.cached_snapshot(
        prefetch.SnapshotSpec(repo, revision=sha, allow_patterns=tuple(ALLOW_PATTERNS))
    )


def prefetch_finalize(model: str | None, emit) -> dict | None:
    """For the ``phonon-q8``/``phonon-q4`` aliases, build the quantized cache now so
    the first ``serve`` does not pay for the one-time conversion (imports mlx)."""
    pin, bits = _resolve_pin(model or DEFAULT_PHONON_MODEL)
    if pin is not None and bits is not None:
        _prefetch_quantized(pin[0], pin[1], bits, emit)
    return None


def _prefetch_quantized(repo: str, sha: str, bits: int, emit) -> None:
    if emit is not None:
        emit({"event": "convert", "repo": repo, "bits": bits, "state": "start", "path": None})
    path = _ensure_quantized(_cached_pinned_snapshot(repo, sha), sha, bits)
    if emit is not None:
        emit({"event": "convert", "repo": repo, "bits": bits, "state": "done", "path": path})


def prefetch_check_extra(model: str | None) -> dict:
    """``--check`` summary fields: whether a quantized alias is already converted. Never sets
    ``cached: True``."""
    pin, bits = _resolve_pin(model or DEFAULT_PHONON_MODEL)
    if pin is not None and bits is not None:
        qdir = _quantized_dir(pin[1], bits)
        return {"quantized": qdir.is_dir(), "quantized_path": str(qdir)}
    return {}
