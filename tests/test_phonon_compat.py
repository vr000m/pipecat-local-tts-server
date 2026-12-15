"""Small Phonon checkpoints (``phonon-8m`` / ``phonon-15m``): config rewrite, compat dir,
alias/pin wiring, default-voice-only policy, gated-repo hint. LEAN (no mlx, no
huggingface_hub): the mlx-audio patch tests skip when mlx_audio is not installed.

The config fixtures are the ``mimi`` / ``fuser`` shape of the real
``gradium/phonon-c39ba90f.50`` and ``gradium/phonon-31m-en`` configs (trimmed to what the
rewrite reads).
"""

# ruff: noqa: F811  (the imported ``seams`` fixture is re-requested by name in test args)
from __future__ import annotations

import json
import logging
import os
import re
import struct
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from tts_server.backends import phonon as PH
from tts_server.backends import phonon_compat as PC

from .test_phonon_lean import _LOGGER, Seams, _ChunkSpyModel, _dead_pid, seams  # noqa: F401

_MIMI_SMALL = {
    "channels": 1,
    "sample_rate": 24000,
    "frame_rate": 12.5,
    "dimension": 512,
    "quantizer_dimension": 32,
    "quantizer_output_dimension": 512,
    "n_filters": 32,
    "n_residual_layers": 1,
    "ratios": [6, 5, 4],
    "kernel_size": 3,
    "last_kernel_size": 3,
    "residual_kernel_size": 3,
    "dilation_base": 2,
    "compress": 2,
    "transformer_d_model": 128,
    "transformer_num_heads": 2,
    "transformer_num_layers": 12,
    "transformer_layer_scale": 0.01,
    "transformer_context": 250,
    "transformer_max_period": 10000.0,
    "transformer_dim_feedforward": 384,
    "gelu": "erf",
    "decoder_dimension": 128,
}


def _small_cfg() -> dict:
    return {"flow_lm": {"d_model": 256}, "mimi": dict(_MIMI_SMALL), "temp": 0.8}


def _flat_31m_cfg() -> dict:
    mimi = {k: v for k, v in _MIMI_SMALL.items() if k != "decoder_dimension"}
    mimi["transformer_d_model"] = 512
    return {"flow_lm": {"d_model": 1024}, "mimi": mimi}


# --- config rewrite ---------------------------------------------------------------


def test_needs_compat_only_for_a_differing_decoder_dimension():
    assert PC.needs_compat(_small_cfg())
    assert not PC.needs_compat(_flat_31m_cfg())
    same = _small_cfg()
    same["mimi"]["decoder_dimension"] = 512
    assert not PC.needs_compat(same)
    assert not PC.needs_compat({})
    assert not PC.needs_compat({"mimi": "nope"})


def test_rewrite_config_builds_the_nested_form_without_mutating_its_input():
    cfg = _small_cfg()
    before = json.dumps(cfg, sort_keys=True)
    out = PC.rewrite_config(cfg)
    assert json.dumps(cfg, sort_keys=True) == before
    mimi = out["mimi"]
    # No flat ``dimension`` at the top: mlx-audio would re-derive the flat form from it.
    assert "dimension" not in mimi
    assert mimi["seanet"]["dimension"] == 128
    assert mimi["seanet"]["ratios"] == [6, 5, 4]
    assert mimi["seanet"]["pad_mode"] == "constant"
    assert mimi["transformer"]["input_dimension"] == 512
    assert mimi["transformer"]["output_dimensions"] == [128]
    assert mimi["transformer"]["d_model"] == 128
    assert mimi["transformer"]["dim_feedforward"] == 384
    assert mimi["quantizer"] == {"dimension": 32, "output_dimension": 512}
    assert mimi["encoder_enabled"] is False
    assert (mimi["sample_rate"], mimi["frame_rate"], mimi["gelu"]) == (24000, 12.5, "erf")
    assert out["flow_lm"] == cfg["flow_lm"] and out["temp"] == 0.8


def test_rewrite_config_leaves_a_normal_config_unchanged():
    cfg = _flat_31m_cfg()
    assert PC.rewrite_config(cfg) == cfg


# --- compat dir ---------------------------------------------------------------------


def _snapshot(tmp_path: Path, cfg: dict) -> Path:
    snap = tmp_path / "snap"
    snap.mkdir()
    (snap / "config.json").write_text(json.dumps(cfg))
    (snap / "model.safetensors").write_bytes(b"w")
    (snap / "default-voice.safetensors").write_bytes(b"v")
    return snap


def _ls(parent: Path) -> list[str]:
    """Directory names under ``parent`` ignoring the shared ``.compat.lock`` file (never removed)."""
    return sorted(p.name for p in parent.iterdir() if not p.name.endswith(".lock"))


def test_snapshot_needs_compat_detects_the_snapshot_config(tmp_path):
    assert PC.snapshot_needs_compat(str(_snapshot(tmp_path, _small_cfg())))
    assert not PC.snapshot_needs_compat(str(tmp_path / "does-not-exist"))
    other = tmp_path / "o"
    other.mkdir()
    (other / "config.json").write_text(json.dumps(_flat_31m_cfg()))
    assert not PC.snapshot_needs_compat(str(other))
    bad = tmp_path / "b"
    bad.mkdir()
    (bad / "config.json").write_text("{not json")
    assert not PC.snapshot_needs_compat(str(bad))


def test_build_compat_dir_symlinks_files_and_rewrites_only_config(tmp_path):
    snap = _snapshot(tmp_path, _small_cfg())
    dest = tmp_path / "cache" / "compat-x"
    out = PC.build_compat_dir(str(snap), str(dest))
    assert out == str(dest)
    assert (dest / "model.safetensors").is_symlink()
    assert (dest / "model.safetensors").read_bytes() == b"w"
    assert (dest / "default-voice.safetensors").read_bytes() == b"v"
    cfg = json.loads((dest / "config.json").read_text())
    assert not (dest / "config.json").is_symlink()
    assert cfg["mimi"]["seanet"]["dimension"] == 128
    # The snapshot's own config is untouched.
    assert json.loads((snap / "config.json").read_text())["mimi"]["decoder_dimension"] == 128
    assert _ls(dest.parent) == ["compat-x"]  # no stray temp dir


def _dir_id(path: Path) -> int:
    """Identity of a view dir: a rebuild renames a fresh dir in, so the inode changes (the
    old one was alive when the new one was created, so it cannot be reused)."""
    return os.stat(path).st_ino


def test_build_compat_dir_reuses_an_existing_dir(tmp_path):
    snap = _snapshot(tmp_path, _small_cfg())
    dest = tmp_path / "compat-y"
    PC.build_compat_dir(str(snap), str(dest))
    built = _dir_id(dest)
    PC.build_compat_dir(str(snap), str(dest))
    assert _dir_id(dest) == built  # reused, not rebuilt


def test_build_compat_dir_rebuilds_a_view_of_another_snapshot(tmp_path):
    """A cached dir whose links point elsewhere (another snapshot, a moved HF cache) is
    not reused: it would load the wrong weights or fail on dangling links."""
    first = _snapshot(tmp_path, _small_cfg())
    dest = tmp_path / "compat-shared"
    PC.build_compat_dir(str(first), str(dest))
    other = tmp_path / "other"
    other.mkdir()
    (other / "config.json").write_text(json.dumps(_small_cfg()))
    (other / "model.safetensors").write_bytes(b"other-weights")
    (other / "default-voice.safetensors").write_bytes(b"v")
    PC.build_compat_dir(str(other), str(dest))
    assert (dest / "model.safetensors").read_bytes() == b"other-weights"
    assert os.path.realpath(dest / "model.safetensors") == os.path.realpath(
        other / "model.safetensors"
    )


