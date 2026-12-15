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

THREAT MODEL. (a) The pinned Hugging Face aliases are immutable snapshots. (b) An unpinned
local ``--model <dir>`` is supported, but treated as possibly hostile or edited while a server
runs. (c) The builder guarantees: it never writes through a snapshot symlink (everything it
writes goes in first, into an empty temp dir); it never publishes a view that is not current
for the snapshot (``_view_is_current``, re-checked under the lock), nor one whose name
(``snapshot_identity``) no longer matches the snapshot (``SnapshotChanged``: the caller
recomputes the name and rebuilds); it never deletes a published view in place (a changed
snapshot yields a differently named view, and a stale view at the very same path is moved
aside, not removed). Nothing ever deletes a published view or an aside automatically: no
age or mtime can tell whether a running server still reads one (pocket_tts re-reads
``default-voice.safetensors`` from the view on every utterance), so superseded views
accumulate until an operator removes them by hand. Only the builder's own abandoned temp dirs
are swept (``phonon._sweep_stale_tmp``). (d) It does NOT defend: a hostile directory is still loaded by mlx-audio's own
loader, and a same-user process that edits the cache can break any view.

Lean: stdlib only at module load; mlx / mlx_audio are imported inside the patch context.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import stat
import struct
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
    "SnapshotChanged",
    "build_compat_dir",
    "load_voice_vectors",
    "loader_patches",
    "snapshot_identity",
    "snapshot_needs_compat",
    "tmp_sibling",
    "view_voice_ids",
]

# Serialises the process-wide monkeypatching (one model load at a time).
_PATCH_LOCK = threading.Lock()

_MIMI_PASSTHROUGH = ("sample_rate", "channels", "frame_rate", "gelu")

# Bump when ``rewrite_config`` / ``_split_voice_weights`` change what they write, so a cached
# compat dir built by older code is not reused (it is part of the cache key, see phonon.py).
# Not bumped for the view's content-addressed name (``snapshot_identity``) or the in-view voice
# ids: neither shipped before, and an older view is never looked up under the new name.
COMPAT_FORMAT = 2

VOICE_CONDITIONER = "voice_name"
VOICE_VECTORS_FILE = os.path.join("cond", "voice_conditioning.safetensors")
# Identity (size, mtime, ctime, inode) of the source weights, plus the ordered voice ids (row i
# of the vectors = ids[i]), a voice-table view was split from (see ``_view_is_current``).
SOURCE_STAMP_FILE = ".source-weights.json"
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


def weights_name(cfg: dict[str, Any]) -> str:
    """The ``weights_name`` a voice-table config names, validated. It is used as a read
    path under the snapshot and a write path under the compat dir, and the config comes from
    a downloaded repo, so only a plain ``*.safetensors`` basename is accepted. It must not
    collide (case / Unicode-normalisation-insensitively) with a file the build writes itself
    (``default-voice.safetensors``, the stamp, ``config.json``). A SNAPSHOT entry that differs
    from it only by case / normalisation is refused by ``_expected_view`` (it checks every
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
    if key in {_norm(n) for n in (CONFIG_FILE, DEFAULT_VOICE_FILE, SOURCE_STAMP_FILE, _COND_DIR)}:
        raise ValueError(f"weights_name {name!r} collides with a file the compat build writes")
    return name


def _generated_names(cfg: dict[str, Any]) -> tuple[frozenset[str], frozenset[str]]:
    """``(written, sources)``: every name the build writes into the view itself, and the
    subset whose same-named snapshot entry is its legitimate input (so it is read, not
    linked). The single list the build and ``_expected_view`` share."""
    if voice_ids(cfg) is None:
        return frozenset({CONFIG_FILE}), frozenset({CONFIG_FILE})
    weights = weights_name(cfg)
    written = frozenset({CONFIG_FILE, weights, DEFAULT_VOICE_FILE, SOURCE_STAMP_FILE, _COND_DIR})
    return written, frozenset({CONFIG_FILE, weights, DEFAULT_VOICE_FILE})


# Snapshot directories mlx-audio searches for voices before ``default-voice.safetensors``.
_SHADOWING_DIRS = frozenset({"voices", "embeddings"})


def _expected_view(cfg: dict[str, Any], snapshot: str) -> tuple[list[str], frozenset[str]]:
    """``(links, written)``: THE description of a view of ``snapshot`` -- the snapshot
    entries it symlinks and the names the build writes into it. Its directory listing is
    exactly ``links`` plus ``written`` (``_view_is_current`` requires equality).

    ``ValueError`` if an entry could shadow a file the build writes (neither byte-identical to
    a name it legitimately supplies nor distinct from every written name once case / NFC are
    ignored: a hostile local snapshot, e.g. a clone with ``.source-weights.json`` or
    ``Default-Voice.safetensors`` symlinks, must not steer a write), or, for a voice-table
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
    return links, written


