"""Phonon TTS backend (Gradium ``phonon-31m-en`` via mlx-audio 0.6.11's ``pocket_tts``).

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
which mlx-audio 0.6.1 could not load (0.6.11 can; the pin stays because the chunk ceiling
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

Small checkpoints: ``--model phonon-8m`` / ``phonon-15m`` (``gradium/phonon-c39ba90f.50`` /
``phonon-e73abf82.50``; gated, CC-BY-NC-4.0, fp only, ``default`` voice only) and
``phonon-9v`` (``gradium/phonon-hda192pw.15``; gated, no license declared, fp only, 9 named
voices from a lookup table). Their newer configs do not load on mlx-audio 0.6.x as-is;
``phonon_compat`` rewrites them and patches the load (see that module).

Voices: ``default`` (the model's shipped voice; ``voice`` kwarg omitted) plus the
operator-enabled catalog voices (``PIPECAT_TTS_PHONON_VOICES``, comma-separated
slugs), except the small checkpoints (above), which advertise their own voices only.
Only enabled voices are downloaded (one file each, pinned voices sha) and
advertised; an unknown or unfetchable enabled voice is warned about and skipped
(Kokoro-style soft failure), never substituted. ``generate(voice=...)`` only ever
receives an absolute local ``.safetensors`` path resolved here -- no client
string, ``hf://`` URL or bare name reaches it.
"""

from __future__ import annotations

import asyncio
import atexit
import functools
import logging
import os
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from ..backend import TTSStream
from . import phonon_compat, phonon_voices
from ._bridge_stream import BridgedStream
from ._extras_util import (
    TEMPERATURE_MAX,
    TEMPERATURE_MIN,
    coerce_temperature,
    merge_extras,
    validate_extras,
)
from ._introspect_util import verify_generate_signature

logger = logging.getLogger("tts_server.backends.phonon")

_T = TypeVar("_T")

DEFAULT_PHONON_MODEL = "gradium/phonon-31m-en"

# Repo ids of the small checkpoints (see "Small checkpoints" above).
PHONON_8M_MODEL = "gradium/phonon-c39ba90f.50"
PHONON_15M_MODEL = "gradium/phonon-e73abf82.50"
PHONON_9V_MODEL = "gradium/phonon-hda192pw.15"

# Per-repo revision pin table {repo_id: full 40-char sha} (Phase 0 Q1/Q2).
_REVISION_PINS: dict[str, str] = {
    DEFAULT_PHONON_MODEL: "52433c46975bfa13144c56204c9f4ee1c5b148aa",
    PHONON_8M_MODEL: "eb5811895c01f5e0bbefe8ab8b01b8a890bda080",
    PHONON_15M_MODEL: "d7791b6ff30a3bf848020aeaa6d423e969fd55e5",
    PHONON_9V_MODEL: "4153a7aa1f84529ad779a4fdd4debd00aa11d3ba",
}

# Small checkpoints: gated on the Hub (accept the terms with the HF account whose token the
# server uses), CC-BY-NC-4.0 (non-commercial), and only their shipped ``default`` voice is
# advertised -- the 31M voice catalog was built for another speaker space and is not
# verified against them (rationale: docs/backends.md, "Small models"). They load through
# ``phonon_compat`` (see that module).
_SMALL_REPOS = frozenset({PHONON_8M_MODEL, PHONON_15M_MODEL, PHONON_9V_MODEL})
_NONCOMMERCIAL_REPOS = frozenset({PHONON_8M_MODEL, PHONON_15M_MODEL})
# The 9-voice repo's card declares no license: warn to check before commercial use.
_UNLICENSED_REPOS = frozenset({PHONON_9V_MODEL})

