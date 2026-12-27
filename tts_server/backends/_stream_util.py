"""Shared daemon-thread -> ``asyncio.Queue`` streaming bridge.

The single bridge every streaming-capable backend uses (Kokoro in Phase 2,
``voxtral_tts``/``pocket_tts`` in Phase 5) so "backend-agnostic" is enforced,
not aspirational. It is the one boundary stt's ``_thread_util`` does **not**
cross: ``_thread_util`` marshals a single Future per call (commit-then-drain),
whereas TTS streams need a per-chunk queue so audio reaches the client as each
``GenerationResult`` lands.

Invariants (R3 / Streaming-bridge spec / Architecture & Call Flow):

- A daemon thread, dedicated to one utterance or reused by its backend, acquires ``metal_lock`` (process-wide; Metal is not
  concurrency-safe) and holds it for the WHOLE generator-drain — the commit is
  the unit of GPU-lock holding.
- Each yielded result's ``.audio`` (float32 mono) is clipped+mapped to int16-LE
  PCM via the shared converter (R3) and pushed with **producer-side
  backpressure**: a full bridge blocks or cancels the producer, it never drops
  chunks and never schedules unbounded callbacks. Bare
  ``loop.call_soon_threadsafe`` is insufficient (it returns without applying
  backpressure), so the put goes through
  ``asyncio.run_coroutine_threadsafe(queue.put(pcm), loop).result(timeout=...)``.
- ``cancel`` (a ``threading.Event``) breaks the generator out so a cancelled
  response does not pin the lock.
- A generator left suspended (cancel / dead consumer / worker error) is
  ``close()``d **before** the lock is released, so its ``finally`` (e.g.
  mlx-audio pocket_tts restoring ``self.temp``) runs under the lock instead of
  racing the next commit on the shared model.
- **EOF is enqueued on generator exhaustion in a ``finally``**, never keyed off
  ``.is_final_chunk`` (Kokoro never sets that field; it is advisory only).

This module stays stdlib-only so it imports on the lean base. The converter is
shared with ``ToneBackend`` via ``tts_server._audio``; the float->PCM mapping is
single-sourced there.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import Future
from typing import Any

from .._audio import float_to_pcm16

logger = logging.getLogger("tts_server.backends._stream_util")

# Sentinel enqueued on generator exhaustion / error to terminate iteration.
_EOF = object()


def _put_eof(queue: asyncio.Queue) -> None:
    """Enqueue the EOF sentinel from inside a loop callback without backpressure.

    Runs on the event loop via ``call_soon_threadsafe``. A plain
    ``put_nowait(_EOF)`` raises ``QueueFull`` when the consumer broke out early
    (cancel) and left the bounded queue full — a spurious unhandled exception in
    the loop. Since the consumer has stopped reading, a buffered item is dead
    data: drain one slot to make room, then put. The post-drain put is wrapped in
    a final ``QueueFull`` swallow as a belt-and-suspenders guard (the queue has a
    single producer, so a slot freed here cannot be re-taken before the put).
    """
    try:
        queue.put_nowait(_EOF)
        return
    except asyncio.QueueFull:
        pass
    # Queue full: drop one buffered chunk (consumer is gone) and retry.
    try:
        queue.get_nowait()
    except asyncio.QueueEmpty:
        pass
    try:
        queue.put_nowait(_EOF)
    except asyncio.QueueFull:
        # Should not happen (single producer), but never let teardown raise.
        pass


# How long a producer put blocks before re-checking the cancel flag. Bounds the
# window between ``cancel`` being set and the producer thread noticing while it
# is parked on a full queue. ALL puts (audio chunks AND the terminal EOF) re-poll
# ``cancel`` at this granularity, so no put is ever truly pinned: the consumer's
# ``finally: cancel.set()`` (run on break, exception, ``aclose``, or async-gen
# finalization) releases a parked producer within one timeout. This is why the
# EOF put can stay unbounded without risking a hung worker.
_PUT_TIMEOUT_SECONDS = 0.5

# How a result's audio is extracted. mlx-audio ``GenerationResult`` exposes
# ``.audio`` as a float32 mono ``mx.array``. It MUST be bulk-materialized to
# Python floats in one transfer before the stdlib converter walks it — see the
# sync-per-element trap in ``_audio_to_pcm``. Kept here so a backend yields raw
# ``GenerationResult``s and the bridge owns conversion.


def _audio_to_pcm(result: Any) -> bytes:
    """Convert one ``GenerationResult`` (or a raw float sequence) to int16-LE PCM.

    Accepts either an object with an ``.audio`` attribute (the mlx-audio shape)
    or a bare iterable of floats (so tests can drive the bridge without mlx).
    """
    audio = getattr(result, "audio", result)
    # CRITICAL: ``audio`` is an ``mx.array`` (float32 mono). Iterating it
    # element-by-element (which ``float_to_pcm16`` does) forces a device->host
    # sync PER element — O(samples) syncs, ~500x slower (a 3 s utterance took
    # ~40 s). Materialize it to a Python list in ONE bulk transfer first.
    # ``.tolist()`` exists on ``mx.array`` / numpy arrays; a bare list/iterable
    # (tests) has none and passes through unchanged. Duck-typed, so this stays
    # numpy/mlx-free at import time.
    if hasattr(audio, "tolist"):
        audio = audio.tolist()
    return float_to_pcm16(audio)


def _close_generator(gen: Any) -> None:
    """``close()`` a (possibly suspended) generator, never raising.

    Called by the worker while it still holds the Metal lock. Breaking out of
    ``for result in gen`` leaves ``gen`` suspended at its ``yield``; its
    ``finally`` would otherwise run only when the worker frame dies — after the
    lock release — so model state it restores (pocket_tts ``self.temp``) races
    the next commit. A plain iterator without ``close`` (tests) is a no-op, as
    is an exhausted generator. A ``close()`` that raises is logged, not
    propagated: by then the consumer has stopped reading (or a worker error is
    already recorded), and the lock release / EOF / ``worker_done`` must still
    happen.
    """
    close = getattr(gen, "close", None)
    if close is None:
        return
    try:
        close()
    except BaseException:
        logger.exception("tts_server: closing the synthesis generator failed")


class SynthesisWorker:
    """Backend-owned daemon thread for work that benefits from a warm MLX thread."""

    def __init__(self, name: str) -> None:
        self._ready = threading.Condition()
        self._pending: dict[Future[None], tuple[Callable[[], None], threading.Event]] = {}
        self._active_cancel: threading.Event | None = None
        self._closed = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def submit(self, job: Callable[[], None], cancel: threading.Event) -> Future[None]:
        future: Future[None] = Future()
        future.add_done_callback(self._forget_cancelled)
        with self._ready:
            if self.closed:
                raise RuntimeError("synthesis worker is closed")
            self._pending[future] = (job, cancel)
            self._ready.notify()
        return future

    def _forget_cancelled(self, future: Future[None]) -> None:
        if future.cancelled():
            # Release the queued closure immediately, even if the active
            # generator is still blocked in native code.
            with self._ready:
                self._pending.pop(future, None)

    def _run(self) -> None:
        while self._run_next():
            pass

    def _run_next(self) -> bool:
        with self._ready:
            self._ready.wait_for(lambda: self.closed or self._pending)
            if self.closed:
                return False
            future = next(iter(self._pending))
            job, self._active_cancel = self._pending.pop(future)

        try:
            if future.set_running_or_notify_cancel():
                try:
                    job()
                except BaseException as exc:
                    future.set_exception(exc)
                else:
                    future.set_result(None)
        finally:
            with self._ready:
                self._active_cancel = None
        return True

    async def close(self) -> None:
        with self._ready:
            self._closed.set()
            if self._active_cancel is not None:
                self._active_cancel.set()
            pending = tuple(self._pending)
            self._pending.clear()
            self._ready.notify()
        for future in pending:
            future.cancel()
        # One bridge cancellation poll is enough for an idle worker or a
        # blocked queue put. A native call that has yet to yield can finish
        # on the daemon thread without blocking server shutdown indefinitely.
        await asyncio.to_thread(self._thread.join, _PUT_TIMEOUT_SECONDS)


async def stream_generate(
    gen_factory: Callable[[], Iterator[Any]],
    *,
    loop: asyncio.AbstractEventLoop,
    metal_lock: threading.Lock,
    cancel: threading.Event,
    maxsize: int,
    worker_done: threading.Event | None = None,
    submit: Callable[[Callable[[], None]], Future[None]] | None = None,
) -> AsyncIterator[bytes]:
    """Drive a blocking ``model.generate()`` generator on a daemon thread and
    yield int16-LE PCM chunks with producer-side backpressure. An optional
    ``submit`` dispatches the drain to a backend-owned worker.

    ``gen_factory`` builds the (blocking) generator on the worker thread so the
    Metal lock is held for the whole drain. Iteration ends when the worker
    enqueues the EOF sentinel from its ``finally`` (generator exhaustion, cancel,
    or error). On a worker error the exception is re-raised in the consumer.

    ``worker_done`` (if supplied) is **set as the worker's final act**, after the
    generator has been closed (under the lock), the Metal lock has been released
    and EOF enqueued. It lets a caller wait for the
    drain to finish — and thus the model's lock to be free — even on the
    cancel path where the consumer stops reading early (the async generator is
    abandoned and its ``finally`` may not run until GC). ``worker_done`` set
    therefore guarantees the lock is released.
    """
    queue: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
    error_box: dict[str, BaseException] = {}

    def _put_blocking(item: object) -> bool:
        """Put ``item`` onto the async queue from the worker thread, applying
        backpressure. Returns False if cancelled while waiting (so the worker
        breaks out and releases the lock).

        Retries until the consumer drains a slot or ``cancel`` is set — the
        backpressure contract, used for both audio chunks and the terminal EOF.
        It re-polls ``cancel`` every ``_PUT_TIMEOUT_SECONDS``, so a parked
        producer is never pinned: the consumer's ``finally: cancel.set()``
        releases it on any teardown (break / exception / ``aclose`` / async-gen
        finalization).
        """
        while not cancel.is_set():
            fut = asyncio.run_coroutine_threadsafe(queue.put(item), loop)
            try:
                fut.result(timeout=_PUT_TIMEOUT_SECONDS)
                return True
            except TimeoutError:
                # Queue still full after the timeout. Try to cancel the pending
                # put before re-checking the cancel flag. ``fut.cancel()``
                # returns True only if the put had NOT completed — then the item
                # was not enqueued and it is safe to loop and retry. If it
                # returns False the put has already completed (or is completing)
                # on the loop, so the item IS enqueued exactly once; blindly
                # retrying here would put a DUPLICATE chunk (audible glitch /
                # wrong duration accounting). In that case wait out the put and
                # report success instead of re-enqueueing.
                if fut.cancel():
                    continue
                try:
                    fut.result()
                    return True
                except (RuntimeError, asyncio.CancelledError):
                    return False
                except Exception:
                    # The put itself failed; surface via the worker's handler.
                    raise
            except RuntimeError:
                # Event loop is gone (consumer torn down). Stop the worker.
                return False
        return False

    def _notify_eof() -> None:
        try:
            loop.call_soon_threadsafe(_put_eof, queue)
        except RuntimeError:
            # The loop may already be closed.
            pass

    def _mark_done() -> None:
        if worker_done is not None:
            worker_done.set()

    def _worker() -> None:
        # Acquire the process-wide Metal lock for the WHOLE drain. Independent
        # workers must not race for the lock; the caller serializes admission.
        #
        # Acquisition is CANCELLATION-AWARE. A worker can be parked here for a
        # long time while a prior (possibly cancelled) synthesis still holds the
        # lock past the caller's bounded teardown wait. Block in bounded slices,
        # re-polling ``cancel`` between them, so a response cancelled WHILE
        # waiting for the lock never constructs or advances its generator. A
        # plain ``metal_lock.acquire()`` would hand the lock over after the prior
        # synthesis releases it and then drive at least one stale generation
        # segment before the in-loop cancel check — defeating cancellation,
        # synthesizing dead text, and re-pinning the GPU lock under barge-in.
        acquired = False
        while not cancel.is_set():
            if metal_lock.acquire(timeout=_PUT_TIMEOUT_SECONDS):
                acquired = True
                break
        gen: Iterator[Any] | None = None
        try:
            # Re-check AFTER acquiring: ``cancel`` may have fired in the window
            # between the final poll and the lock being handed over. Skip
            # generation entirely — never call ``gen_factory()`` or advance the
            # iterator once cancelled.
            if acquired and not cancel.is_set():
                gen = gen_factory()
                for result in gen:
                    if cancel.is_set():
                        break
                    pcm = _audio_to_pcm(result)
                    if not pcm:
                        continue
                    if not _put_blocking(pcm):
                        break
        except BaseException as exc:
            error_box["error"] = exc
            logger.exception("tts_server: synthesis worker failed")
        finally:
            # Close the generator while the lock is STILL held, so its cleanup
            # (``finally`` restoring shared model state) finishes before the
            # next commit can acquire the lock. Only if it was created.
            if gen is not None:
                _close_generator(gen)
            # GPU/Metal work is finished once the generator is drained or broke
            # out; release the lock BEFORE the EOF enqueue so a slow consumer
            # cannot extend the lock hold and stall other connections' synthesis.
            # Guarded by ``acquired``: a worker cancelled before it ever took the
            # lock must not release a lock it does not hold.
            if acquired:
                metal_lock.release()
            # EOF is ALWAYS enqueued (exhaustion/error/cancel) — never keyed off
            # ``.is_final_chunk``. The PATH matters:
            #  - NORMAL exhaustion / worker error: the consumer is STILL draining,
            #    so EOF goes in WITH backpressure (unbounded ``_put_blocking``). A
            #    full queue must WAIT for a slot — dropping a buffered chunk here
            #    would silently truncate the tail of the audio, however SLOW the
            #    consumer is. The put is not pinned: ``_put_blocking`` re-polls
            #    ``cancel`` every ``_PUT_TIMEOUT_SECONDS`` and the consumer's
            #    ``finally: cancel.set()`` releases it on any teardown.
            #  - CANCEL (consumer has stopped reading), or cancel set WHILE the
            #    EOF put is parked: fall back to the non-blocking ``_put_eof``,
            #    which drops one now-dead buffered item if the queue is full so
            #    teardown can never block on a queue that nobody is draining.
            try:
                if cancel.is_set() or not _put_blocking(_EOF):
                    _notify_eof()
            except Exception:
                logger.exception("tts_server: EOF enqueue failed during worker teardown")
            finally:
                # The drain's last act, after releasing the lock.
                _mark_done()

    def _submitted_done(future: Future[None]) -> None:
        if not future.cancelled():
            error = future.exception()
            if error is None:
                return  # The drain already sent EOF and signalled completion.
            error_box["error"] = error
        _notify_eof()
        _mark_done()

    submission = None
    try:
        try:
            if submit is None:
                thread = threading.Thread(target=_worker, name="tts-synth", daemon=True)
                thread.start()
            else:
                submission = submit(_worker)
                submission.add_done_callback(_submitted_done)
        except BaseException:
            _mark_done()
            raise
        while True:
            item = await queue.get()
            if item is _EOF:
                break
            yield item
    finally:
        # Ensure the worker can break out and release the lock if the consumer
        # stops early (cancel / exception upstream).
        cancel.set()
        if submission is not None:
            submission.cancel()
    if "error" in error_box:
        raise error_box["error"]
