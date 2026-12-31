"""Sentence-level streaming TTS chunker and epoch-guarded playback queue."""

from __future__ import annotations

import logging
import queue
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from aura.voice.sanitizer import clean_text_for_tts

logger = logging.getLogger("aura.voice.streaming_tts")

_ABBREVIATIONS: frozenset[str] = frozenset(
    {
        "mr",
        "mrs",
        "ms",
        "dr",
        "prof",
        "sr",
        "jr",
        "vs",
        "etc",
        "eg",
        "ie",
        "e.g",
        "i.e",
        "st",
        "no",
        "fig",
        "approx",
        "inc",
        "ltd",
    }
)

_SENTENCE_BOUNDARY_RE = re.compile(r"([.!?।]+|\n+)")
_INITIALISM_RE = re.compile(r"^(?:[a-z]\.){1,}[a-z]$")
_OPEN_THINK_RE = re.compile(r"<think>", re.IGNORECASE)
_CLOSE_THINK_RE = re.compile(r"</think>", re.IGNORECASE)


def _strip_hidden_and_code_blocks(
    text: str,
    *,
    in_think: bool,
    in_code: bool,
) -> tuple[str, bool, bool]:
    """Strip <think>...</think> and fenced ```code``` spans across streaming deltas."""
    out: list[str] = []
    idx = 0
    length = len(text)

    while idx < length:
        if in_think:
            close_m = _CLOSE_THINK_RE.search(text, idx)
            if close_m is None:
                return "".join(out), True, in_code
            idx = close_m.end()
            in_think = False
            continue

        if in_code:
            end_fence = text.find("```", idx)
            if end_fence == -1:
                return "".join(out), in_think, True
            out.append(" Code snippet omitted. ")
            idx = end_fence + 3
            in_code = False
            continue

        open_think = _OPEN_THINK_RE.search(text, idx)
        fence_pos = text.find("```", idx)
        next_think = open_think.start() if open_think is not None else -1

        if next_think != -1 and (fence_pos == -1 or next_think < fence_pos):
            out.append(text[idx:next_think])
            idx = open_think.end()  # type: ignore[union-attr]
            in_think = True
        elif fence_pos != -1:
            out.append(text[idx:fence_pos])
            idx = fence_pos + 3
            in_code = True
        else:
            out.append(text[idx:])
            break

    return "".join(out), in_think, in_code


def _is_real_sentence_end(prefix: str, punct: str) -> bool:
    """Reject decimals, version numbers, and common abbreviations as sentence endings."""
    if "\n" in punct or "।" in punct or "!" in punct or "?" in punct:
        return True
    stripped = prefix.rstrip()
    if not stripped:
        return False
    token_match = re.search(r"([A-Za-z0-9._-]+)$", stripped)
    if token_match is None:
        return True
    token = token_match.group(1).lower().strip(".")
    if token in _ABBREVIATIONS or _INITIALISM_RE.fullmatch(token):
        return False
    if len(token) == 1 and token.isalpha():
        return False
    if token.isdigit() and len(stripped) <= 3:
        return False
    return True