def test_compat_dir_for_keys_unpinned_snapshots_by_path(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    a, b = tmp_path / "a", tmp_path / "b"
    for d in (a, b):
        d.mkdir()
        (d / "config.json").write_text(json.dumps(_small_cfg()))
    dir_a = PH._compat_dir_for(str(a), None)
    dir_b = PH._compat_dir_for(str(b), None)
    assert dir_a != dir_b
    assert dir_a == PH._compat_dir_for(str(a), None)  # stable for the same path
    assert f"-f{PC.COMPAT_FORMAT}" in Path(dir_a).name


def test_build_compat_dir_failure_leaves_no_dir(tmp_path):
    snap = tmp_path / "empty-snap"
    snap.mkdir()  # no config.json -> the build fails
    dest = tmp_path / "cache" / "compat-z"
    with pytest.raises(OSError):
        PC.build_compat_dir(str(snap), str(dest))
    assert not dest.exists()
    assert _ls(dest.parent) == []


def _other_snapshot(tmp_path: Path) -> Path:
    other = tmp_path / "other"
    other.mkdir()
    (other / "config.json").write_text(json.dumps(_small_cfg()))
    (other / "model.safetensors").write_bytes(b"other-weights")
    (other / "default-voice.safetensors").write_bytes(b"v")
    return other


def test_a_stale_view_at_the_published_path_is_moved_aside_never_removed(tmp_path, monkeypatch):
    """A server may be loading from (or re-reading ``default-voice.safetensors`` of) the old
    view: rebuilding at the same path renames it aside in one step, it is never ``rmtree``d."""
    first = _snapshot(tmp_path, _small_cfg())
    dest = tmp_path / "cache" / "compat-same"
    PC.build_compat_dir(str(first), str(dest))
    real_rmtree = PC.shutil.rmtree
    removed: list[str] = []

    def spy(path, *a, **k):
        removed.append(Path(path).name)
        real_rmtree(path, *a, **k)

    monkeypatch.setattr(PC.shutil, "rmtree", spy)
    other = _other_snapshot(tmp_path)
    PC.build_compat_dir(str(other), str(dest))
    assert (dest / "model.safetensors").read_bytes() == b"other-weights"
    (aside,) = [p for p in dest.parent.iterdir() if PC.ASIDE_NAME_RE.fullmatch(p.name)]
    assert os.path.realpath(aside / "model.safetensors") == os.path.realpath(
        first / "model.safetensors"
    )  # the old view is intact, just renamed
    assert "compat-same" not in removed and aside.name not in removed


def test_build_compat_dir_does_not_return_a_stale_view_it_failed_to_move_aside(
    tmp_path, monkeypatch
):
    """If the stale view cannot be moved aside, the build fails: the stale view is never
    handed back as a view of the new snapshot, and is left exactly as it was."""
    first = _snapshot(tmp_path, _small_cfg())
    dest = tmp_path / "cache" / "compat-stuck"
    PC.build_compat_dir(str(first), str(dest))
    other = _other_snapshot(tmp_path)
    real_rename = os.rename

    def stuck(src, dst, *a, **k):
        if Path(src) == dest:
            raise PermissionError("cannot move")
        return real_rename(src, dst, *a, **k)

    monkeypatch.setattr(PC.os, "rename", stuck)
    with pytest.raises(OSError):
        PC.build_compat_dir(str(other), str(dest))
    assert os.path.realpath(dest / "model.safetensors") == os.path.realpath(
        first / "model.safetensors"
    )
    assert _ls(dest.parent) == ["compat-stuck"]  # temp build cleaned up


def test_build_compat_dir_accepts_a_concurrent_builders_finished_view(tmp_path, monkeypatch):
    snap = _snapshot(tmp_path, _small_cfg())
    dest = tmp_path / "cache" / "compat-race"
    real_rename = Path.rename

    def rival_wins(self, target):
        if Path(target) == dest:  # another process finished the same view first
            PC.shutil.copytree(self, dest, symlinks=True)
        return real_rename(self, target)  # now fails: ``dest`` exists and is not empty

    monkeypatch.setattr(Path, "rename", rival_wins)
    assert PC.build_compat_dir(str(snap), str(dest)) == str(dest)
    assert (dest / "config.json").is_file()
    assert _ls(dest.parent) == ["compat-race"]


# --- mlx-audio loader patches (only where mlx_audio is installed) ----------------------


def test_loader_patches_apply_then_restore():
    pytest.importorskip("mlx_audio")
    from mlx_audio.tts.models.pocket_tts import mimi, pocket_tts

    orig_fc = mimi.MimiAdapter.__dict__["from_config"]
    orig_init = pocket_tts.Model.__init__
    with PC.loader_patches():
        assert mimi.MimiAdapter.__dict__["from_config"] is not orig_fc
        assert pocket_tts.Model.__init__ is not orig_init
    assert mimi.MimiAdapter.__dict__["from_config"] is orig_fc
    assert pocket_tts.Model.__init__ is orig_init


def test_loader_patches_restore_after_an_error():
    pytest.importorskip("mlx_audio")
    from mlx_audio.tts.models.pocket_tts import pocket_tts

    orig_init = pocket_tts.Model.__init__
    with pytest.raises(RuntimeError, match="boom"), PC.loader_patches():
        raise RuntimeError("boom")
    assert pocket_tts.Model.__init__ is orig_init


# --- aliases, pins, ceilings -----------------------------------------------------------


@pytest.mark.parametrize(
    ("alias", "repo"),
    [("phonon-8m", PH.PHONON_8M_MODEL), ("phonon-15m", PH.PHONON_15M_MODEL)],
)
def test_aliases_resolve_to_pinned_fp_repos(alias, repo):
    pin, bits = PH._resolve_pin(alias)
    assert pin == (repo, PH._REVISION_PINS[repo])
    assert bits is None
    assert len(pin[1]) == 40
    assert PH._resolve_pin(f"  {alias.upper()} ")[0] == pin  # strip + casefold
    assert PH._resolve_pin(repo)[0] == pin  # the raw repo id hits the same pin


def test_small_models_have_measured_chunk_ceilings():
    for repo in (PH.PHONON_8M_MODEL, PH.PHONON_15M_MODEL):
        assert PH._CHUNK_FRAMES_CEILINGS[(repo, PH._REVISION_PINS[repo])] == 560


# --- start(): compat load, default voice only, license warning --------------------------


@pytest.fixture
def small_snapshot(seams, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    snap = tmp_path / "snapshot"
    snap.mkdir()
    (snap / "config.json").write_text(json.dumps(_small_cfg()))
    (snap / "model.safetensors").write_bytes(b"w")
    compat_loads: list[str] = []

    def load_compat(path):
        compat_loads.append(path)
        return seams.model

    monkeypatch.setattr(PH, "_load_model_compat", load_compat)
    seams.compat_loads = compat_loads
    return snap


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["phonon-8m", "phonon-15m"])
async def test_small_model_loads_through_the_compat_dir_with_the_pinned_sha(
    seams,
    small_snapshot,
    monkeypatch,
    alias,  # noqa: F811
):
    backend = PH.PhononBackend(model=alias)
    await backend.start()
    (args, kwargs), *_ = seams.snapshot_calls
    repo = PH._MODEL_ALIASES[alias][0]
    assert repo in args and PH._REVISION_PINS[repo] in [*args, *kwargs.values()]
    assert seams.load_calls == []  # the plain loader is not used
    (compat_path,) = seams.compat_loads
    assert Path(compat_path).name.startswith(f"compat-{PH._REVISION_PINS[repo][:12]}-")
    cfg = json.loads((Path(compat_path) / "config.json").read_text())
    assert cfg["mimi"]["seanet"]["dimension"] == 128
    assert backend.voices() == ["default"]
    assert backend.capabilities()["voice_count"] == 1


@pytest.mark.asyncio
async def test_small_model_ignores_enabled_catalog_voices(
    seams,
    small_snapshot,
    monkeypatch,
    caplog,  # noqa: F811
):
    monkeypatch.setenv(PH.VOICES_ENV, "zoey,juniper")
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        backend = PH.PhononBackend(model="phonon-8m")
        await backend.start()
    assert backend.voices() == ["default"]
    assert seams.voice_calls == []  # no catalog voice is even looked up
    assert any(
        PH.VOICES_ENV in r.getMessage() and "ignored" in r.getMessage() for r in caplog.records
    )


@pytest.mark.asyncio
async def test_unpinned_local_small_snapshot_ignores_enabled_catalog_voices(
    seams,
    small_snapshot,
    monkeypatch,  # noqa: F811
):
    monkeypatch.setenv(PH.VOICES_ENV, "zoey,juniper")
    backend = PH.PhononBackend(model=str(small_snapshot))
    await backend.start()
    assert backend.voices() == ["default"]
    assert seams.voice_calls == []


@pytest.mark.asyncio
async def test_small_model_warns_non_commercial_and_installs_the_tripwire(
    seams,
    small_snapshot,
    caplog,  # noqa: F811
):
    seams.model = _ChunkSpyModel()
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        backend = PH.PhononBackend(model="phonon-15m")
        await backend.start()
    assert any("CC-BY-NC" in r.getMessage() for r in caplog.records)
    assert not [r for r in caplog.records if "truncation guard is OFF" in r.getMessage()]
    fn = backend._loaded_model._generate_audio_stream_short_text
    assert getattr(fn, "_phonon_tripwire", False)


@pytest.mark.asyncio
async def test_default_model_does_not_warn_or_use_the_compat_loader(seams, caplog):  # noqa: F811
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        backend = PH.PhononBackend()
        await backend.start()
    assert not [r for r in caplog.records if "CC-BY-NC" in r.getMessage()]
    assert len(seams.load_calls) == 1


# --- prefetch ---------------------------------------------------------------------------


def test_prefetch_small_model_fetches_only_the_pinned_snapshot(monkeypatch):
    monkeypatch.setenv(PH.VOICES_ENV, "zoey")
    (spec,) = PH.prefetch_specs("phonon-8m")
    assert spec.repo_id == PH.PHONON_8M_MODEL
    assert spec.revision == PH._REVISION_PINS[PH.PHONON_8M_MODEL]
    assert PH.prefetch_check_extra("phonon-8m") == {}


def _prefetch_snapshot(tmp_path, monkeypatch):
    """A cached small snapshot for ``prefetch_finalize`` and an isolated cache root."""
    snap = tmp_path / "snap"
    snap.mkdir()
    (snap / "config.json").write_text(json.dumps(_small_cfg()))
    (snap / "model.safetensors").write_bytes(b"w")
    (snap / "default-voice.safetensors").write_bytes(b"v")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr("tts_server.prefetch.cached_snapshot", lambda spec: str(snap))
    monkeypatch.setattr(PH, "_mlx_audio_version", lambda: "0.0.0")  # lean env: not installed
    return snap


def test_prefetch_finalize_prebuilds_the_compat_view_silently(tmp_path, monkeypatch):
    snap = _prefetch_snapshot(tmp_path, monkeypatch)
    events: list[dict] = []
    PH.prefetch_finalize("phonon-8m", events.append)
    assert events == []  # the prefetch event contract has no event for this step
    sha = PH._REVISION_PINS[PH.PHONON_8M_MODEL]
    # Where the view must be, computed without building: prefetch_finalize alone made it.
    built = PH._compat_dest(str(snap), sha)
    assert sha[:12] in built.name
    assert (built / "config.json").is_file()
    assert os.path.realpath(built / "model.safetensors") == os.path.realpath(
        snap / "model.safetensors"
    )


def test_prefetch_finalize_build_failure_is_a_warning_not_an_error(tmp_path, monkeypatch):
    _prefetch_snapshot(tmp_path, monkeypatch)

    def boom(snapshot, sha):
        raise ModuleNotFoundError("No module named 'mlx'")

    monkeypatch.setattr(PH, "_compat_dir_for", boom)
    events: list[dict] = []
    PH.prefetch_finalize("phonon-9v", events.append)  # must not raise
    (event,) = events
    assert event["event"] == "warning"
    assert event["repo"] == PH.PHONON_9V_MODEL
    assert "serve will build it" in event["message"] and "mlx" in event["message"]
    PH.prefetch_finalize("phonon-9v", None)  # no emitter: still no raise


def test_prefetch_finalize_leaves_non_small_models_alone(tmp_path, monkeypatch):
    def not_called(spec):
        raise AssertionError("cached_snapshot must not be touched for the 31M model")

    monkeypatch.setattr("tts_server.prefetch.cached_snapshot", not_called)
    events: list[dict] = []
    PH.prefetch_finalize(None, events.append)  # default 31M pin
    PH.prefetch_finalize("/some/local/snapshot", events.append)  # no pin
    assert events == []


def test_compat_dir_for_sweeps_stale_temp_dirs_only(tmp_path, monkeypatch):
    snap = _prefetch_snapshot(tmp_path, monkeypatch)
    parent = tmp_path / "xdg" / "pipecat-tts-server" / "phonon"
    parent.mkdir(parents=True)
    # Named by the helper the builders use (so a rename there cannot silently stop the sweep),
    # with a dead builder pid: our own pid would be a live build, which is never swept.
    fresh = PC.tmp_sibling(parent / "compat-def-mlxaudio0-f1")
    stale = parent / fresh.name.replace(f".tmp-{os.getpid()}-", f".tmp-{_dead_pid()}-").replace(
        "def", "abc"
    )
    assert PH._STALE_TMP_RE.fullmatch(stale.name) and PH._STALE_TMP_RE is PC.TMP_NAME_RE
    for d in (stale, fresh):
        d.mkdir()
        (d / "x").write_text("x")
    old = time.time() - PH._STALE_TMP_AGE_S - 60
    os.utime(stale / "x", (old, old))
    os.utime(stale, (old, old))
    PH._compat_dir_for(str(snap), PH._REVISION_PINS[PH.PHONON_8M_MODEL])
    assert not stale.exists()
    assert fresh.exists()


# --- gated repo hint ----------------------------------------------------------------------


def test_snapshot_download_adds_a_hint_for_gated_repos(monkeypatch):
    class GatedRepoError(Exception):
        pass

    def boom(*_a, **_k):
        raise GatedRepoError("401 Client Error")

    fake = types.SimpleNamespace(snapshot_download=boom)
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake)
    with pytest.raises(RuntimeError, match=r"gated.*hf auth login") as ei:
        PH._snapshot_download(PH.PHONON_8M_MODEL, "a" * 40)
    assert PH.PHONON_8M_MODEL in str(ei.value)
    assert isinstance(ei.value.__cause__, GatedRepoError)


def test_snapshot_download_passes_other_errors_through(monkeypatch):
    def boom(*_a, **_k):
        raise ConnectionError("offline")

    monkeypatch.setitem(
        sys.modules, "huggingface_hub", types.SimpleNamespace(snapshot_download=boom)
    )
    with pytest.raises(ConnectionError):
        PH._snapshot_download(PH.DEFAULT_PHONON_MODEL, "a" * 40)


# --- phonon-9v: voice_name lookup table ---------------------------------------------------

_NINE_IDS = [value for _slug, value in PH._NINE_VOICES]
# The repo's table is sorted, not in model-card order: a position-based index must follow it.
_TABLE_IDS = sorted(_NINE_IDS)


def _nine_cfg() -> dict:
    return {
        "flow_lm": {"d_model": 256},
        "mimi": {**{k: v for k, v in _MIMI_SMALL.items() if k != "decoder_dimension"}},
        "conditioners": [
            {"type": "lut", "lut": {"possible_values": ["0", "1", "2"]}, "name": "num_speakers"},
            {"type": "lut", "lut": {"possible_values": _TABLE_IDS}, "name": "voice_name"},
            {"type": "continuous", "continuous": {}, "name": "duration_delta"},
        ],
        "fuser": {"sum": ["num_speakers", "voice_name", "duration_delta"], "prepend": ["t"]},
        "weights_name": "model.safetensors",
    }