def _source_stamp(weights_path: str, voices: list[str]) -> dict[str, Any]:
    """Identity of the source weights and the ordered voice ids they were split for (row i of
    the vectors is ``voice_ids[i]``). ``ctime`` cannot be restored from user space (unlike
    ``mtime``) and ``ino`` changes when a file is replaced, so a same-size replacement with a
    restored mtime is still seen. The rewritten config drops the voice table, so the ids kept
    here are what notices a voice removed, restored or reordered, and what the server reads
    (``view_voice_ids``) instead of the live snapshot config, which can change after the build."""
    st = os.stat(weights_path)  # follows the HF snapshot symlink to the blob
    return {
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "ctime_ns": st.st_ctime_ns,
        "ino": st.st_ino,
        "voice_ids": list(voices),
    }


def view_voice_ids(compat_path: str) -> list[str] | None:
    """The ordered voice ids the view's vectors were split for, as recorded at build time, or
    ``None`` for a view with no voice table. ``ValueError`` for a malformed record."""
    try:
        with open(os.path.join(compat_path, SOURCE_STAMP_FILE), encoding="utf-8") as fh:
            ids = json.load(fh).get("voice_ids")
    except FileNotFoundError:
        return None
    except (OSError, AttributeError) as exc:
        raise ValueError(f"unreadable voice record in {compat_path}: {exc}") from exc
    if not isinstance(ids, list) or not ids or not all(isinstance(v, str) for v in ids):
        raise ValueError(f"{compat_path}: the source stamp holds no usable voice_ids")
    return ids