class SentenceStreamChunker:
    """Incrementally splits streaming LLM deltas into natural spoken sentences."""

    def __init__(
        self,
        *,
        min_sentence_chars: int = 18,
        first_sentence_min_chars: int = 10,
        max_buffer_chars: int = 220,
    ) -> None:
        self._min_sentence_chars = max(4, min_sentence_chars)
        self._first_sentence_min_chars = max(4, first_sentence_min_chars)
        self._max_buffer_chars = max(80, max_buffer_chars)
        self._buffer = ""
        self._in_think = False
        self._in_code = False
        self._emitted_count = 0

    def reset(self) -> None:
        """Clear partial buffer and block-tracking state for a new response turn."""
        self._buffer = ""
        self._in_think = False
        self._in_code = False
        self._emitted_count = 0

    def push(self, delta: str) -> list[str]:
        """Consume a streaming text delta and return any complete speakable sentences."""
        if not delta:
            return []
        visible, self._in_think, self._in_code = _strip_hidden_and_code_blocks(
            delta,
            in_think=self._in_think,
            in_code=self._in_code,
        )
        if not visible:
            return []
        self._buffer += visible
        return self._drain_ready(force=False)

    def flush(self) -> list[str]:
        """Emit any trailing buffered text at end-of-stream."""
        emitted = self._drain_ready(force=True)
        self.reset()
        return emitted

    def _drain_ready(self, *, force: bool) -> list[str]:
        results: list[str] = []
        min_len = (
            self._first_sentence_min_chars if self._emitted_count == 0 else self._min_sentence_chars
        )

        search_from = 0
        while True:
            match = _SENTENCE_BOUNDARY_RE.search(self._buffer, search_from)
            if match is None:
                break
            punct = match.group(1)
            end_pos = match.end()
            if not force and end_pos == len(self._buffer) and punct == ".":
                break
            if punct == "." and end_pos < len(self._buffer) and self._buffer[end_pos].isalnum():
                search_from = end_pos
                continue
            prefix = self._buffer[: match.start()]
            if not _is_real_sentence_end(prefix, punct):
                search_from = end_pos
                continue
            candidate_raw = self._buffer[:end_pos].strip()
            candidate = clean_text_for_tts(candidate_raw)
            if not force and len(candidate) < min_len:
                search_from = end_pos
                continue
            self._buffer = self._buffer[end_pos:].lstrip()
            search_from = 0
            if candidate:
                results.append(candidate)
                self._emitted_count += 1
                min_len = self._min_sentence_chars

        if not force and len(self._buffer) >= self._max_buffer_chars:
            split_at = self._buffer.rfind(" ", 0, self._max_buffer_chars)
            if split_at <= 0:
                split_at = self._buffer.rfind(",", 0, self._max_buffer_chars)
            if split_at > 0:
                chunk_raw = self._buffer[:split_at].strip()
                self._buffer = self._buffer[split_at:].lstrip()
                cleaned = clean_text_for_tts(chunk_raw)
                if cleaned:
                    results.append(cleaned)
                    self._emitted_count += 1

        if force and self._buffer.strip():
            if not self._in_think and not self._in_code:
                tail = clean_text_for_tts(self._buffer)
                if tail:
                    results.append(tail)
                    self._emitted_count += 1
            self._buffer = ""

        return results


@dataclass(frozen=True, slots=True)
class _SpeechJob:
    epoch: int
    text: str
    voice: str
    is_private: bool


