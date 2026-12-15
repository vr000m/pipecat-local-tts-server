"""dia multi-speaker DIALOGUE TTS backend (mlx-audio 0.6.11).

dia is a **dialogue** model: speakers are addressed purely in-text via ``[S1]``/
``[S2]`` tags inside an ordinary ``plain`` payload. It is segment-level (like
Kokoro — ``generate()`` returns a generator that yields one ``GenerationResult``
per ``split_pattern='\n'`` segment), NOT a sub-segment streamer, so it advertises
**``streaming:false``** and reuses the SAME shared ``_stream_util`` bridge with no
server-side change. Phase 0 (2026-06-30, ``mlx-community/Dia-1.6B-fp16``) verified
``model.sample_rate == 44100`` and the live signature::

    generate(text, voice=None, temperature=1.3, top_p=0.95, split_pattern='\n',
             max_tokens=None, verbose=False, ref_audio=None, ref_text=None,
             **kwargs)

Three deliberate departures from the single-voice sibling backends
(Kokoro/Pocket), all locked design decisions (see the dev plan):

1. **Voice-ignore is STRUCTURAL.** dia advertises ``voice_count: 0`` and defines
   no ``voices()`` method, so the server's ``_validate_voice`` treats it as having
   no voice concept and ACCEPTS a supplied ``voice`` rather than rejecting it
   (``server.py:752-768``) and carries it into ``open_stream`` (``server.py:1152``).
   The backend MUST therefore ignore it. To make "never build a ``voice`` kwarg"
   *unrepresentable* rather than merely test-enforced, ``_DiaStream`` takes NO
   ``voice`` parameter and stores no ``self._voice`` — ``open_stream(voice=...)``
   accepts the arg at the server-facing signature and DISCARDS it without
   threading it into the stream. This deliberately avoids Pocket's
   conditional-``voice=None``-omit look-alike, which would forward a non-None
   voice (the exact bug).
2. **No voice cloning.** Both ``ref_audio`` AND ``ref_text`` are real
   ``generate()`` kwargs (Phase 0) but are left UNWIRED (decision #2) — never
   advertised, never forwarded. ``_gen_factory`` only splats advertised, coerced
   extras, so neither can ever reach ``generate()``.
3. **extras are ``{temperature, top_p}``** — dia's two effective sampling
   tunables (verified via ``inspect.signature``). ``text_formats`` is
   ``["plain"]`` (dialogue tags ride inside plain text, undocumented on the wire).

Lazy-imports ``mlx_audio`` INSIDE ``start()`` — never at module load (the
lean-base invariant). Heavy deps stay behind the ``dia`` extra.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

from ..backend import TTSStream
from ._bridge_stream import BridgedStream
from ._extras_util import (
    TEMPERATURE_MAX,
    TEMPERATURE_MIN,
    TOP_P_MAX,
    TOP_P_MIN,
    coerce_temperature,
    coerce_top_p,
    merge_extras,
    validate_extras,
)
from ._introspect_util import verify_generate_signature

logger = logging.getLogger("tts_server.backends.dia")

# Default model for ``--backend dia``. The concrete repo id verified in Phase 0.
DEFAULT_DIA_MODEL = "mlx-community/Dia-1.6B-fp16"

# dia's advertised effective extras (R7), verified via ``inspect.signature``:
# ``temperature`` and ``top_p`` are dia's two sampling tunables. ORDERED list —
# ``docs/protocol.md`` + ``tests/test_capabilities_extras.py`` assert this exact
# order.

# Params dia's generate() accepts that this backend MUST NEVER forward:
# ``ref_audio``/``ref_text`` are the voice-cloning channel (decision #2 — no
# cloning in v1). This constant is DOCUMENTARY ONLY (and anchors the negative-guard
# test); it enforces nothing at runtime. The actual enforcement is the allow-list in
# ``_EXTRA_COERCERS`` — ``open_stream``/``_gen_factory`` copy ONLY those keys, so any
# kwarg not advertised (these two included) can never reach ``generate()``.
_FORBIDDEN_GENERATE_KWARGS = ("ref_audio", "ref_text")

# Sampling-extra coercion is shared across backends — see ``_extras_util``
# for the bounds and the clamp/reject rationale. Aliased under the historical
# private names so tests and in-module references keep working.
_TEMPERATURE_MIN = TEMPERATURE_MIN
_TEMPERATURE_MAX = TEMPERATURE_MAX
_TOP_P_MIN = TOP_P_MIN
_TOP_P_MAX = TOP_P_MAX
_coerce_temperature = coerce_temperature
_coerce_top_p = coerce_top_p

# Chunk-size hints (R7). Chosen defaults, not model facts (mirrors Kokoro/Pocket).
_IDEAL_WORDS = 40
_MAX_TEXT_CHARS = 2000

# Bounded depth of the daemon-thread -> asyncio bridge queue. dia yields one
# (potentially large) segment per ``\n`` group like Kokoro; a small bound keeps
# the send loop fed while applying producer-side backpressure.
_BRIDGE_MAXSIZE = 8

# dia is a dialogue model: only English is verified on-host, so that is all that
# is advertised.
_STATIC_LANGUAGES = ["en"]


# Coercion dispatch for the advertised extras. Kept as a dict so the
# filter/validate code is identical in shape to Pocket/Voxtral. Entry ORDER is
# load-bearing — the advertised extras list is derived from this dict and its
# order is asserted by the lean tests / documented in docs/protocol.md.
_EXTRA_COERCERS = {"temperature": _coerce_temperature, "top_p": _coerce_top_p}

# Derived, not restated — the advertised list cannot drift from the coercer
# allowlist.
_DIA_EXTRAS = list(_EXTRA_COERCERS)


class _DiaStream(BridgedStream):
    """Adapts one dia dialogue utterance to the ``TTSStream`` protocol.

    Structurally identical to ``_KokoroStream`` (the streaming seam is
    backend-agnostic; dia is segment-level, so it drains a plain
    ``model.generate(text, **extras)`` generator through the shared bridge —
    ``feed``/``end``/``cancel``/``wait_closed``/``events`` all live on the
    shared ``BridgedStream`` base now), with ONE deliberate departure: there
    is **no ``voice`` parameter** and no ``self._voice`` member. dia ignores
    ``voice`` entirely (decision #1); omitting it from the constructor makes
    "never build a ``voice`` kwarg" unrepresentable rather than
    test-enforced. ``ref_audio``/``ref_text`` are never built either
    (decision #2) — only advertised, coerced extras splat into ``generate()``.
    """

    def __init__(
        self,
        *,
        model: Any,
        extras: dict[str, Any],
        metal_lock: threading.Lock,
    ) -> None:
        super().__init__(metal_lock=metal_lock, bridge_maxsize=_BRIDGE_MAXSIZE)
        self._model = model
        self._extras = extras  # pre-coerced advertised extras only

    def _gen_factory(self):
        # Built on the worker thread (inside the Metal lock) so the whole drain is
        # serialized. dia is segment-level (split_pattern='\n'), so generate()
        # returns a generator of GenerationResults — NO ``stream`` param. The
        # committed buffer (with its ``[S1]``/``[S2]`` tags intact) is fed
        # verbatim. ``voice`` is NEVER built (decision #1 — there is no
        # ``self._voice`` to forward); ``ref_audio``/``ref_text`` are NEVER built
        # (decision #2). Only advertised, coerced extras splat in.
        return self._model.generate(self._text, **self._extras)


class DiaBackend:
    """mlx-audio dia dialogue backend (Apple Silicon). Lazy-imports ``mlx_audio``."""

    backend_name = "dia"

    def __init__(self, *, model: str = DEFAULT_DIA_MODEL) -> None:
        self._model_id = model
        # Public identity for ``server.hello`` / ``server.status``.
        self.model = model
        # The loaded mlx-audio model. ``None`` until ``start()``.
        self._loaded_model: Any = None
        # Rate is read from ``model.sample_rate`` in ``start()`` (pre-warmup);
        # 0 before load means "not started". Phase 0 recorded 44100.
        self.sample_rate = 0
        # Process-wide Metal lock: Metal is not concurrency-safe, so every drain
        # serializes on this one lock (the commit is the unit of GPU-lock holding).
        self._metal_lock = threading.Lock()
        self._languages: list[str] = list(_STATIC_LANGUAGES)

    async def start(self) -> None:
        # Lazy import — the ONLY place ``mlx_audio`` enters the process. Fails
        # fast here (not at module load / construction) if the extra is absent.
        from mlx_audio.tts.utils import load  # type: ignore

        loop = asyncio.get_running_loop()
        self._loaded_model = await loop.run_in_executor(
            None,
            lambda: load(self._model_id, lazy=False, strict=True),
        )

        # Re-verify the live ``generate()`` signature (R7/R8). Written against
        # ``mlx-audio==0.4.4`` (Phase 0) and re-verified on each mlx-audio bump (now
        # 0.6.11). A future bump that drops ``temperature``/``top_p`` or makes ``voice``
        # positionally required would silently break the contract. Warn (do not
        # hard-fail) so an upstream signature reshape is
        # actionable rather than fatal at serve time. Shared helper (fish_tts is
        # the second backend that needs this guard — see its own docstring).
        verify_generate_signature(self._loaded_model, _DIA_EXTRAS, "dia", logger=logger)

        # Rate is a config property available IMMEDIATELY after load — no
        # warmup-generate needed to learn it (R1/R3). Phase 0: dia = 44100.
        rate = getattr(self._loaded_model, "sample_rate", None)
        if not rate:
            raise RuntimeError(
                "dia: model.sample_rate is missing after load() — cannot "
                "advertise the rate contract (R1)"
            )
        self.sample_rate = int(rate)

        logger.info(
            "dia: serving dialogue backend, rate %d, languages %s",
            self.sample_rate,
            self._languages,
        )

        await loop.run_in_executor(None, self._warmup)

    def _warmup(self) -> None:
        """Drain a tiny dialogue generate under the Metal lock to JIT-compile
        kernels. Best-effort; rate discovery does NOT depend on it (R3)."""
        try:
            with self._metal_lock:
                for _ in self._loaded_model.generate("[S1] Hello there. [S2] Hi."):
                    pass
        except Exception as exc:  # noqa: BLE001 - warmup is non-critical
            logger.warning("dia: warmup generate failed (non-fatal): %s", exc)

    def capabilities(self) -> dict:
        return {
            # ``streaming:false`` = no SUB-segment streaming; dia is segment-level
            # (split_pattern='\n'), the server emits each segment as it completes.
            "streaming": False,
            "binary_audio": False,
            # Dialogue tags ride inside ``plain`` (decision #2) — no new format.
            "text_formats": ["plain"],
            "languages": list(self._languages),
            # Speaker control is purely in-text via ``[S1]``/``[S2]`` (decision
            # #1): no enumerable voices. ``voice_count: 0`` makes the server's
            # ``_validate_voice`` accept a supplied voice instead of rejecting it,
            # and the backend ignores it (no ``voices()`` method is defined).
            "voice_count": 0,
            # dia's effective set ONLY (R7): temperature + top_p, in this order.
            # ``ref_audio``/``ref_text`` are deliberately ABSENT (no cloning,
            # decision #2).
            "extras": list(_DIA_EXTRAS),
            "ideal_words": _IDEAL_WORDS,
            "max_text_chars": _MAX_TEXT_CHARS,
        }

    def validate_extras(self, extras: dict) -> str | None:
        """``SupportsExtrasValidation``: reject a malformed advertised extra at
        the trust boundary (commit/update) so the client gets a clean
        ``INVALID_CONFIG`` instead of a mid-synthesis ``BACKEND_ERROR`` raised
        under the Metal lock. Only advertised keys are checked."""
        return validate_extras(_EXTRA_COERCERS, extras)

    async def open_stream(
        self,
        *,
        voice: str | None = None,
        language: str | None = None,
        extras: dict | None = None,
    ) -> TTSStream:
        if self._loaded_model is None:
            raise RuntimeError("dia: open_stream() called before start()")
        # ``voice`` is accepted at the server-facing signature (the server carries
        # a client voice through here because dia advertises ``voice_count: 0``,
        # which makes ``_validate_voice`` ACCEPT it) and DISCARDED — it is never
        # threaded into ``_DiaStream`` (decision #1). The discard is structural:
        # ``_DiaStream`` has no ``voice`` param to forward it to.
        # ``language`` is accepted for protocol uniformity but dia has no
        # ``lang_code`` kwarg, so it is not forwarded.
        # DROP any kwarg outside the advertised effective set — only
        # ``temperature``/``top_p`` survive; ``ref_audio``/``ref_text`` can never
        # reach ``generate()`` because only keys in ``_EXTRA_COERCERS`` are copied.
        effective = merge_extras(_EXTRA_COERCERS, extras)
        return _DiaStream(
            model=self._loaded_model,
            extras=effective,
            metal_lock=self._metal_lock,
        )

    async def close(self) -> None:
        # Release the model so its mlx/Metal resources can be reclaimed.
        self._loaded_model = None


# mlx-audio 0.6.11's Dia loader pulls its audio codec from a second repo
# (``DAC.from_pretrained`` -> ``snapshot_download(allow_patterns=[*.safetensors, *.json])``).
DIA_CODEC_REPO = "mlx-community/descript-audio-codec-44khz"


def prefetch_specs(model: str | None) -> list:
    """Snapshots ``python -m tts_server prefetch --backend dia`` fetches: the model
    repo plus the DAC codec repo mlx-audio loads alongside it."""
    from ..prefetch import SnapshotSpec, model_specs

    specs = model_specs(model, DEFAULT_DIA_MODEL)
    specs.append(
        SnapshotSpec(DIA_CODEC_REPO, allow_patterns=("*.safetensors", "*.json"), kind="codec")
    )
    return specs
