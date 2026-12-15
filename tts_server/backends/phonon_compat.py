"""Loader compatibility for the small Gradium Phonon checkpoints (``phonon-8m`` /
``phonon-15m`` / ``phonon-9v``) on mlx-audio's ``pocket_tts`` model.

``phonon-8m`` / ``phonon-15m`` ship a newer config than the 31M model: ``mimi.decoder_dimension``
(the Mimi decoder runs at 128 dimensions, with no output projection) and a ``speaker_mimi``
section for a speaker encoder whose weights are NOT in the checkpoint. ``phonon-9v`` has
neither (its Mimi section is the flat 31M form; verified against the pinned config, 2026-12):
only the ``voice_name`` conditioner below. mlx-audio (verified on 0.6.11) mis-sizes three
things for the ``decoder_dimension`` config; this module fixes them without touching
mlx-audio on disk:

1. ``rewrite_config`` converts ``mimi`` to mlx-audio's nested form (SEANet decoder
   dimension = ``decoder_dimension``; decoder transformer in 512 -> out 128; encoder off).
2. ``loader_patches`` (a context manager, active only while one model loads) makes
   ``MimiAdapter`` build its frame-rate upsampler over the 512-dim latent the checkpoint
   stores it for, and sizes ``speaker_proj_weight`` from the quantizer output dimension
   (512) instead of the decoder dimension (128).

The 9-voice checkpoint (``phonon-9v``) has a ``voice_name`` lookup conditioner that
mlx-audio does not implement. It is a constant vector added to the conditioning, so the
compat dir drops those tensors from the weights (``build_compat_dir``), precomputes one
vector per voice (``embed.weight[i] @ output_proj.weight.T``) into
``cond/voice_conditioning.safetensors``, and the backend adds the chosen voice's vector
to the model's cached conditioning before each utterance (``load_voice_vectors``).

Everything is keyed on ``decoder_dimension`` being present and different from the Mimi
``dimension``, or a ``voice_name`` conditioner being present -- any other config is
returned unchanged and the patches are no-ops, so the 31M model never goes through here. If mlx-audio's internals
move, the patched load fails (strict weight load), never silently mis-loads.

THREAT MODEL. (a) A pinned alias's view is immutable by construction: the Hugging Face
snapshot at a revision sha never changes, so the view is a pure function of (pin sha, mlx-audio
version, ``COMPAT_FORMAT``) and is named after exactly that (``phonon._compat_dest``). It is
built once, into an empty temp dir, and published by one atomic rename under ``.compat.lock``;
the build first refuses a snapshot missing a file the loader needs (a partial download) and
flushes the view to disk, so a directory at that name is complete and is reused as is
(``build_compat_dir``). (b) An
unpinned local ``--model <dir>`` may be edited at any time, so its view is never cached: each
process builds a PRIVATE view (``private_view_path`` / ``build_private_view``), uses it for its
lifetime and removes it on shutdown. (c) Nothing ever deletes or renames a published view: a
running server re-reads ``default-voice.safetensors`` through it on every utterance. Only temp
dirs of dead builders (a crashed build or a crashed server's private view) are swept
(``phonon._sweep_stale_tmp``). (d) The build never writes through a snapshot symlink (it writes
its own files first, into an empty dir, then links, never overwriting) and refuses a hostile or
ambiguous snapshot (colliding names, a bad ``weights_name``, a dangling link). It does NOT
defend: a hostile directory is still loaded by mlx-audio's own loader, a same-user process
that edits the cache can break any view, and a linked file edited in place while a server
runs is read as edited. A pinned view links into the Hugging Face cache that built it by
absolute path, and two HF caches holding one pin share one view: if that cache is moved or
deleted, the view fails to load and nothing rebuilds it. The fix is manual: delete that one
``compat-*`` directory, and the next start rebuilds it.

Lean: stdlib only at module load; mlx / mlx_audio are imported inside the patch context.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import shutil
import stat
import threading
import time
import unicodedata
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# The names ``phonon.py`` uses; everything else is internal (tests reach in by attribute).
__all__ = [
    "COMPAT_FORMAT",
    "TMP_NAME_RE",
    "build_compat_dir",
    "build_private_view",
    "fsync_path",
    "load_voice_vectors",
    "loader_patches",
    "private_view_path",
    "snapshot_needs_compat",
    "sync_tree",
    "tmp_sibling",
    "view_voice_ids",
]

# Serialises the process-wide monkeypatching (one model load at a time).
_PATCH_LOCK = threading.Lock()

_MIMI_PASSTHROUGH = ("sample_rate", "channels", "frame_rate", "gelu")

# Bump whenever what the build writes, or how a view is named, changes: it is part of a pinned
# view's name (``phonon._compat_dest``), so a view built by older code is never looked up.
COMPAT_FORMAT = 3

VOICE_CONDITIONER = "voice_name"
VOICE_VECTORS_FILE = os.path.join("cond", "voice_conditioning.safetensors")
# The ordered voice ids (row i of the vectors = ids[i]) a voice-table view was split for.
VOICE_IDS_FILE = os.path.join("cond", "voice_ids.json")
# ONE advisory lock file per cache dir (never removed), shared by every view built in it.
_LOCK_FILE = ".compat.lock"
_DEFAULT_WEIGHTS_NAME = "model.safetensors"
CONFIG_FILE = "config.json"
DEFAULT_VOICE_FILE = "default-voice.safetensors"
_COND_DIR = os.path.dirname(VOICE_VECTORS_FILE)
_VOICE_KEY_PREFIX = f"flow_lm.condition_provider.conditioners.{VOICE_CONDITIONER}."


def voice_ids(config: dict[str, Any]) -> list[str] | None:
    """The ``voice_name`` lookup table's values in table order (index = position), or
    ``None`` when the config has no such conditioner."""
    for cond in config.get("conditioners") or []:
        if isinstance(cond, dict) and cond.get("name") == VOICE_CONDITIONER:
            values = (cond.get("lut") or {}).get("possible_values")
            if isinstance(values, list) and values:
                return [str(v) for v in values]
    return None


def _needs_mimi_rewrite(config: dict[str, Any]) -> bool:
    mimi = config.get("mimi")
    if not isinstance(mimi, dict):
        return False
    dec = mimi.get("decoder_dimension")
    return dec is not None and dec != mimi.get("dimension")


def needs_compat(config: dict[str, Any]) -> bool:
    """True for a config mlx-audio 0.6.x cannot load as-is: ``mimi.decoder_dimension``
    differing from ``mimi.dimension``, or a ``voice_name`` conditioner."""
    return _needs_mimi_rewrite(config) or voice_ids(config) is not None


def rewrite_config(config: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``config`` with ``mimi`` in mlx-audio's nested form. A config
    for which ``needs_compat`` is false is returned as an unchanged copy."""
    out = json.loads(json.dumps(config))
    if not needs_compat(out):
        return out
    if voice_ids(out) is not None:
        out["conditioners"] = [c for c in out["conditioners"] if c.get("name") != VOICE_CONDITIONER]
        fuser = out.get("fuser")
        if isinstance(fuser, dict) and isinstance(fuser.get("sum"), list):
            fuser["sum"] = [n for n in fuser["sum"] if n != VOICE_CONDITIONER]
    if not _needs_mimi_rewrite(out):
        return out
    mimi = out["mimi"]
    dec = int(mimi["decoder_dimension"])
    seanet = {
        k: v
        for k, v in mimi.items()
        if not k.startswith("transformer_") and k != "decoder_dimension"
    }
    seanet["dimension"] = dec
    seanet["pad_mode"] = mimi.get("pad_mode", "constant")
    transformer = {
        k.removeprefix("transformer_"): v for k, v in mimi.items() if k.startswith("transformer_")
    }
    transformer["input_dimension"] = mimi["dimension"]
    transformer["output_dimensions"] = [dec]
    nested: dict[str, Any] = {k: mimi[k] for k in _MIMI_PASSTHROUGH if k in mimi}
    nested["seanet"] = seanet
    nested["transformer"] = transformer
    nested["quantizer"] = {
        "dimension": mimi["quantizer_dimension"],
        "output_dimension": mimi["quantizer_output_dimension"],
    }
    # The checkpoint has no speaker-encoder weights (default-voice latents only).
    nested["encoder_enabled"] = False
    out["mimi"] = nested
    return out