def test_voice_ids_and_needs_compat_for_a_voice_table_config():
    cfg = _nine_cfg()
    assert PC.voice_ids(cfg) == _TABLE_IDS
    assert PC.needs_compat(cfg)  # no decoder_dimension, but a voice_name conditioner
    assert PC.voice_ids(_small_cfg()) is None
    assert PC.voice_ids({"conditioners": [{"name": "voice_name", "lut": {}}]}) is None


def test_rewrite_config_drops_the_voice_conditioner_and_keeps_mimi_flat():
    cfg = _nine_cfg()
    out = PC.rewrite_config(cfg)
    assert [c["name"] for c in out["conditioners"]] == ["num_speakers", "duration_delta"]
    assert out["fuser"]["sum"] == ["num_speakers", "duration_delta"]
    assert out["fuser"]["prepend"] == ["t"]
    assert out["mimi"] == cfg["mimi"]  # decoder_dimension absent: mlx-audio's flat path is fine
    assert [c["name"] for c in cfg["conditioners"]][1] == "voice_name"  # input untouched


def test_nine_voice_table_covers_every_advertised_voice_once():
    assert len({slug for slug, _v in PH._NINE_VOICES}) == 9
    assert len(set(_NINE_IDS)) == 9
    assert PH._resolve_pin("phonon-9v")[0] == (
        PH.PHONON_9V_MODEL,
        PH._REVISION_PINS[PH.PHONON_9V_MODEL],
    )
    assert (
        PH._CHUNK_FRAMES_CEILINGS[(PH.PHONON_9V_MODEL, PH._REVISION_PINS[PH.PHONON_9V_MODEL])]
        == 560
    )


def test_build_compat_dir_splits_the_voice_weights(tmp_path):
    mx = pytest.importorskip("mlx.core")
    import numpy as np

    snap = _nine_snapshot_dir(tmp_path)
    n, dm, vd = 9, _D_MODEL, 4
    embed = np.arange(10 * vd, dtype=np.float32).reshape(10, vd) / 10
    proj = np.arange(dm * vd, dtype=np.float32).reshape(dm, vd) / 7
    key = "flow_lm.condition_provider.conditioners.voice_name."
    mx.save_safetensors(
        str(snap / "model.safetensors"),
        {
            key + "embed.weight": mx.array(embed),
            key + "output_proj.weight": mx.array(proj),
            key + "learnt_padding": mx.zeros((1, 1, dm)),
            "mimi.decoder_transformer.output_proj.0.weight": mx.ones((3, 2)),
            "flow_lm.other": mx.ones((2,)),
        },
    )
    dest = snap.parent / "out"
    PC.build_compat_dir(str(snap), str(dest))
    kept = mx.load(str(dest / "model.safetensors"))
    assert set(kept) == {
        "mimi.decoder_transformer.output_projs.0.weight",  # renamed for mlx-audio's list
        "flow_lm.other",
        "flow_lm.condition_provider.conditioners.speaker_wavs.output_proj.weight",
    }
    assert kept[
        "flow_lm.condition_provider.conditioners.speaker_wavs.output_proj.weight"
    ].shape == (dm, 512)
    assert PC._view_is_current(dest, str(snap))  # the header checks accept real mlx output
    voices = PC.load_voice_vectors(str(dest))
    assert voices.shape == (n, dm)
    assert np.allclose(np.array(voices), embed[:n] @ proj.T, atol=1e-5)
    empty = mx.load(str(dest / "default-voice.safetensors"))["speaker_wavs"]
    assert empty.shape == (1, 512, 0)  # zero-length: an empty speaker prompt
    assert json.loads((dest / "config.json").read_text())["fuser"]["sum"] == [
        "num_speakers",
        "duration_delta",
    ]


def _nine_snapshot_dir(tmp_path: Path) -> Path:
    snap = tmp_path / "snap9v"
    snap.mkdir()
    (snap / "config.json").write_text(json.dumps(_nine_cfg()))
    return snap


def _st_bytes(tensors: dict[str, tuple[list[int], bytes]], dtype: str = "U8") -> bytes:
    """A structurally valid safetensors file (one ``dtype`` throughout, U8 unless given): what
    the generated outputs of the real split look like to ``_safetensors_header``, without mlx."""
    header: dict = {}
    data = b""
    for name, (shape, payload) in tensors.items():
        header[name] = {
            "dtype": dtype,
            "shape": shape,
            "data_offsets": [len(data), len(data) + len(payload)],
        }
        data += payload
    raw = json.dumps(header).encode()
    return struct.pack("<Q", len(raw)) + raw + data


def _fake_weights(src: bytes) -> bytes:
    """What ``_stub_split`` writes for the split weights of a source holding ``src``."""
    return _st_bytes({"flow_lm.other": ([len(src)], src)})


_D_MODEL = 256  # ``_nine_cfg()["flow_lm"]["d_model"]``
_SPEAKER_DIM = 512  # ``_nine_cfg()["mimi"]["dimension"]``: the placeholder voice's latent size


def _write_split_outputs(dest: Path, weights_name: str, n_voices: int, src: bytes) -> None:
    (dest / weights_name).write_bytes(_fake_weights(src))
    (dest / "default-voice.safetensors").write_bytes(
        _st_bytes({"speaker_wavs": ([1, _SPEAKER_DIM, 0], b"")}, dtype="F32")
    )
    (dest / "cond").mkdir()
    (dest / PC.VOICE_VECTORS_FILE).write_bytes(
        _st_bytes({"voices": ([n_voices, _D_MODEL], bytes(n_voices * _D_MODEL * 4))}, dtype="F32")
    )


def _stub_split(monkeypatch):
    """Stand in for the mlx split (lean CI): write the files it would, count the builds."""
    calls: list[str] = []

    def split(src, dest, weights_name, n_voices, speaker_dim):
        calls.append(weights_name)
        _write_split_outputs(dest, weights_name, n_voices, Path(src).read_bytes())

    monkeypatch.setattr(PC, "_split_voice_weights", split)
    return calls


def _nine_snapshot_with(tmp_path: Path, weights: bytes = b"w1", **cfg_extra) -> Path:
    snap = _nine_snapshot_dir(tmp_path)
    cfg = {**_nine_cfg(), **cfg_extra}
    if cfg.get("weights_name", ...) is ...:
        del cfg["weights_name"]
    (snap / "config.json").write_text(json.dumps(cfg))
    (snap / (cfg.get("weights_name") or "model.safetensors")).write_bytes(weights)
    return snap


def _set_weights(path: Path, data: bytes, mtime_ns: int | None = None) -> None:
    path.write_bytes(data)
    if mtime_ns is not None:
        os.utime(path, ns=(mtime_ns, mtime_ns))


@pytest.mark.parametrize(
    ("change", "rebuilds"),
    [
        ("none", False),
        ("size", True),
        ("mtime_only", True),
        ("stamp_missing", True),
        ("stamp_corrupt", True),
    ],
)
def test_voice_table_view_follows_the_source_weights(tmp_path, monkeypatch, change, rebuilds):
    """The split weights are COPIES, so a symlink check cannot see an in-place change to
    the source weights: the build records their size/mtime/ctime/inode and reuse requires a match
    (this is what keeps an unpinned local ``phonon-9v`` snapshot honest)."""
    calls = _stub_split(monkeypatch)
    snap = _nine_snapshot_with(tmp_path)
    dest = tmp_path / "cache" / "compat-9v"
    PC.build_compat_dir(str(snap), str(dest))
    assert calls == ["model.safetensors"]
    weights = snap / "model.safetensors"
    old = weights.stat().st_mtime_ns
    if change == "size":
        _set_weights(weights, b"w1-longer", old)
    elif change == "mtime_only":
        _set_weights(weights, b"w2", old + 5_000_000_000)
    elif change == "stamp_missing":
        (dest / PC.SOURCE_STAMP_FILE).unlink()
    elif change == "stamp_corrupt":
        (dest / PC.SOURCE_STAMP_FILE).write_text("{not json")
    PC.build_compat_dir(str(snap), str(dest))
    assert len(calls) == (2 if rebuilds else 1)
    stamp = json.loads((dest / PC.SOURCE_STAMP_FILE).read_text())
    st = weights.stat()
    assert stamp == {
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "ctime_ns": st.st_ctime_ns,
        "ino": st.st_ino,
        "voice_ids": _TABLE_IDS,
    }
    assert (dest / "model.safetensors").read_bytes() == _fake_weights(weights.read_bytes())


