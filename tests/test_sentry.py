"""Pruebas de la integración con Sentry (se omiten si no está instalado)."""

from __future__ import annotations

import logging

import pytest

sentry_sdk = pytest.importorskip("sentry_sdk")


def test_sentry_init_options(telemetry, core):
    telemetry.init_telemetry(
        "Sentry App",
        "2.0.0",
        dsn="https://public@127.0.0.1:9/1",
        environment="testing",
        user_id="user-123",
        log_level=logging.INFO,
    )

    assert core._sentry_enabled is True

    client = sentry_sdk.get_client()
    assert client.is_active()
    assert client.options.get("release") == "Sentry App@2.0.0"
    assert client.options.get("environment") == "testing"
    assert client.options.get("attach_stacktrace") is True

    data_collection = client.options.get("data_collection") or {}
    assert data_collection.get("stack_frame_variables") is True

    user = getattr(sentry_sdk.get_isolation_scope(), "_user", None) or {}
    assert user.get("id") == "user-123"

    from sentry_sdk.integrations.logging import (
        _IGNORED_LOGGERS_EVENTS,
        _IGNORED_LOGGERS_SENTRY_LOGS,
    )

    assert "leotelemetry" in _IGNORED_LOGGERS_EVENTS
    assert "leotelemetry" in _IGNORED_LOGGERS_SENTRY_LOGS


def test_sentry_before_send_sanitizes_everything():
    from leotelemetry._core import _before_breadcrumb, _before_send

    event = {
        "tags": {"authorization": "Bearer abc"},
        "extra": {"response": {"headers": {"Set-Cookie": "sid=1"}, "ok": 1}},
        "contexts": {"custom": {"access_token": "tok"}},
        "request": {
            "url": "https://api.test/x?token=abc123",
            "headers": {"Authorization": "Bearer xyz", "Accept": "application/json"},
            "cookies": "sid=1",
            "data": '{"password": "hunter2"}',
        },
        "breadcrumbs": {
            "values": [{"message": "token=abc123", "data": {"api_key": "k"}}]
        },
        "exception": {
            "values": [
                {
                    "value": "fallo con token=abc123",
                    "stacktrace": {
                        "frames": [
                            {
                                "vars": {
                                    "password": "p",
                                    "safe": 1,
                                    "authorization": "Bearer z",
                                }
                            }
                        ]
                    },
                }
            ]
        },
        "message": "password=hunter2",
    }

    clean = _before_send(event, {})

    assert clean["tags"]["authorization"] == "***REDACTED***"
    assert clean["extra"]["response"]["headers"]["Set-Cookie"] == "***REDACTED***"
    assert clean["extra"]["response"]["ok"] == 1
    assert clean["contexts"]["custom"]["access_token"] == "***REDACTED***"
    assert "abc123" not in clean["request"]["url"]
    assert clean["request"]["cookies"] == "***REDACTED***"
    assert "hunter2" not in str(clean["request"]["data"])
    assert "abc123" not in clean["breadcrumbs"]["values"][0]["message"]
    frame_vars = clean["exception"]["values"][0]["stacktrace"]["frames"][0]["vars"]
    assert frame_vars["password"] == "***REDACTED***"
    assert frame_vars["safe"] == 1
    assert "hunter2" not in clean["message"]

    crumb = _before_breadcrumb(
        {"message": "token=abc", "data": {"secret": "x"}}, {}
    )
    assert crumb["data"]["secret"] == "***REDACTED***"
    assert "abc" not in crumb["message"]


def test_local_log_does_not_leak_secrets(telemetry, tmp_path):
    from conftest import app_dir

    telemetry.init_telemetry(
        "Sentry Leak App",
        "1.0",
        dsn="https://public@127.0.0.1:9/1",
        environment="testing",
    )

    telemetry.report_bug("bug con secreto", {"token": "abc", "valor": 2}, level="error")
    telemetry.shutdown_telemetry()

    text = (app_dir(tmp_path, "Sentry Leak App") / "app.log").read_text(
        encoding="utf-8"
    )
    assert "bug con secreto" in text
    assert "'token': 'abc'" not in text