def read_config(snapshot: str) -> dict[str, Any]:
    """The parsed ``config.json`` of ``snapshot``. It is opened non-blocking and checked with
    ``fstat`` before it is read, so a FIFO there cannot hang the caller. ``OSError`` if it
    cannot be opened (e.g. absent), ``ValueError`` if it is not a regular file,
    ``json.JSONDecodeError`` / ``UnicodeDecodeError`` if it is not UTF-8 JSON."""
    path = os.path.join(snapshot, CONFIG_FILE)
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{path} is not a regular file; refusing to read it")
        with os.fdopen(fd, encoding="utf-8") as fh:
            fd = -1  # owned by ``fh`` now
            return json.load(fh)
    finally:
        if fd >= 0:
            os.close(fd)


def snapshot_needs_compat(snapshot: str) -> bool:
    """Whether the snapshot at ``snapshot`` has a config that needs the compat path. ``False``
    when it has no readable JSON config (mlx-audio's loader reports that). ``ValueError`` when
    ``config.json`` exists but is not a regular file: mlx-audio would reopen it blocking and
    hang startup (this runs on the event loop)."""
    try:
        return needs_compat(read_config(snapshot))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return False


def _norm(name: str) -> str:
    """Comparison key for file names that is blind to case and Unicode normalisation, the
    two ways a case-insensitive / normalising volume (APFS, HFS+) can make two distinct
    names the same directory entry."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


def weights_name(cfg: dict[str, Any]) -> str:
    """The ``weights_name`` a voice-table config names, validated. It is used as a read
    path under the snapshot and a write path under the compat dir, and the config comes from
    a downloaded repo, so only a plain ``*.safetensors`` basename is accepted. It must not
    collide (case / Unicode-normalisation-insensitively) with a file the build writes itself
    (``default-voice.safetensors``, ``config.json``, ``cond``). A SNAPSHOT entry that differs
    from it only by case / normalisation is refused by ``_snapshot_links`` (it checks every
    entry against the written names, this one included)."""
    name = cfg.get("weights_name")
    if name is None:
        return _DEFAULT_WEIGHTS_NAME
    seps = {os.sep, os.altsep, "/", "\\"} - {None}
    if (
        not isinstance(name, str)
        or not name.endswith(".safetensors")
        or name.startswith(".")
        or "\0" in name
        or any(sep in name for sep in seps)
    ):
        raise ValueError(f"unsupported weights_name in config.json: {name!r}")
    key = _norm(name)
    if key in {_norm(n) for n in (CONFIG_FILE, DEFAULT_VOICE_FILE, _COND_DIR)}:
        raise ValueError(f"weights_name {name!r} collides with a file the compat build writes")
    return name


def _generated_names(cfg: dict[str, Any]) -> tuple[frozenset[str], frozenset[str]]:
    """``(written, sources)``: every name the build writes into the view itself, and the
    subset whose same-named snapshot entry is its legitimate input (so it is read, not
    linked)."""
    if voice_ids(cfg) is None:
        return frozenset({CONFIG_FILE}), frozenset({CONFIG_FILE})
    weights = weights_name(cfg)
    written = frozenset({CONFIG_FILE, weights, DEFAULT_VOICE_FILE, _COND_DIR})
    return written, frozenset({CONFIG_FILE, weights, DEFAULT_VOICE_FILE})


# Snapshot directories mlx-audio searches for voices before ``default-voice.safetensors``.
_SHADOWING_DIRS = frozenset({"voices", "embeddings"})


def _snapshot_links(cfg: dict[str, Any], snapshot: str) -> list[str]:
    """The snapshot entries a view of ``snapshot`` symlinks (everything but the names the build
    writes itself and, for a voice-table model, the directories below).

    ``ValueError`` if an entry could shadow a file the build writes (neither byte-identical to
    a name it legitimately supplies nor distinct from every written name once case / NFC are
    ignored: a hostile local snapshot, e.g. a clone with a ``Default-Voice.safetensors`` or
    ``cond`` symlink, must not steer a write), or, for a voice-table
    model, if the snapshot has any top-level ``*.safetensors`` besides the weights file and the
    placeholder voice: mlx-audio merges EVERY top-level safetensors file in the dir, so a
    linked unsplit one would bring the ``voice_name`` tensors back next to the split weights.

    A voice-table view does not link a snapshot ``voices`` / ``embeddings`` directory (any
    case): mlx-audio looks a ``default`` voice up in those BEFORE ``default-voice.safetensors``
    (``setdefault``), so a ``default.safetensors`` there would replace the generated empty
    prompt for every voice."""
    written, sources = _generated_names(cfg)
    voice_table = voice_ids(cfg) is not None
    keys = {_norm(n) for n in written}
    links: list[str] = []
    for entry in os.listdir(snapshot):
        if entry in sources:
            continue
        if voice_table and _norm(entry) in _SHADOWING_DIRS:
            continue
        if entry in written or _norm(entry) in keys:
            raise ValueError(
                f"snapshot entry {entry!r} collides with a file the compat build writes"
            )
        if voice_table and entry.casefold().endswith(".safetensors"):
            raise ValueError(
                f"snapshot entry {entry!r} is a second top-level safetensors file next to the "
                f"weights {weights_name(cfg)!r}; mlx-audio would merge it back into the split "
                "weights, so this voice-table snapshot is not supported"
            )
        links.append(entry)
    return links


def view_voice_ids(compat_path: str) -> list[str] | None:
    """The ordered voice ids the view's vectors were split for, as written at build time, or
    ``None`` for a view with no voice table. ``ValueError`` for a malformed record."""
    try:
        with open(os.path.join(compat_path, VOICE_IDS_FILE), encoding="utf-8") as fh:
            ids = json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ValueError(f"unreadable voice record in {compat_path}: {exc}") from exc
    if not isinstance(ids, list) or not ids or not all(isinstance(v, str) for v in ids):
        raise ValueError(f"{compat_path}: the voice record holds no usable voice ids")
    return ids


@contextlib.contextmanager
def _dest_lock(final: Path) -> Iterator[None]:
    """Exclusive advisory lock on ONE fixed ``.compat.lock`` file in ``final``'s parent (the
    cache dir; shared by every view in it, builds are rare), so that checking for a view and
    building + publishing it are one step across processes and threads (two starts of the same
    alias build it once). The lock file is never removed (removing it would let two builders
    hold different inodes). ``fcntl`` is imported here, unguarded: a platform without it
    fails loudly instead of running the build unlocked."""
    import fcntl

    path = final.parent / _LOCK_FILE
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # drops the flock


# Temp sibling of a view / quantized dir while it is built (``.<name>.tmp-<pid>-<tid>``), and a
# process's private view of a local snapshot (``.compat-local.tmp-<pid>-<ns>``). The names and
# the pattern the stale-dir sweep (``phonon._sweep_stale_tmp``) matches live here so they cannot
# drift apart; group 1 is the owner's pid (a live owner's dir is never swept).
TMP_NAME_RE = re.compile(r"\..+\.tmp-(\d+)-\d+")


def tmp_sibling(final: Path) -> Path:
    """The temp dir ``final`` is built in before it is renamed into place."""
    return final.parent / f".{final.name}.tmp-{os.getpid()}-{threading.get_ident()}"


_TOKENIZER_NAMES = ("tokenizer.json", "tokenizer.model")


def _require_loader_files(cfg: dict[str, Any], snapshot: str) -> None:
    """``ValueError`` unless ``snapshot`` holds every file mlx-audio 0.6.11's ``pocket_tts``
    loader reads from the view: the weights (the ``weights_name`` file a voice-table build
    splits, else any top-level ``*.safetensors`` besides the default voice, which is what the
    loader globs), a tokenizer (``tokenizer_name``, ``tokenizer.json`` or ``tokenizer.model``;
    with none it resolves a relative path and fails) and, for a model without a voice table,
    ``default-voice.safetensors`` (the only voice it has; without it mlx-audio falls back to a
    foreign voice). huggingface_hub returns a PARTIAL snapshot offline when it has no cached
    tree listing; a pinned view built from one would be published and reused for good."""
    entries = {e for e in os.listdir(snapshot) if os.path.isfile(os.path.join(snapshot, e))}
    missing: list[str] = []
    if voice_ids(cfg) is not None:
        if (weights := weights_name(cfg)) not in entries:
            missing.append(weights)
    else:
        if not any(e.endswith(".safetensors") and e != DEFAULT_VOICE_FILE for e in entries):
            missing.append("a *.safetensors weights file")
        if DEFAULT_VOICE_FILE not in entries:
            missing.append(DEFAULT_VOICE_FILE)
    tokenizers = [cfg.get("tokenizer_name"), *_TOKENIZER_NAMES]
    if not any(isinstance(t, str) and t in entries for t in tokenizers):
        missing.append("a tokenizer (" + " / ".join(_TOKENIZER_NAMES) + ")")
    if missing:
        raise ValueError(
            f"snapshot {snapshot} is incomplete (missing {', '.join(missing)}); it may be a "
            "partial download: fetch it again with network access"
        )


def fsync_path(path: str | Path) -> None:
    """Best-effort flush of the file or directory ``path`` to stable storage: ``F_FULLFSYNC``
    where the platform has it (on macOS a plain ``fsync`` stops at the drive's cache), else
    ``fsync``. A filesystem that rejects both is left as is (the build does not fail)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        import fcntl

        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
    except (ImportError, AttributeError, OSError):
        with contextlib.suppress(OSError):
            os.fsync(fd)
    finally:
        os.close(fd)


def sync_tree(root: Path) -> None:
    """``fsync_path`` every regular file and directory under ``root`` (symlinks are not followed:
    they point into an immutable snapshot), so a dir published by renaming ``root`` can never
    hold a torn file after a power loss."""
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = os.path.join(dirpath, name)
            if not os.path.islink(path):
                fsync_path(path)
        fsync_path(dirpath)


def _build_into(tmp: Path, snapshot: str) -> None:
    """Fill the empty dir ``tmp`` with the view. Every file the build writes goes in FIRST,
    with nothing from the snapshot present yet, so a write can never follow a snapshot
    symlink; only then are the snapshot entries linked (never overwriting)."""
    cfg = read_config(snapshot)
    names = _snapshot_links(cfg, snapshot)  # refuses a colliding entry before any write
    _require_loader_files(cfg, snapshot)
    targets = {name: os.path.realpath(os.path.join(snapshot, name)) for name in names}
    for name, target in targets.items():
        if not os.path.exists(target):
            raise ValueError(f"snapshot entry {name!r} is a dangling link ({target})")
    voices = voice_ids(cfg)
    if voices:
        weights = weights_name(cfg)
        src = os.path.join(snapshot, weights)
        _split_voice_weights(src, tmp, weights, len(voices), int(cfg["mimi"]["dimension"]))
        with open(tmp / VOICE_IDS_FILE, "x", encoding="utf-8") as fh:
            json.dump(voices, fh)
    with open(tmp / CONFIG_FILE, "x", encoding="utf-8") as fh:
        json.dump(rewrite_config(cfg), fh)
    for name, target in targets.items():
        try:
            os.symlink(target, tmp / name)
        except FileExistsError as exc:
            raise ValueError(
                f"snapshot entry {name!r} collides with a file the compat build wrote"
            ) from exc


def build_compat_dir(snapshot: str, dest: str) -> str:
    """The view of the PINNED (immutable) ``snapshot`` at ``dest``: every snapshot entry
    symlinked except ``config.json`` (the rewritten one) and, for a voice-table model, the files
    the build generates. ``dest`` only ever appears by an atomic rename of a complete temp view,
    so an existing ``dest`` is complete and is returned as is. Otherwise, under ``_dest_lock``,
    it is built into an empty temp sibling, flushed to disk (``sync_tree``) and renamed into
    place; a failed build leaves no ``dest`` and no temp dir. Never deletes or renames an
    existing ``dest``. ``ValueError`` for a hostile, ambiguous or incomplete snapshot (see
    ``_build_into``). Returns ``dest``."""
    final = Path(dest)
    if final.is_dir():
        return str(final)
    final.parent.mkdir(parents=True, exist_ok=True)
    with _dest_lock(final):
        if final.is_dir():
            return str(final)  # a concurrent builder published it while this one waited
        tmp = tmp_sibling(final)
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir()
        try:
            _build_into(tmp, snapshot)
            sync_tree(tmp)
            try:
                os.rename(tmp, final)
            except OSError as exc:
                # Only a finished view already at ``dest`` counts as a lost race.
                if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY) or not final.is_dir():
                    raise
            fsync_path(final.parent)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return str(final)