def test_unpinned_voice_table_snapshot_rebuilds_after_an_in_place_weights_change(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    calls = _stub_split(monkeypatch)
    snap = _nine_snapshot_with(tmp_path)
    first = PH._compat_dir_for(str(snap), None)
    assert PH._compat_dir_for(str(snap), None) == first and len(calls) == 1
    _set_weights(snap / "model.safetensors", b"new-weights")
    second = PH._compat_dir_for(str(snap), None)
    assert second != first  # same path key, new identity: a NEW dir; the old one is left alone
    assert len(calls) == 2
    assert (Path(second) / "model.safetensors").read_bytes() == _fake_weights(b"new-weights")
    assert (Path(first) / "model.safetensors").read_bytes() == _fake_weights(b"w1")


def test_non_voice_table_view_needs_no_weights_stamp(tmp_path):
    """Its weights are symlinked, so an in-place change is already visible through the
    view; no stamp is written and none is required to reuse it."""
    snap = _snapshot(tmp_path, _small_cfg())
    dest = tmp_path / "compat-plain"
    PC.build_compat_dir(str(snap), str(dest))
    assert not (dest / PC.SOURCE_STAMP_FILE).exists()
    built = _dir_id(dest)
    (snap / "model.safetensors").write_bytes(b"changed in place")
    PC.build_compat_dir(str(snap), str(dest))
    assert _dir_id(dest) == built
    assert (dest / "model.safetensors").read_bytes() == b"changed in place"


@pytest.mark.parametrize(
    "extra",
    [
        {"weights_name": ...},  # key missing -> default name
        {"weights_name": None},
        {"weights_name": "voices.safetensors"},
    ],
)
def test_weights_name_accepted_forms_round_trip_build_and_reuse(tmp_path, monkeypatch, extra):
    calls = _stub_split(monkeypatch)
    snap = _nine_snapshot_with(tmp_path, **extra)
    name = extra["weights_name"] if isinstance(extra["weights_name"], str) else "model.safetensors"
    assert PC.weights_name(json.loads((snap / "config.json").read_text())) == name
    dest = tmp_path / "cache" / "compat-name"
    PC.build_compat_dir(str(snap), str(dest))
    PC.build_compat_dir(str(snap), str(dest))  # build and reuse check agree on the name
    assert calls == [name]
    assert (dest / name).is_file() and not (dest / name).is_symlink()


@pytest.mark.parametrize(
    "bad",
    [
        "../x.safetensors",
        "/abs/x.safetensors",
        "sub/w.safetensors",
        "sub\\w.safetensors",
        "w.bin",
        "",
        ".hidden.safetensors",
        "..",
        "a\0b.safetensors",
        123,
        "default-voice.safetensors",  # the build writes its own placeholder under this name
        "Default-voice.safetensors",  # case variant of it: one file on a case-insensitive volume
        "DEFAULT-VOICE.safetensors",
    ],
)
def test_weights_name_is_rejected_unless_a_plain_safetensors_basename(tmp_path, monkeypatch, bad):
    calls = _stub_split(monkeypatch)
    snap = _nine_snapshot_dir(tmp_path)
    (snap / "config.json").write_text(json.dumps({**_nine_cfg(), "weights_name": bad}))
    (snap / "model.safetensors").write_bytes(b"w")
    with pytest.raises(ValueError, match="weights_name"):
        PC.weights_name(json.loads((snap / "config.json").read_text()))
    dest = tmp_path / "cache" / "compat-bad"
    with pytest.raises(ValueError, match="weights_name"):
        PC.build_compat_dir(str(snap), str(dest))
    assert calls == [] and not dest.exists()
    assert not PC._view_is_current(dest, str(snap))
    assert not (tmp_path / "x.safetensors").exists()  # nothing written outside the view


class _FlowLM:
    def __init__(self):
        self._conditioning_embedding = None
        self.cache_calls = 0

    def cache_conditioning(self):
        self.cache_calls += 1
        self._conditioning_embedding = 100


class _VoiceModel:
    sample_rate = 24000

    def __init__(self):
        self.flow_lm = _FlowLM()
        self.seen_conditioning: list[int] = []

    def generate(self, text, **kwargs):
        self.seen_conditioning.append(self.flow_lm._conditioning_embedding)
        return iter(())


@pytest.fixture
def nine_backend(seams, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    snap = tmp_path / "snapshot"
    snap.mkdir()
    (snap / "config.json").write_text(json.dumps(_nine_cfg()))
    model = _VoiceModel()
    monkeypatch.setattr(PH, "_load_model_compat", lambda path: model)
    # One vector per table position: 0, 1, 2, ... so base + vec[i] == 100 + i.
    monkeypatch.setattr(PC, "load_voice_vectors", lambda path: list(range(9)))
    # The real build needs mlx to split the weights; here only the config rewrite matters.
    view = tmp_path / "compat"
    view.mkdir()
    # What the build records: the voice table the vectors were split for.
    (view / PC.SOURCE_STAMP_FILE).write_text(json.dumps({"voice_ids": _TABLE_IDS}))
    monkeypatch.setattr(PH, "_compat_dir_for", lambda snapshot, sha: str(view))
    seams.nine_model = model
    return PH.PhononBackend(model="phonon-9v")


@pytest.mark.asyncio
async def test_nine_voice_backend_advertises_the_nine_voices_in_card_order(nine_backend):
    await nine_backend.start()
    assert nine_backend.voices() == [slug for slug, _v in PH._NINE_VOICES]
    assert nine_backend.capabilities()["voice_count"] == 9
    assert "default" not in nine_backend.voices()


@pytest.mark.asyncio
async def test_nine_voice_index_follows_the_repos_table_position(nine_backend):
    await nine_backend.start()
    for slug, value in PH._NINE_VOICES:
        assert nine_backend._voice_index[slug] == _TABLE_IDS.index(value)


@pytest.mark.asyncio
async def test_nine_voice_stream_sets_the_voice_conditioning_before_generate(nine_backend, seams):  # noqa: F811
    await nine_backend.start()
    model = seams.nine_model
    model.seen_conditioning.clear()
    for slug in ("harper", "reuben", "freya"):
        stream = await nine_backend.open_stream(voice=slug)
        stream._text = "hi"
        list(stream._gen_factory())
    expect = [100 + nine_backend._voice_index[s] for s in ("harper", "reuben", "freya")]
    assert model.seen_conditioning == expect


@pytest.mark.asyncio
async def test_nine_voice_no_voice_means_the_first_card_voice(nine_backend, seams):  # noqa: F811
    await nine_backend.start()
    model = seams.nine_model
    model.seen_conditioning.clear()
    stream = await nine_backend.open_stream(voice=None)
    stream._text = "hi"
    list(stream._gen_factory())
    first = PH._NINE_VOICES[0][0]
    assert model.seen_conditioning == [100 + nine_backend._voice_index[first]]


@pytest.mark.asyncio
async def test_nine_voice_rejects_unknown_voices_and_never_forwards_a_voice_kwarg(nine_backend):
    await nine_backend.start()
    for bad in ("default", "nobody", "../x", "hf://a/b"):
        with pytest.raises(ValueError, match="unknown voice"):
            await nine_backend.open_stream(voice=bad)
    stream = await nine_backend.open_stream(voice="toby")
    assert stream._voice is None  # no ``voice=`` path/string reaches generate()


@pytest.mark.asyncio
async def test_nine_voice_warns_that_the_card_has_no_license(nine_backend, caplog):
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        await nine_backend.start()
    assert any("declares no license" in r.getMessage() for r in caplog.records)
    assert not [r for r in caplog.records if "CC-BY-NC" in r.getMessage()]


# --- hostile snapshots, view validity, locking, patch lock, bounds ---------------------------


def _real_9v_snapshot(tmp_path: Path, weights: bytes = b"w1") -> Path:
    """The file layout of the real ``gradium/phonon-hda192pw.15`` snapshot (no voice file)."""
    snap = _nine_snapshot_with(tmp_path, weights)
    (snap / "tokenizer.json").write_text("{}")
    (snap / "tokenizer.model").write_bytes(b"tok")
    return snap


def test_real_9v_layout_builds_with_links_for_everything_but_its_own_outputs(tmp_path, monkeypatch):
    _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)
    dest = tmp_path / "cache" / "compat-9v"
    PC.build_compat_dir(str(snap), str(dest))
    assert (dest / "tokenizer.json").is_symlink() and (dest / "tokenizer.model").is_symlink()
    for own in ("model.safetensors", "config.json", "default-voice.safetensors"):
        assert (dest / own).is_file() and not (dest / own).is_symlink()
    assert (dest / PC.SOURCE_STAMP_FILE).is_file() and (dest / PC.VOICE_VECTORS_FILE).is_file()
    assert PC._view_is_current(dest, str(snap))


def test_build_writes_its_own_files_before_any_snapshot_entry_is_linked(tmp_path, monkeypatch):
    """The root of the symlink-overwrite class: nothing from the snapshot is in the build
    dir when the weights split runs, so none of its writes can land on a snapshot symlink."""
    seen: list[list[str]] = []

    def split(src, dest, weights_name, n_voices, speaker_dim):
        seen.append(sorted(p.name for p in dest.iterdir()))
        _write_split_outputs(dest, weights_name, n_voices, b"x")

    monkeypatch.setattr(PC, "_split_voice_weights", split)
    snap = _real_9v_snapshot(tmp_path)
    PC.build_compat_dir(str(snap), str(tmp_path / "cache" / "v"))
    assert seen == [[]]


@pytest.mark.parametrize(
    "hostile",
    [
        ".source-weights.json",  # the stamp the build writes
        ".Source-Weights.json",  # case variant
        "Default-Voice.safetensors",  # case variant of the placeholder (source has none)
        "DEFAULT-VOICE.SAFETENSORS",
        "cond",  # the directory the build creates
        "Cond",
    ],
)
def test_snapshot_entry_shadowing_a_generated_file_is_refused_and_nothing_is_written(
    tmp_path, monkeypatch, hostile
):
    """A hostile local snapshot (e.g. a git clone with symlinks) must not steer a write
    onto a victim file, whether the collision is byte-exact or only case-insensitive."""
    calls = _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    (snap / hostile).symlink_to(victim)
    dest = tmp_path / "cache" / "compat-hostile"
    with pytest.raises(ValueError, match="collides"):
        PC.build_compat_dir(str(snap), str(dest))
    assert victim.read_text() == "precious"
    assert calls == [] and not dest.exists()
    assert _ls(dest.parent) == []  # no half-built temp dir either
    assert not PC._view_is_current(dest, str(snap))


def _list_extra(monkeypatch, snap: Path, *names: str) -> None:
    """Make ``os.listdir(snap)`` also return ``names``. Such entries cannot be created on a
    case-insensitive / normalising volume (they ARE the existing file there), but the
    refusal must hold wherever the listing can show them."""
    real = os.listdir

    def listing(path="."):
        out = real(path)
        return [*out, *names] if str(path) == str(snap) else out

    monkeypatch.setattr(PC.os, "listdir", listing)


@pytest.mark.parametrize(
    ("cfg_extra", "variant"),
    [
        ({}, "Config.json"),
        ({}, "CONFIG.JSON"),
        ({}, "Model.safetensors"),  # case variant of the weights file
        ({"weights_name": "caf\u00e9.safetensors"}, "cafe\u0301.safetensors"),  # NFD of it
    ],
)
def test_a_case_or_nfc_variant_of_an_input_file_is_refused(
    tmp_path, monkeypatch, cfg_extra, variant
):
    calls = _stub_split(monkeypatch)
    snap = (
        _real_9v_snapshot(tmp_path) if not cfg_extra else _nine_snapshot_with(tmp_path, **cfg_extra)
    )
    _list_extra(monkeypatch, snap, variant)
    dest = tmp_path / "cache" / "compat-variant"
    with pytest.raises(ValueError, match="collides|ambiguous"):
        PC.build_compat_dir(str(snap), str(dest))
    assert calls == [] and not dest.exists() and _ls(dest.parent) == []
    assert not PC._view_is_current(dest, str(snap))


def test_a_non_voice_table_variant_of_config_json_is_refused(tmp_path, monkeypatch):
    snap = _snapshot(tmp_path, _small_cfg())
    _list_extra(monkeypatch, snap, "Config.json")
    with pytest.raises(ValueError, match="collides"):
        PC.build_compat_dir(str(snap), str(tmp_path / "cache" / "c"))
    assert _ls(tmp_path / "cache") == []


def test_the_normalised_name_key_ignores_case_and_unicode_form():
    assert PC._norm("Default-Voice.safetensors") == PC._norm("default-voice.safetensors")
    assert PC._norm("caf\u00e9") == PC._norm("cafe\u0301")
    assert PC._norm("model.safetensors") != PC._norm("model2.safetensors")


def test_a_symlink_failure_in_the_build_is_a_hostile_snapshot_not_an_overwrite(
    tmp_path, monkeypatch
):
    """``os.symlink`` never overwrites; a name that already exists in the build dir (a
    normalising volume merging two entries) is reported as a collision."""
    snap = _snapshot(tmp_path, _small_cfg())

    def exists(src, dst, *a, **k):
        raise FileExistsError(dst)

    monkeypatch.setattr(PC.os, "symlink", exists)
    with pytest.raises(ValueError, match="collides"):
        PC.build_compat_dir(str(snap), str(tmp_path / "cache" / "c"))
    assert _ls(tmp_path / "cache") == []


# -- view validity --


def test_a_view_rebuilds_when_the_source_config_is_edited_in_place(tmp_path):
    snap = _snapshot(tmp_path, _small_cfg())
    dest = tmp_path / "compat-cfg"
    PC.build_compat_dir(str(snap), str(dest))
    built = _dir_id(dest)
    cfg = _small_cfg()
    cfg["temp"] = 0.1  # same file name, same links: only the config content changed
    (snap / "config.json").write_text(json.dumps(cfg))
    assert not PC._view_is_current(dest, str(snap))
    PC.build_compat_dir(str(snap), str(dest))
    assert _dir_id(dest) != built
    assert json.loads((dest / "config.json").read_text()) == PC.rewrite_config(cfg)
    assert PC._view_is_current(dest, str(snap))


@pytest.mark.parametrize(
    "missing",
    [
        "model.safetensors",
        "default-voice.safetensors",
        os.path.join("cond", "voice_conditioning.safetensors"),
    ],
)
def test_a_voice_table_view_missing_a_generated_output_is_rebuilt(tmp_path, monkeypatch, missing):
    calls = _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)
    dest = tmp_path / "cache" / "compat-9v"
    PC.build_compat_dir(str(snap), str(dest))
    (dest / missing).unlink()
    assert not PC._view_is_current(dest, str(snap))
    PC.build_compat_dir(str(snap), str(dest))
    assert len(calls) == 2
    assert (dest / missing).is_file()
    assert PC._view_is_current(dest, str(snap))


def test_a_generated_output_replaced_by_a_symlink_is_not_a_current_view(tmp_path, monkeypatch):
    _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)
    dest = tmp_path / "cache" / "compat-9v"
    PC.build_compat_dir(str(snap), str(dest))
    out = dest / "default-voice.safetensors"
    out.unlink()
    out.symlink_to(snap / "model.safetensors")
    assert not PC._view_is_current(dest, str(snap))


