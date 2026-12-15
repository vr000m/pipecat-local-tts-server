"""Small Phonon checkpoints (``phonon-8m`` / ``phonon-15m``): config rewrite, compat view,
alias/pin wiring, default-voice-only policy, gated-repo hint. LEAN (no mlx, no
huggingface_hub): the mlx-audio patch tests skip when mlx_audio is not installed.

The config fixtures are the ``mimi`` / ``fuser`` shape of the real
``gradium/phonon-c39ba90f.50`` and ``gradium/phonon-31m-en`` configs (trimmed to what the
rewrite reads).
"""

# ruff: noqa: F811  (the imported ``seams`` fixture is re-requested by name in test args)
from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import re
import shutil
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


# --- compat view --------------------------------------------------------------------


def _snapshot(tmp_path: Path, cfg: dict) -> Path:
    snap = tmp_path / "snap"
    snap.mkdir()
    (snap / "config.json").write_text(json.dumps(cfg))
    (snap / "model.safetensors").write_bytes(b"w")
    (snap / "default-voice.safetensors").write_bytes(b"v")
    (snap / "tokenizer.model").write_bytes(b"tok")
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


def test_a_config_that_is_not_a_json_object_is_no_config_not_a_crash(tmp_path):
    """A JSON list / string in ``config.json`` is parseable but not a config: the probes answer
    ``False`` / ``None`` instead of raising ``AttributeError``, and a build refuses it."""
    snap = tmp_path / "s"
    snap.mkdir()
    (snap / "config.json").write_text("[]")
    assert PC.snapshot_needs_compat(str(snap)) is False
    assert PH._needs_view(str(snap)) is False
    assert PH._view_refusal(str(snap)) is None
    assert PH.prefetch_check_extra(str(snap)) == {}
    with pytest.raises(ValueError, match="not a JSON object"):
        PC.check_snapshot(str(snap))


def test_a_malformed_conditioner_entry_does_not_break_the_voice_table_probes():
    junk_lut = {"conditioners": ["junk", {"name": PC.VOICE_CONDITIONER, "lut": "x"}]}
    assert PC.voice_ids(junk_lut) is None
    table = {
        "conditioners": ["junk", {"name": PC.VOICE_CONDITIONER, "lut": {"possible_values": ["a"]}}]
    }
    assert PC.voice_ids(table) == ["a"]
    assert PC.rewrite_config(table)["conditioners"] == ["junk"]


def test_build_pinned_view_symlinks_files_and_rewrites_only_config(tmp_path):
    snap = _snapshot(tmp_path, _small_cfg())
    dest = tmp_path / "cache" / "compat-x"
    out = PC.build_pinned_view(str(snap), str(dest))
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


def test_build_pinned_view_reuses_an_existing_dir(tmp_path):
    snap = _snapshot(tmp_path, _small_cfg())
    dest = tmp_path / "compat-y"
    PC.build_pinned_view(str(snap), str(dest))
    built = _dir_id(dest)
    PC.build_pinned_view(str(snap), str(dest))
    assert _dir_id(dest) == built  # reused, not rebuilt