def private_view_path(parent: Path) -> Path:
    """A fresh name for this process's private view of an unpinned local snapshot. It matches
    ``TMP_NAME_RE`` with this process's pid, so ``phonon._sweep_stale_tmp`` reclaims it once the
    process is dead (a crashed server) and never while it runs."""
    return parent / f".compat-local.tmp-{os.getpid()}-{time.time_ns()}"


def build_private_view(snapshot: str, dest: str) -> str:
    """Build the view of an unpinned (mutable) local ``snapshot`` into the NEW dir ``dest``
    (``private_view_path``), for one process's use only: nothing else reads it, it is never
    reused, and the caller removes it when it stops. A failed build removes ``dest``."""
    final = Path(dest)
    final.parent.mkdir(parents=True, exist_ok=True)
    final.mkdir()  # exclusive: never builds into an existing dir
    try:
        _build_into(final, snapshot)
    except BaseException:
        shutil.rmtree(final, ignore_errors=True)
        raise
    return str(final)


def _require_voice_rows(rows: int, n_voices: int) -> None:
    """The lookup table must have a row per voice: each voice's index comes from the
    config's ``possible_values`` and mlx does not bounds-check, so a short ``embed.weight``
    (silently clamped by a slice) would give out-of-range indices at synthesis time."""
    if rows < n_voices:
        raise ValueError(
            f"voice table lists {n_voices} voices but embed.weight has only {rows} rows"
        )