@pytest.mark.parametrize("how", ["rewrite_in_place", "replace_with_new_inode"])
def test_a_same_size_replacement_with_a_restored_mtime_is_still_seen(tmp_path, monkeypatch, how):
    """size + mtime alone are defeated by a same-size write followed by ``utime``: ctime
    cannot be restored from user space and a replaced file has a new inode."""
    calls = _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path, b"AAAA")
    dest = tmp_path / "cache" / "compat-9v"
    PC.build_compat_dir(str(snap), str(dest))
    weights = snap / "model.safetensors"
    mtime = weights.stat().st_mtime_ns
    time.sleep(0.02)  # step past a coarse ctime clock
    if how == "rewrite_in_place":
        weights.write_bytes(b"BBBB")
    else:
        new = snap / "new.tmp"
        new.write_bytes(b"BBBB")
        os.replace(new, weights)
    os.utime(weights, ns=(mtime, mtime))
    st = weights.stat()
    assert st.st_size == 4 and st.st_mtime_ns == mtime  # size + mtime look unchanged
    assert not PC._view_is_current(dest, str(snap))
    PC.build_compat_dir(str(snap), str(dest))
    assert len(calls) == 2
    assert (dest / "model.safetensors").read_bytes() == _fake_weights(b"BBBB")


# -- locking --


def test_build_keeps_a_view_a_concurrent_builder_installed_after_the_lock_was_taken(
    tmp_path, monkeypatch
):
    """Two builders both saw ``dest`` stale; the loser must re-check once it holds the lock
    and keep the winner's fresh view (a server may already be loading from it), not
    ``rmtree`` it."""
    _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)
    rival_view = tmp_path / "rival-view"
    PC.build_compat_dir(str(snap), str(rival_view))
    dest = tmp_path / "cache" / "compat-race"
    real_lock = PC._dest_lock
    rival_id: list[int] = []

    @PC.contextlib.contextmanager
    def lock_after_rival_won(final):
        with real_lock(final):
            os.rename(rival_view, final)  # the rival finished while this builder waited
            rival_id.append(_dir_id(final))
            yield

    monkeypatch.setattr(PC, "_dest_lock", lock_after_rival_won)
    assert PC.build_compat_dir(str(snap), str(dest)) == str(dest)
    assert _dir_id(dest) == rival_id[0]  # the rival's view is kept, not rmtree'd and replaced
    assert _ls(dest.parent) == ["compat-race"]


def test_dest_lock_serialises_threads_and_leaves_a_private_lock_file(tmp_path):
    dest = tmp_path / "cache" / "compat-lock"
    dest.parent.mkdir()
    order: list[str] = []
    holder_in, release = threading.Event(), threading.Event()

    def holder():
        with PC._dest_lock(dest):
            order.append("a-in")
            holder_in.set()
            release.wait(5)
            order.append("a-out")

    def waiter():
        holder_in.wait(5)
        with PC._dest_lock(dest):
            order.append("b-in")

    threads = [threading.Thread(target=holder), threading.Thread(target=waiter)]
    for t in threads:
        t.start()
    assert holder_in.wait(5)
    time.sleep(0.2)
    assert order == ["a-in"]  # the second builder is blocked while the first holds the lock
    release.set()
    for t in threads:
        t.join(5)
    assert order == ["a-in", "a-out", "b-in"]
    lock = dest.parent / PC._LOCK_FILE
    assert lock.is_file() and (lock.stat().st_mode & 0o777) == 0o600


def test_dest_lock_does_not_follow_a_symlinked_lock_file(tmp_path):
    dest = tmp_path / "cache" / "compat-lock"
    dest.parent.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    (dest.parent / PC._LOCK_FILE).symlink_to(victim)
    with pytest.raises(OSError), PC._dest_lock(dest):
        pass
    assert victim.read_text() == "precious"


# -- loader patch lock --


def _stub_mlx_audio(monkeypatch):
    class Adapter:
        @classmethod
        def from_config(cls, config):
            return "adapter"

    class Model:
        def __init__(self, *a, **k):
            pass

    def mod(name, **attrs):
        m = types.ModuleType(name)
        m.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, m)
        return m

    mimi = mod("mlx_audio.tts.models.pocket_tts.mimi", MimiAdapter=Adapter, ConvTrUpsample1d=object)
    pt = mod("mlx_audio.tts.models.pocket_tts.pocket_tts", Model=Model)
    mod("mlx_audio.tts.models.pocket_tts", mimi=mimi, pocket_tts=pt)
    mod("mlx_audio.tts.models")
    mod("mlx_audio.tts")
    mod("mlx_audio")
    core = mod("mlx.core")
    mod("mlx", core=core)
    return mimi, pt


def test_overlapping_loader_patches_restore_the_real_originals(monkeypatch):
    """The second load must read the originals only once it holds the patch lock: read
    earlier, it captures the first load's wrappers and 'restores' them, leaving mlx-audio
    patched for the life of the process."""
    mimi, pt = _stub_mlx_audio(monkeypatch)
    orig_fc = mimi.MimiAdapter.__dict__["from_config"]
    orig_init = pt.Model.__init__
    first_in, release, second_started = threading.Event(), threading.Event(), threading.Event()
    still_patched: list[bool] = []  # recorded in the thread, asserted in the test thread

    def first():
        with PC.loader_patches():
            first_in.set()
            release.wait(5)

    def second():
        first_in.wait(5)
        second_started.set()
        with PC.loader_patches():
            # still patched while it loads, by ITS wrappers over the real methods
            still_patched.append(mimi.MimiAdapter.__dict__["from_config"] is not orig_fc)

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for t in threads:
        t.start()
    assert second_started.wait(5)
    time.sleep(0.2)  # old order: the second load has now captured the first's wrappers
    release.set()
    for t in threads:
        t.join(5)
        assert not t.is_alive()
    assert still_patched == [True]  # an assert inside the thread would only be a warning
    assert mimi.MimiAdapter.__dict__["from_config"] is orig_fc
    assert pt.Model.__init__ is orig_init


# -- voice-table bounds --


def test_require_voice_rows_refuses_a_short_table():
    PC._require_voice_rows(9, 9)
    PC._require_voice_rows(10, 9)  # extra rows (padding) are fine
    with pytest.raises(ValueError, match="only 5 rows"):
        PC._require_voice_rows(5, 9)


def test_build_refuses_a_voice_table_with_fewer_embedding_rows_than_voices(tmp_path):
    mx = pytest.importorskip("mlx.core")
    snap = _nine_snapshot_dir(tmp_path)
    key = "flow_lm.condition_provider.conditioners.voice_name."
    mx.save_safetensors(
        str(snap / "model.safetensors"),
        {key + "embed.weight": mx.ones((5, 4)), key + "output_proj.weight": mx.ones((6, 4))},
    )
    dest = tmp_path / "cache" / "out"
    with pytest.raises(ValueError, match="only 5 rows"):
        PC.build_compat_dir(str(snap), str(dest))
    assert not dest.exists() and _ls(dest.parent) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("vectors", [list(range(3)), list(range(8)), []])
async def test_voice_index_outside_the_vector_array_fails_start(nine_backend, monkeypatch, vectors):
    monkeypatch.setattr(PC, "load_voice_vectors", lambda path: vectors)
    with pytest.raises(RuntimeError, match="outside the"):
        await nine_backend.start()


# -- prefetch --


def test_prefetch_without_mlx_audio_warns_and_builds_nothing(tmp_path, monkeypatch):
    """The view is keyed on the mlx-audio version; built without it, it would sit under a
    key ``serve`` never reads, silently."""
    _prefetch_snapshot(tmp_path, monkeypatch)
    monkeypatch.setattr(PH, "_mlx_audio_version", lambda: "unknown")

    def not_called(*_a, **_k):
        raise AssertionError("nothing may be built under the 'unknown' key")

    monkeypatch.setattr(PH, "_compat_dir_for", not_called)
    events: list[dict] = []
    PH.prefetch_finalize("phonon-8m", events.append)
    (event,) = events
    assert set(event) == {"event", "repo", "message"}  # the existing warning shape
    assert event["event"] == "warning" and event["repo"] == PH.PHONON_8M_MODEL
    assert "mlx-audio" in event["message"] and "serve will build it" in event["message"]
    PH.prefetch_finalize("phonon-8m", None)  # no emitter: still no raise
    assert not (tmp_path / "xdg").exists()


def test_prefetch_of_a_local_small_snapshot_skips_the_catalog_like_serve(tmp_path, monkeypatch):
    monkeypatch.setenv(PH.VOICES_ENV, "zoey,juniper")
    small = _snapshot(tmp_path, _small_cfg())
    assert PH.prefetch_specs(str(small)) == []  # local path: nothing to download, no voices
    flat = tmp_path / "flat"
    flat.mkdir()
    (flat / "config.json").write_text(json.dumps(_flat_31m_cfg()))
    (spec,) = PH.prefetch_specs(str(flat))  # a plain local 31M snapshot still gets its voices
    assert spec.kind == "voice"


# --- exact view description, generated outputs, key, publish check ------------------------------


def test_safetensors_header_reader_rejects_empty_truncated_and_malformed_files(tmp_path):
    good = _st_bytes({"voices": ([3, 2], bytes(6))})
    f = tmp_path / "x.safetensors"
    f.write_bytes(good)
    assert PC._safetensors_header(f)["voices"]["shape"] == [3, 2]
    for bad in (b"", good[:5], good[:-1], struct.pack("<Q", 10**12) + b"{}", b"\0" * 8 + b"{}"):
        f.write_bytes(bad)
        with pytest.raises(ValueError):
            PC._safetensors_header(f)
    f.write_bytes(struct.pack("<Q", 3) + b"[1]")  # JSON, but not an object
    with pytest.raises(ValueError):
        PC._safetensors_header(f)


def _snapshot_with_blob_links(tmp_path: Path, *names: str) -> Path:
    """A non-voice-table snapshot whose extra entries are symlinks to blobs (as in the HF
    cache), so removing the entry leaves the blob behind."""
    snap = _snapshot(tmp_path, _small_cfg())
    blobs = tmp_path / "blobs"
    blobs.mkdir()
    for name in names:
        (blobs / name).write_bytes(b"blob")
        (snap / name).symlink_to(blobs / name)
    return snap


@pytest.mark.parametrize("blob_survives", [True, False])
def test_a_link_for_an_entry_the_snapshot_no_longer_has_makes_the_view_stale(
    tmp_path, blob_survives
):
    snap = _snapshot_with_blob_links(tmp_path, "tokenizer.model", "extra.json")
    dest = tmp_path / "cache" / "compat-x"
    PC.build_compat_dir(str(snap), str(dest))
    assert PC._view_is_current(dest, str(snap))
    (snap / "tokenizer.model").unlink()  # the snapshot drops it ...
    if not blob_survives:
        (tmp_path / "blobs" / "tokenizer.model").unlink()  # ... and the link now dangles
    assert (dest / "tokenizer.model").is_symlink()
    assert not PC._view_is_current(dest, str(snap))
    PC.build_compat_dir(str(snap), str(dest))
    assert not os.path.lexists(dest / "tokenizer.model")
    assert (dest / "extra.json").is_symlink() and PC._view_is_current(dest, str(snap))


def test_a_stray_file_in_the_view_makes_it_stale(tmp_path):
    snap = _snapshot(tmp_path, _small_cfg())
    dest = tmp_path / "cache" / "compat-x"
    PC.build_compat_dir(str(snap), str(dest))
    (dest / "stray").write_text("x")
    assert not PC._view_is_current(dest, str(snap))
    PC.build_compat_dir(str(snap), str(dest))
    assert not (dest / "stray").exists()


