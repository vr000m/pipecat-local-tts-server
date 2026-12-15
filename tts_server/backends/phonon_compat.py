"""Loader compatibility for the small Gradium Phonon checkpoints (``phonon-8m`` /
``phonon-15m``) on mlx-audio's ``pocket_tts`` model.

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
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# Serialises the process-wide monkeypatching (one model load at a time).
_PATCH_LOCK = threading.Lock()

_MIMI_PASSTHROUGH = ("sample_rate", "channels", "frame_rate", "gelu")

# Bump when ``rewrite_config`` / ``_split_voice_weights`` change what they write, so a cached
# compat dir built by older code is not reused (it is part of the cache key, see phonon.py).
COMPAT_FORMAT = 1

VOICE_CONDITIONER = "voice_name"
VOICE_VECTORS_FILE = os.path.join("cond", "voice_conditioning.safetensors")
# Size + mtime of the source weights a voice-table view was split from (see ``_view_is_current``).
SOURCE_STAMP_FILE = ".source-weights.json"
_DEFAULT_WEIGHTS_NAME = "model.safetensors"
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


def weights_name(cfg: dict[str, Any], snapshot: str) -> str:
    """The ``weights_name`` a voice-table config names, validated. It is used as a read
    path under ``snapshot`` and a write path under the compat dir, and the config comes from
    a downloaded repo, so only a plain ``*.safetensors`` basename is accepted. A snapshot
    entry that differs from it only by case is refused too: on a case-insensitive filesystem
    the write would go through that entry's symlink into the Hugging Face cache."""
    name = cfg.get("weights_name")
    if name is None:
        return _DEFAULT_WEIGHTS_NAME
    seps = {os.sep, os.altsep, "/", "\\"} - {None}
    if (
        not isinstance(name, str)
        or not name.endswith(".safetensors")
        or name.startswith(".")
        or name == "default-voice.safetensors"
        or "\0" in name
        or any(sep in name for sep in seps)
    ):
        raise ValueError(f"unsupported weights_name in config.json: {name!r}")
    folded = name.casefold()
    for entry in os.listdir(snapshot):
        if entry != name and entry.casefold() == folded:
            raise ValueError(f"weights_name {name!r} is ambiguous with snapshot entry {entry!r}")
    return name


def _skipped_names(cfg: dict[str, Any], snapshot: str) -> set[str]:
    """Snapshot entries the compat dir does NOT symlink (it writes its own)."""
    if voice_ids(cfg) is None:
        return {"config.json"}
    return {"config.json", weights_name(cfg, snapshot), "default-voice.safetensors"}


def _source_stamp(weights_path: str) -> dict[str, int]:
    st = os.stat(weights_path)  # follows the HF snapshot symlink to the blob
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _view_is_current(final: Path, snapshot: str) -> bool:
    """Whether the cached ``final`` is still a view of THIS ``snapshot``: every symlinked
    entry points at the snapshot's current file, and (voice-table models) the weights it
    was split from are unchanged. A dir built for another snapshot (an unpinned local path),
    left dangling by a moved/cleared Hugging Face cache, or split from since-replaced
    weights is stale."""
    try:
        with open(os.path.join(snapshot, "config.json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
        skip = _skipped_names(cfg, snapshot)
        for entry in os.scandir(snapshot):
            if entry.name in skip:
                continue
            link = final / entry.name
            if not link.is_symlink() or os.path.realpath(link) != os.path.realpath(entry.path):
                return False
        if voice_ids(cfg) is not None:
            # The split weights are copies, so a symlink check cannot see them go stale.
            with open(final / SOURCE_STAMP_FILE, encoding="utf-8") as fh:
                built_from = json.load(fh)
            if built_from != _source_stamp(os.path.join(snapshot, weights_name(cfg, snapshot))):
                return False
        return (final / "config.json").is_file()
    except (OSError, ValueError):
        return False


def build_compat_dir(snapshot: str, dest: str) -> str:
    """Materialise ``dest``: every snapshot file symlinked except ``config.json``, which
    is the rewritten one. Crash-safe (temp sibling + atomic rename). An existing ``dest``
    is reused only while it is still a view of ``snapshot`` (``_view_is_current``);
    otherwise it is rebuilt. Returns ``dest``."""
    final = Path(dest)
    if final.is_dir():
        if _view_is_current(final, snapshot):
            return str(final)
        shutil.rmtree(final, ignore_errors=True)
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = final.parent / f".{final.name}.tmp-{os.getpid()}-{threading.get_ident()}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    try:
        with open(os.path.join(snapshot, "config.json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
        voices = voice_ids(cfg)
        skip = _skipped_names(cfg, snapshot)
        for entry in os.scandir(snapshot):
            if entry.name not in skip:
                os.symlink(os.path.realpath(entry.path), tmp / entry.name)
        if voices:
            name = weights_name(cfg, snapshot)
            src = os.path.join(snapshot, name)
            stamp = _source_stamp(src)  # taken before the read, so a later change is seen
            _split_voice_weights(src, tmp, name, len(voices), int(cfg["mimi"]["dimension"]))
            with open(tmp / SOURCE_STAMP_FILE, "w", encoding="utf-8") as fh:
                json.dump(stamp, fh)
        with open(tmp / "config.json", "w", encoding="utf-8") as fh:
            json.dump(rewrite_config(cfg), fh)
        try:
            tmp.rename(final)
        except OSError:
            # Only a concurrent builder's finished view counts as a lost race; a ``final``
            # that survived the ``rmtree`` above (partly removed) must not be handed back.
            if not (final.is_dir() and _view_is_current(final, snapshot)):
                raise
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    shutil.rmtree(tmp, ignore_errors=True)
    return str(final)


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
        str(dest / "default-voice.safetensors"),
        {"speaker_wavs": mx.zeros((1, speaker_dim, 0), dtype=mx.float32)},
    )
    (dest / "cond").mkdir()
    mx.save_safetensors(str(dest / VOICE_VECTORS_FILE), {"voices": vectors})


def load_voice_vectors(compat_path: str) -> Any:
    """The ``[n_voices, d_model]`` per-voice conditioning array written by the build."""
    import mlx.core as mx  # type: ignore

    return mx.load(os.path.join(compat_path, VOICE_VECTORS_FILE))["voices"]


@contextlib.contextmanager
def loader_patches() -> Iterator[None]:
    """Apply the two mlx-audio patches for the duration of one model load, then restore
    the originals (also on error)."""
    import mlx.core as mx  # type: ignore
    from mlx_audio.tts.models.pocket_tts import mimi as _mimi  # type: ignore
    from mlx_audio.tts.models.pocket_tts import pocket_tts as _pt  # type: ignore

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

    with _PATCH_LOCK:
        _mimi.MimiAdapter.from_config = classmethod(from_config)
        _pt.Model.__init__ = model_init
        try:
            yield
        finally:
            _mimi.MimiAdapter.from_config = orig_from_config
            _pt.Model.__init__ = orig_init
