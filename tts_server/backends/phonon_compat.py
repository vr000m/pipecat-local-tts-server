"""Loader compatibility for the small Gradium Phonon checkpoints (``phonon-8m`` /
``phonon-15m`` / ``phonon-9v``) on mlx-audio's ``pocket_tts`` model.

These repos ship a newer config than the 31M model: ``mimi.decoder_dimension`` (the
Mimi decoder runs at 128 dimensions, with no output projection) and a ``speaker_mimi``
section for a speaker encoder whose weights are NOT in the checkpoint. mlx-audio
(verified on 0.6.11) mis-sizes three things for such a config; this module fixes them
without touching mlx-audio on disk:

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

Lean: stdlib only at module load; mlx / mlx_audio are imported inside the patch context.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import threading
import unicodedata
from collections.abc import Iterator
from pathlib import Path
from typing import Any

try:  # POSIX only; the build lock degrades to a no-op where it is missing
    import fcntl
except ImportError:  # pragma: no cover - not reachable on macOS / Linux
    fcntl = None  # type: ignore[assignment]

# Serialises the process-wide monkeypatching (one model load at a time).
_PATCH_LOCK = threading.Lock()

_MIMI_PASSTHROUGH = ("sample_rate", "channels", "frame_rate", "gelu")

# Bump when ``rewrite_config`` / ``_split_voice_weights`` change what they write, so a cached
# compat dir built by older code is not reused (it is part of the cache key, see phonon.py).
COMPAT_FORMAT = 1

VOICE_CONDITIONER = "voice_name"
VOICE_VECTORS_FILE = os.path.join("cond", "voice_conditioning.safetensors")
# Identity (size, mtime, ctime, inode) of the source weights a voice-table view was split from
# (see ``_view_is_current``).
SOURCE_STAMP_FILE = ".source-weights.json"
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


def snapshot_needs_compat(snapshot: str) -> bool:
    """Whether the snapshot at ``snapshot`` has a config that needs the compat path."""
    try:
        with open(os.path.join(snapshot, "config.json"), encoding="utf-8") as fh:
            return needs_compat(json.load(fh))
    except (OSError, ValueError):
        return False


def _norm(name: str) -> str:
    """Comparison key for file names that is blind to case and Unicode normalisation, the
    two ways a case-insensitive / normalising volume (APFS, HFS+) can make two distinct
    names the same directory entry."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


def weights_name(cfg: dict[str, Any], snapshot: str) -> str:
    """The ``weights_name`` a voice-table config names, validated. It is used as a read
    path under ``snapshot`` and a write path under the compat dir, and the config comes from
    a downloaded repo, so only a plain ``*.safetensors`` basename is accepted. It must not
    collide (case / Unicode-normalisation-insensitively) with a file the build writes itself
    (``default-voice.safetensors``, the stamp, ``config.json``), nor differ only that way
    from a snapshot entry: on a case-insensitive volume the two would be one file."""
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
    if key in {_norm(n) for n in (CONFIG_FILE, DEFAULT_VOICE_FILE, SOURCE_STAMP_FILE, _COND_DIR)}:
        raise ValueError(f"weights_name {name!r} collides with a file the compat build writes")
    for entry in os.listdir(snapshot):
        if entry != name and _norm(entry) == key:
            raise ValueError(f"weights_name {name!r} is ambiguous with snapshot entry {entry!r}")
    return name


def _generated_names(cfg: dict[str, Any], snapshot: str) -> tuple[frozenset[str], frozenset[str]]:
    """``(written, sources)``: every name the build writes into the view itself, and the
    subset whose same-named snapshot entry is its legitimate input (so it is read, not
    linked). The single list the build, the entry skip-set and ``_view_is_current`` share."""
    if voice_ids(cfg) is None:
        return frozenset({CONFIG_FILE}), frozenset({CONFIG_FILE})
    weights = weights_name(cfg, snapshot)
    written = frozenset({CONFIG_FILE, weights, DEFAULT_VOICE_FILE, SOURCE_STAMP_FILE, _COND_DIR})
    return written, frozenset({CONFIG_FILE, weights, DEFAULT_VOICE_FILE})


def _view_entries(cfg: dict[str, Any], snapshot: str) -> list[str]:
    """The snapshot entries the view symlinks. ``ValueError`` if an entry could shadow a
    file the build writes: it is neither byte-identical to a name it legitimately supplies
    nor distinct from every written name once case / NFC are ignored (a hostile local
    snapshot, e.g. a clone with ``.source-weights.json`` or ``Default-Voice.safetensors``
    symlinks, must not steer a write)."""
    written, sources = _generated_names(cfg, snapshot)
    keys = {_norm(n) for n in written}
    names: list[str] = []
    for entry in os.listdir(snapshot):
        if entry in sources:
            continue
        if entry in written or _norm(entry) in keys:
            raise ValueError(
                f"snapshot entry {entry!r} collides with a file the compat build writes"
            )
        names.append(entry)
    return names


def _source_stamp(weights_path: str) -> dict[str, int]:
    """Identity of the source weights. ``ctime`` cannot be restored from user space (unlike
    ``mtime``) and ``ino`` changes when a file is replaced, so a same-size replacement with
    a restored mtime is still seen."""
    st = os.stat(weights_path)  # follows the HF snapshot symlink to the blob
    return {
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "ctime_ns": st.st_ctime_ns,
        "ino": st.st_ino,
    }


