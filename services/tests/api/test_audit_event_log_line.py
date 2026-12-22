"""The audit trail leaves the box as its own structured log line (#2833).

A row in `audit_logs` is readable only by whoever can read that database, and the
middleware wrote the row and emitted nothing -- so Alloy, Datadog, Fluent Bit and
Loki saw none of the audit trail, and there was no copy of it anywhere a log
shipper could reach. These pin the line, its two names, and the two properties
that make it worth having: it survives the database being unavailable, and it
cannot fail the request.
"""

import io
import json
import logging
import sys
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import structlog
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from terrapod.api.app import create_application

#: Audited, cheap, and reachable without authentication. The audit middleware
#: runs on the way back out whatever the handler answered, so what the route does
#: is immaterial -- it only has to be a path `should_audit` does not exclude
#: (/health, /ready, /metrics and the docs are).
AUDITED_PATH = "/api/v2/ping"


@pytest.fixture
def client():
    app = create_application()
    return TestClient(app, raise_server_exceptions=False)


def _session_factory(session: object | None = None):
    """Stand in for `get_db_session`, which raises when no app has started."""

    @asynccontextmanager
    async def _cm():  # type: ignore[no-untyped-def]
        yield MagicMock() if session is None else session

    return _cm


def _audit_events(logs: list[dict]) -> list[dict]:
    return [e for e in logs if e.get("event") == "audit_event"]


class TestTheAuditEventIsEmitted:
    def test_an_audited_request_emits_exactly_one_audit_event(self, client):
        with (
            patch("terrapod.api.app.get_db_session", _session_factory()),
            patch("terrapod.services.audit_service.log_audit_event", new=AsyncMock()),
            capture_logs() as logs,
        ):
            response = client.get(AUDITED_PATH)

        events = _audit_events(logs)
        assert len(events) == 1, logs
        assert response.status_code == 200

    def test_the_event_carries_the_fields_the_row_carries(self, client):
        """The point of the line: it has to answer the same questions the row
        does, or shipping it off the box buys an operator nothing."""
        with (
            patch("terrapod.api.app.get_db_session", _session_factory()),
            patch("terrapod.services.audit_service.log_audit_event", new=AsyncMock()),
            capture_logs() as logs,
        ):
            response = client.get(AUDITED_PATH)

        event = _audit_events(logs)[0]
        assert event["action"] == "GET"
        assert event["resource_type"] == "ping"
        assert event["resource_id"] == ""
        assert event["status_code"] == response.status_code
        assert event["request_id"] == response.headers["X-Request-ID"]
        assert event["actor_email"] == ""
        assert isinstance(event["duration_ms"], int)
        assert event["duration_ms"] >= 0
        # Stated rather than left to log_audit_event's defaults, so a reader of
        # the line knows which actor model produced it without inferring it.
        assert event["actor_type"] == "terrapod_user"
        assert event["origin"] == "api"

    def test_an_excluded_path_emits_nothing(self, client):
        """The pair for the above: the exclusions must still exclude, or the
        separate index fills with health checks and nobody reads it."""
        with capture_logs() as logs:
            client.get("/health")
        assert _audit_events(logs) == []

    def test_the_line_and_the_row_are_built_from_one_dict(self, client):
        """So the two copies cannot come to describe different things.

        Asserting field-by-field equality rather than a hand-kept list of names:
        a field added to the row and not to the line is the drift this exists to
        prevent, and a per-field list would be a second place to remember it.
        """
        written = AsyncMock()
        with (
            patch("terrapod.api.app.get_db_session", _session_factory()),
            patch("terrapod.services.audit_service.log_audit_event", new=written),
            capture_logs() as logs,
        ):
            client.get(AUDITED_PATH)

        row = written.await_args.kwargs
        line = {k: v for k, v in _audit_events(logs)[0].items() if k not in ("event", "log_level")}
        assert row == line