def _content_stat(path: str) -> list[int] | None:
    """``[size, mtime_ns]`` of the regular file ``path`` resolves to (links followed), else
    ``None`` (a directory, or a dangling link). ctime / atime / inode are left out on purpose:
    they change without the content changing."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return [st.st_size, st.st_mtime_ns] if stat.S_ISREG(st.st_mode) else None


def snapshot_identity(snapshot: str) -> str:
    """Eight hex digits naming everything a view of ``snapshot`` is built from: the digest of
    its ``config.json`` bytes, its top-level entries, where each resolves to and the size and
    mtime of each regular file (so replacing a linked file such as ``default-voice.safetensors``
    in place, which the view reads on every utterance, is a different identity; Hugging Face
    blobs are immutable, so a pinned snapshot never changes it), and (voice-table models) the
    source-weights stamp and voice ids. The view's directory name carries them
    (``phonon._compat_dest``), so a changed snapshot publishes a DIFFERENT directory and the
    one a server may still be reading is left alone. Raises like the build would (a missing or
    unparsable config, a missing weights file, a bad ``weights_name``)."""
    with open(os.path.join(snapshot, CONFIG_FILE), "rb") as fh:
        raw = fh.read()
    cfg = json.loads(raw)
    voices = voice_ids(cfg)
    entries = []
    for name in sorted(os.listdir(snapshot)):
        path = os.path.join(snapshot, name)
        entries.append([name, os.path.realpath(path), _content_stat(path)])
    identity = {
        "config": hashlib.sha256(raw).hexdigest(),
        "entries": entries,
        "stamp": _source_stamp(os.path.join(snapshot, weights_name(cfg)), voices)
        if voices
        else None,
    }
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode("utf-8")).hexdigest()[:8]


_MAX_SAFETENSORS_HEADER = 64 * 1024 * 1024
# Bytes per element of every safetensors dtype; an unknown dtype is invalid (so stale).
_ST_ITEMSIZE = {
    "BOOL": 1, "U8": 1, "I8": 1, "F8_E5M2": 1, "F8_E4M3": 1,
    "I16": 2, "U16": 2, "F16": 2, "BF16": 2,
    "I32": 4, "U32": 4, "F32": 4,
    "I64": 8, "U64": 8, "F64": 8,
}  # fmt: skip


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_tensor_entry(path: Path, key: str, meta: Any, data_size: int) -> None:
    """``ValueError`` unless the header entry ``meta`` describes a tensor whose bytes lie
    inside the ``data_size``-byte data section and are EXACTLY ``prod(shape) * itemsize`` long
    (a declared shape with no data would pass a range check alone and fail in MLX's loader)."""
    try:
        itemsize = _ST_ITEMSIZE[meta["dtype"]]
        shape = meta["shape"]
        start, end = meta["data_offsets"]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"{path}: malformed or unsupported tensor entry {key!r}") from exc
    if not isinstance(shape, list) or not all(_is_int(d) and d >= 0 for d in shape):
        raise ValueError(f"{path}: bad shape for tensor {key!r}")
    if not (_is_int(start) and _is_int(end)) or not 0 <= start <= end:
        raise ValueError(f"{path}: bad data offsets for tensor {key!r}")
    if end > data_size:
        raise ValueError(f"{path}: truncated (tensor {key!r} ends past the end of the file)")
    if end - start != math.prod(shape) * itemsize:
        raise ValueError(
            f"{path}: tensor {key!r} holds {end - start} bytes, not {shape} x {itemsize}"
        )


def _safetensors_header(path: Path) -> dict[str, Any]:
    """The JSON header of a structurally complete safetensors file (stdlib only: an 8-byte
    little-endian length, the JSON, then the data it addresses). ``ValueError`` if the file is
    empty, truncated or malformed, or if any tensor's byte range is not exactly its shape x
    dtype size, so a cut-short or hollow generated output is not taken for a view."""
    size = os.stat(path).st_size
    with open(path, "rb") as fh:
        raw = fh.read(8)
        if len(raw) != 8:
            raise ValueError(f"{path}: too short for a safetensors header")
        (hlen,) = struct.unpack("<Q", raw)
        if not 0 < hlen <= _MAX_SAFETENSORS_HEADER or 8 + hlen > size:
            raise ValueError(f"{path}: bad safetensors header length {hlen}")
        header = json.loads(fh.read(hlen))
    if not isinstance(header, dict):
        raise ValueError(f"{path}: safetensors header is not an object")
    for key, meta in header.items():
        if key != "__metadata__":
            _check_tensor_entry(path, key, meta, size - 8 - hlen)
    return header


def _check_generated_outputs(final: Path, n_voices: int, d_model: int, speaker_dim: int) -> None:
    """Raise unless the voice-table build's outputs in ``final`` are loadable-shaped: the
    placeholder voice is exactly the float32 ``[1, speaker_dim, 0]`` latent ``_split_voice_weights``
    writes (a byte-consistent tensor of another shape is discarded by strict loading and every
    request then fails), and the vectors file is float32 ``[n_voices, d_model]`` (one row per
    configured voice; a short, hollow or cut-off file would fail the load, or index past the
    end, on every start)."""
    for rel in (DEFAULT_VOICE_FILE, VOICE_VECTORS_FILE):
        if (final / rel).is_symlink():
            raise ValueError(f"{rel} is a symlink")
    prompt = _safetensors_header(final / DEFAULT_VOICE_FILE).get("speaker_wavs")
    if not isinstance(prompt, dict) or (prompt.get("dtype"), prompt.get("shape")) != (
        "F32",
        [1, speaker_dim, 0],
    ):
        raise ValueError(f"placeholder voice {prompt!r} is not float32 [1, {speaker_dim}, 0]")
    vectors = _safetensors_header(final / VOICE_VECTORS_FILE).get("voices")
    if not isinstance(vectors, dict) or (vectors.get("dtype"), vectors.get("shape")) != (
        "F32",
        [n_voices, d_model],
    ):
        raise ValueError(f"voice vectors {vectors!r} are not float32 [{n_voices}, {d_model}]")