def test_build_pinned_view_failure_leaves_no_dir(tmp_path):
    snap = tmp_path / "empty-snap"
    snap.mkdir()  # no config.json -> an incomplete snapshot
    dest = tmp_path / "cache" / "compat-z"
    with pytest.raises(ValueError, match="incomplete .*missing config.json"):
        PC.build_pinned_view(str(snap), str(dest))
    assert not dest.exists()
    assert _ls(dest.parent) == []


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
    (snap / "default-voice.safetensors").write_bytes(b"v")
    (snap / "tokenizer.model").write_bytes(b"tok")
    compat_loads: list[str] = []

    def load_compat(path):
        compat_loads.append(path)
        return seams.model

    monkeypatch.setattr(PH, "_load_model_compat", load_compat)
    seams.compat_loads = compat_loads
    return snap


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["phonon-8m", "phonon-15m"])
async def test_small_model_loads_through_the_pinned_view_with_the_pinned_sha(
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
    (view,) = seams.compat_loads
    assert Path(view).name.startswith(f"compat-{PH._REVISION_PINS[repo][:12]}-")
    cfg = json.loads((Path(view) / "config.json").read_text())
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
    (snap / "tokenizer.model").write_bytes(b"tok")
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
    built = PH._pinned_view_dest(sha)
    assert sha[:12] in built.name
    assert (built / "config.json").is_file()
    assert os.path.realpath(built / "model.safetensors") == os.path.realpath(
        snap / "model.safetensors"
    )


def test_prefetch_finalize_build_failure_is_a_warning_not_an_error(tmp_path, monkeypatch):
    _prefetch_snapshot(tmp_path, monkeypatch)

    def boom(snapshot, sha):
        raise ModuleNotFoundError("No module named 'mlx'")

    monkeypatch.setattr(PH, "_pinned_view_for", boom)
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


def test_pinned_view_for_sweeps_stale_temp_dirs_only(tmp_path, monkeypatch):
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
    PH._pinned_view_for(str(snap), PH._REVISION_PINS[PH.PHONON_8M_MODEL])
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


def test_snapshot_download_hints_for_a_subclass_of_the_gated_error(monkeypatch):
    class GatedRepoError(Exception):
        pass

    class _Subclass(GatedRepoError):
        pass

    def boom(*_a, **_k):
        raise _Subclass("401 Client Error")

    monkeypatch.setitem(
        sys.modules, "huggingface_hub", types.SimpleNamespace(snapshot_download=boom)
    )
    with pytest.raises(RuntimeError, match=r"gated.*hf auth login"):
        PH._snapshot_download(PH.PHONON_8M_MODEL, "a" * 40)


@pytest.mark.asyncio
async def test_the_pinned_fp_snapshot_path_is_guarded_like_every_other_loader_path(
    tmp_path, monkeypatch
):
    """A Hugging Face cache under a dir with '@' would make mlx-audio split the default-voice
    path there: refuse at start, not at the first request."""
    snap = tmp_path / "hf@cache" / "snapshots" / ("a" * 40)
    snap.mkdir(parents=True)
    monkeypatch.setattr(PH, "_snapshot_download", lambda repo, sha: str(snap))

    def reached(path):
        raise AssertionError("the model was loaded from a path mlx-audio cannot use")

    monkeypatch.setattr(PH, "_load_model", reached)
    with pytest.raises(RuntimeError, match=r"model snapshot path.*'@'"):
        await PH.PhononBackend().start()


def test_prefetch_specs_does_not_raise_for_an_unreadable_local_config(tmp_path):
    """``_view_refusal`` owns the verdict for a config that is not a regular file."""
    model = tmp_path / "local"
    model.mkdir()
    os.mkfifo(model / "config.json")
    assert PH.prefetch_specs(str(model)) == []  # a local dir has nothing to download
    assert PH._view_refusal(str(model)) is not None


def test_a_voice_conditioner_with_unexpected_tensors_is_refused(tmp_path):
    mx = pytest.importorskip("mlx.core")
    snap = _nine_snapshot_dir(tmp_path)
    key = "flow_lm.condition_provider.conditioners.voice_name."
    mx.save_safetensors(
        str(snap / "model.safetensors"),
        {
            key + "embed.weight": mx.ones((10, 4)),
            key + "output_proj.weight": mx.ones((_D_MODEL, 4)),
            key + "output_proj.bias": mx.ones((_D_MODEL,)),  # would offset every voice
        },
    )
    dest = tmp_path / "out"
    with pytest.raises(ValueError, match=r"unexpected tensors.*output_proj\.bias"):
        PC.build_pinned_view(str(snap), str(dest))
    assert not dest.exists()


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


def test_build_pinned_view_splits_the_voice_weights(tmp_path):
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
    PC.build_pinned_view(str(snap), str(dest))
    kept = mx.load(str(dest / "model.safetensors"))
    assert set(kept) == {
        "mimi.decoder_transformer.output_projs.0.weight",  # renamed for mlx-audio's list
        "flow_lm.other",
        "flow_lm.condition_provider.conditioners.speaker_wavs.output_proj.weight",
    }
    assert kept[
        "flow_lm.condition_provider.conditioners.speaker_wavs.output_proj.weight"
    ].shape == (dm, 512)
    assert PC.view_voice_ids(str(dest)) == _TABLE_IDS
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
    (snap / "tokenizer.model").write_bytes(b"tok")
    return snap


def _st_bytes(tensors: dict[str, tuple[list[int], bytes]], dtype: str = "U8") -> bytes:
    """A structurally valid safetensors file (one ``dtype`` throughout, U8 unless given): what
    the generated outputs of the real split look like on disk, without mlx."""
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
    PC.build_pinned_view(str(snap), str(dest))
    PC.build_pinned_view(str(snap), str(dest))  # build and reuse check agree on the name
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
        PC.build_pinned_view(str(snap), str(dest))
    assert calls == [] and not dest.exists()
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
    (view / "cond").mkdir()
    (view / PC.VOICE_IDS_FILE).write_text(json.dumps(_TABLE_IDS))
    monkeypatch.setattr(PH, "_pinned_view_for", lambda snapshot, sha: str(view))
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
async def test_nine_voice_stream_keeps_the_voice_table_it_was_opened_with(nine_backend, seams):  # noqa: F811
    """A stream opened before ``close()`` still selects its voice on its own model and table."""
    await nine_backend.start()
    model = seams.nine_model
    model.seen_conditioning.clear()
    stream = await nine_backend.open_stream(voice="harper")
    expect = 100 + nine_backend._voice_index["harper"]
    await nine_backend.close()
    stream._text = "hi"
    list(stream._gen_factory())  # must not raise on the reset backend state
    assert model.seen_conditioning == [expect]


@pytest.mark.asyncio
async def test_nine_voice_start_fails_when_the_model_has_no_base_conditioning(
    nine_backend,
    seams,
    monkeypatch,  # noqa: F811
):
    """Warmup only logs, so a missing base would otherwise fail every utterance, not start()."""
    monkeypatch.setattr(_FlowLM, "cache_conditioning", lambda self: None)
    with pytest.raises(RuntimeError, match="no base conditioning"):
        await nine_backend.start()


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


# --- hostile snapshots, locking, patch lock, bounds ------------------------------------------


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
    PC.build_pinned_view(str(snap), str(dest))
    assert (dest / "tokenizer.json").is_symlink() and (dest / "tokenizer.model").is_symlink()
    for own in ("model.safetensors", "config.json", "default-voice.safetensors"):
        assert (dest / own).is_file() and not (dest / own).is_symlink()
    assert (dest / PC.VOICE_IDS_FILE).is_file() and (dest / PC.VOICE_VECTORS_FILE).is_file()


def test_build_writes_its_own_files_before_any_snapshot_entry_is_linked(tmp_path, monkeypatch):
    """The root of the symlink-overwrite class: nothing from the snapshot is in the build
    dir when the weights split runs, so none of its writes can land on a snapshot symlink."""
    seen: list[list[str]] = []

    def split(src, dest, weights_name, n_voices, speaker_dim):
        seen.append(sorted(p.name for p in dest.iterdir()))
        _write_split_outputs(dest, weights_name, n_voices, b"x")

    monkeypatch.setattr(PC, "_split_voice_weights", split)
    snap = _real_9v_snapshot(tmp_path)
    PC.build_pinned_view(str(snap), str(tmp_path / "cache" / "v"))
    assert seen == [[]]


@pytest.mark.parametrize(
    "hostile",
    [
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
        PC.build_pinned_view(str(snap), str(dest))
    assert victim.read_text() == "precious"
    assert calls == [] and not dest.exists()
    assert _ls(dest.parent) == []  # no half-built temp dir either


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
        PC.build_pinned_view(str(snap), str(dest))
    assert calls == [] and not dest.exists() and _ls(dest.parent) == []


def test_a_non_voice_table_variant_of_config_json_is_refused(tmp_path, monkeypatch):
    snap = _snapshot(tmp_path, _small_cfg())
    _list_extra(monkeypatch, snap, "Config.json")
    with pytest.raises(ValueError, match="collides"):
        PC.build_pinned_view(str(snap), str(tmp_path / "cache" / "c"))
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
        PC.build_pinned_view(str(snap), str(tmp_path / "cache" / "c"))
    assert _ls(tmp_path / "cache") == []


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
    PC.build_pinned_view(str(snap), str(rival_view))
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
    assert PC.build_pinned_view(str(snap), str(dest)) == str(dest)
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
        PC.build_pinned_view(str(snap), str(dest))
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

    monkeypatch.setattr(PH, "_pinned_view_for", not_called)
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
        PC.build_pinned_view(str(snap), str(dest))
    assert calls == [] and not dest.exists() and _ls(dest.parent) == []


def test_a_non_voice_table_snapshot_keeps_linking_every_safetensors_shard(tmp_path):
    snap = _snapshot(tmp_path, _small_cfg())
    (snap / "model-2.safetensors").write_bytes(b"shard")
    dest = tmp_path / "cache" / "compat-plain"
    PC.build_pinned_view(str(snap), str(dest))
    assert (dest / "model-2.safetensors").is_symlink()


def test_a_case_variant_of_the_weights_name_is_refused_by_the_build(tmp_path, monkeypatch):
    """What ``weights_name`` used to refuse by listing the snapshot: now ``_snapshot_links``
    does, for every written name, from the one listing the build uses."""
    calls = _stub_split(monkeypatch)
    snap = _nine_snapshot_with(tmp_path, weights_name="Model.safetensors")
    _list_extra(monkeypatch, snap, "model.safetensors")  # the entry it is a case variant of
    dest = tmp_path / "cache" / "compat-variant"
    with pytest.raises(ValueError, match="collides"):
        PC.build_pinned_view(str(snap), str(dest))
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
    (view,) = seams.compat_loads
    assert Path(view).name.startswith(".compat-local.tmp-")  # a private view
    # built from the expanded snapshot
    assert os.path.realpath(Path(view) / "model.safetensors") == os.path.realpath(
        small_snapshot / "model.safetensors"
    )
    await backend.close()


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
        PH._pinned_view_for(str(small_snapshot), "a" * 40)
    with pytest.raises(RuntimeError, match="XDG_CACHE_HOME"):
        PH._private_view_dest()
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


# -- machinery --


def test_every_view_in_a_cache_dir_shares_one_lock_file(tmp_path, monkeypatch):
    _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    plain = _snapshot(other, _small_cfg())
    cache = tmp_path / "cache"
    PC.build_pinned_view(str(snap), str(cache / "compat-a"))
    PC.build_pinned_view(str(snap), str(cache / "compat-b"))
    PC.build_pinned_view(str(plain), str(cache / "compat-c"))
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
        PC.build_pinned_view(str(snap), str(dest))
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
    for internal in ("weights_name", "VOICE_IDS_FILE", "VOICE_VECTORS_FILE", "needs_compat"):
        assert internal not in PC.__all__


# -- in-view voice ids, shadowing, loader paths, pids --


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
    PC.build_pinned_view(str(snap), str(dest))
    assert PC.view_voice_ids(str(dest)) == _TABLE_IDS
    plain = _snapshot(tmp_path / "p", _small_cfg()) if (tmp_path / "p").mkdir() is None else None
    PC.build_pinned_view(str(plain), str(tmp_path / "cache" / "compat-plain"))
    assert PC.view_voice_ids(str(tmp_path / "cache" / "compat-plain")) is None
    (dest / PC.VOICE_IDS_FILE).write_text(json.dumps([]))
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
    PC.build_pinned_view(str(snap), str(dest))
    assert shadow not in os.listdir(dest) and not (dest / shadow).exists()
    assert (dest / "tokenizer.json").is_symlink()  # everything else is still linked


def test_a_plain_small_view_still_links_a_voices_directory(tmp_path):
    snap = _snapshot(tmp_path, _small_cfg())
    (snap / "voices").mkdir()
    (snap / "voices" / "x.safetensors").write_bytes(b"x")
    dest = tmp_path / "cache" / "compat-plain"
    PC.build_pinned_view(str(snap), str(dest))
    assert (dest / "voices").is_symlink()


@pytest.mark.parametrize("char", ["@", "[", "]", "*", "?"])
def test_a_cache_path_with_a_loader_breaking_character_is_refused(
    seams, small_snapshot, monkeypatch, tmp_path, char
):
    cache = tmp_path / f"Models {char}SSD{char}" / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    assert PH._loader_path_problem(str(cache)) is not None
    with pytest.raises(RuntimeError, match="XDG_CACHE_HOME"):
        PH._pinned_view_for(str(small_snapshot), "a" * 40)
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


# -- voice files: only '@' is refused (mlx-audio never globs a voice path) -----------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("char", ["[", "]", "*", "?"])
async def test_a_voice_path_with_a_glob_character_is_advertised(seams, monkeypatch, tmp_path, char):
    seams.tmp = tmp_path / f"a{char}b"
    seams.tmp.mkdir()
    monkeypatch.setenv("PIPECAT_TTS_PHONON_VOICES", "alba")
    backend = PH.PhononBackend()
    await backend.start()
    assert backend.voices() == ["default", "alba"]


def test_the_voice_file_rule_checks_only_the_at_sign_and_model_dirs_check_both():
    for char in PH._GLOB_CHARS:
        assert PH._loader_path_problem(f"/v{char}/x.safetensors", model_dir=False) is None
        assert "glob" in PH._loader_path_problem(f"/m{char}/x")
    assert "'@'" in PH._loader_path_problem("/v@/x.safetensors", model_dir=False)
    # one remedy text, derived from the same rule
    assert PH._path_fix("fix", model_dir=False) == "fix a path without '@'"
    assert PH._path_fix("fix") == f"fix a path without '@' or any of {' '.join(PH._GLOB_CHARS)}"


# -- snapshot_needs_compat reads only a regular config.json ----------------------------------------


def _non_regular_config_snapshot(tmp_path: Path, kind: str) -> Path:
    snap = tmp_path / "snap"
    snap.mkdir()
    if kind == "fifo":
        os.mkfifo(snap / "config.json")  # no writer: a blocking open would hang forever
    else:
        (snap / "config.json").mkdir()
    return snap


def _outcome_within(fn, timeout: float = 5.0) -> BaseException | object:
    """``fn()``'s result or raised exception, failing the test if it blocks."""
    out: list = []

    def run():
        try:
            out.append(fn())
        except BaseException as exc:  # noqa: BLE001 - the outcome under test
            out.append(exc)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    assert not t.is_alive(), "blocked on a non-regular config.json"
    return out[0]


@pytest.mark.parametrize("kind", ["fifo", "dir"])
@pytest.mark.parametrize("reader", ["probe", "pinned build", "private build"])
def test_a_non_regular_config_json_is_refused_by_every_reader_without_blocking(
    tmp_path, monkeypatch, kind, reader
):
    """Every path that reads a snapshot's config.json refuses a FIFO / dir there instead of
    returning "no compat needed" (mlx-audio would then reopen it blocking and hang start)."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    snap = str(_non_regular_config_snapshot(tmp_path, kind))
    call = {
        "probe": lambda: PC.snapshot_needs_compat(snap),
        "pinned build": lambda: PC.build_pinned_view(snap, str(tmp_path / "cache" / "v")),
        "private build": lambda: PH._private_view_for(snap, PH._private_view_dest()),
    }[reader]
    outcome = _outcome_within(call)
    assert isinstance(outcome, ValueError) and "not a regular file" in str(outcome)
    assert not (tmp_path / "cache" / "v").exists()


@pytest.mark.asyncio
async def test_start_refuses_a_local_snapshot_with_a_fifo_config_json(seams, tmp_path):
    snap = _non_regular_config_snapshot(tmp_path, "fifo")
    backend = PH.PhononBackend(model=str(snap))
    with pytest.raises(ValueError, match="not a regular file"):
        await asyncio.wait_for(backend.start(), 5)
    assert seams.load_calls == []  # never handed to mlx-audio's blocking open


def test_a_missing_or_malformed_config_still_means_no_compat(tmp_path):
    assert not PC.snapshot_needs_compat(str(tmp_path / "absent"))
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "config.json").write_bytes(b"\xff\xfe not utf-8")
    assert not PC.snapshot_needs_compat(str(tmp_path / "bad"))


# -- the build refuses a dangling link ------------------------------------------------------------


def test_a_dangling_snapshot_link_is_refused_and_nothing_is_published(tmp_path):
    snap = _snapshot(tmp_path, _small_cfg())
    (snap / "extra.json").symlink_to(tmp_path / "gone")
    dest = tmp_path / "cache" / "compat-x"
    with pytest.raises(ValueError, match="dangling"):
        PC.build_pinned_view(str(snap), str(dest))
    assert not dest.exists() and _ls(dest.parent) == []


# -- pinned views: named after (pin, mlx-audio, format), built once, never touched again ----------

_SHA_8M = PH._REVISION_PINS[PH.PHONON_8M_MODEL]


def _count_builds(monkeypatch) -> list[Path]:
    builds: list[Path] = []
    real = PC._build_into

    def counted(tmp, snapshot):
        builds.append(Path(tmp))
        real(tmp, snapshot)

    monkeypatch.setattr(PC, "_build_into", counted)
    return builds


def test_a_pinned_view_name_is_the_pin_mlx_audio_version_and_format_only(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(PH, "_mlx_audio_version", lambda: "1.2.3")
    assert PC.COMPAT_FORMAT == 3
    dest = PH._pinned_view_dest(_SHA_8M)
    assert dest.name == f"compat-{_SHA_8M[:12]}-mlxaudio1.2.3-f3"
    assert dest.parent == tmp_path / "xdg" / "pipecat-tts-server" / "phonon"
    # Neither the snapshot's path nor its content takes part: two caches holding the same pin
    # get the one view.
    (tmp_path / "hf-a").mkdir()
    (tmp_path / "hf-b").mkdir()
    a = _snapshot(tmp_path / "hf-a", _small_cfg())
    b = _snapshot(tmp_path / "hf-b", {**_small_cfg(), "temp": 0.1})
    assert PH._pinned_view_for(str(a), _SHA_8M) == PH._pinned_view_for(str(b), _SHA_8M) == str(dest)


def test_a_pinned_view_is_built_once_and_then_reused_as_is(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    builds = _count_builds(monkeypatch)
    snap = _snapshot(tmp_path, _small_cfg())
    first = Path(PH._pinned_view_for(str(snap), _SHA_8M))
    inode = _dir_id(first)
    assert Path(PH._pinned_view_for(str(snap), _SHA_8M)) == first
    assert len(builds) == 1 and _dir_id(first) == inode
    assert PC.TMP_NAME_RE.fullmatch(builds[0].name)  # built in a temp sibling, then renamed


@pytest.mark.parametrize("exc", [RuntimeError("split failed"), KeyboardInterrupt()])
def test_a_failed_or_interrupted_pinned_build_publishes_nothing(tmp_path, monkeypatch, exc):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    snap = _snapshot(tmp_path, _small_cfg())
    real = PC._build_into

    def half_then_fail(tmp, snapshot):
        real(tmp, snapshot)  # a complete-looking temp view ...
        raise exc  # ... that must never be published

    monkeypatch.setattr(PC, "_build_into", half_then_fail)
    dest = PH._pinned_view_dest(_SHA_8M)
    with pytest.raises(type(exc)):
        PH._pinned_view_for(str(snap), _SHA_8M)
    assert not os.path.lexists(dest) and _ls(dest.parent) == []
    monkeypatch.setattr(PC, "_build_into", real)
    assert PH._pinned_view_for(str(snap), _SHA_8M) == str(dest)  # the next start builds it


def test_a_published_view_is_never_deleted_renamed_or_rebuilt(tmp_path, monkeypatch):
    """A running server re-reads ``default-voice.safetensors`` through its view on every
    utterance: no later call may remove, move or replace a published view."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    snap = _snapshot(tmp_path, _small_cfg())
    dest = Path(PH._pinned_view_for(str(snap), _SHA_8M))
    older = dest.parent / f"compat-{_SHA_8M[:12]}-mlxaudio0.0.1-f2"  # superseded by an upgrade
    older.mkdir()
    inode, config = _dir_id(dest), (dest / "config.json").read_bytes()
    touched: list[str] = []
    real_rmtree, real_rename = shutil.rmtree, os.rename

    def rmtree_spy(path, *a, **k):
        touched.append(f"rmtree {Path(path).name}")
        real_rmtree(path, *a, **k)

    def rename_spy(src, dst, *a, **k):
        touched.append(f"rename {Path(src).name}")
        real_rename(src, dst, *a, **k)

    for mod in (PC, PH):
        monkeypatch.setattr(mod.shutil, "rmtree", rmtree_spy)
    monkeypatch.setattr(PC.os, "rename", rename_spy)
    (snap / "config.json").write_text(json.dumps({**_small_cfg(), "temp": 0.5}))  # ignored
    builds = _count_builds(monkeypatch)
    assert PH._pinned_view_for(str(snap), _SHA_8M) == str(dest)
    assert builds == [] and touched == []
    assert _dir_id(dest) == inode and (dest / "config.json").read_bytes() == config
    assert older.is_dir()


def test_a_builder_that_lost_the_rename_race_keeps_the_winners_view(tmp_path, monkeypatch):
    snap = _snapshot(tmp_path, _small_cfg())
    dest = tmp_path / "cache" / "compat-race"
    real_rename = os.rename
    winner: list[int] = []

    def rival_wins(src, dst, *a, **k):
        if Path(dst) == dest:  # another process (no shared lock: e.g. NFS) published first
            shutil.copytree(src, dest, symlinks=True)
            winner.append(_dir_id(dest))
        return real_rename(src, dst, *a, **k)  # now fails: ``dest`` exists and is not empty

    monkeypatch.setattr(PC.os, "rename", rival_wins)
    assert PC.build_pinned_view(str(snap), str(dest)) == str(dest)
    assert _dir_id(dest) == winner[0] and _ls(dest.parent) == ["compat-race"]


def test_a_rename_failure_that_is_not_a_lost_race_propagates(tmp_path, monkeypatch):
    snap = _snapshot(tmp_path, _small_cfg())
    dest = tmp_path / "cache" / "compat-x"

    def denied(src, dst, *a, **k):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(PC.os, "rename", denied)
    with pytest.raises(PermissionError):
        PC.build_pinned_view(str(snap), str(dest))
    assert not dest.exists() and _ls(dest.parent) == []


# -- unpinned local snapshots: a private view per process, removed on close -----------------------


def _private_views(parent: Path) -> list[Path]:
    return sorted(p for p in parent.glob(".compat-local.tmp-*") if p.is_dir())


@pytest.mark.asyncio
async def test_a_local_snapshot_gets_a_private_view_removed_on_close(
    seams, small_snapshot, monkeypatch, tmp_path
):
    registered: list = []
    monkeypatch.setattr(PH.atexit, "register", registered.append)
    monkeypatch.setattr(PH.atexit, "unregister", registered.remove)
    backend = PH.PhononBackend(model=str(small_snapshot))
    await backend.start()
    (view,) = map(Path, seams.compat_loads)
    match = PC.TMP_NAME_RE.fullmatch(view.name)
    assert match and int(match.group(1)) == os.getpid()  # swept only once this pid is dead
    assert view.parent == tmp_path / "xdg" / "pipecat-tts-server" / "phonon"
    assert (view / "config.json").is_file() and len(registered) == 1
    assert not [p for p in view.parent.iterdir() if p.name.startswith("compat-")]  # not cached
    await backend.close()
    assert not view.exists() and registered == []
    await backend.close()  # idempotent


@pytest.mark.asyncio
async def test_each_local_start_builds_its_own_view_from_the_snapshot_as_it_is(
    seams, small_snapshot, monkeypatch, tmp_path
):
    first = PH.PhononBackend(model=str(small_snapshot))
    await first.start()
    (small_snapshot / "config.json").write_text(json.dumps({**_small_cfg(), "temp": 0.5}))
    second = PH.PhononBackend(model=str(small_snapshot))
    await second.start()
    a, b = map(Path, seams.compat_loads)
    assert a != b
    assert json.loads((a / "config.json").read_text())["temp"] == 0.8
    assert json.loads((b / "config.json").read_text())["temp"] == 0.5
    await first.close()
    assert not a.exists() and b.is_dir()  # closing one never touches the other's view
    await second.close()


def test_the_atexit_hook_removes_a_private_view(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    view = Path(
        PH._private_view_for(str(_snapshot(tmp_path, _small_cfg())), PH._private_view_dest())
    )
    assert view.is_dir()
    PH._remove_private_view(str(view))
    assert not view.exists()


def test_a_crashed_servers_private_view_is_swept_once_its_pid_is_dead(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    snap = _snapshot(tmp_path, _small_cfg())
    crashed = Path(PH._private_view_for(str(snap), PH._private_view_dest()))
    dead = crashed.with_name(crashed.name.replace(f".tmp-{os.getpid()}-", f".tmp-{_dead_pid()}-"))
    os.rename(crashed, dead)
    live_old = Path(
        PH._private_view_for(str(snap), PH._private_view_dest())
    )  # this (live) process's own view
    for d in (dead, live_old):
        _age(d, PH._STALE_TMP_AGE_S + 60)
    young = Path(PH._private_view_for(str(snap), PH._private_view_dest()))
    young_dead = young.with_name(young.name.replace(f".tmp-{os.getpid()}-", f".tmp-{_dead_pid()}-"))
    os.rename(young, young_dead)
    current = Path(PH._private_view_for(str(snap), PH._private_view_dest()))  # its sweep runs first
    assert not dead.exists()  # dead pid + older than the age gate
    assert live_old.is_dir() and young_dead.is_dir() and current.is_dir()


def test_a_failed_private_build_leaves_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    snap = tmp_path / "empty"
    snap.mkdir()  # no config.json
    with pytest.raises(ValueError, match="incomplete .*missing config.json"):
        PH._private_view_for(str(snap), PH._private_view_dest())
    assert _private_views(tmp_path / "xdg" / "pipecat-tts-server" / "phonon") == []


def test_prefetch_of_a_local_small_snapshot_builds_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    snap = _snapshot(tmp_path, _small_cfg())
    events: list[dict] = []
    PH.prefetch_finalize(str(snap), events.append)
    assert events == [] and not (tmp_path / "xdg").exists()


# -- a partial snapshot is never published (huggingface_hub returns one offline) -----------------


def _complete_snapshot(tmp_path: Path, kind: str) -> Path:
    """A snapshot holding every file the loader reads: ``small`` (8m/15m) or ``nine`` (9v)."""
    if kind == "small":
        return _snapshot(tmp_path, _small_cfg())
    return _real_9v_snapshot(tmp_path)


# (model kind, file a partial download lacks)
_PARTIAL_CELLS = [
    ("small", "model.safetensors"),
    ("small", "default-voice.safetensors"),
    ("small", "tokenizers"),
    ("nine", "model.safetensors"),
    ("nine", "tokenizers"),
]


def _drop(snap: Path, missing: str) -> None:
    for name in ("tokenizer.json", "tokenizer.model") if missing == "tokenizers" else (missing,):
        (snap / name).unlink(missing_ok=True)


def _build(path_kind: str, snap: Path, tmp_path: Path) -> Path:
    if path_kind == "pinned":
        return Path(PH._pinned_view_for(str(snap), _SHA_8M))
    return Path(PH._private_view_for(str(snap), PH._private_view_dest()))


@pytest.mark.parametrize("path_kind", ["pinned", "private"])
@pytest.mark.parametrize(("kind", "missing"), _PARTIAL_CELLS)
def test_a_partial_snapshot_is_refused_and_the_completed_one_then_builds(
    tmp_path, monkeypatch, path_kind, kind, missing
):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    _stub_split(monkeypatch)
    snap = _complete_snapshot(tmp_path, kind)
    complete = {p.name: p.read_bytes() for p in snap.iterdir()}
    _drop(snap, missing)
    with pytest.raises(ValueError, match="incomplete"):
        _build(path_kind, snap, tmp_path)
    cache = tmp_path / "xdg" / "pipecat-tts-server" / "phonon"
    assert _ls(cache) == []  # no view, no temp dir, no private view
    for name, data in complete.items():  # a later online start completes the snapshot ...
        (snap / name).write_bytes(data)
    view = _build(path_kind, snap, tmp_path)  # ... and gets a complete view, not a stale one
    names = set(os.listdir(view))
    assert {"config.json", "model.safetensors", "default-voice.safetensors"} <= names
    assert names & {"tokenizer.json", "tokenizer.model"}


def test_a_weights_link_into_a_missing_blob_counts_as_missing(tmp_path, monkeypatch):
    _stub_split(monkeypatch)
    snap = _real_9v_snapshot(tmp_path)
    (snap / "model.safetensors").unlink()
    (snap / "model.safetensors").symlink_to(tmp_path / "blob.incomplete")
    with pytest.raises(ValueError, match="incomplete"):
        PC.build_pinned_view(str(snap), str(tmp_path / "cache" / "v"))
    assert not (tmp_path / "cache" / "v").exists()


def test_the_tokenizer_the_config_names_satisfies_the_check(tmp_path):
    snap = _snapshot(tmp_path, {**_small_cfg(), "tokenizer_name": "custom.model"})
    (snap / "tokenizer.model").rename(snap / "custom.model")
    PC.build_pinned_view(str(snap), str(tmp_path / "cache" / "v"))
    assert (tmp_path / "cache" / "v" / "custom.model").is_symlink()


# -- a published dir is on disk before its name is --------------------------------------------


def _durability_log(monkeypatch, *mods) -> list[tuple[str, str]]:
    log: list[tuple[str, str]] = []
    real_rename = os.rename

    def rename(src, dst, *a, **k):
        log.append(("rename", str(dst)))
        return real_rename(src, dst, *a, **k)

    monkeypatch.setattr(PC, "fsync_path", lambda p: log.append(("fsync", str(p))))
    for mod in mods:
        monkeypatch.setattr(mod.os, "rename", rename)
    return log


@pytest.mark.parametrize("kind", ["small", "nine"])
def test_every_generated_file_and_dir_is_flushed_before_the_rename(tmp_path, monkeypatch, kind):
    _stub_split(monkeypatch)
    snap = _complete_snapshot(tmp_path, kind)
    dest = tmp_path / "cache" / "v"
    log = _durability_log(monkeypatch, PC)
    PC.build_pinned_view(str(snap), str(dest))
    rename_at = log.index(("rename", str(dest)))
    synced_before = {Path(p) for op, p in log[:rename_at] if op == "fsync"}
    tmp = next(p for p in synced_before if PC.TMP_NAME_RE.fullmatch(p.name))
    for path in dest.rglob("*"):
        built = tmp / path.relative_to(dest)
        if path.is_symlink():
            assert built not in synced_before  # snapshot links are never opened
        else:
            assert built in synced_before, built
    assert tmp in synced_before
    assert log[rename_at + 1 :] == [("fsync", str(dest.parent))]  # the new name itself


def test_a_reused_view_is_not_flushed_again(tmp_path, monkeypatch):
    snap = _snapshot(tmp_path, _small_cfg())
    dest = tmp_path / "cache" / "v"
    PC.build_pinned_view(str(snap), str(dest))
    log = _durability_log(monkeypatch, PC)
    PC.build_pinned_view(str(snap), str(dest))
    assert log == []


def test_the_quantized_dir_is_flushed_before_its_rename_too(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))

    def quantize(snapshot, dest, bits):
        os.makedirs(dest, exist_ok=True)
        Path(dest, "model.safetensors").write_bytes(b"q")

    monkeypatch.setattr(PH, "_quantize", quantize)
    log = _durability_log(monkeypatch, PH)
    final = Path(PH._ensure_quantized(str(tmp_path), "a" * 40, 8))
    rename_at = log.index(("rename", str(final)))
    before = [p for op, p in log[:rename_at] if op == "fsync"]
    assert any(p.endswith("model.safetensors") for p in before)
    assert log[rename_at + 1 :] == [("fsync", str(final.parent))]


def _fault_fsync(monkeypatch, stage: str, err: int | None) -> list[str]:
    """Make the ``stage`` flush (``full`` = ``F_FULLFSYNC``, ``plain`` = ``fsync`` with no
    ``F_FULLFSYNC``) fail with ``err`` (``None``: succeed). Returns the flush calls made."""
    import fcntl

    calls: list[str] = []

    def fake_fcntl(fd, op, *a):
        calls.append("full")
        if stage == "full" and err is not None:
            raise OSError(err, os.strerror(err))

    def fake_fsync(fd):
        calls.append("plain")
        if stage == "plain" and err is not None:
            raise OSError(err, os.strerror(err))

    monkeypatch.setattr(fcntl, "fcntl", fake_fcntl)
    if stage == "plain":
        monkeypatch.delattr(fcntl, "F_FULLFSYNC", raising=False)
    elif not hasattr(fcntl, "F_FULLFSYNC"):
        monkeypatch.setattr(fcntl, "F_FULLFSYNC", 51, raising=False)
    monkeypatch.setattr(PC.os, "fsync", fake_fsync)
    return calls


# (errno, does it fail the build?): a filesystem that cannot flush is skipped; an I/O error is not.
_FSYNC_ERRORS = [
    (None, False),
    (errno.EINVAL, False),
    (errno.ENOTSUP, False),
    (errno.EOPNOTSUPP, False),
    (errno.ENOSYS, False),
    (errno.ENOTTY, False),
    (errno.ENODEV, False),
    (errno.EIO, True),
    (errno.ENOSPC, True),
    (errno.EROFS, True),
]


def _publish(target: str, tmp_path: Path, monkeypatch) -> Path:
    """Build and publish a pinned view or a quantized dir; returns its final path."""
    if target == "pinned view":
        dest = tmp_path / "cache" / "v"
        PC.build_pinned_view(str(_snapshot(tmp_path, _small_cfg())), str(dest))
        return dest

    def quantize(snapshot, dest, bits):
        os.makedirs(dest, exist_ok=True)
        Path(dest, "model.safetensors").write_bytes(b"q")

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(PH, "_quantize", quantize)
    return Path(PH._ensure_quantized(str(tmp_path), "a" * 40, 8))


@pytest.mark.parametrize("target", ["pinned view", "quantized dir"])
@pytest.mark.parametrize("stage", ["full", "plain"])
@pytest.mark.parametrize(("err", "fatal"), _FSYNC_ERRORS)
def test_a_flush_error_fails_the_build_unless_the_filesystem_cannot_flush(
    tmp_path, monkeypatch, target, stage, err, fatal
):
    calls = _fault_fsync(monkeypatch, stage, err)
    if fatal:
        with pytest.raises(OSError) as info:
            _publish(target, tmp_path, monkeypatch)
        assert info.value.errno == err
        parent = tmp_path / (
            "cache" if target == "pinned view" else "xdg/pipecat-tts-server/phonon"
        )
        assert _ls(parent) == []  # nothing published, no temp dir left
    else:
        assert _publish(target, tmp_path, monkeypatch).is_dir()
    unsupported = err is not None and not fatal
    assert calls[0] == stage
    assert ("plain" in calls) == (stage == "plain" or unsupported)  # full falls back to plain


@pytest.mark.parametrize("target", ["pinned view", "quantized dir"])
def test_a_scan_error_in_the_temp_dir_fails_the_build_before_the_rename(
    tmp_path, monkeypatch, target
):
    """A walk that skips an unreadable dir would flush nothing there and still publish it."""
    real = os.scandir
    faulted: list[str] = []

    def scandir(path="."):
        if (
            not faulted
            and isinstance(path, (str, os.PathLike))
            and PC.TMP_NAME_RE.fullmatch(os.path.basename(os.fspath(path)))
            and os.path.isdir(path)
        ):
            faulted.append(os.fspath(path))
            raise OSError(errno.EIO, "injected scan error")
        return real(path)

    monkeypatch.setattr(PC.os, "scandir", scandir)
    with pytest.raises(OSError) as info:
        _publish(target, tmp_path, monkeypatch)
    assert info.value.errno == errno.EIO and faulted
    parent = tmp_path / ("cache" if target == "pinned view" else "xdg/pipecat-tts-server/phonon")
    assert _ls(parent) == []  # nothing published, no temp dir left


@pytest.mark.parametrize("target", ["pinned view", "quantized dir"])
def test_a_failed_flush_of_the_parent_after_the_rename_keeps_the_published_dir(
    tmp_path, monkeypatch, target
):
    parent = tmp_path / ("cache" if target == "pinned view" else "xdg/pipecat-tts-server/phonon")
    real = PC.fsync_path
    failed: list[Path] = []

    def fsync_path(path):
        if Path(path) == parent:
            failed.append(parent)
            raise OSError(errno.EIO, "parent flush failed")
        real(path)

    monkeypatch.setattr(PC, "fsync_path", fsync_path)
    final = _publish(target, tmp_path, monkeypatch)
    assert final.is_dir() and final.parent == parent and failed == [parent]


# -- close() resets per-model state, so the next start() sees only the new model -------------------


def _write_model(snap: Path, kind: str) -> None:
    """Replace the local snapshot at ``snap`` with a ``nine`` / ``small`` / ``flat`` model."""
    shutil.rmtree(snap, ignore_errors=True)
    snap.mkdir()
    cfg = {"nine": _nine_cfg(), "small": _small_cfg(), "flat": _flat_31m_cfg()}[kind]
    (snap / "config.json").write_text(json.dumps(cfg))
    for name in ("model.safetensors", "default-voice.safetensors", "tokenizer.model"):
        if not (kind == "nine" and name == "default-voice.safetensors"):
            (snap / name).write_bytes(b"x")


_EXPECTED_VOICES = {
    "nine": [slug for slug, _v in PH._NINE_VOICES],
    "small": ["default"],
    "flat": ["default", "zoey"],
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second"),
    [(a, b) for a in _EXPECTED_VOICES for b in _EXPECTED_VOICES if a != b],
)
async def test_a_restarted_backend_advertises_only_the_new_models_voices(
    seams, tmp_path, monkeypatch, first, second
):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv(PH.VOICES_ENV, "zoey")
    _stub_split(monkeypatch)
    monkeypatch.setattr(PC, "load_voice_vectors", lambda path: list(range(9)))
    monkeypatch.setattr(PH, "_load_model_compat", lambda path: _VoiceModel())
    seams.model = _VoiceModel()
    snap = tmp_path / "local-model"
    backend = PH.PhononBackend(model=str(snap))
    for kind in (first, second):
        _write_model(snap, kind)
        await backend.start()
        assert backend.voices() == _EXPECTED_VOICES[kind]
        assert bool(backend._voice_index) == (kind == "nine")
        await backend.close()
    assert backend._voice_vectors is None and backend._base_cond is None


# -- start()/close() lifecycle: no stale state, no stranded or stolen private view -------------


class _Gate:
    """Fake executor work: the FIRST call of the wrapped function blocks until ``release`` (a
    start() to cancel) or raises (a start() that fails); later calls run normally."""

    def __init__(self, *, block: bool, fail: bool) -> None:
        self.block, self.fail = block, fail
        self.entered, self.release = threading.Event(), threading.Event()
        self.calls = 0

    def wrap(self, fn):
        def gated(*args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                self.entered.set()
                if self.block:
                    self.release.wait(10)
                if self.fail:
                    raise RuntimeError("gated failure (strict load)")
            return fn(*args, **kwargs)

        return gated


_GATED = {  # phase -> (module, attribute) of the executor work start() runs in that phase
    "build": (PC, "build_private_view"),
    "load": (PH, "_load_model_compat"),
    # The last step of the 9v voice init, after the worker has captured the model.
    "voice": (_FlowLM, "cache_conditioning"),
    "warmup": (PH.PhononBackend, "_warmup"),
}
# Phases whose worker reads the built view: a cancelled start() must leave it in place until
# that worker ends.
_READS_VIEW = ("load", "voice", "warmup")
_OTHER_KIND = {"nine": "small", "small": "nine"}


def _lifecycle_cells() -> list[tuple[str, str, str]]:
    """(kind, start outcome, close). ``voice`` work exists only for the 9v table. ``during`` /
    ``cancelled``: close() runs (and is then cancelled) while the gated work still blocks;
    ``overlap``: the backend is restarted while it still blocks."""
    cells = []
    for kind in ("nine", "small"):
        phases = ["build", "load", "voice"] if kind == "nine" else ["build", "load"]
        # Warmup failures are logged, not raised: only a cancel ends start() there.
        outcomes = [
            "ok",
            *(f"{a}@{p}" for a in ("cancel", "fail") for p in phases),
            "cancel@warmup",
        ]
        for outcome in outcomes:
            for close in ("never", "during", "cancelled", "once", "twice"):
                cells.append((kind, outcome, close))
        cells.append((kind, "cancel@build", "overlap"))
    return cells


def _fresh_model_state(backend) -> dict:
    """The backend's per-model fields (everything but its identity, lock and private view)."""
    skip = {"_model_id", "model", "_enabled_voices", "_metal_lock", "_languages"}
    return {
        k: v for k, v in vars(backend).items() if k not in skip and not k.startswith("_private")
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "outcome", "close"), _lifecycle_cells())
async def test_no_private_view_or_atexit_hook_outlives_start_and_close(
    seams, tmp_path, monkeypatch, kind, outcome, close
):
    """start() x close() x restart: once every worker has finished, no private view dir and no
    atexit hook is left unless a started backend is still open (its hook removes the dir at
    exit), and the backend holds no state of a start() that failed or was cancelled."""
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    registered: list = []
    monkeypatch.setattr(PH.atexit, "register", registered.append)
    monkeypatch.setattr(PH.atexit, "unregister", registered.remove)
    _stub_split(monkeypatch)
    monkeypatch.setattr(PC, "load_voice_vectors", lambda path: list(range(9)))
    monkeypatch.setattr(PH, "_load_model_compat", lambda path: _VoiceModel())
    action, _, phase = outcome.partition("@")
    gate = _Gate(block=action == "cancel", fail=action == "fail")
    if phase:
        mod, attr = _GATED[phase]
        monkeypatch.setattr(mod, attr, gate.wrap(getattr(mod, attr)))
    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(4)
    loop.set_default_executor(pool)
    cache = tmp_path / "xdg" / "pipecat-tts-server" / "phonon"
    snap = tmp_path / "local-model"
    _write_model(snap, kind)
    backend = PH.PhononBackend(model=str(snap))
    fresh = _fresh_model_state(backend)

    async def restart() -> None:
        _write_model(snap, _OTHER_KIND[kind])
        await backend.start()
        assert backend.voices() == _EXPECTED_VOICES[_OTHER_KIND[kind]]

    task = asyncio.create_task(backend.start())
    if action == "ok":
        await task
    else:
        if action == "cancel":
            while not gate.entered.is_set():
                await asyncio.sleep(0.005)
            task.cancel()
        with pytest.raises(asyncio.CancelledError if action == "cancel" else RuntimeError):
            await task
        assert _fresh_model_state(backend) == fresh

    restarted = close == "overlap"
    if close in ("during", "cancelled"):
        closing = asyncio.create_task(backend.close())
        await asyncio.sleep(0)  # close() runs up to its first await, if it has one
        if close == "cancelled":
            closing.cancel()
        await asyncio.gather(closing, return_exceptions=True)
    elif restarted:
        await restart()
    if action == "cancel" and phase in _READS_VIEW:
        # Regression (round 4): the worker still blocks inside the view, so it must be there.
        assert len(_private_views(cache)) == 1 and len(registered) == 1
    gate.release.set()
    pool.shutdown(wait=True)  # every job a cancelled start() left running has finished
    await asyncio.sleep(0)
    loop.set_default_executor(ThreadPoolExecutor(4))
    for _ in range({"once": 1, "twice": 2}.get(close, 0)):
        await backend.close()

    still_open = action == "ok" and close == "never"
    if not (restarted or still_open):
        assert _private_views(cache) == [] and registered == []
        assert _fresh_model_state(backend) == fresh
        await restart()
    view = backend._private_view
    assert _private_views(cache) == [Path(view.path)] and registered == [view._atexit]
    live_kind = kind if still_open else _OTHER_KIND[kind]
    assert bool(backend._voice_index) == (live_kind == "nine")
    if still_open:
        registered[0]()  # what the interpreter runs at exit
        assert _private_views(cache) == []
        return
    await backend.close()
    assert _private_views(cache) == [] and registered == []
    assert _fresh_model_state(backend) == fresh


# -- tokenizer_name: a confined relative path, as mlx-audio joins it to the model dir ------------


# (tokenizer_name, file the snapshot holds instead of a root tokenizer or None, outcome). On
# "ok" the held file is the one the loader opens.
_TOKENIZER_CELLS = [
    ("assets/tokenizer.model", "assets/tokenizer.model", "ok"),
    ("assets/deep/tok.json", "assets/deep/tok.json", "ok"),
    ("custom.model", "custom.model", "ok"),
    ("assets/missing.model", "tokenizer.model", "ok"),  # the loader falls back to the root name
    ("assets/missing.model", "assets/other.model", "incomplete"),
    ("assets", "assets/tokenizer.model", "incomplete"),  # a directory, not a file
    ("", "assets/tokenizer.model", "incomplete"),  # unset: only the root names count
    # Not a relative path in normal form: the loader joins it as written, so ``assets/../x``
    # needs an ``assets`` dir in the view that a normalised check never looks for.
    ("assets/../custom.model", "custom.model", "unsupported"),
    ("./assets/tok.model", "assets/tok.model", "unsupported"),
    ("assets//tok.model", "assets/tok.model", "unsupported"),
    ("../outside.model", None, "unsupported"),
    ("assets/../../outside.model", None, "unsupported"),
    ("ABSOLUTE", None, "unsupported"),
    (7, "assets/tokenizer.model", "unsupported"),
]


def _tokenizer_snapshot(tmp_path: Path, kind: str, name, holds: str | None) -> Path:
    snap = _complete_snapshot(tmp_path, kind)
    _drop(snap, "tokenizers")
    (tmp_path / "outside.model").write_bytes(b"tok")
    if name == "ABSOLUTE":
        name = str(tmp_path / "outside.model")
    cfg = json.loads((snap / "config.json").read_text())
    (snap / "config.json").write_text(json.dumps({**cfg, "tokenizer_name": name}))
    if holds is not None:
        (snap / holds).parent.mkdir(parents=True, exist_ok=True)
        (snap / holds).write_bytes(b"tok")
    return snap


@pytest.mark.parametrize("path_kind", ["pinned", "private"])
@pytest.mark.parametrize("kind", ["small", "nine"])
@pytest.mark.parametrize(("name", "holds", "outcome"), _TOKENIZER_CELLS)
def test_the_checked_tokenizer_is_the_file_the_loader_opens_through_the_view(
    tmp_path, monkeypatch, path_kind, kind, name, holds, outcome
):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    _stub_split(monkeypatch)
    snap = _tokenizer_snapshot(tmp_path, kind, name, holds)
    if outcome != "ok":
        match = "incomplete" if outcome == "incomplete" else "unsupported tokenizer_name"
        with pytest.raises(ValueError, match=match):
            _build(path_kind, snap, tmp_path)
        return
    view = _build(path_kind, snap, tmp_path)
    # The name exactly as the loader joins it (``root / name``), never a normalised path.
    assert PC.loader_files(PC.read_config(str(snap)), str(snap))[-1] == holds
    assert (view / holds).is_file()


def test_a_voice_table_tokenizer_in_a_directory_the_view_skips_is_refused(tmp_path, monkeypatch):
    _stub_split(monkeypatch)
    snap = _tokenizer_snapshot(tmp_path, "nine", "voices/tokenizer.model", "voices/tokenizer.model")
    with pytest.raises(ValueError, match="incomplete"):
        PC.build_pinned_view(str(snap), str(tmp_path / "cache" / "v"))


# -- a view reads voice ids only from a voice table its own build generated ---------------------


def _plant_cond(snap: Path, cond: str) -> None:
    """Give a snapshot its own ``cond`` entry (a non-voice-table build links it as is)."""
    if cond == "none":
        return
    if cond == "cond file":
        (snap / "cond").write_text("not a dir")
        return
    (snap / "cond").mkdir()
    ids = snap / PC.VOICE_IDS_FILE
    if cond == "garbage ids":
        ids.write_text("{not json")
    elif cond == "fifo ids":
        os.mkfifo(ids)  # no writer: a blocking open would hang start() forever
    elif cond == "spoofed table":
        ids.write_text(json.dumps(_TABLE_IDS))
        (snap / PC.VOICE_VECTORS_FILE).write_bytes(b"x")


@pytest.mark.parametrize("path_kind", ["pinned", "private"])
@pytest.mark.parametrize("cond", ["none", "garbage ids", "fifo ids", "spoofed table", "cond file"])
def test_a_view_without_a_generated_voice_table_never_reads_a_snapshots_cond(
    tmp_path, monkeypatch, path_kind, cond
):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(PC, "load_voice_vectors", lambda path: list(range(9)))
    snap = _snapshot(tmp_path, _small_cfg())
    _plant_cond(snap, cond)
    view = _build(path_kind, snap, tmp_path)
    assert _outcome_within(lambda: PH._voice_table(_VoiceModel(), str(view))) is None


@pytest.mark.parametrize("path_kind", ["pinned", "private"])
def test_a_view_with_a_generated_voice_table_reads_it(tmp_path, monkeypatch, path_kind):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    _stub_split(monkeypatch)
    monkeypatch.setattr(PC, "load_voice_vectors", lambda path: list(range(9)))
    view = _build(path_kind, _real_9v_snapshot(tmp_path), tmp_path)
    index, vectors, base = _outcome_within(lambda: PH._voice_table(_VoiceModel(), str(view)))
    assert index == {slug: _TABLE_IDS.index(v) for slug, v in PH._NINE_VOICES} and base == 100


@pytest.mark.asyncio
async def test_a_small_snapshot_with_a_spoofed_voice_table_serves_only_its_default_voice(
    seams, small_snapshot, monkeypatch
):
    monkeypatch.setattr(PC, "load_voice_vectors", lambda path: list(range(9)))
    _plant_cond(small_snapshot, "spoofed table")
    backend = PH.PhononBackend(model=str(small_snapshot))
    await backend.start()
    assert backend.voices() == ["default"] and backend._voice_index == {}
    await backend.close()


# -- the check names the tokenizer and default voice mlx-audio opens through the view -----------


# flow_lm in mlx-audio's lookup-table form (no ``d_model``): the table's own ``tokenizer_path``.
_LUT_FLOW = {
    "flow": {"dim": 8, "depth": 1},
    "transformer": {
        "hidden_scale": 2.0,
        "max_period": 10000,
        "d_model": 8,
        "num_heads": 2,
        "num_layers": 1,
    },
    "lookup_table": {"dim": 8, "n_bins": 10, "tokenizer": "sentencepiece", "tokenizer_path": ""},
}

_DV = "default-voice.safetensors"

# shape -> (small, nine) expectation: ``(tokenizer, default voice)`` the check names, the
# default voice ``None`` for 9v (the build generates it), or ``None`` when the check refuses.
# ``...``: depends on the volume's case sensitivity (only the mlx-audio comparison applies).
# Every shape starts from a complete snapshot holding both root tokenizers.
_LOADER_EXPECT: dict[str, tuple] = {
    "both root tokenizers": (("tokenizer.json", _DV), ("tokenizer.json", None)),
    "only tokenizer.model": (("tokenizer.model", _DV), ("tokenizer.model", None)),
    "only tokenizer.json": (("tokenizer.json", _DV), ("tokenizer.json", None)),
    "named + root json": (("tokenizer.json", _DV), ("tokenizer.json", None)),
    "named, no json": (("custom.model", _DV), ("custom.model", None)),
    # 9v: the build generates default-voice.safetensors, which would shadow tokenizer.model.
    "named builtin voice": ((_DV, _DV), None),
    "named builtin voice, other case": (..., None),
    "named config": (None, None),
    "named cond ids": (("tokenizer.model", _DV), None),
    "lut path": (("assets/tok.model", _DV), ("assets/tok.model", None)),
    "lut url": (("tokenizer.model", _DV), ("tokenizer.model", None)),
    "lut dotdot": (None, None),
    "voices default": (("tokenizer.json", "voices/default.safetensors"), ("tokenizer.json", None)),
    "voices default is a dir": (None, ("tokenizer.json", None)),
    "embeddings over voices": (
        ("tokenizer.json", "embeddings/default.safetensors"),
        ("tokenizer.json", None),
    ),
    "voices upper stem": (
        ("tokenizer.json", "voices/DEFAULT.safetensors"),
        ("tokenizer.json", None),
    ),
    "voices upper suffix": (("tokenizer.json", _DV), ("tokenizer.json", None)),
    "voices default, no root": (
        ("tokenizer.json", "voices/default.safetensors"),
        ("tokenizer.json", None),
    ),
    "other voice, no root": (None, ("tokenizer.json", None)),
}
_LOADER_SHAPES = list(_LOADER_EXPECT)


def _put(snap: Path, rel: str, data: bytes = b"x") -> None:
    (snap / rel).parent.mkdir(parents=True, exist_ok=True)
    (snap / rel).write_bytes(data)


def _loader_shape(snap: Path, shape: str) -> None:
    """Apply a ``_LOADER_EXPECT`` shape to a complete ``_complete_snapshot``."""
    cfg = json.loads((snap / "config.json").read_text())
    _put(snap, "tokenizer.json", b"{}")
    drop_json = shape.startswith("named") and shape != "named + root json"
    if drop_json or shape == "only tokenizer.model":
        (snap / "tokenizer.json").unlink()
    if shape == "only tokenizer.json":
        (snap / "tokenizer.model").unlink()
    if shape.startswith("named"):
        cfg["tokenizer_name"] = {
            "named + root json": "custom.model",
            "named, no json": "custom.model",
            "named builtin voice": _DV,
            "named builtin voice, other case": "Default-Voice.safetensors",
            "named config": "config.json",
            "named cond ids": PC.VOICE_IDS_FILE,
        }[shape]
        if cfg["tokenizer_name"] == "custom.model":
            _put(snap, "custom.model")
    if shape.startswith("lut"):
        flow = json.loads(json.dumps(_LUT_FLOW))
        flow["lookup_table"]["tokenizer_path"] = {
            "lut path": "assets/tok.model",
            "lut url": "hf://example/repo/tokenizer.json",
            "lut dotdot": "../tok.model",
        }[shape]
        cfg["flow_lm"] = flow
        _put(snap, "assets/tok.model")
    if shape in ("voices default", "embeddings over voices", "voices default, no root"):
        _put(snap, "voices/default.safetensors")
    if shape == "embeddings over voices":
        _put(snap, "embeddings/default.safetensors")
    if shape == "voices default is a dir":
        (snap / "voices" / "default.safetensors").mkdir(parents=True)
    if shape == "voices upper stem":
        _put(snap, "voices/DEFAULT.safetensors")
    if shape == "voices upper suffix":
        _put(snap, "voices/default.SAFETENSORS")
    if shape == "other voice, no root":
        _put(snap, "voices/zoey.safetensors")
    if shape.endswith("no root"):
        (snap / _DV).unlink(missing_ok=True)
    (snap / "config.json").write_text(json.dumps(cfg))


_LOADER_CELLS = [
    (kind, shape, _LOADER_EXPECT[shape][i])
    for shape in _LOADER_SHAPES
    for i, kind in enumerate(("small", "nine"))
]


def _loader_snapshot(tmp_path: Path, kind: str, shape: str) -> Path:
    snap = _complete_snapshot(tmp_path, kind)
    _loader_shape(snap, shape)
    return snap


@pytest.mark.parametrize(("kind", "shape", "expected"), _LOADER_CELLS)
def test_the_check_names_the_tokenizer_and_default_voice_the_loader_opens(
    tmp_path, kind, shape, expected
):
    """Regression (round 4): the check named ``tokenizer_name`` first (mlx-audio opens the
    lookup table's ``tokenizer.json`` first), accepted a 9v tokenizer the build then shadows
    with its generated voice placeholder, and validated the root default voice while mlx-audio
    plays a ``voices/default.safetensors``. ``test_the_loader_facts_match_what_mlx_audio_opens``
    ties this table to the installed mlx-audio."""
    snap = _loader_snapshot(tmp_path, kind, shape)
    if expected is None:
        with pytest.raises(ValueError):
            PC.check_snapshot(str(snap))
        return
    PC.check_snapshot(str(snap))
    if expected is ...:
        return
    tokenizer, voice = expected
    files = PC.loader_files(PC.read_config(str(snap)), str(snap))
    assert files[-1] == tokenizer
    if voice is not None:
        assert files[-2] == voice


_LOADABLE_FLAT_FLOW = dict(
    num_heads=2, num_layers=1, dim_feedforward=512, max_period=10000.0, n_bins=10,
    lut_dim=8, flow_dim=8, flow_depth=1,
)  # fmt: skip


def _what_mlx_audio_opens(view: Path, snap: Path, kind: str) -> tuple[str, str | None] | None:
    """``(tokenizer, default voice)`` relative to ``view`` as mlx-audio's own config and voice
    resolution open them, or ``None`` when either is not the right file: a tokenizer that is
    not a snapshot file, or a default voice that is not a regular ``default`` file (from the
    snapshot, or the generated placeholder for 9v)."""
    from types import SimpleNamespace

    from mlx_audio.tts.models.pocket_tts import config as pocket_config
    from mlx_audio.tts.models.pocket_tts import pocket_tts as pt

    conf = json.loads((view / "config.json").read_text())
    if "d_model" in conf["flow_lm"]:
        conf["flow_lm"].update(_LOADABLE_FLAT_FLOW)
    conf["model_path"] = str(view)
    lut = pocket_config.ModelConfig.from_dict(conf).flow_lm.lookup_table
    tok = Path(lut.tokenizer_path)
    inside = str(snap.resolve()) + os.sep
    if not (tok.is_file() and os.path.realpath(tok).startswith(inside)):
        return None
    stub = SimpleNamespace(
        config=SimpleNamespace(model_path=str(view)),
        mimi=SimpleNamespace(encoder=None),
        # mlx-audio 0.6.12 reads ``flow_lm.voice_name`` first; ``None`` keeps the file-voice path.
        flow_lm=SimpleNamespace(voice_name=None),
    )
    voice = pt.Model._resolve_audio_prompt(stub, None, None, False)
    if not isinstance(voice, Path) or not voice.is_file():
        return None
    if voice.name != _DV and voice.stem.lower() != "default":
        return None
    from_snapshot = os.path.realpath(voice).startswith(inside)
    if from_snapshot != (kind == "small"):
        return None
    rel_voice = os.path.relpath(voice, view) if kind == "small" else None
    return os.path.relpath(tok, view), rel_voice


@pytest.mark.parametrize(("kind", "shape", "expected"), _LOADER_CELLS)
def test_the_loader_facts_match_what_mlx_audio_opens_for_every_snapshot_shape(
    tmp_path, monkeypatch, kind, shape, expected
):
    """The completeness check and the installed mlx-audio, over the same shapes: a view built
    WITHOUT the check is loaded by mlx-audio's own tokenizer and voice resolution (config
    parsing only, no weights, nothing on Metal), and what it opens must be what the check
    names, or the check must refuse. Fails on an mlx-audio bump that moves either rule."""
    pytest.importorskip("mlx_audio")
    _stub_split(monkeypatch)
    snap = _loader_snapshot(tmp_path, kind, shape)
    view = tmp_path / "unchecked-view"
    _put(tmp_path, "tok.model")  # what ``../tok.model`` reaches from the view: outside the snapshot
    try:
        PC.check_snapshot(str(snap))
        named = PC.loader_files(PC.read_config(str(snap)), str(snap))
        verdict = (named[-1], named[-2] if kind == "small" else None)
    except ValueError:
        verdict = None
    monkeypatch.setattr(PC, "loader_files", lambda cfg, snapshot: [PC.CONFIG_FILE])
    PC.build_private_view(str(snap), str(view))
    assert _what_mlx_audio_opens(view, snap, kind) == verdict
    assert expected is ... or verdict == expected


# -- prefetch --check says cached only for a snapshot serve would build a view from ------------


_CHECK_SHAPES = [
    "complete",
    "no config",
    "no weights",
    "no tokenizer",
    "no default voice",
    "dangling",
    "cond",
    "tokenizer dotdot",
    "tokenizer fallback",
]


def _shape(snap: Path, kind: str, shape: str) -> None:
    def name_tokenizer(name: str) -> None:
        cfg = json.loads((snap / "config.json").read_text())
        (snap / "config.json").write_text(json.dumps({**cfg, "tokenizer_name": name}))

    if shape == "no config":
        (snap / "config.json").unlink()
    elif shape == "no weights":
        (snap / "model.safetensors").unlink()
    elif shape == "no tokenizer":
        _drop(snap, "tokenizers")
    elif shape == "no default voice":
        (snap / "default-voice.safetensors").unlink(missing_ok=True)
    elif shape == "dangling":
        (snap / "notes.txt").symlink_to(snap / "gone.txt")
    elif shape == "cond":  # collides with the generated table for 9v only
        (snap / "cond").mkdir()
    elif shape == "tokenizer dotdot":  # the loader would need an ``assets`` dir in the view
        _drop(snap, "tokenizers")
        (snap / "custom.model").write_bytes(b"tok")
        name_tokenizer("assets/../custom.model")
    elif shape == "tokenizer fallback":  # a missing named file: the loader takes the root one
        name_tokenizer("assets/missing.model")
    else:
        _loader_shape(snap, shape)


async def _serve_accepts(snap: Path, model: str, monkeypatch) -> bool:
    """Whether ``start()`` serves ``model`` from ``snap`` through a compat view. Every model
    here is a small one, so loading it as given (without a view) fails the test outright."""

    def as_given(path):
        raise AssertionError(f"{model} was loaded as given, without a view")

    monkeypatch.setattr(PH, "_snapshot_download", lambda repo, sha: str(snap))
    monkeypatch.setattr(PH, "_load_model", as_given)
    monkeypatch.setattr(PH, "_load_model_compat", lambda path: _VoiceModel())
    monkeypatch.setattr(PC, "load_voice_vectors", lambda path: list(range(9)))
    backend = PH.PhononBackend(model=model)
    try:
        await backend.start()
    except (OSError, ValueError, RuntimeError):
        return False
    await backend.close()
    return True


# A local snapshot without a config is not known to be a small model: serve hands it to
# mlx-audio as given, and prefetch reports only that its files are there.
_CHECK_CELLS = [
    (source, kind, shape)
    for source in ("pinned", "local")
    for kind in ("small", "nine")
    for shape in [*_CHECK_SHAPES, *_LOADER_SHAPES]
    if not (source == "local" and shape == "no config")
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("source", "kind", "shape"), _CHECK_CELLS)
async def test_prefetch_check_and_serve_give_one_verdict_for_every_snapshot_shape(
    tmp_path, monkeypatch, source, kind, shape
):
    """One verdict per snapshot from serve, the direct pinned build, ``prefetch --check`` and
    ``prefetch`` (its ``complete.cached``)."""
    from tts_server import prefetch

    monkeypatch.delenv(PH.VOICES_ENV, raising=False)
    _stub_split(monkeypatch)
    snap = _complete_snapshot(tmp_path, kind)
    _shape(snap, kind, shape)
    monkeypatch.setattr(prefetch, "_snapshot_download", lambda spec, **kw: str(snap))
    monkeypatch.setattr(prefetch, "_progress_class", lambda repo, emit: None)  # no tqdm (lean)
    model = {"small": "phonon-8m", "nine": "phonon-9v"}[kind] if source == "pinned" else str(snap)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    events: list[dict] = []
    assert prefetch._run_check("phonon", model, events.append) == 0
    summary = events[-1]
    assert summary["event"] == "summary"
    assert not (tmp_path / "xdg").exists()  # the check builds nothing
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-fetch"))
    fetched: list[dict] = []
    assert prefetch._run_fetch("phonon", model, fetched.append) == 0
    assert fetched[-1]["event"] == "complete"
    try:
        PC.build_pinned_view(str(snap), str(tmp_path / "direct" / "view"))
        built = True
    except (OSError, ValueError):
        built = False
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-serve"))
    served = await _serve_accepts(snap, model, monkeypatch)
    assert summary["cached"] == fetched[-1]["cached"] == built == served


# -- the mlx-audio loader facts phonon_compat relies on ------------------------------------------


def test_the_pocket_tts_loader_facts_still_hold(tmp_path):
    """Each fact in phonon_compat's loader-facts block, read off the installed mlx-audio. When
    one fails after a pin bump, re-derive the completeness check and the view layout from the
    new loader, then update the block and this test together. Source inspection and config
    parsing only: no weights are loaded, nothing runs on Metal."""
    import inspect

    pytest.importorskip("mlx_audio")
    from mlx_audio import utils as mlx_utils
    from mlx_audio.tts.models.pocket_tts import config as pocket_config
    from mlx_audio.tts.models.pocket_tts import pocket_tts as pt

    src = inspect.getsource(mlx_utils.load_weights)
    assert f'glob.glob(str(model_path / "{PC.WEIGHTS_GLOB}"))' in src
    src = inspect.getsource(pocket_config.ModelConfig.from_dict)
    names = ", ".join(f'"{n}"' for n in PC.TOKENIZER_NAMES)
    assert f"for name in (model.tokenizer_name, {names})" in src
    assert "root / name" in src and "path.is_file()" in src
    assert 'if "://" not in lut.tokenizer_path:' in src
    assert "candidates.insert(0, root / lut.tokenizer_path)" in src
    src = inspect.getsource(pocket_config.FlowLMConfig.from_dict)
    assert f'"tokenizer_path": "{PC.LUT_TOKENIZER_FLAT}"' in src and '"d_model" in config' in src
    src = inspect.getsource(pt.Model._resolve_audio_prompt)
    dirs = ", ".join(f'root / "{d}"' for d in PC.SHADOWING_DIRS)
    assert f"for directory in ({dirs})" in src
    assert "p.stem.lower(): p" in src
    assert f'sorted(directory.glob("{PC.WEIGHTS_GLOB}"))' in src
    assert f'root / "{PC.DEFAULT_VOICE_FILE}"' in src
    assert 'voices.setdefault("default", default_voice)' in src

    # The tokenizer the loader opens is the one ``loader_files`` names, joined as written; a
    # name with ``..`` needs every dir before it, which a normalised check would not see.
    cfg = _small_cfg()
    cfg["flow_lm"].update(
        num_heads=2, num_layers=1, dim_feedforward=512, max_period=10000.0, n_bins=10,
        lut_dim=8, flow_dim=8, flow_depth=1,
    )  # fmt: skip
    view = tmp_path / "view"
    (view / "assets").mkdir(parents=True)
    (view / "assets" / "tok.model").write_bytes(b"t")
    (view / "custom.model").write_bytes(b"t")

    def opened(name: str) -> str:
        conf = {**PC.rewrite_config({**cfg, "tokenizer_name": name}), "model_path": str(view)}
        return pocket_config.ModelConfig.from_dict(conf).flow_lm.lookup_table.tokenizer_path

    named = {**cfg, "tokenizer_name": "assets/tok.model"}
    assert opened("assets/tok.model") == str(view / PC.loader_files(named, str(view))[-1])
    shutil.rmtree(view / "assets")
    assert opened("assets/../custom.model") != str(view / "custom.model")


# -- a second start() without close() releases the view it displaces ----------------------------


@pytest.mark.asyncio
async def test_a_second_start_without_close_removes_the_first_private_view(
    seams, small_snapshot, monkeypatch, tmp_path
):
    """Regression (round 4): a retried start() (e.g. after a bind failure) replaced the
    backend's private view without releasing it, so the first dir stayed until exit."""
    registered: list = []
    monkeypatch.setattr(PH.atexit, "register", registered.append)
    monkeypatch.setattr(PH.atexit, "unregister", registered.remove)
    cache = tmp_path / "xdg" / "pipecat-tts-server" / "phonon"
    backend = PH.PhononBackend(model=str(small_snapshot))
    await backend.start()
    first = Path(backend._private_view.path)
    await backend.start()
    second = Path(backend._private_view.path)
    assert first != second
    assert _private_views(cache) == [second] and registered == [backend._private_view._atexit]
    await backend.close()
    assert _private_views(cache) == [] and registered == []


# -- every dir a build creates is private to its owner ------------------------------------------


def _mlx_9v_snapshot(tmp_path: Path) -> Path:
    """A 9v snapshot with real (tiny) mlx weights, so the real split runs."""
    mx = pytest.importorskip("mlx.core")
    snap = _nine_snapshot_dir(tmp_path)
    key = "flow_lm.condition_provider.conditioners.voice_name."
    mx.save_safetensors(
        str(snap / "model.safetensors"),
        {
            key + "embed.weight": mx.ones((10, 4)),
            key + "output_proj.weight": mx.ones((_D_MODEL, 4)),
            "flow_lm.other": mx.ones((2,)),
        },
    )
    return snap


def _build_for_mode(target: str, tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    if target == "quantized dir":

        def quantize(snapshot, dest, bits):
            os.makedirs(dest, exist_ok=True)  # as convert() does
            Path(dest, "model.safetensors").write_bytes(b"q")

        monkeypatch.setattr(PH, "_quantize", quantize)
        return Path(PH._ensure_quantized(str(tmp_path), "a" * 40, 8))
    path_kind, kind = target.split()
    snap = _mlx_9v_snapshot(tmp_path) if kind == "nine" else _snapshot(tmp_path, _small_cfg())
    return _build(path_kind, snap, tmp_path)


@pytest.mark.parametrize(
    "target", ["pinned small", "private small", "pinned nine", "private nine", "quantized dir"]
)
def test_every_dir_a_build_creates_is_owner_only_under_a_permissive_umask(
    tmp_path, monkeypatch, target
):
    """Regression (round 4): view and temp dirs took the umask (0755 under 022), so a private
    copy of restricted weights was readable by other local users. The cache parent is the
    operator's and keeps its mode."""
    old = os.umask(0o022)
    try:
        built = _build_for_mode(target, tmp_path, monkeypatch)
    finally:
        os.umask(old)
    dirs = [built] + [
        Path(root) / d for root, names, _files in os.walk(built) for d in names
        if not (Path(root) / d).is_symlink()
    ]  # fmt: skip
    assert (built / "cond" in dirs) == target.endswith("nine")
    assert {d.name: oct(d.stat().st_mode & 0o777) for d in dirs} == {d.name: "0o700" for d in dirs}
    assert built.parent.stat().st_mode & 0o777 == 0o755


# -- one answer to "does this model go through a view" ------------------------------------------


_VIEW_MODELS = {  # model -> (snapshot kind, goes through a view)
    "phonon": ("flat", False),
    "phonon-q8": ("flat", False),
    "phonon-8m": ("small", True),
    "phonon-9v": ("nine", True),
    "local flat": ("flat", False),
    "local small": ("small", True),
    "local nine": ("nine", True),
    "local no config": (None, False),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(_VIEW_MODELS))
async def test_start_and_every_prefetch_hook_agree_on_which_models_use_a_view(
    tmp_path, monkeypatch, name
):
    """``start()``, ``prefetch_specs``, ``prefetch_finalize`` and ``prefetch_check_extra``
    answer from ``_needs_view``; each must see the same model as view-loaded, the pinned 31M
    (fp and quantized) and a plain local snapshot included."""
    from tts_server import prefetch

    kind, expected = _VIEW_MODELS[name]
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv(PH.VOICES_ENV, "zoey")
    _stub_split(monkeypatch)
    snap = tmp_path / "local-model"
    if kind is None:
        snap.mkdir()
        (snap / "model.safetensors").write_bytes(b"w")
    else:
        _write_model(snap, kind)
        (snap / "tokenizer.json").write_text("{}")
    model = str(snap) if name.startswith("local") else name
    checked: list[str] = []
    real_check = PC.check_snapshot
    monkeypatch.setattr(PC, "check_snapshot", lambda s: (checked.append(s), real_check(s))[1])
    monkeypatch.setattr(prefetch, "cached_snapshot", lambda spec: str(snap))
    monkeypatch.setattr(PH, "_snapshot_download", lambda repo, sha: str(snap))
    monkeypatch.setattr(PH, "_quantize", lambda s, dest, bits: Path(dest, "q").write_bytes(b"q"))
    monkeypatch.setattr(PH, "_download_voice", lambda *a, **k: str(_voice_file(tmp_path)))
    monkeypatch.setattr(PC, "load_voice_vectors", lambda path: list(range(9)))
    loads: list[str] = []

    def load(how):
        return lambda path: (loads.append(how), _VoiceModel())[1]

    monkeypatch.setattr(PH, "_load_model", load("as given"))
    monkeypatch.setattr(PH, "_load_model_compat", load("view"))
    backend = PH.PhononBackend(model=model)
    await backend.start()
    await backend.close()
    verdicts = {"start": loads == ["view"]}
    voice_specs = [s for s in PH.prefetch_specs(model) if s.kind == "voice"]
    verdicts["prefetch_specs"] = not voice_specs
    checked.clear()
    PH.prefetch_check_extra(model)
    verdicts["prefetch_check_extra"] = bool(checked)
    checked.clear()
    PH.prefetch_finalize(model, None)
    verdicts["prefetch_finalize"] = bool(checked)
    assert verdicts == dict.fromkeys(verdicts, expected)


def _voice_file(tmp_path: Path) -> Path:
    path = tmp_path / "voices" / "zoey.safetensors"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"v")
    return path


@pytest.mark.parametrize("json_mode", [True, False])
def test_prefetch_reports_a_snapshot_serve_would_refuse_as_not_cached(
    tmp_path, monkeypatch, capsys, json_mode
):
    """Regression (round 4): the compat-view prebuild turned the refusal of an incomplete
    snapshot into a warning and ``complete`` still said ``cached: true``."""
    from tts_server import prefetch

    snap = _prefetch_snapshot(tmp_path, monkeypatch)
    _drop(snap, "tokenizers")
    monkeypatch.setattr(prefetch, "_snapshot_download", lambda spec, **kw: str(snap))
    monkeypatch.setattr(prefetch, "_progress_class", lambda repo, emit: None)
    events: list[dict] = []
    assert prefetch._run_fetch("phonon", "phonon-8m", events.append if json_mode else None) == 0
    if json_mode:
        warning, complete = events[-2:]
        assert warning["event"] == "warning" and warning["repo"] == PH.PHONON_8M_MODEL
        assert "incomplete" in warning["message"] and "serve would refuse" in warning["message"]
        assert complete["event"] == "complete" and complete["cached"] is False
    else:
        assert "serve would refuse it" in capsys.readouterr().out
    assert not (tmp_path / "xdg").exists()  # nothing built from it