def _view_is_current(final: Path, snapshot: str) -> bool:
    """Whether the cached ``final`` is still a valid view of THIS ``snapshot``: every symlinked
    entry points at the snapshot's current file, its ``config.json`` is the rewrite of the
    CURRENT source config, and (voice-table models) the generated outputs exist and the
    weights they were split from are unchanged. A dir built for another snapshot (an unpinned
    local path), left dangling by a moved/cleared Hugging Face cache, split from since-replaced
    weights, or missing an output is stale."""
    try:
        with open(os.path.join(snapshot, CONFIG_FILE), encoding="utf-8") as fh:
            cfg = json.load(fh)
        for name in _view_entries(cfg, snapshot):
            link = final / name
            if not link.is_symlink() or os.path.realpath(link) != os.path.realpath(
                os.path.join(snapshot, name)
            ):
                return False
        view_config = final / CONFIG_FILE
        if view_config.is_symlink():
            return False
        with open(view_config, encoding="utf-8") as fh:
            if json.load(fh) != rewrite_config(cfg):
                return False
        if voice_ids(cfg) is not None:
            weights = weights_name(cfg, snapshot)
            # The split weights are copies, so a symlink check cannot see them go stale, and
            # every generated output must be there or the load fails on every start.
            if (final / _COND_DIR).is_symlink():
                return False
            for rel in (weights, DEFAULT_VOICE_FILE, VOICE_VECTORS_FILE):
                out = final / rel
                if out.is_symlink() or not out.is_file():
                    return False
            with open(final / SOURCE_STAMP_FILE, encoding="utf-8") as fh:
                built_from = json.load(fh)
            if built_from != _source_stamp(os.path.join(snapshot, weights)):
                return False
        return True
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


@contextlib.contextmanager
def _dest_lock(final: Path) -> Iterator[None]:
    """Exclusive advisory lock on a sibling ``<dest>.lock`` file, so that checking a view,
    clearing it and renaming a fresh one in are one step across processes and threads (a
    second builder must not delete the view a first one just installed while a server is
    loading from it). The lock file is never removed (removing it would let two builders
    hold different inodes)."""
    if fcntl is None:  # pragma: no cover - not reachable on macOS / Linux
        yield
        return
    path = final.parent / f"{final.name}.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # drops the flock


def _build_into(tmp: Path, snapshot: str) -> None:
    """Fill the empty dir ``tmp`` with the view. Every file the build writes goes in FIRST,
    with nothing from the snapshot present yet, so a write can never follow a snapshot
    symlink; only then are the snapshot entries linked (never overwriting)."""
    with open(os.path.join(snapshot, CONFIG_FILE), encoding="utf-8") as fh:
        cfg = json.load(fh)
    names = _view_entries(cfg, snapshot)  # refuses a colliding entry before anything is written
    voices = voice_ids(cfg)
    if voices:
        weights = weights_name(cfg, snapshot)
        src = os.path.join(snapshot, weights)
        stamp = _source_stamp(src)  # taken before the read, so a later change is seen
        _split_voice_weights(src, tmp, weights, len(voices), int(cfg["mimi"]["dimension"]))
        with open(tmp / SOURCE_STAMP_FILE, "x", encoding="utf-8") as fh:
            json.dump(stamp, fh)
    with open(tmp / CONFIG_FILE, "x", encoding="utf-8") as fh:
        json.dump(rewrite_config(cfg), fh)
    for name in names:
        try:
            os.symlink(os.path.realpath(os.path.join(snapshot, name)), tmp / name)
        except FileExistsError as exc:
            raise ValueError(
                f"snapshot entry {name!r} collides with a file the compat build wrote"
            ) from exc


def build_compat_dir(snapshot: str, dest: str) -> str:
    """Materialise ``dest``: every snapshot file symlinked except ``config.json`` (the
    rewritten one) and, for a voice-table model, the files the build generates. An existing
    ``dest`` is reused only while it is still a valid view of ``snapshot``
    (``_view_is_current``); otherwise it is rebuilt in a temp sibling OUTSIDE the lock, then
    swapped in under ``_dest_lock`` after re-checking, so a concurrent builder's finished view
    is kept rather than deleted. ``ValueError`` for a snapshot whose entries or
    ``weights_name`` collide with the files the build writes. Returns ``dest``."""
    final = Path(dest)
    if final.is_dir() and _view_is_current(final, snapshot):
        return str(final)
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = final.parent / f".{final.name}.tmp-{os.getpid()}-{threading.get_ident()}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    try:
        _build_into(tmp, snapshot)
        with _dest_lock(final):
            if final.is_dir() and _view_is_current(final, snapshot):
                return str(final)  # a concurrent builder finished first: keep its view
            if final.is_dir():
                shutil.rmtree(final, ignore_errors=True)
            try:
                tmp.rename(final)
            except OSError:
                # Only a concurrent builder's finished view counts as a lost race; a
                # ``final`` that survived the ``rmtree`` above (partly removed) must not be
                # handed back.
                if not (final.is_dir() and _view_is_current(final, snapshot)):
                    raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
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