def _view_is_current(final: Path, snapshot: str) -> bool:
    """Whether the cached ``final`` is exactly the view of THIS ``snapshot`` as it is NOW.

    * its directory listing equals ``_expected_view`` (no entry for a file the snapshot no
      longer has, none missing), and every link points at the snapshot's current file;
    * its ``config.json`` is the rewrite of the CURRENT source config;
    * (voice-table models) the generated outputs are loadable-shaped (``_check_generated_outputs``)
      and the stamp -- source weights identity + voice-table digest -- matches.

    A dir built for another snapshot (an unpinned local path), left dangling by a moved or
    cleared Hugging Face cache, split from since-replaced weights or a different voice table,
    cut short, or holding extra entries is stale."""
    try:
        with open(os.path.join(snapshot, CONFIG_FILE), encoding="utf-8") as fh:
            cfg = json.load(fh)
        links, written = _expected_view(cfg, snapshot)
        if set(os.listdir(final)) != set(links) | written:
            return False
        for name in links:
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
        voices = voice_ids(cfg)
        if voices is not None:
            weights = weights_name(cfg)
            # The split weights are copies, so a symlink check cannot see them go stale, and
            # every generated output must be there or the load fails on every start.
            if (final / _COND_DIR).is_symlink() or os.listdir(final / _COND_DIR) != [
                os.path.basename(VOICE_VECTORS_FILE)
            ]:
                return False
            if (final / weights).is_symlink() or any(
                k.startswith(_VOICE_KEY_PREFIX) for k in _safetensors_header(final / weights)
            ):
                return False
            _check_generated_outputs(
                final, len(voices), cfg["flow_lm"]["d_model"], int(cfg["mimi"]["dimension"])
            )
            with open(final / SOURCE_STAMP_FILE, encoding="utf-8") as fh:
                built_from = json.load(fh)
            if built_from != _source_stamp(os.path.join(snapshot, weights), voices):
                return False
        return True
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, struct.error):
        return False