@pytest.mark.parametrize(
    "victim",
    ["model.safetensors", "default-voice.safetensors", PC.VOICE_VECTORS_FILE],
)
@pytest.mark.parametrize("damage", ["empty", "cut_short"])
def test_a_zero_byte_or_truncated_generated_output_is_rebuilt(
    tmp_path, monkeypatch, victim, damage
):
    calls = _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)
    dest = tmp_path / "cache" / "compat-9v"
    PC.build_compat_dir(str(snap), str(dest))
    out = dest / victim
    data = out.read_bytes()
    out.write_bytes(b"" if damage == "empty" else data[:-1])
    assert not PC._view_is_current(dest, str(snap))
    PC.build_compat_dir(str(snap), str(dest))
    assert len(calls) == 2 and PC._view_is_current(dest, str(snap))
    assert out.read_bytes() == data


def test_split_weights_that_still_carry_the_voice_table_are_not_current(tmp_path, monkeypatch):
    _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)
    dest = tmp_path / "cache" / "compat-9v"
    PC.build_compat_dir(str(snap), str(dest))
    (dest / "model.safetensors").write_bytes(
        _st_bytes({PC._VOICE_KEY_PREFIX + "embed.weight": ([2], b"ab")})
    )
    assert not PC._view_is_current(dest, str(snap))


def test_a_short_vector_cache_is_not_reused_after_a_removed_voice_is_restored(
    tmp_path, monkeypatch
):
    """The rewritten config drops the voice table, so a view built from an 8-voice config
    compares equal to the 9-voice one; the row count and the stamp's voice digest are what
    see the restored voice."""
    calls = _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)
    full = json.loads((snap / "config.json").read_text())
    short = json.loads(json.dumps(full))
    short["conditioners"][1]["lut"]["possible_values"] = _TABLE_IDS[:8]
    assert PC.rewrite_config(short) == PC.rewrite_config(full)
    (snap / "config.json").write_text(json.dumps(short))
    dest = tmp_path / "cache" / "compat-9v"
    PC.build_compat_dir(str(snap), str(dest))
    (snap / "config.json").write_text(json.dumps(full))  # the ninth voice is back
    assert not PC._view_is_current(dest, str(snap))
    PC.build_compat_dir(str(snap), str(dest))
    assert len(calls) == 2
    rows = PC._safetensors_header(dest / PC.VOICE_VECTORS_FILE)["voices"]["shape"][0]
    assert rows == 9


def test_the_stamp_notices_a_changed_voice_table_of_the_same_size(tmp_path, monkeypatch):
    """Same weights, same voice COUNT (so the row check passes), different table: only the
    digest in the stamp can tell."""
    calls = _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)
    dest = tmp_path / "cache" / "compat-9v"
    PC.build_compat_dir(str(snap), str(dest))
    cfg = json.loads((snap / "config.json").read_text())
    cfg["conditioners"][1]["lut"]["possible_values"] = list(reversed(_TABLE_IDS))
    (snap / "config.json").write_text(json.dumps(cfg))
    assert PC.rewrite_config(cfg) == json.loads((dest / "config.json").read_text())
    assert not PC._view_is_current(dest, str(snap))
    PC.build_compat_dir(str(snap), str(dest))
    assert len(calls) == 2


# -- unsplit weights next to the split one --


@pytest.mark.parametrize("extra", ["model.safetensors", "shard-2.SAFETENSORS"])
def test_a_second_top_level_safetensors_in_a_voice_table_snapshot_is_refused(
    tmp_path, monkeypatch, extra
):
    """mlx-audio merges every top-level safetensors in the dir: a linked unsplit one would
    bring the ``voice_name`` tensors back next to the split weights."""
    calls = _stub_split(monkeypatch)
    snap = _nine_snapshot_with(tmp_path, weights_name="new.safetensors")
    (snap / extra).write_bytes(b"unsplit")
    dest = tmp_path / "cache" / "compat-9v"
    with pytest.raises(ValueError, match="second top-level safetensors"):
        PC.build_compat_dir(str(snap), str(dest))
    assert calls == [] and not dest.exists() and _ls(dest.parent) == []
    assert not PC._view_is_current(dest, str(snap))


def test_a_non_voice_table_snapshot_keeps_linking_every_safetensors_shard(tmp_path):
    snap = _snapshot(tmp_path, _small_cfg())
    (snap / "model-2.safetensors").write_bytes(b"shard")
    dest = tmp_path / "cache" / "compat-plain"
    PC.build_compat_dir(str(snap), str(dest))
    assert (dest / "model-2.safetensors").is_symlink() and PC._view_is_current(dest, str(snap))


def test_a_case_variant_of_the_weights_name_is_refused_by_the_build(tmp_path, monkeypatch):
    """What ``weights_name`` used to refuse by listing the snapshot: now ``_expected_view``
    does, for every written name, from the one listing the build uses."""
    calls = _stub_split(monkeypatch)
    snap = _nine_snapshot_with(tmp_path, weights_name="Model.safetensors")
    _list_extra(monkeypatch, snap, "model.safetensors")  # the entry it is a case variant of
    dest = tmp_path / "cache" / "compat-variant"
    with pytest.raises(ValueError, match="collides"):
        PC.build_compat_dir(str(snap), str(dest))
    assert calls == [] and not dest.exists() and _ls(dest.parent) == []


# -- `~` and `@` --


def test_local_model_path_expands_a_home_relative_model(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert PH._local_model_path("~/models/x") == str(tmp_path / "models" / "x")
    assert PH._local_model_path("gradium/phonon-31m-en") == "gradium/phonon-31m-en"
    assert PH._local_model_path("/abs/x") == "/abs/x"


@pytest.mark.asyncio
async def test_a_home_relative_local_small_snapshot_goes_through_the_compat_shim(
    seams, small_snapshot, monkeypatch, tmp_path
):
    monkeypatch.setenv("HOME", str(tmp_path))
    backend = PH.PhononBackend(model=f"~/{small_snapshot.name}")
    await backend.start()
    assert seams.load_calls == []  # not the plain loader that rejects the shim-only config
    (compat_path,) = seams.compat_loads
    assert Path(compat_path).name.startswith("compat-local-")
    # keyed by the expanded snapshot, the same view the absolute spelling gets
    assert compat_path == PH._compat_dir_for(str(small_snapshot), None)


def test_prefetch_of_a_home_relative_small_snapshot_skips_the_catalog(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(PH.VOICES_ENV, "zoey,juniper")
    snap = tmp_path / "models" / "small"
    snap.mkdir(parents=True)
    (snap / "config.json").write_text(json.dumps(_small_cfg()))
    assert PH.prefetch_specs("~/models/small") == []  # same decision serve makes


def test_a_compat_view_path_with_an_at_sign_fails_loudly_and_builds_nothing(
    seams, small_snapshot, monkeypatch, tmp_path
):
    cache = tmp_path / "models@local" / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    with pytest.raises(RuntimeError, match="XDG_CACHE_HOME"):
        PH._compat_dir_for(str(small_snapshot), None)
    assert not cache.exists()


@pytest.mark.asyncio
async def test_start_fails_rather_than_reporting_ready_with_an_at_sign_cache(
    seams, small_snapshot, monkeypatch, tmp_path
):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "a@b"))
    backend = PH.PhononBackend(model="phonon-8m")
    with pytest.raises(RuntimeError, match="contains '@'"):
        await backend.start()
    assert seams.compat_loads == []


def test_prefetch_with_an_at_sign_cache_warns_like_any_failed_prebuild(tmp_path, monkeypatch):
    _prefetch_snapshot(tmp_path, monkeypatch)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "a@b"))
    events: list[dict] = []
    PH.prefetch_finalize("phonon-8m", events.append)
    (event,) = events
    assert event["event"] == "warning" and "'@'" in event["message"]


def test_mlx_audio_still_splits_a_voice_path_at_the_at_sign():
    """The upstream behaviour the '@' guard stands in for. When mlx-audio fixes it this
    fails: drop ``_loader_path_problem``'s '@' check (and this test) with the next pin bump."""
    import inspect

    pytest.importorskip("mlx_audio")
    from mlx_audio.tts.models.pocket_tts import pocket_tts as pt

    src = inspect.getsource(pt.Model.get_state_for_audio_prompt)
    assert 'split("@")[0].endswith(".safetensors")' in src


# -- key --


def test_a_pinned_key_includes_a_hash_of_the_snapshot_path(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    sha = PH._REVISION_PINS[PH.PHONON_8M_MODEL]
    a, b = tmp_path / "hf-a" / "snap", tmp_path / "hf-b" / "snap"
    for d in (a, b):
        d.mkdir(parents=True)
        (d / "config.json").write_text(json.dumps(_small_cfg()))
    dest_a, dest_b = PH._compat_dest(str(a), sha), PH._compat_dest(str(b), sha)
    pattern = rf"compat-{sha[:12]}-[0-9a-f]{{8}}-mlxaudio.+-f{PC.COMPAT_FORMAT}-[0-9a-f]{{8}}"
    assert re.fullmatch(pattern, dest_a.name) and re.fullmatch(pattern, dest_b.name)
    assert dest_a != dest_b  # two HF caches never share (and alternately rebuild) one view
    assert dest_a == PH._compat_dest(str(a), sha)  # stable for the same snapshot
    # prefetch and serve share the key function, so they land on the same view
    one = PH._compat_dir_for(str(a), sha)
    built = _dir_id(Path(one))
    PH._compat_dir_for(str(b), sha)
    assert _dir_id(Path(one)) == built  # the second root did not rebuild the first root's view
    assert PH._compat_dir_for(str(a), sha) == one and _dir_id(Path(one)) == built


# -- publish check --


def test_a_view_that_went_stale_while_building_is_rebuilt_not_published(tmp_path, monkeypatch):
    calls = _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)
    real_split = PC._split_voice_weights

    def split_then_change(src, dest, weights_name, n_voices, speaker_dim):
        real_split(src, dest, weights_name, n_voices, speaker_dim)
        if len(calls) == 1:  # the operator updates the snapshot once the first split is read
            _set_weights(Path(src), b"w2-newer")

    monkeypatch.setattr(PC, "_split_voice_weights", split_then_change)
    dest = tmp_path / "cache" / "compat-9v"
    PC.build_compat_dir(str(snap), str(dest))
    assert len(calls) == 2  # rebuilt under the lock from the snapshot as it is now
    assert (dest / "model.safetensors").read_bytes() == _fake_weights(b"w2-newer")
    assert PC._view_is_current(dest, str(snap))
    assert _ls(dest.parent) == ["compat-9v"]


def test_a_config_edited_while_building_is_not_published(tmp_path, monkeypatch):
    snap = _snapshot(tmp_path, _small_cfg())
    real_build = PC._build_into
    builds: list[int] = []

    def build_then_edit(tmp, snapshot):
        real_build(tmp, snapshot)
        builds.append(1)
        if len(builds) == 1:
            cfg = _small_cfg()
            cfg["temp"] = 0.1
            (snap / "config.json").write_text(json.dumps(cfg))

    monkeypatch.setattr(PC, "_build_into", build_then_edit)
    dest = tmp_path / "cache" / "compat-cfg"
    PC.build_compat_dir(str(snap), str(dest))
    assert len(builds) == 2
    assert json.loads((dest / "config.json").read_text())["temp"] == 0.1


def test_a_snapshot_that_keeps_changing_is_never_published(tmp_path, monkeypatch):
    snap = _snapshot(tmp_path, _small_cfg())
    real_build = PC._build_into
    n = [0]

    def always_stale(tmp, snapshot):
        real_build(tmp, snapshot)
        n[0] += 1
        cfg = _small_cfg()
        cfg["temp"] = n[0]
        (snap / "config.json").write_text(json.dumps(cfg))

    monkeypatch.setattr(PC, "_build_into", always_stale)
    dest = tmp_path / "cache" / "compat-never"
    with pytest.raises(RuntimeError, match="not current"):
        PC.build_compat_dir(str(snap), str(dest))
    assert not dest.exists() and _ls(dest.parent) == []


# -- machinery --


