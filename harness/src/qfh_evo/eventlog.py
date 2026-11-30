"""Redacted, validated one-line JSON events for the Stage A harness.

Uses the shared line contract and redaction rules (qfr_core LogLine, Redactor and
configs/logging.yaml). Lines go to stderr, because several harness commands print a JSON
result on stdout that callers parse. An optional file sink appends the same lines.
"""

from __future__ import annotations

import os
import sys
import threading
import traceback
from collections.abc import Iterable
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, TextIO, get_args
from uuid import uuid4

import yaml
from qfr_core.config import LoggingConfig, canonical_json
from qfr_core.contracts import LogLine, Outcome
from qfr_core.logging import Redactor

from qfh_evo.datasets import REPO_ROOT

Zone = Literal["control", "research", "registry", "eval"]

_LINE_FIELDS = frozenset(LogLine.model_fields) - {"ts", "level", "service", "zone", "event"}
_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_OUTCOMES = frozenset(get_args(Outcome))


@lru_cache(maxsize=1)
def _logging_config() -> LoggingConfig:
    raw = yaml.safe_load((REPO_ROOT / "configs/logging.yaml").read_text(encoding="utf-8"))
    return LoggingConfig.model_validate(raw)


class EventLog:
    """One service's structured event writer. Emitting never raises into the caller."""

    def __init__(
        self,
        service: str,
        zone: Zone,
        *,
        path: Path | None = None,
        stream: TextIO | None = None,
        secrets: Iterable[str] = (),
    ) -> None:
        self.service = service
        self.zone = zone
        self.path = path
        self._stream = stream
        self._secrets = [s for s in secrets if s]
        self._lock = threading.Lock()
        self._redactor: Redactor | None = None

    def add_secret(self, value: str | None) -> None:
        """Register a value that must never appear in any line (for example a credential)."""
        if value:
            with self._lock:
                self._secrets.append(value)
                self._redactor = None

    def _scrub(self, line: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._redactor is None:
                self._redactor = Redactor(_logging_config(), list(self._secrets))
            redactor = self._redactor
        return dict(redactor.scrub(line))

    def emit(self, level: str, event: str, **fields: Any) -> dict[str, Any] | None:
        try:
            line: dict[str, Any] = {
                "ts": datetime.now(UTC).isoformat(timespec="microseconds"),
                "level": level.upper() if level.upper() in _LEVELS else "INFO",
                "service": self.service,
                "zone": self.zone,
                "event": event,
            }
            payload: dict[str, Any] = dict(fields.pop("payload", None) or {})
            if fields.pop("exc_info", False):
                fields.setdefault("stack", traceback.format_exc())
                active = sys.exception()
                if active is not None:
                    fields.setdefault("error_type", type(active).__name__)
            outcome = fields.get("outcome")
            if outcome is not None and outcome not in _OUTCOMES:
                # Keep the line valid: an outcome outside the shared enum goes to the payload.
                payload["outcome_detail"] = str(fields.pop("outcome"))
            for key, value in fields.items():
                if value is None:
                    continue
                if key in _LINE_FIELDS:
                    keep_type = key in ("duration_ms", "payload")
                    line[key] = value if keep_type else str(value)
                else:
                    payload[key] = value
            line.setdefault("request_id", str(uuid4()))
            if payload:
                line["payload"] = payload
            validated = LogLine.model_validate(self._scrub(line))
            text = canonical_json(validated.model_dump(mode="json", exclude_none=True))
            stream = self._stream if self._stream is not None else sys.stderr
            with self._lock:
                stream.write(text + "\n")
                stream.flush()
                if self.path is not None:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640)
                    try:
                        os.write(fd, (text + "\n").encode("utf-8"))
                    finally:
                        os.close(fd)
            return validated.model_dump(mode="json", exclude_none=True)
        except Exception:
            # A logging defect must not change spend accounting or research state.
            try:
                sys.stderr.write(f'{{"event":"event_log_failed","source_event":"{event}"}}\n')
            except Exception:
                return None
            return None

    def info(self, event: str, **fields: Any) -> dict[str, Any] | None:
        return self.emit("INFO", event, **fields)

    def warning(self, event: str, **fields: Any) -> dict[str, Any] | None:
        return self.emit("WARNING", event, **fields)

    def error(self, event: str, **fields: Any) -> dict[str, Any] | None:
        return self.emit("ERROR", event, **fields)


_REGISTRY: dict[tuple[str, str], EventLog] = {}
_REGISTRY_LOCK = threading.Lock()


def get_event_log(service: str, zone: Zone) -> EventLog:
    """Process-wide event writer for one service name."""
    with _REGISTRY_LOCK:
        key = (service, zone)
        if key not in _REGISTRY:
            _REGISTRY[key] = EventLog(service, zone)
        return _REGISTRY[key]
