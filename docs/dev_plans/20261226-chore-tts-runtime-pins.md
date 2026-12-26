# Task: Upgrade the pinned TTS dependencies

**Status**: In Review
**Component**: tts-server (backends, ops scripts, example adapter)
**Plan format**: 2
**Priority**: Medium
**Branch**: chore/bump-tts-pins-43
**Created**: 2026-12-26
**Completed**: YYYY-MM-DD (fill when done)

## Objective

Update the two exact pins tracked in [issue #43](https://github.com/vr000m/pipecat-local-tts-server/issues/43) in one PR, with separate commits for the adapter and model runtime.

## Requirements

- Move the examples extra to Pipecat 1.19.0 and all seven model extras to MLX-Audio 0.6.13.
- Keep the merged lock versions of MLX, MLX Metal, Hugging Face Hub and Ruff. Review any other resolver changes for necessity.
- Preserve Phonon's revision-specific truncation detection, including the per-sentence frame count, streaming delivery and early cancellation.
- Update current pin references and preserve historical measurement dates, values and environments.

## Implementation Checklist

### Phase 1: Pipecat adapter pin

- Refresh the exact pin and lock entry. Verify the protected versions and run the adapter tests and real pipeline smoke with a 16 kHz pipeline and a 24 kHz server. Commit the verified adapter update before editing the MLX-Audio pin.

### Phase 2: MLX-Audio pin and Phonon compatibility

- Verify the old and new wheel code paths. Move the frame-count wrapper to the per-sentence hook both streaming paths use in 0.6.13. Close the decoder before the synthesis bridge releases the Metal lock.
- Extend the existing guard tests to exercise the new hook and retain coverage of missing hooks, exact revision matching, multiple sentences and cancellation.
- Sync all locked extras and verify cached source snapshots. Require live synthesis passes for each default backend and both new quantized conversions. Probe all accessible small Phonon variants and report any gated weight misses. Verify Phonon's above- and below-ceiling behavior on the new decoder, including the accelerated path where available. Run the Pocket TTS, Qwen3-TTS and Phonon streaming cadence checks.

## Technical Specifications

### Files to Modify

- `pyproject.toml` and `uv.lock` define the exact pins and dependency resolution.
- `tts_server/backends/phonon.py` installs the frame wrapper after resolving the exact revision in the ceiling table.
- `tests/test_phonon_lean.py` covers the runtime hook, its gate and explicit cancellation cleanup with model doubles. `tests/smoke/pipecat_adapter_e2e.py` checks a server rate that differs from the pipeline rate.
- Current pin references in `AGENTS.md`, `docs/backends.md`, `docs/clients.md`, `examples/pipecat_tts_service.py`, `.github/workflows/test.yml`, `docs/upstream/mlx-audio-phonon-model-type.md`, and `CHANGELOG.md` follow the new versions. Profiling notes keep the original measurements and omit stale current-pin claims.

### Dependency behavior

The adapter writes the negotiated rate to Pipecat's `_sample_rate` and checks the public property. MLX-Audio 0.6.13 routes both streaming paths through `generate_audio_stream` → `_decode_sentence`. Its fallback and accelerated decoder both yield one codec frame at a time. The existing guard counts frames from the iterator per call and raises only if that call exhausts at or above the ceiling. Preserve that behavior.

The Pipecat process learns the server rate from `server.hello` and uses it for pipeline audio frames. Within the server, Phonon's decoder yields frames through the wrapper and bridge. Exhaustion may raise the truncation error; cancellation closes the decoder before releasing the shared Metal lock. The wire contract stays the same.

The plan was grounded on `origin/main` at `3b5e8ac` at creation.

## Testing Notes

Use the pinned dependencies in clean environments. Compare the lockfile against the merged baseline and diff the released model modules. Run Ruff lint and formatting, the full pytest suite, the MLX TTS API verifier, and live Apple Silicon synthesis. Record any unavailable weight, test skip or regression here.

## Acceptance Criteria

The branch contains the two requested upgrades, preserves the Phonon guard, passes the available local gates, and opens one PR tied to issue #43.

## Progress

- [x] Pipecat adapter pin and targeted tests
- [x] MLX-Audio pin and Phonon regression tests
- [x] Combined checks and PR prepared

## Issues & Solutions

MLX-Audio replaced the old per-sentence generator hook in 0.6.13. Its current wheel source identifies the new hook used by both the accelerated and fallback paths.

## Final Results

Plan review added explicit per-commit lock checks, live adapter and decoder checks, and cancellation cleanup coverage. With 0.6.13 overlaid before the fix, the live long-run-on Phonon test failed because the old hook was missing.

The Apple Silicon full suite passed with 844 tests and 5 skips. The lockfile
changes package versions only for Pipecat, its exact `sentencex` dependency, and
MLX-Audio. The pin checker reports both pins current.

All eight default supervised paths, the five Phonon aliases, cadence smokes
and the Phonon cancellation smoke passed. On all six guarded Phonon model
paths, the long input reached 564 frames and raised the truncation error.
The 4.5M accelerated decoder also passed below and above a test-only ceiling.

Warm adapter TTFB was 20–22 ms on 0.6.12 and 80–91 ms on 0.6.13 across three
paired runs. An earlier 0.6.13 run measured 100.3 ms and missed the 100 ms
gate. The current 300 ms interval remains in use. An 80 ms interval probe
improved first-frame timing but produced a 100 ms gap after an 80 ms packet.