class QueuedTtsStreamer:
    """FIFO background speech queue with epoch-guarded instant barge-in cancellation."""

    def __init__(
        self,
        speak_fn: Callable[[str, str, bool], None],
        stop_fn: Callable[[], None],
        *,
        on_state_change: Callable[[str], None] | None = None,
    ) -> None:
        self._speak_fn = speak_fn
        self._stop_fn = stop_fn
        self._on_state_change = on_state_change
        self._lock = threading.Lock()
        self._queue: queue.Queue[_SpeechJob | None] = queue.Queue()
        self._epoch = 0
        self._speaking = False
        self._pending = 0
        self._closed = False
        self._worker: threading.Thread | None = None
        self._on_cadence_pulse: Callable[[float], None] | None = None

    @property
    def is_speaking(self) -> bool:
        """Return whether a queued sentence is actively synthesizing or playing."""
        with self._lock:
            return self._speaking or self._pending > 0

    @property
    def pending_count(self) -> int:
        """Return number of queued utterances not yet finished."""
        with self._lock:
            return self._pending

    @property
    def epoch(self) -> int:
        """Return the current cancellation epoch counter."""
        with self._lock:
            return self._epoch

    def set_state_callback(self, callback: Callable[[str], None] | None) -> None:
        """Attach or replace an activity state listener ('speaking', 'idle', 'interrupted')."""
        with self._lock:
            self._on_state_change = callback

    def _emit_state(self, state: str) -> None:
        with self._lock:
            cb = self._on_state_change
        if cb is not None:
            try:
                cb(state)
            except Exception as exc:
                logger.debug("TTS state callback skipped: %s", exc)

    def set_cadence_callback(self, callback: Callable[[float], None] | None) -> None:
        """Attach or replace a speaking-cadence pulse listener (0.0-1.0)."""
        with self._lock:
            self._on_cadence_pulse = callback

    def _emit_cadence(self, level: float) -> None:
        with self._lock:
            cb = self._on_cadence_pulse
        if cb is not None:
            try:
                cb(max(0.0, min(1.0, float(level))))
            except Exception as exc:
                logger.debug("TTS cadence callback skipped: %s", exc)

    def _ensure_worker_locked(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._closed = False
        self._worker = threading.Thread(
            target=self._run_loop,
            name="aura-tts-stream-worker",
            daemon=True,
        )
        self._worker.start()

    def enqueue(self, text: str, *, voice: str, is_private: bool = False) -> int:
        """Append one sanitized utterance to the FIFO queue and return its epoch."""
        cleaned = text.strip()
        if not cleaned:
            return self.epoch
        with self._lock:
            epoch = self._epoch
            self._pending += 1
            self._ensure_worker_locked()
            self._queue.put(
                _SpeechJob(epoch=epoch, text=cleaned, voice=voice, is_private=is_private)
            )
        return epoch

    def replace(self, text: str, *, voice: str, is_private: bool = False) -> int:
        """Interrupt active playback, discard queued jobs, and play text immediately."""
        self.interrupt(notify=False)
        return self.enqueue(text, voice=voice, is_private=is_private)

    def interrupt(self, *, notify: bool = True) -> None:
        """Invalidate all pending utterances and stop active speech immediately."""
        with self._lock:
            self._epoch += 1
            drained = 0
            saw_sentinel = False
            while True:
                try:
                    item = self._queue.get_nowait()
                    if item is None:
                        saw_sentinel = True
                    else:
                        drained += 1
                except queue.Empty:
                    break
            if saw_sentinel and self._closed:
                self._queue.put(None)
            self._pending = max(0, self._pending - drained)
            was_active = self._speaking or drained > 0
            self._speaking = False
        try:
            self._stop_fn()
        except Exception as exc:
            logger.debug("TTS stop_fn skipped during interrupt: %s", exc)
        if was_active:
            self._emit_cadence(0.0)
        if notify and was_active:
            self._emit_state("interrupted")

    def shutdown(self) -> None:
        """Stop playback and terminate the background worker thread cleanly."""
        self.interrupt(notify=False)
        with self._lock:
            self._closed = True
            self._queue.put(None)
            worker = self._worker
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=1.0)

    def wait_idle(self, timeout_s: float = 2.0) -> bool:
        """Block until the speech queue finishes draining (useful for deterministic tests)."""
        deadline = time.monotonic() + max(0.05, timeout_s)
        while time.monotonic() < deadline:
            if not self.is_speaking:
                return True
            time.sleep(0.01)
        return not self.is_speaking

    def _run_loop(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                return
            with self._lock:
                is_stale = job.epoch != self._epoch or self._closed
                if is_stale:
                    self._pending = max(0, self._pending - 1)
                    continue
                self._speaking = True
            self._emit_state("speaking")
            cadence_level = (
                0.0 if job.is_private else min(1.0, 0.35 + (min(len(job.text), 120) / 185.0))
            )
            self._emit_cadence(cadence_level)
            try:
                self._speak_fn(job.text, job.voice, job.is_private)
            except Exception as exc:
                with self._lock:
                    stale_now = job.epoch != self._epoch
                if not stale_now:
                    logger.warning("Queued TTS utterance failed: %s", exc)
            finally:
                became_idle = False
                with self._lock:
                    self._pending = max(0, self._pending - 1)
                    if self._queue.empty() and self._pending == 0:
                        self._speaking = False
                        became_idle = True
                    elif job.epoch != self._epoch:
                        self._speaking = False
                if became_idle:
                    self._emit_cadence(0.0)
                    self._emit_state("idle")
