"""Reconnect supervisor with exponential backoff for long-lived channel adapters."""
from __future__ import annotations

import logging
import random
import threading
import time
from typing import Any, Callable

from freehand.assistant import providers as asst_providers

logger = logging.getLogger(__name__)


class ReconnectLoop:
    """Runs a blocking adapter loop in a daemon thread and reconnects with jittered exponential backoff."""

    def __init__(
        self,
        platform: str,
        worker: Callable[[threading.Event, Callable[[str], None]], None],
        *,
        base_delay_s: float = 1.0,
        max_delay_s: float = 60.0,
        healthy_reset_s: float = 30.0,
    ) -> None:
        self.platform = platform
        self._worker = worker
        self.base_delay_s = max(0.05, float(base_delay_s))
        self.max_delay_s = max(self.base_delay_s, float(max_delay_s))
        self.healthy_reset_s = max(1.0, float(healthy_reset_s))
        self.stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._state = "stopped"
        self._error: str | None = None
        self._started_at: float | None = None
        self._last_event_at: float | None = None
        self._reconnects = 0

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self.stop_event.clear()
            self._state = "starting"
            self._error = None
            self._started_at = time.time()
            self._thread = threading.Thread(target=self._run, name=f"freehand-gw-{self.platform}", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self.stop_event.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        with self._lock:
            self._state = "stopped"

    def set_state(self, state: str, error: str | None = None) -> None:
        with self._lock:
            self._state = state
            self._error = error

    def mark_event(self) -> None:
        with self._lock:
            self._last_event_at = time.time()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "platform": self.platform,
                "state": self._state,
                "error": self._error,
                "started_at": self._started_at,
                "last_event_at": self._last_event_at,
                "reconnects": self._reconnects,
            }

    def _run(self) -> None:
        delay = self.base_delay_s
        attempt = 0
        while not self.stop_event.is_set():
            attempt_start = time.monotonic()
            try:
                self.set_state("connecting")
                self._worker(self.stop_event, self.set_state)
                if self.stop_event.is_set():
                    break
                if time.monotonic() - attempt_start >= self.healthy_reset_s:
                    delay = self.base_delay_s
                self.set_state("reconnecting", "connection closed")
            except Exception as exc:  # noqa: BLE001
                if self.stop_event.is_set():
                    break
                if time.monotonic() - attempt_start >= self.healthy_reset_s:
                    delay = self.base_delay_s
                attempt += 1
                err_msg = asst_providers.redact_error_text(f"{type(exc).__name__}: {exc}")
                self.set_state("reconnecting", err_msg)
                logger.error(
                    "ERROR: %s adapter connection failed (attempt %d): %s",
                    self.platform,
                    attempt,
                    err_msg,
                )
            with self._lock:
                self._reconnects += 1
            jitter = random.uniform(0.8, 1.2)
            self.stop_event.wait(min(self.max_delay_s, delay * jitter))
            delay = min(self.max_delay_s, delay * 2.0)
        self.set_state("stopped")