class TestTheEventSurvivesTheDatabase:
    """The independent copy matters most exactly when the row cannot be written,
    so the emit is placed before the database attempt and outside its handler."""

    def test_the_event_is_emitted_when_the_write_raises(self, client):
        def _boom():
            raise RuntimeError("database is unreachable")

        with (
            patch("terrapod.api.app.get_db_session", side_effect=_boom),
            capture_logs() as logs,
        ):
            response = client.get(AUDITED_PATH)

        assert len(_audit_events(logs)) == 1, logs
        assert response.status_code == 200

    def test_the_event_is_emitted_when_the_session_is_never_available(self, client):
        """Unpatched, and deliberately so: outside a running app `get_db_session`
        raises `Database not initialized`, which is the real shape of the failure
        -- the session is not obtainable at all, so an emit written inside the
        `async with` could never run. Nothing here is mocked into failing."""
        with capture_logs() as logs:
            response = client.get(AUDITED_PATH)

        assert len(_audit_events(logs)) == 1, logs
        assert response.status_code == 200


class TestABrokenLogPipelineCannotBreakTheRequest:
    def test_an_emit_failure_still_serves_the_response(self, client):
        broken = MagicMock()
        broken.info.side_effect = RuntimeError("log shipper is wedged")
        with (
            patch("terrapod.api.app.audit_logger", broken),
            patch("terrapod.api.app.get_db_session", _session_factory()),
            patch("terrapod.services.audit_service.log_audit_event", new=AsyncMock()),
        ):
            response = client.get(AUDITED_PATH)
        assert response.status_code == 200

    def test_an_emit_failure_does_not_skip_the_row(self, client):
        """The emit has its OWN handler for this reason. Sharing the database
        one would make a broken log pipeline silently stop the audit row too --
        one failure taking out both copies of the trail."""
        broken = MagicMock()
        broken.info.side_effect = RuntimeError("log shipper is wedged")
        written = AsyncMock()
        with (
            patch("terrapod.api.app.audit_logger", broken),
            patch("terrapod.api.app.get_db_session", _session_factory()),
            patch("terrapod.services.audit_service.log_audit_event", new=written),
        ):
            client.get(AUDITED_PATH)
        assert written.await_count == 1


class TestTheLineIsSeparableFromEverythingElse:
    """The reason both names are fixed: an operator routes the trail to its own
    index, with its own retention, by matching a FIELD -- never by
    pattern-matching the text of a message.

    `capture_logs` cannot prove this half. It replaces the processor chain, so
    `add_logger_name` never runs and the logger name is absent from the event
    dicts it captures (measured -- the audit line and an ordinary one are
    indistinguishable under it). So this drives the real logging configuration
    and reads the line that would actually be shipped, restoring the global
    structlog and stdlib state afterwards so no later test inherits it.
    """

    #: Every logger `configure_logging` reconfigures, so this test cannot leave a
    #: quieter logger behind for whatever xdist schedules after it on this worker.
    _TOUCHED = (
        "",
        "urllib3",
        "httpx",
        "asyncio",
        "botocore",
        "aiobotocore",
        "uvicorn",
        "uvicorn.access",
        "uvicorn.error",
    )

    def test_the_rendered_line_carries_both_names_as_fields(self, client):
        saved_config = structlog.get_config()
        saved_loggers = {
            name: (
                logging.getLogger(name).handlers[:],
                logging.getLogger(name).level,
                logging.getLogger(name).propagate,
            )
            for name in self._TOUCHED
        }
        buffer, real_stdout = io.StringIO(), sys.stdout
        # Redirected BEFORE configure_logging: it binds sys.stdout into the
        # handler it installs, so redirecting afterwards would capture nothing.
        sys.stdout = buffer
        try:
            from terrapod.logging_config import configure_logging

            configure_logging(json_logs=True, log_level="INFO")
            with (
                patch("terrapod.api.app.get_db_session", _session_factory()),
                patch("terrapod.services.audit_service.log_audit_event", new=AsyncMock()),
            ):
                client.get(AUDITED_PATH)
        finally:
            sys.stdout = real_stdout
            structlog.configure(**saved_config)
            for name, (handlers, level, propagate) in saved_loggers.items():
                lg = logging.getLogger(name)
                lg.handlers[:] = handlers
                lg.setLevel(level)
                lg.propagate = propagate

        lines = [
            json.loads(line)
            for line in buffer.getvalue().splitlines()
            if line.startswith("{") and '"audit_event"' in line
        ]
        assert len(lines) == 1, buffer.getvalue()
        assert lines[0]["event"] == "audit_event"
        assert lines[0]["logger"] == "terrapod.audit"
        # And the fields survive the real renderer, not just the test capture.
        assert lines[0]["action"] == "GET"
        assert lines[0]["resource_type"] == "ping"