def test_every_view_in_a_cache_dir_shares_one_lock_file(tmp_path, monkeypatch):
    _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    plain = _snapshot(other, _small_cfg())
    cache = tmp_path / "cache"
    PC.build_compat_dir(str(snap), str(cache / "compat-a"))
    PC.build_compat_dir(str(snap), str(cache / "compat-b"))
    PC.build_compat_dir(str(plain), str(cache / "compat-c"))
    assert sorted(p.name for p in cache.iterdir() if p.name.endswith(".lock")) == [PC._LOCK_FILE]
    assert _ls(cache) == ["compat-a", "compat-b", "compat-c"]


def test_the_build_lock_fails_loudly_where_fcntl_is_missing(tmp_path, monkeypatch):
    """No silent no-op: an unsupported platform must not build unlocked."""
    assert not hasattr(PC, "fcntl")  # not a guarded module-level import
    monkeypatch.setitem(sys.modules, "fcntl", None)  # ``import fcntl`` -> ImportError
    dest = tmp_path / "cache" / "compat-x"
    dest.parent.mkdir()
    with pytest.raises(ImportError), PC._dest_lock(dest):
        pass
    snap = _snapshot(tmp_path, _small_cfg())
    with pytest.raises(ImportError):
        PC.build_compat_dir(str(snap), str(dest))
    assert not dest.exists()


def test_the_tmp_name_and_the_sweep_pattern_come_from_one_place(tmp_path):
    final = tmp_path / "compat-abc-mlxaudio0-f1"
    tmp = PC.tmp_sibling(final)
    assert tmp.parent == final.parent and PC.TMP_NAME_RE.fullmatch(tmp.name)
    assert PH._STALE_TMP_RE is PC.TMP_NAME_RE
    assert not PC.TMP_NAME_RE.fullmatch(PC._LOCK_FILE)  # the lock file is never swept
    assert PC.tmp_sibling(Path(PH._quantized_dir("a" * 40, 8))).name.startswith(".")


def test_the_public_surface_is_what_phonon_py_uses():
    assert sorted(PC.__all__) == sorted(set(PC.__all__))
    for name in PC.__all__:
        assert hasattr(PC, name)
    used = set(re.findall(r"phonon_compat\.([A-Za-z_]\w*)", Path(PH.__file__).read_text()))
    assert used <= set(PC.__all__)
    for internal in ("weights_name", "SOURCE_STAMP_FILE", "VOICE_VECTORS_FILE", "needs_compat"):
        assert internal not in PC.__all__


# -- tensor sizes, content-addressed views, in-view voice ids, shadowing, loader paths, pids --


def _st_file(tmp_path: Path, header: dict, data: bytes = b"") -> Path:
    raw = json.dumps(header).encode()
    f = tmp_path / "t.safetensors"
    f.write_bytes(struct.pack("<Q", len(raw)) + raw + data)
    return f


@pytest.mark.parametrize(
    ("entry", "data"),
    [
        # shape claims 9 x 256 float32 values, offsets claim no data at all
        ({"dtype": "F32", "shape": [9, 256], "data_offsets": [0, 0]}, b""),
        # data present but not exactly shape x itemsize (short, and long)
        ({"dtype": "F32", "shape": [2, 2], "data_offsets": [0, 12]}, bytes(12)),
        ({"dtype": "F32", "shape": [2, 2], "data_offsets": [0, 20]}, bytes(20)),
        ({"dtype": "F32", "shape": [2], "data_offsets": [0, 8]}, bytes(4)),  # past the file
        ({"dtype": "F33", "shape": [1], "data_offsets": [0, 4]}, bytes(4)),  # unknown dtype
        ({"dtype": "F32", "shape": [-1], "data_offsets": [0, 4]}, bytes(4)),
        ({"dtype": "F32", "shape": [1], "data_offsets": [4, 0]}, bytes(4)),  # end before start
        ({"dtype": "F32", "shape": [1]}, b""),  # no offsets
        ({"shape": [1], "data_offsets": [0, 4]}, bytes(4)),  # no dtype
    ],
)
def test_a_tensor_whose_bytes_are_not_its_declared_shape_is_rejected(tmp_path, entry, data):
    with pytest.raises(ValueError):
        PC._safetensors_header(_st_file(tmp_path, {"voices": entry}, data))


def test_well_formed_tensors_including_empty_and_metadata_are_accepted(tmp_path):
    header = {
        "__metadata__": {"format": "mlx"},
        "a": {"dtype": "F32", "shape": [9, 2], "data_offsets": [0, 72]},
        "b": {"dtype": "BF16", "shape": [1, 4, 0], "data_offsets": [72, 72]},  # empty latent
        "c": {"dtype": "I64", "shape": [], "data_offsets": [72, 80]},  # scalar
    }
    assert set(PC._safetensors_header(_st_file(tmp_path, header, bytes(80)))) == {
        "__metadata__",
        "a",
        "b",
        "c",
    }


def test_a_hollow_or_misshapen_voice_vector_file_is_not_a_current_view(tmp_path, monkeypatch):
    _stub_split(monkeypatch)
    snap = _nine_snapshot_with(tmp_path)
    dest = tmp_path / "cache" / "compat-9v"
    PC.build_compat_dir(str(snap), str(dest))
    vectors = dest / PC.VOICE_VECTORS_FILE
    good = vectors.read_bytes()
    assert PC._view_is_current(dest, str(snap))
    cases = {
        "hollow": _st_bytes({"voices": ([9, _D_MODEL], b"")}, dtype="F32"),
        "wrong_dim": _st_bytes({"voices": ([9, 2], bytes(72))}, dtype="F32"),
        "wrong_rows": _st_bytes({"voices": ([8, _D_MODEL], bytes(8 * _D_MODEL * 4))}, "F32"),
        "wrong_dtype": _st_bytes({"voices": ([9, _D_MODEL], bytes(9 * _D_MODEL))}, "U8"),
    }
    for name, bad in cases.items():
        vectors.write_bytes(bad)
        assert not PC._view_is_current(dest, str(snap)), name
    vectors.write_bytes(good)
    assert PC._view_is_current(dest, str(snap))


def test_the_name_of_a_view_follows_everything_it_is_built_from(tmp_path, monkeypatch):
    """The identity digest is the last component of the view's directory name: it changes
    with the config, an added entry, or (voice-table) the weights or the voice order, and
    not otherwise."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)

    def name() -> str:
        return PH._compat_dest(str(snap), None).name

    base = name()
    assert name() == base  # stable
    assert re.fullmatch(r"compat-local-[0-9a-f]{16}-mlxaudio.+-f\d+-[0-9a-f]{8}", base)
    (snap / "extra.json").write_text("{}")
    with_entry = name()
    assert with_entry != base
    (snap / "extra.json").unlink()
    assert name() == base
    _set_weights(snap / "model.safetensors", b"w2-new")
    assert name() != base
    cfg = json.loads((snap / "config.json").read_text())
    swapped = json.loads(json.dumps(cfg))
    ids = swapped["conditioners"][1]["lut"]["possible_values"]
    ids[0], ids[1] = ids[1], ids[0]
    before = name()
    (snap / "config.json").write_text(json.dumps(swapped))
    assert name() != before


def test_a_changed_snapshot_publishes_a_new_view_and_leaves_the_old_one_alone(
    tmp_path, monkeypatch
):
    """The root of 'a rebuild removed files a running server was using': the old view is a
    different directory, untouched, and nothing is ever ``rmtree``d on the publish path."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)
    old = Path(PH._compat_dir_for(str(snap), None))
    old_files = {p.name: p.read_bytes() for p in old.iterdir() if p.is_file()}
    removed: list[str] = []
    real_rmtree = PC.shutil.rmtree

    def spy(path, *a, **k):
        removed.append(Path(path).name)
        real_rmtree(path, *a, **k)

    monkeypatch.setattr(PC.shutil, "rmtree", spy)
    monkeypatch.setattr(PH.shutil, "rmtree", spy)
    _set_weights(snap / "model.safetensors", b"w2-edited")
    new = Path(PH._compat_dir_for(str(snap), None))
    assert new != old and new.parent == old.parent
    assert {p.name: p.read_bytes() for p in old.iterdir() if p.is_file()} == old_files
    assert (old / PC.VOICE_VECTORS_FILE).is_file() and PC._view_is_current(new, str(snap))
    assert old.name not in removed and new.name not in removed
    assert all(PC.TMP_NAME_RE.fullmatch(n) for n in removed)  # only its own temp dirs


def _age(path: Path, age_s: float) -> None:
    t = time.time() - age_s
    for p in [path, *path.iterdir()]:
        os.utime(p, (t, t), follow_symlinks=False)


@pytest.mark.asyncio
async def test_the_served_voice_table_is_the_one_recorded_in_the_view(nine_backend, tmp_path):
    """Editing the snapshot's voice order after the view was built must not remap names: the
    vectors were split in the OLD order, so the OLD ids are what pairs with them."""
    snap = tmp_path / "snapshot"
    cfg = json.loads((snap / "config.json").read_text())
    ids = cfg["conditioners"][1]["lut"]["possible_values"]
    ids[0], ids[1] = ids[1], ids[0]
    (snap / "config.json").write_text(json.dumps(cfg))
    await nine_backend.start()
    for slug, value in PH._NINE_VOICES:
        assert nine_backend._voice_index[slug] == _TABLE_IDS.index(value)  # the build's order


def test_the_view_records_the_voice_ids_it_was_split_for(tmp_path, monkeypatch):
    _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)
    dest = tmp_path / "cache" / "compat-9v"
    PC.build_compat_dir(str(snap), str(dest))
    assert PC.view_voice_ids(str(dest)) == _TABLE_IDS
    plain = _snapshot(tmp_path / "p", _small_cfg()) if (tmp_path / "p").mkdir() is None else None
    PC.build_compat_dir(str(plain), str(tmp_path / "cache" / "compat-plain"))
    assert PC.view_voice_ids(str(tmp_path / "cache" / "compat-plain")) is None
    (dest / PC.SOURCE_STAMP_FILE).write_text(json.dumps({"voice_ids": []}))
    with pytest.raises(ValueError):
        PC.view_voice_ids(str(dest))


@pytest.mark.parametrize("shadow", ["voices", "embeddings", "Voices", "EMBEDDINGS"])
def test_a_voice_table_view_does_not_link_directories_that_shadow_the_default_voice(
    tmp_path, monkeypatch, shadow
):
    """mlx-audio resolves ``default`` from ``voices/`` and ``embeddings/`` BEFORE
    ``default-voice.safetensors`` (``setdefault``), so a snapshot's own ``default.safetensors``
    there would replace the generated empty prompt for every voice."""
    _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)
    (snap / shadow).mkdir()
    (snap / shadow / "default.safetensors").write_bytes(b"hostile")
    dest = tmp_path / "cache" / "compat-9v"
    PC.build_compat_dir(str(snap), str(dest))
    assert shadow not in os.listdir(dest) and not (dest / shadow).exists()
    assert PC._view_is_current(dest, str(snap))
    assert (dest / "tokenizer.json").is_symlink()  # everything else is still linked


def test_a_plain_small_view_still_links_a_voices_directory(tmp_path):
    snap = _snapshot(tmp_path, _small_cfg())
    (snap / "voices").mkdir()
    (snap / "voices" / "x.safetensors").write_bytes(b"x")
    dest = tmp_path / "cache" / "compat-plain"
    PC.build_compat_dir(str(snap), str(dest))
    assert (dest / "voices").is_symlink() and PC._view_is_current(dest, str(snap))


@pytest.mark.parametrize("char", ["@", "[", "]", "*", "?"])
def test_a_cache_path_with_a_loader_breaking_character_is_refused(
    seams, small_snapshot, monkeypatch, tmp_path, char
):
    cache = tmp_path / f"Models {char}SSD{char}" / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    assert PH._loader_path_problem(str(cache)) is not None
    with pytest.raises(RuntimeError, match="XDG_CACHE_HOME"):
        PH._compat_dir_for(str(small_snapshot), None)
    assert not cache.exists()  # nothing built


