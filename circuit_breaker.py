from __future__ import annotations

import threading
import time
from dataclasses import dataclass


@dataclass
class CircuitBreakerSnapshot:
    state: str
    failure_count: int
    opened_until: float | None
    transitioned: bool = False


class CircuitBreaker:
    def __init__(self, *, failure_threshold: int = 3, recovery_timeout_seconds: int = 30) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.recovery_timeout_seconds = max(1, int(recovery_timeout_seconds))
        self._lock = threading.Lock()
        self._state = "closed"
        self._failure_count = 0
        self._opened_until: float | None = None

    def before_call(self) -> CircuitBreakerSnapshot:
        with self._lock:
            now = time.monotonic()
            if self._state == "open":
                if self._opened_until is not None and now >= self._opened_until:
                    self._state = "half_open"
                    return CircuitBreakerSnapshot(
                        state=self._state,
                        failure_count=self._failure_count,
                        opened_until=self._opened_until,
                        transitioned=True,
                    )
                return CircuitBreakerSnapshot(
                    state=self._state,
                    failure_count=self._failure_count,
                    opened_until=self._opened_until,
                )
            return CircuitBreakerSnapshot(
                state=self._state,
                failure_count=self._failure_count,
                opened_until=self._opened_until,
            )

    def record_success(self) -> CircuitBreakerSnapshot:
        with self._lock:
            transitioned = self._state != "closed" or self._failure_count != 0 or self._opened_until is not None
            self._state = "closed"
            self._failure_count = 0
            self._opened_until = None
            return CircuitBreakerSnapshot(
                state=self._state,
                failure_count=self._failure_count,
                opened_until=self._opened_until,
                transitioned=transitioned,
            )

    def record_failure(self) -> CircuitBreakerSnapshot:
        with self._lock:
            self._failure_count += 1
            transitioned = False
            if self._state == "half_open" or self._failure_count >= self.failure_threshold:
                self._state = "open"
                self._opened_until = time.monotonic() + self.recovery_timeout_seconds
                transitioned = True
            return CircuitBreakerSnapshot(
                state=self._state,
                failure_count=self._failure_count,
                opened_until=self._opened_until,
                transitioned=transitioned,
            )