def _split_voice_weights(
    src: str, dest: Path, weights_name: str, n_voices: int, speaker_dim: int
) -> None:
    """Write ``dest/weights_name`` without the ``voice_name`` tensors and
    ``dest/cond/voice_conditioning.safetensors`` holding the per-voice conditioning
    vectors (``[n_voices, d_model]``, float32). Imports mlx (this runs on the start path).

    The voice-table checkpoint has no speaker conditioner at all, but mlx-audio always
    builds a ``speaker_proj_weight`` and, with no ``default-voice.safetensors``, prompts the
    model with a foreign voice. So the dir also gets a zero placeholder projection and a
    ZERO-LENGTH default speaker latent (``speaker_wavs`` ``[1, speaker_dim, 0]``): generation
    then runs with an empty speaker prompt, which is what this model was trained for."""
    import mlx.core as mx  # type: ignore

    weights = mx.load(src)
    embed = weights[_VOICE_KEY_PREFIX + "embed.weight"]
    _require_voice_rows(int(embed.shape[0]), n_voices)
    proj = weights[_VOICE_KEY_PREFIX + "output_proj.weight"]
    vectors = embed[:n_voices].astype(mx.float32) @ proj.astype(mx.float32).T
    # The checkpoint names the Mimi decoder's output projection ``output_proj.N``; mlx-audio's
    # ``ProjectedTransformer`` keeps them in a list called ``output_projs``.
    kept = {
        k.replace(".decoder_transformer.output_proj.", ".decoder_transformer.output_projs."): v
        for k, v in weights.items()
        if not k.startswith(_VOICE_KEY_PREFIX)
    }
    kept["flow_lm.condition_provider.conditioners.speaker_wavs.output_proj.weight"] = mx.zeros(
        (proj.shape[0], speaker_dim), dtype=mx.float32
    )
    mx.save_safetensors(str(dest / weights_name), kept)
    mx.save_safetensors(
        str(dest / DEFAULT_VOICE_FILE),
        {"speaker_wavs": mx.zeros((1, speaker_dim, 0), dtype=mx.float32)},
    )
    (dest / _COND_DIR).mkdir()
    mx.save_safetensors(str(dest / VOICE_VECTORS_FILE), {"voices": vectors})