@pytest.mark.parametrize("char", ["[", "*", "?"])
def test_prefetch_with_a_glob_character_in_the_cache_path_warns(tmp_path, monkeypatch, char):
    _prefetch_snapshot(tmp_path, monkeypatch)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / f"a{char}b"))
    events: list[dict] = []
    PH.prefetch_finalize("phonon-8m", events.append)
    (event,) = events
    assert event["event"] == "warning" and "XDG_CACHE_HOME" in event["message"]
    assert "glob" in event["message"]


def test_a_clean_path_has_no_loader_path_problem():
    assert PH._loader_path_problem("/Users/me/.cache/pipecat-tts-server/phonon/compat-x-1") is None


def test_the_glob_characters_are_the_ones_glob_expands():
    """The upstream behaviour the guard stands in for: ``glob`` reads these as a pattern."""
    import glob

    assert {c for c in "[]*?" if glob.escape(c) != c} <= set(PH._GLOB_CHARS)


def test_pid_alive_tells_a_live_pid_from_a_dead_one():
    assert PH._pid_alive(os.getpid())
    assert not PH._pid_alive(_dead_pid())
    assert not PH._pid_alive(0) and not PH._pid_alive(-3) and not PH._pid_alive(10**30)


def test_pid_alive_counts_a_process_we_may_not_signal_as_alive(monkeypatch):
    def denied(pid, sig):
        raise PermissionError

    monkeypatch.setattr(PH.os, "kill", denied)
    assert PH._pid_alive(4242)


def test_the_sweep_keeps_an_old_temp_dir_of_a_live_build_and_removes_a_dead_ones(tmp_path):
    """A Mac that slept >10 minutes in the middle of a split leaves a live build looking old."""
    root = tmp_path / "phonon"
    day = 24 * 3600.0
    live = root / f".compat-k.tmp-{os.getpid()}-1"
    dead = root / f".compat-k.tmp-{_dead_pid()}-1"
    for d in (live, dead):
        d.mkdir(parents=True)
        (d / "x").write_text("x")
        _age(d, day)
    PH._sweep_stale_tmp(root)
    assert live.exists() and not dead.exists()


# -- nothing deletes a published view; the name follows the snapshot ----------------------------


def test_published_views_and_asides_are_never_deleted_however_old(tmp_path, monkeypatch):
    """No age tells whether a running server still reads a view (pocket_tts re-reads its
    ``default-voice.safetensors`` on every utterance), so a superseded view just stays."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    snap = _prefetch_snapshot(tmp_path, monkeypatch)
    sha = PH._REVISION_PINS[PH.PHONON_8M_MODEL]
    first = Path(PH._compat_dir_for(str(snap), sha))
    (snap / "config.json").write_text(json.dumps({**_small_cfg(), "temp": 0.5}))
    second = Path(PH._compat_dir_for(str(snap), sha))
    aside = PC._aside_sibling(second)
    aside.mkdir()
    for d in (first, second, aside):
        _age(d, 30 * 24 * 3600.0)
    assert Path(PH._compat_dir_for(str(snap), sha)) == second
    assert first.is_dir() and second.is_dir() and aside.is_dir()
    assert not hasattr(PH, "_sweep_superseded")


def test_the_aside_name_matches_the_pattern_for_the_view_name_phonon_chooses(tmp_path, monkeypatch):
    """The view name is composed in ``phonon._compat_dest`` and the aside name in
    ``phonon_compat._aside_sibling``: this keeps them from drifting apart silently."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    snap = _snapshot(tmp_path, _small_cfg())
    for sha in (None, "a" * 40):
        dest = PH._compat_dest(str(snap), sha)
        aside = PC._aside_sibling(dest)
        assert aside.parent == dest.parent and PC.ASIDE_NAME_RE.fullmatch(aside.name), aside.name


# -- the view is published only for the snapshot it was named after --------------------------


def _edit_config(snap: Path, **extra) -> None:
    (snap / "config.json").write_text(json.dumps({**_small_cfg(), **extra}))


def test_a_build_named_after_an_old_identity_publishes_and_moves_nothing(tmp_path):
    snap = _snapshot(tmp_path, _small_cfg())
    dest = tmp_path / "cache" / "compat-x"
    PC.build_compat_dir(str(snap), str(dest))  # a view a server may be reading
    stale = PC.snapshot_identity(str(snap))
    _edit_config(snap, temp=0.5)
    with pytest.raises(PC.SnapshotChanged):
        PC.build_compat_dir(str(snap), str(dest), stale)
    assert _ls(dest.parent) == ["compat-x"]  # no aside, no temp dir
    assert json.loads((dest / "config.json").read_text())["temp"] == 0.8  # still the old view
    PC.build_compat_dir(str(snap), str(dest), PC.snapshot_identity(str(snap)))
    assert json.loads((dest / "config.json").read_text())["temp"] == 0.5


def test_a_snapshot_edited_between_naming_and_building_is_named_again(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    snap = _snapshot(tmp_path, _small_cfg())
    chosen: list[Path] = []
    real_dest = PH._compat_dest

    def edit_after_naming(snapshot, sha, identity=None):
        dest = real_dest(snapshot, sha, identity)
        chosen.append(dest)
        if len(chosen) == 1:
            _edit_config(snap, temp=0.5)  # lands after the name was derived, before the build
        return dest

    monkeypatch.setattr(PH, "_compat_dest", edit_after_naming)
    built = Path(PH._compat_dir_for(str(snap), None))
    assert len(chosen) == 2 and chosen[0] != chosen[1]
    assert not chosen[0].exists()  # never published at the old snapshot's path
    assert built == chosen[1] and PC._view_is_current(built, str(snap))
    assert json.loads((built / "config.json").read_text())["temp"] == 0.5


def test_a_stable_snapshot_is_built_once(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    snap = _snapshot(tmp_path, _small_cfg())
    builds: list[Path] = []
    real_build = PC._build_into
    monkeypatch.setattr(
        PC, "_build_into", lambda tmp, snapshot: (builds.append(tmp), real_build(tmp, snapshot))
    )
    PH._compat_dir_for(str(snap), None)
    assert len(builds) == 1


def test_a_snapshot_that_never_stops_changing_is_not_published(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    snap = _snapshot(tmp_path, _small_cfg())
    names: list[Path] = []
    real_dest = PH._compat_dest

    def always_editing(snapshot, sha, identity=None):
        names.append(real_dest(snapshot, sha, identity))
        _edit_config(snap, temp=len(names))
        return names[-1]

    monkeypatch.setattr(PH, "_compat_dest", always_editing)
    with pytest.raises(RuntimeError, match="changed 3 times"):
        PH._compat_dir_for(str(snap), None)
    assert len(names) == PH._COMPAT_BUILD_ATTEMPTS == 3
    assert not any(p.exists() for p in names)
    assert not [p for p in names[0].parent.iterdir() if PC.TMP_NAME_RE.fullmatch(p.name)]


# -- the identity covers the content of the files the view links --------------------------------


def test_replacing_a_linked_file_in_place_changes_the_identity_and_touching_nothing_does_not(
    tmp_path,
):
    snap = _snapshot(tmp_path, _small_cfg())
    voice = snap / "default-voice.safetensors"
    base = PC.snapshot_identity(str(snap))
    voice.read_bytes()  # a read (atime) is not a change
    os.chmod(voice, 0o600)  # nor is a ctime-only change
    assert PC.snapshot_identity(str(snap)) == base
    st = os.stat(voice)
    os.utime(voice, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))  # same bytes, new mtime
    assert PC.snapshot_identity(str(snap)) != base
    os.utime(voice, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert PC.snapshot_identity(str(snap)) == base
    voice.write_bytes(b"vv")  # another size
    assert PC.snapshot_identity(str(snap)) != base


def test_replacing_the_blob_a_linked_entry_points_at_changes_the_identity(tmp_path):
    snap = _snapshot(tmp_path, _small_cfg())
    blob = tmp_path / "blob"
    blob.write_bytes(b"prompt-1")
    (snap / "default-voice.safetensors").unlink()
    (snap / "default-voice.safetensors").symlink_to(blob)
    base = PC.snapshot_identity(str(snap))
    assert PC.snapshot_identity(str(snap)) == base
    blob.write_bytes(b"prompt-2")  # same size, replaced in place
    st = os.stat(blob)
    os.utime(blob, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    assert PC.snapshot_identity(str(snap)) != base
    blob.unlink()  # dangling: still computable, still a change
    assert PC.snapshot_identity(str(snap)) != base


def test_a_replaced_default_voice_gets_a_new_view_name(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    snap = _snapshot(tmp_path, _small_cfg())
    old = Path(PH._compat_dir_for(str(snap), None))
    (snap / "default-voice.safetensors").write_bytes(b"another voice")
    new = Path(PH._compat_dir_for(str(snap), None))
    assert new != old and old.is_dir()  # the server reading ``old`` keeps its own prompt
    assert (new / "default-voice.safetensors").read_bytes() == b"another voice"


# -- the placeholder voice has exactly the shape the build writes ---------------------------------


@pytest.mark.parametrize(
    ("shape", "payload", "dtype"),
    [
        ([1, 128, 1], bytes(128 * 4), "F32"),  # byte-consistent, wrong shape
        ([1, _SPEAKER_DIM, 1], bytes(_SPEAKER_DIM * 4), "F32"),  # not the empty latent
        ([_SPEAKER_DIM, 0], b"", "F32"),  # wrong rank
        ([1, _SPEAKER_DIM, 0], b"", "U8"),  # wrong dtype
    ],
    ids=["byte_consistent_wrong_shape", "not_empty", "wrong_rank", "wrong_dtype"],
)
def test_a_misshapen_placeholder_voice_is_not_a_current_view(
    tmp_path, monkeypatch, shape, payload, dtype
):
    _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)
    dest = tmp_path / "cache" / "compat-9v"
    PC.build_compat_dir(str(snap), str(dest))
    voice = dest / "default-voice.safetensors"
    good = voice.read_bytes()
    assert PC._view_is_current(dest, str(snap))
    voice.write_bytes(_st_bytes({"speaker_wavs": (shape, payload)}, dtype=dtype))
    assert not PC._view_is_current(dest, str(snap))
    PC.build_compat_dir(str(snap), str(dest))  # rebuilt, not handed back
    assert voice.read_bytes() == good and PC._view_is_current(dest, str(snap))


# -- one loader-path check for every path that reaches mlx-audio ------------------------------


def test_the_quantized_dir_path_is_checked(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "x[y]"))
    monkeypatch.setattr(PH, "_quantize", lambda *a: pytest.fail("must not convert"))
    with pytest.raises(RuntimeError, match="XDG_CACHE_HOME"):
        PH._ensure_quantized(str(tmp_path), "a" * 40, 8)
    assert not (tmp_path / "x[y]").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("char", ["@", "[", "*"])
async def test_an_unpinned_local_model_path_is_checked_and_named(seams, tmp_path, char):
    model = tmp_path / f"m{char}x"
    model.mkdir()
    backend = PH.PhononBackend(model=str(model))
    with pytest.raises(RuntimeError, match="move the model") as exc:
        await backend.start()
    assert str(model) in str(exc.value)
    assert seams.load_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("char", ["[", "?"])
async def test_a_voice_path_with_a_glob_character_is_skipped_at_start(
    seams, monkeypatch, caplog, tmp_path, char
):
    seams.tmp = tmp_path / f"a{char}b"
    seams.tmp.mkdir()
    monkeypatch.setenv("PIPECAT_TTS_PHONON_VOICES", "alba")
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        backend = PH.PhononBackend()
        await backend.start()
    assert backend.voices() == ["default"]
    assert any("glob" in r.getMessage() and "alba" in r.getMessage() for r in caplog.records)