# ``phonon-9v``: 9 built-in voices selected by a lookup conditioner (no speaker latents, no
# ``default`` voice in the checkpoint). ``(advertised slug, voice_name value)`` in the model
# card's order; the first is used when a client names no voice. The value's index in the
# repo's ``possible_values`` picks the conditioning vector (``phonon_compat``).
_NINE_VOICES: tuple[tuple[str, str], ...] = (
    ("reuben", "CF0NgaMwHMMrHZn0.ba7a5a45@300"),
    ("sterling", "6MFfc37kq0sBjBjy.ba7a5a45@300"),
    ("russell", "_6Aslh2DxfmnRLmP.ba7a5a45@300"),
    ("toby", "dME3IWyZBvmh1n1q.ba7a5a45@300"),
    ("harper", "4SZHfMpw-p46Ywgs.ba7a5a45@300"),
    ("tilly", "4rdlkbxRv4m3UQTW.ba7a5a45@300"),
    ("marlowe", "Bla6SbVMczYnOhfK.ba7a5a45@300"),
    ("brooklyn", "D6COLz20Hw7uh3UK.ba7a5a45@300"),
    ("freya", "GgfEkEJtxZR7gnpy.ba7a5a45@300"),
)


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
    "phonon-8m": (PHONON_8M_MODEL, None),
    "phonon-15m": (PHONON_15M_MODEL, None),
    "phonon-9v": (PHONON_9V_MODEL, None),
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
    """The dir holding quantized models, compat views and their temp dirs."""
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
# (a loader-compat table): ``start()`` installs the tripwire only when the pin it resolved
# ALSO has a measured ceiling here, so pinning a new repo for loader reasons, or bumping
# an existing repo's pin sha, never switches on an unmeasured ceiling. A new repo or a
# new revision needs its own measurement before it gets an entry.
# The sha is spelled out (not read from ``_REVISION_PINS``) on purpose: a pin bump must
# not silently carry the old revision's measurement.
_DEFAULT_CEILING_KEY = (DEFAULT_PHONON_MODEL, "52433c46975bfa13144c56204c9f4ee1c5b148aa")
# phonon-8m / phonon-15m / phonon-9v: run-on sentences of 200/300/400 words all stop at 564 frames
# (45.1 s), same as the 31M (measured 2026-12-14 through the compat loader).
_CHUNK_FRAMES_CEILINGS: dict[tuple[str, str], int] = {
    _DEFAULT_CEILING_KEY: 560,
    (PHONON_8M_MODEL, "eb5811895c01f5e0bbefe8ab8b01b8a890bda080"): 560,
    (PHONON_15M_MODEL, "d7791b6ff30a3bf848020aeaa6d423e969fd55e5"): 560,
    (PHONON_9V_MODEL, "4153a7aa1f84529ad779a4fdd4debd00aa11d3ba"): 560,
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


# ``_ensure_quantized`` and the pinned compat view build into ``phonon_compat.tmp_sibling(final)``
# (``.<final>.tmp-<pid>-<tid>``) and rename it into place, so a crash (kill -9, power loss)
# mid-build strands only that sibling dir; a crashed server likewise strands its private view
# of a local snapshot (``.compat-local.tmp-<pid>-<ns>``).
# A dir whose embedded pid is still alive is never swept (a Mac asleep for minutes in the middle
# of a weight split leaves a live build looking old, and a running server's private view is in
# use). Otherwise age decides. 600 s is a chosen value, not a measured one: a convert takes
# seconds (a few minutes at worst), so a 10-minute-old dir of a dead pid is taken to belong to
# no live build. The pid is not trusted further: across hosts sharing a home directory it looks
# dead (age decides) and after pid reuse it looks alive (the dir waits for the reused pid to
# exit). Kept short because a convert that is killed on every start (launchd restarts it every
# 10 s) strands one ~60 MB dir per start, and this age bounds how many pile up.
# Published compat views are never swept: a running server may read one (``phonon_compat``
# threat model).
_STALE_TMP_RE = phonon_compat.TMP_NAME_RE  # the pattern of ``phonon_compat.tmp_sibling``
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
    """Best-effort removal of orphaned quantize / compat-view temp dirs and dead processes'
    private views under ``parent``. Only real (non-symlink) directories named exactly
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
            logger.info("phonon: removing stale quantize/compat temp dir %s", entry.path)
            shutil.rmtree(entry.path, ignore_errors=True)
        except OSError:
            continue


def _ensure_quantized(snapshot_path: str, sha: str, bits: int) -> str:
    """Return a complete quantized dir, building it if absent. Crash-safe: convert
    into a sibling temp dir, then ``phonon_compat.publish`` it; a dir that already exists (a
    prior run or a concurrent start) is reused without converting. Any failure
    removes the temp dir, leaves no final dir and propagates (no fp fallback)."""
    final = _quantized_dir(sha, bits)
    _require_loader_path(str(final), "the quantized model path", _FIX_XDG)
    _sweep_stale_tmp(final.parent)
    if final.is_dir():
        return str(final)
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = phonon_compat.tmp_sibling(final)
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        phonon_compat.private_mkdir(tmp)  # convert() writes into an existing dir
        _quantize(snapshot_path, str(tmp), bits)
        phonon_compat.publish(tmp, final)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return str(final)


def _load_model(path: str) -> Any:
    from mlx_audio.tts.utils import load  # type: ignore

    return load(path, lazy=False, strict=True)


def _load_model_compat(path: str) -> Any:
    """``_load_model`` with the ``phonon_compat`` loader patches active (small models)."""
    with phonon_compat.loader_patches():
        return _load_model(path)


def _local_model_path(model_id: str) -> str:
    """``model_id`` with a leading ``~`` expanded, as mlx-audio's ``get_model_path`` does
    before it looks for a local snapshot. The ONE place a model id becomes a local snapshot
    path here: ``start()`` and ``prefetch_specs`` both go through it, so the compat-shim
    detection, the cache key and the view all see the path mlx-audio would load. An HF repo id
    is returned unchanged."""
    return os.path.expanduser(model_id)


def _needs_view(model_id: str) -> bool:
    """Whether ``model_id`` loads through a compat view: a pinned small checkpoint always (so a
    snapshot without its config is refused as incomplete, not handed to mlx-audio as is), any
    other pin (the 31M, fp or quantized) never, and an unpinned local snapshot when its config
    needs it. The ONE answer ``start()`` and every prefetch hook use."""
    pin, _bits = _resolve_pin(model_id)
    if pin is not None:
        return pin[0] in _SMALL_REPOS
    return phonon_compat.snapshot_needs_compat(_local_model_path(model_id))


def _pinned_view_dest(sha: str) -> Path:
    """Where the compat view of the snapshot pinned at ``sha`` lives: a pure function of the pin
    sha, the mlx-audio version and ``phonon_compat.COMPAT_FORMAT`` (the snapshot at a revision
    never changes), so a pin bump, an mlx-audio upgrade or a change to what the build writes
    gets a fresh directory and the old one is left alone. The single place both ``serve`` and
    ``prefetch`` get the path from."""
    key = f"compat-{sha[:12]}-mlxaudio{_mlx_audio_version()}-f{phonon_compat.COMPAT_FORMAT}"
    return _phonon_cache() / key


# Characters mlx-audio 0.6.11's weight discovery (``glob.glob(str(model_path / "*.safetensors"))``,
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


def _pinned_view_for(snapshot: str, sha: str) -> str:
    """Build (once) or reuse the compat view of the snapshot pinned at ``sha``
    (``_pinned_view_dest``)."""
    dest = _pinned_view_dest(sha)
    _require_loader_path(str(dest), "the compat view path", _FIX_XDG)
    # A build killed mid-way (kill -9, launchd restarting a slow first start) strands
    # ``.<key>.tmp-<pid>-<tid>``; age out those siblings as ``_ensure_quantized`` does.
    _sweep_stale_tmp(dest.parent)
    return phonon_compat.build_pinned_view(snapshot, str(dest))


def _private_view_dest() -> str:
    """A fresh path for this process's private compat view, checked for loader-breaking
    characters. No I/O."""
    dest = phonon_compat.private_view_path(_phonon_cache())
    _require_loader_path(str(dest), "the compat view path", _FIX_XDG)
    return str(dest)


def _private_view_for(snapshot: str, dest: str) -> str:
    """Build this process's private compat view of the unpinned local ``snapshot`` into ``dest``
    (``_private_view_dest``; never cached: the snapshot may be edited at any time). The caller
    removes it when it stops."""
    _sweep_stale_tmp(Path(dest).parent)  # also reclaims a crashed server's private view
    return phonon_compat.build_private_view(snapshot, dest)


def _remove_private_view(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


class _PrivateView:
    """One private compat view (``_private_view_dest``) and the ONE owner of its removal. Every
    startup worker that reads the dir (the build, the model load, the voice-table load, the
    warmup) runs inside ``hold``. The dir is removed exactly once, as soon as it is released and
    no worker holds it: by ``release()``, or by the last holding worker as it ends. No coroutine
    waits for a worker, so cancelling ``start()`` or ``close()`` at any point can neither strand
    the dir nor remove it under a worker. An atexit hook, dropped on removal, covers a process
    that never releases it."""

    def __init__(self) -> None:
        self.path = _private_view_dest()
        self._lock = threading.Lock()
        self._holders = 0
        self._released = False
        self._atexit = functools.partial(_remove_private_view, self.path)
        atexit.register(self._atexit)

    def hold(self, fn: Callable[[], _T]) -> _T:
        """``fn()``, with the dir kept until it returns. Runs on a worker thread.
        ``RuntimeError`` (``fn`` not run) once the view is released."""
        with self._lock:
            if self._released:
                raise RuntimeError("phonon: private compat view released before its worker ran")
            self._holders += 1
        try:
            return fn()
        finally:
            with self._lock:
                self._holders -= 1
                remove = self._released and self._holders == 0
            if remove:
                self._remove()

    def build(self, snapshot: str) -> str:
        """Build the view of ``snapshot`` (``_private_view_for``). Runs on a worker thread."""
        return self.hold(lambda: _private_view_for(snapshot, self.path))

    def release(self) -> None:
        """Remove the view now, or when its last holding worker ends. Idempotent."""
        with self._lock:
            remove = not self._released and self._holders == 0
            self._released = True
        if remove:
            self._remove()

    def _remove(self) -> None:
        atexit.unregister(self._atexit)
        _remove_private_view(self.path)


def _voice_table(model: Any, view: str) -> tuple[dict[str, int], Any, Any] | None:
    """``phonon-9v``: ``(slug -> row of the per-voice conditioning array, that array, the
    model's base conditioning)``, or ``None`` for a view without a voice table. Each slug's row
    is the index of its ``voice_name`` value in the table. The table is read from the VIEW
    (recorded when its vectors were split), never the live snapshot, which can be edited after
    the build and would then name the wrong row. Runs on a worker thread."""
    ids = phonon_compat.view_voice_ids(view)
    if ids is None:
        return None
    index: dict[str, int] = {}
    for slug, value in _NINE_VOICES:
        if value not in ids:
            raise RuntimeError(
                f"phonon: voice {slug!r} ({value}) is not in the model's voice table; "
                "the repo changed under the pin?"
            )
        index[slug] = ids.index(value)
    vectors = phonon_compat.load_voice_vectors(view)
    # mlx does not bounds-check an index: a short or stale vector array would silently
    # read the wrong row (or past the end) at synthesis time.
    rows = len(vectors)
    for slug, i in index.items():
        if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < rows:
            raise RuntimeError(
                f"phonon: voice {slug!r} has table index {i!r}, outside the {rows} "
                "per-voice vectors the compat view holds (stale or corrupt view)"
            )
    flow = model.flow_lm
    flow.cache_conditioning()
    base = flow._conditioning_embedding
    if base is None:
        # Warmup only logs: without a base there is nothing to add a voice vector to, and
        # every utterance would fail instead of start().
        raise RuntimeError(
            "phonon: the model has no base conditioning to add a voice vector to "
            "(mlx-audio changed?)"
        )
    return index, vectors, base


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


def _select_voice(model: Any, table: tuple[dict[str, int], Any, Any], slug: str) -> None:
    """``phonon-9v``: set the model's conditioning to its base plus ``slug``'s vector from
    ``table`` (``_voice_table``). The caller holds the Metal lock."""
    index, vectors, base = table
    model.flow_lm._conditioning_embedding = base + vectors[index[slug]]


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
        for frame in chunk_fn(*args, **kwargs):
            frames += 1
            yield frame
        if frames >= ceiling:
            raise make_error(frames)

    wrapped._phonon_tripwire = True  # type: ignore[attr-defined]
    return wrapped


def _install_chunk_tripwire(model: Any, ceiling: int) -> bool:
    """Wrap ``model._generate_audio_stream_short_text`` (mlx-audio 0.6.11, pinned; the
    only place a sentence chunk's boundary is visible) with the frame cap. Idempotent.
    Returns False when the method is absent (an mlx-audio change), so the caller can say
    the guard is off."""
    fn = getattr(model, "_generate_audio_stream_short_text", None)
    if fn is None:
        return False
    if not getattr(fn, "_phonon_tripwire", False):
        model._generate_audio_stream_short_text = _cap_chunk_frames(
            fn, ceiling, _make_truncation_error
        )
    return True


class _PhononStream(BridgedStream):
    """Adapts one Phonon utterance to ``TTSStream``. ``voice`` is either ``None``
    (default voice -> kwarg omitted) or an absolute local ``.safetensors`` path
    resolved by the backend; ``ref_audio``/``frames_after_eos`` are never added."""

    def __init__(
        self,
        *,
        model: Any,
        voice: str | None,
        extras: dict[str, Any],
        metal_lock: threading.Lock,
        pre_generate: Any = None,
    ) -> None:
        super().__init__(metal_lock=metal_lock, bridge_maxsize=_BRIDGE_MAXSIZE)
        self._model = model
        self._voice = voice
        self._extras = extras
        self._pre_generate = pre_generate

    def _gen_factory(self):
        if self._pre_generate is not None:
            # Runs on the worker thread with the Metal lock held (phonon-9v: select the
            # voice's conditioning vector before this utterance).
            self._pre_generate()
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


class PhononBackend:
    """mlx-audio Phonon backend (Apple Silicon). Lazy-imports ``mlx_audio``.

    Lifecycle: ``start()`` / ``close()`` are not meant to overlap. ``start()`` works on locals
    and assigns the backend's state once, after its last await, so one that raises or is
    cancelled leaves the backend as it was. A private compat view belongs to a
    ``_PrivateView``: ``start()`` releases it on failure or cancel, ``close()`` on stop."""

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
        self._reset_model_state()
        # The private compat view of an unpinned local snapshot (released by ``close()``).
        self._private_view: _PrivateView | None = None
        self._languages: list[str] = list(_STATIC_LANGUAGES)

    def _reset_model_state(self) -> None:
        """Every per-model field, as a new backend has it: a later ``start()`` of this backend
        may load a different model."""
        self._loaded_model: Any = None
        self.sample_rate = 0
        # Advertised name -> absolute local .safetensors path (None = default voice).
        self._voice_paths: dict[str, str | None] = {phonon_voices.DEFAULT_VOICE: None}
        # phonon-9v only: advertised slug -> row of ``_voice_vectors``; the model's cached
        # conditioning (``_base_cond``) plus that row is set before each utterance.
        self._voice_index: dict[str, int] = {}
        self._voice_vectors: Any = None
        self._base_cond: Any = None

    # -- startup ----------------------------------------------------------------

    async def start(self) -> None:
        views: list[_PrivateView] = []
        try:
            model, rate, voice_paths, table = await self._start(views.append)
        except BaseException:
            for view in views:
                view.release()
            raise
        # A start() without close() in between (a retried startup) displaces the view of the
        # model it replaces; nothing else would release it before exit.
        displaced, self._private_view = self._private_view, (views[0] if views else None)
        self._loaded_model, self.sample_rate = model, rate
        self._voice_paths = voice_paths
        self._voice_index, self._voice_vectors, self._base_cond = table or ({}, None, None)
        if displaced is not None:
            displaced.release()

    async def _start(self, own: Any) -> tuple[Any, int, dict[str, str | None], Any]:
        """Load the model; returns ``(model, rate, voice paths, voice table)`` and writes no
        backend state. ``own`` receives the private view, if one is created; every worker that
        reads it runs inside its ``hold``."""
        loop = asyncio.get_running_loop()
        private: _PrivateView | None = None

        def held(fn: Callable[[], _T]) -> _T:
            return private.hold(fn) if private is not None else fn()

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

        if pin is not None and pin[0] in _NONCOMMERCIAL_REPOS:
            logger.warning("phonon: %s weights are CC-BY-NC-4.0 (non-commercial use only)", pin[0])
        if pin is not None and pin[0] in _UNLICENSED_REPOS:
            logger.warning(
                "phonon: %s declares no license on its model card; check the terms before "
                "any commercial use",
                pin[0],
            )
        compat_loaded = _needs_view(self._model_id)
        table = None
        if compat_loaded:
            if pin is not None:
                view = await loop.run_in_executor(
                    None, lambda: _pinned_view_for(local_path, pin[1])
                )
            else:
                private = _PrivateView()
                own(private)
                view = await loop.run_in_executor(None, private.build, local_path)
            logger.info("phonon: loading through the small-model compat shim (%s)", view)
            model = await loop.run_in_executor(None, held, lambda: _load_model_compat(view))
            table = await loop.run_in_executor(None, held, lambda: _voice_table(model, view))
        else:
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
            # The 560-frame / 12.5 Hz ceiling was measured only on the pinned model
            # (fp/q8/q4); another model could end valid chunks past it.
            logger.warning(
                "phonon: model %r has no revision pin; the ~45 s sentence-chunk truncation "
                "guard is OFF (its ceiling is measured only for %s)",
                self._model_id,
                DEFAULT_PHONON_MODEL,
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
                "phonon: model has no _generate_audio_stream_short_text (mlx-audio changed?); "
                "the ~45 s sentence-chunk truncation guard is OFF"
            )

        index = table[0] if table is not None else None
        voice_paths = await loop.run_in_executor(
            None, lambda: self._resolve_voices(index, compat_loaded)
        )

        verify_generate_signature(model, list(_PHONON_EXTRAS), "phonon", logger=logger)
        logger.info(
            "phonon: voices voices_revision=%s advertised=%s",
            phonon_voices.VOICES_REPO_SHA,
            list(voice_paths),
        )

        await loop.run_in_executor(None, held, lambda: self._warmup(model, table))
        return model, int(rate), voice_paths, table

    def _resolve_voices(
        self, voice_index: dict[str, int] | None, compat_loaded: bool
    ) -> dict[str, str | None]:
        """``default`` first, then each enabled catalog voice that resolved to an
        existing absolute local ``.safetensors`` file whose path mlx-audio can use.
        Unknown / unfetchable / unusable names are skipped with a warning (never
        fatal, never substituted). A voice-table model (``voice_index``) advertises its
        table; one loaded through the compat shim only its default voice."""
        paths: dict[str, str | None] = {phonon_voices.DEFAULT_VOICE: None}
        if compat_loaded and self._enabled_voices:
            logger.info(
                "phonon: %s ignored for %s (only the model's own voices are advertised)",
                VOICES_ENV,
                self._model_id,
            )
        if voice_index:
            return {slug: None for slug in voice_index}
        if compat_loaded:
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

    def _warmup(self, model: Any, table: Any) -> None:
        try:
            with self._metal_lock:
                if table is not None:
                    _select_voice(model, table, _NINE_VOICES[0][0])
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
        if model is None:
            raise RuntimeError("phonon: open_stream() called before start()")
        # Only advertised names map; anything else (hf:// URL, path, bare/unknown
        # name, a catalog slug that was not enabled) is rejected here as defence in
        # depth behind ``server._validate_voice``.
        pre_generate = None
        if self._voice_index:
            slug = _NINE_VOICES[0][0] if voice is None else voice
            if slug not in self._voice_index:
                raise ValueError(f"phonon: unknown voice {voice!r}")
            voice_arg: str | None = None
            # The model and voice table of THIS stream, read now: a close() or a later start()
            # must not swap them under a worker that has not yet taken the Metal lock.
            table = (self._voice_index, self._voice_vectors, self._base_cond)
            pre_generate = lambda: _select_voice(model, table, slug)  # noqa: E731
        elif voice is None or voice == phonon_voices.DEFAULT_VOICE:
            voice_arg = None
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
            pre_generate=pre_generate,
        )

    async def close(self) -> None:
        self._reset_model_state()
        view, self._private_view = self._private_view, None
        if view is not None:
            view.release()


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
    try:
        needs_view = _needs_view(model_id)
    except (OSError, ValueError):  # an unreadable config: ``_view_refusal`` reports it
        needs_view = False
    if needs_view:
        # Default voice only (shipped in the model repo), as ``start()`` advertises for a
        # model it loads through a compat view.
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


def _view_refusal(model_id: str) -> Exception | None:
    """Why ``serve`` would refuse to build the compat view of ``model_id`` from the snapshot as
    it is now (``phonon_compat.check_snapshot``; offline, builds nothing), else ``None``: also
    for a model that needs no view, and for a snapshot that is not cached (its snapshot row
    already says so). ``prefetch`` and ``prefetch --check`` both answer from this."""
    try:
        if not _needs_view(model_id):
            return None
    except (OSError, ValueError) as exc:  # e.g. a config.json that is not a regular file
        return exc
    pin, _bits = _resolve_pin(model_id)
    try:
        snapshot = _cached_pinned_snapshot(*pin) if pin is not None else _local_model_path(model_id)
    except Exception:  # noqa: BLE001 - not cached: the snapshot row already says so
        return None
    try:
        phonon_compat.check_snapshot(snapshot)
    except (OSError, ValueError) as exc:
        return exc
    return None


def _prefetch_compat_view(repo: str, sha: str, emit) -> None:
    """Build the compat view of a pinned small checkpoint (``phonon-8m``/``15m``/``9v``)
    now, so the first ``serve`` does not pay for it (``phonon-9v`` imports mlx to split
    its weights). Silent on success by design: the ``prefetch`` event contract has no event
    for it. A failure (e.g. mlx missing in this env) is a ``warning`` event, never fatal: the
    first ``serve`` builds the view itself. The view is keyed on the mlx-audio version, so
    without mlx-audio installed here it would land under a key ``serve`` never reads: that
    is a ``warning`` too, and nothing is built."""
    try:
        if _mlx_audio_version() == "unknown":
            raise RuntimeError(
                "mlx-audio is not installed in this environment, so the view cannot be "
                "keyed for the environment that serves it"
            )
        _pinned_view_for(_cached_pinned_snapshot(repo, sha), sha)
    except Exception as exc:  # noqa: BLE001 - best effort; serve rebuilds it
        message = f"phonon compat view for {repo} was not prebuilt (serve will build it): {exc}"
        logger.warning("prefetch: %s", message)
        if emit is not None:
            emit({"event": "warning", "repo": repo, "message": message})


def prefetch_finalize(model: str | None, emit) -> dict | None:
    """For the ``phonon-q8``/``phonon-q4`` aliases, build the quantized cache now so
    the first ``serve`` does not pay for the one-time conversion (imports mlx). A model that
    loads through a compat view (``_needs_view``) is first checked as ``serve`` checks it
    (``_view_refusal``): a snapshot ``serve`` would refuse is a ``warning`` and
    ``{"cached": False}`` (merged into ``complete``). Otherwise a pinned small checkpoint gets
    its view built (``_prefetch_compat_view``); an unpinned local snapshot gets nothing, as its
    view is private to each ``serve`` process."""
    model_id = model or DEFAULT_PHONON_MODEL
    pin, bits = _resolve_pin(model_id)
    if pin is not None and bits is not None:
        _prefetch_quantized(pin[0], pin[1], bits, emit)
        return None
    refusal = _view_refusal(model_id)
    if refusal is not None:
        repo = pin[0] if pin is not None else model_id
        message = f"serve would refuse {repo}: {refusal}"
        logger.warning("prefetch: %s", message)
        if emit is not None:
            emit({"event": "warning", "repo": repo, "message": message})
        return {"cached": False}
    if pin is not None and _needs_view(model_id):
        _prefetch_compat_view(pin[0], pin[1], emit)
    return None


def _prefetch_quantized(repo: str, sha: str, bits: int, emit) -> None:
    if emit is not None:
        emit({"event": "convert", "repo": repo, "bits": bits, "state": "start", "path": None})
    path = _ensure_quantized(_cached_pinned_snapshot(repo, sha), sha, bits)
    if emit is not None:
        emit({"event": "convert", "repo": repo, "bits": bits, "state": "done", "path": path})


def prefetch_check_extra(model: str | None) -> dict:
    """``--check`` summary fields: whether a quantized alias is already converted, and
    ``cached: False`` for a snapshot ``serve`` would refuse to build a compat view from
    (``_view_refusal``, the answer ``prefetch`` gives too). Never sets ``cached: True``."""
    model_id = model or DEFAULT_PHONON_MODEL
    pin, bits = _resolve_pin(model_id)
    if pin is not None and bits is not None:
        qdir = _quantized_dir(pin[1], bits)
        return {"quantized": qdir.is_dir(), "quantized_path": str(qdir)}
    refusal = _view_refusal(model_id)
    if refusal is not None:
        logger.debug("prefetch: %s would be refused by serve (%s)", model_id, refusal)
        return {"cached": False}
    return {}
