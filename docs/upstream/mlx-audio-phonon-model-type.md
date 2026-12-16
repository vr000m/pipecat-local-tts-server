# mlx-audio: `gradium/phonon-31m-en` HEAD config uses an unsupported `model_type`

Draft only; not filed. The maintainer decides whether to open it.

**Update 2026-12-14:** mlx-audio 0.6.11 loads the 31M HEAD config, so the problem below
no longer reproduces on the repo's pin. The revision pin is kept (the ~45 s chunk ceiling
was measured on the pinned sha). The text below is the original 0.6.1 report.

## Problem

`gradium/phonon-31m-en` at HEAD sets
`model_type: gradium_phonon_tts` in `config.json`. `mlx_audio.tts.utils.load()` in
mlx-audio 0.6.1 (latest on PyPI at the time of writing) and on `main` raises:

    ValueError: Model type gradium_phonon_tts not supported for tts.

The Phonon model is supported by mlx-audio's `pocket_tts` module (PR #1049, first
released in 0.6.1), but only when `config.json` carries no `model_type` (how the
loader then routes that checkpoint to `pocket_tts`, e.g. by path/name, is unverified).

## Workaround in this repo

`tts_server/backends/phonon.py` pins the model to revision
`52433c46975bfa13144c56204c9f4ee1c5b148aa` (config without `model_type`) via
`snapshot_download(revision=...)` and loads the local path. The repo-wide pin is now
`mlx-audio==0.6.12` (it was 0.6.1 at the time of this report; 0.6.11 and later load the 31M, and 0.6.12 also loads the small 4.5M / 6.8M / 13.3M checkpoints natively). The revision pin moves only in a deliberate bump together with an mlx-audio that
registers `gradium_phonon_tts` (or an alias to `pocket_tts`).

## Suggested upstream change

Register `gradium_phonon_tts` as an alias of the `pocket_tts` model type in the TTS
model-type resolver, so current Phonon checkpoints load without pinning an older
revision.