@contextlib.contextmanager
def _dest_lock(final: Path) -> Iterator[None]:
    """Exclusive advisory lock on ONE fixed ``.compat.lock`` file in ``final``'s parent (the
    cache dir; shared by every view in it, builds are rare), so that checking a view, moving a
    stale one aside and renaming a fresh one in are one step across processes and threads (a
    second builder must not displace the view a first one just installed while a server is
    loading from it). The lock file is never removed (removing it would let two builders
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


# Temp sibling of a view / quantized dir while it is built: ``.<name>.tmp-<pid>-<tid>``. The
# name and the pattern the stale-dir sweep (``phonon._sweep_stale_tmp``) matches live here so
# they cannot drift apart; group 1 is the builder's pid (a live builder's dir is never swept).
TMP_NAME_RE = re.compile(r"\..+\.tmp-(\d+)-\d+")
# A not-current view found at the very path a new one is published to is renamed to
# ``.<name>.old-<pid>-<ns>`` (never deleted in place, and never swept: see the threat model).
# The ``compat-`` prefix is the one ``phonon._compat_dest`` chooses (a test keeps them in step).
# Not part of ``__all__``: nothing in ``phonon.py`` matches it any more.
ASIDE_NAME_RE = re.compile(r"\.compat-.+\.old-\d+-\d+")


def tmp_sibling(final: Path) -> Path:
    """The temp dir ``final`` is built in before it is renamed into place."""
    return final.parent / f".{final.name}.tmp-{os.getpid()}-{threading.get_ident()}"


def _build_into(tmp: Path, snapshot: str) -> None:
    """Fill the empty dir ``tmp`` with the view. Every file the build writes goes in FIRST,
    with nothing from the snapshot present yet, so a write can never follow a snapshot
    symlink; only then are the snapshot entries linked (never overwriting)."""
    with open(os.path.join(snapshot, CONFIG_FILE), encoding="utf-8") as fh:
        cfg = json.load(fh)
    names, _written = _expected_view(cfg, snapshot)  # refuses a colliding entry before any write
    voices = voice_ids(cfg)
    if voices:
        weights = weights_name(cfg)
        src = os.path.join(snapshot, weights)
        stamp = _source_stamp(src, voices)  # taken before the read, so a later change is seen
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


def _aside_sibling(final: Path) -> Path:
    return final.parent / f".{final.name}.old-{os.getpid()}-{time.time_ns()}"


def _fresh_tmp(final: Path) -> Path:
    tmp = tmp_sibling(final)
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    return tmp


class SnapshotChanged(RuntimeError):
    """The snapshot no longer has the identity ``dest`` was named after: nothing was published
    and the temp view is gone. The caller recomputes the identity and the name, and retries."""


def build_compat_dir(snapshot: str, dest: str, identity: str | None = None) -> str:
    """Materialise ``dest``: every snapshot file symlinked except ``config.json`` (the
    rewritten one) and, for a voice-table model, the files the build generates. An existing
    ``dest`` is reused only while it is still exactly the view of ``snapshot``
    (``_view_is_current``); otherwise it is rebuilt in a temp sibling OUTSIDE the lock, then
    renamed into place under ``_dest_lock`` after re-checking, so a concurrent builder's
    finished view is kept. The caller names ``dest`` after ``snapshot_identity``, so a changed
    snapshot normally gets a fresh path; a not-current view at the very same path is renamed
    aside (``ASIDE_NAME_RE``), never removed while a server may be reading it. The temp view is
    itself re-validated against the snapshot under the lock, right before it is published: one
    that went stale while it was being built (the snapshot changed in between) is rebuilt there
    once, never published. ``identity`` is the ``snapshot_identity`` ``dest`` was named after
    (pass it whenever the name carries one): under the lock, right before anything is moved or
    published, the snapshot's identity must still equal it, else ``SnapshotChanged`` (a view
    must never be published at the path of a snapshot it was not built from, nor move a
    server's view aside for one). ``ValueError`` for a snapshot whose entries or
    ``weights_name`` collide with the files the build writes. Returns ``dest``."""
    final = Path(dest)
    if final.is_dir() and _view_is_current(final, snapshot):
        return str(final)
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = _fresh_tmp(final)
    try:
        _build_into(tmp, snapshot)
        with _dest_lock(final):
            if final.is_dir() and _view_is_current(final, snapshot):
                return str(final)  # a concurrent builder finished first: keep its view
            if not _view_is_current(tmp, snapshot):
                # The snapshot changed after the build read it: rebuild once, under the lock
                # (nobody else can publish meanwhile), and refuse to publish anything that is
                # still not current.
                shutil.rmtree(tmp, ignore_errors=True)
                tmp = _fresh_tmp(final)
                _build_into(tmp, snapshot)
                if not _view_is_current(tmp, snapshot):
                    raise RuntimeError(
                        f"compat view of {snapshot} was not current when it was built; the "
                        "snapshot is changing under the build"
                    )
            if identity is not None and snapshot_identity(snapshot) != identity:
                raise SnapshotChanged(f"{snapshot} changed after {final.name} was named")
            if os.path.lexists(final):
                os.rename(final, _aside_sibling(final))  # atomic: never a half-removed view
            try:
                tmp.rename(final)
            except OSError:
                # Only a concurrent builder's finished view counts as a lost race; anything
                # else at ``final`` must not be handed back.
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
