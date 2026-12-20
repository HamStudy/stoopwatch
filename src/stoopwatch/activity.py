"""Small structured STDOUT events and explicitly sanitized error reporting."""

import contextlib
import json
import sys
import traceback
from datetime import UTC, datetime
from typing import Any

from .domain import Job, StoopwatchError

FIELDS = frozenset({"organization_id", "project_id", "group_id", "run_id", "command_id", "capability", "stage",
    "duration_ms", "model_calls", "tool_calls", "input_tokens", "output_tokens", "total_tokens",
    "error_kind", "reason", "http_status", "finish_reason", "repository_id", "url", "profile",
    "count", "worker", "exception_type", "context_window", "output_limit", "max_output_tokens",
    "actor_user_id", "settings_revision", "provider"})


def scope_fields(job: Job) -> dict[str, Any]:
    return {**job.scope.model_dump(), "run_id": job.run_id, "command_id": str(job.command_id), "capability": job.capability, "stage": job.stage}


def sanitized_event(event, _hint):
    return {key: event[key] for key in ("event_id", "timestamp", "platform", "level", "logger",
        "release", "environment", "exception", "fingerprint", "tags") if key in event}


def configured_activity(settings, secret_base=None):
    from .config import resolve_secret

    return Activity(dsn=resolve_secret(settings.error_dsn, secret_base).get_secret_value() if settings.error_dsn else None,
                    environment=settings.environment, release=settings.release)


class Activity:
    def __init__(self, *, stream=None, dsn: str | None = None, environment="production", release=None):
        self.stream = stream or sys.stdout
        self.reporter = None
        if dsn:
            import sentry_sdk
            sentry_sdk.init(dsn=dsn, environment=environment, release=release,
                default_integrations=False, auto_enabling_integrations=False,
                send_default_pii=False, include_local_variables=False, include_source_context=False,
                max_breadcrumbs=0, attach_stacktrace=False, traces_sample_rate=0,
                auto_session_tracking=False, enable_logs=False, before_send=sanitized_event)
            self.reporter = sentry_sdk

    def emit(self, event: str, level: str = "info", **fields: Any):
        safe = {key: value for key, value in fields.items() if key in FIELDS and
                (value is None or isinstance(value, (str, int, float, bool)))}
        with contextlib.suppress(OSError, ValueError):
            print(json.dumps({"timestamp": datetime.now(UTC).isoformat(), "level": level,
                              "event": event, **safe}, separators=(",", ":")), file=self.stream, flush=True)

    def failure(self, event: str, error: Exception, **fields: Any):
        failure = error if isinstance(error, StoopwatchError) else StoopwatchError("internal_error", "Unexpected service error")
        safe = {**fields, "error_kind": failure.kind, "reason": failure.safe_message,
                "exception_type": type(error).__name__}
        safe.update({key: value for key, value in getattr(error, "details", {}).items()
                     if key in {"http_status", "finish_reason", "exception_type"}})
        level = "warn" if failure.kind in {"forbidden", "conflict", "cancelled"} else "error"
        self.emit(event, level, **safe)
        if self.reporter and level == "error":
            frames = [{"filename": frame.filename.rsplit("/", 1)[-1], "function": frame.name,
                       "lineno": frame.lineno, "in_app": True}
                      for frame in traceback.extract_tb(error.__traceback__) if "/stoopwatch/" in frame.filename]
            try:
                self.reporter.capture_event({"level": "error", "logger": "stoopwatch",
                    "fingerprint": [event, failure.kind], "tags": {key: str(value) for key, value in safe.items()
                        if key in FIELDS and key not in {"url", "reason"} and value is not None},
                    "exception": {"values": [{"type": type(error).__name__, "value": f"{event}: {failure.kind}",
                        "stacktrace": {"frames": frames}}]}})
            except Exception:
                self.emit("error_reporting_failed", "warn", reason="Error reporting transport failed")

    def close(self):
        if self.reporter:
            with contextlib.suppress(Exception):
                self.reporter.flush()