def load_voice_vectors(compat_path: str) -> Any:
    """The ``[n_voices, d_model]`` per-voice conditioning array written by the build."""
    import mlx.core as mx  # type: ignore

    return mx.load(os.path.join(compat_path, VOICE_VECTORS_FILE))["voices"]


@contextlib.contextmanager
def loader_patches() -> Iterator[None]:
    """Apply the two mlx-audio patches for the duration of one model load, then restore
    the originals (also on error). The lock is taken BEFORE the originals are read: a second
    overlapping load must see the real methods, not the first load's wrappers (it would
    restore those afterwards and leave mlx-audio patched for good)."""
    import mlx.core as mx  # type: ignore
    from mlx_audio.tts.models.pocket_tts import mimi as _mimi  # type: ignore
    from mlx_audio.tts.models.pocket_tts import pocket_tts as _pt  # type: ignore

    with _PATCH_LOCK:
        orig_from_config = _mimi.MimiAdapter.__dict__["from_config"]
        orig_init = _pt.Model.__init__
        from_config_fn = orig_from_config.__func__

        def from_config(cls, config):  # noqa: ANN001
            adapter = from_config_fn(cls, config)
            in_dim = config.transformer.input_dimension
            if adapter.upsample is not None and in_dim != adapter.dimension:
                stride = int(adapter.encoder_frame_rate / adapter.frame_rate)
                adapter.upsample = _mimi.ConvTrUpsample1d(stride, dim=in_dim, causal=True)
            return adapter

        def model_init(self, config, *args, **kwargs):  # noqa: ANN001
            orig_init(self, config, *args, **kwargs)
            qdim = self.config.mimi.quantizer.output_dimension
            if self.speaker_proj_weight.shape[1] != qdim:
                self.speaker_proj_weight = mx.zeros((self.speaker_proj_weight.shape[0], qdim))

        _mimi.MimiAdapter.from_config = classmethod(from_config)
        _pt.Model.__init__ = model_init
        try:
            yield
        finally:
            _mimi.MimiAdapter.from_config = orig_from_config
            _pt.Model.__init__ = orig_init
