"""
Unit tests for JSON logging setup and secret redaction.
"""

import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest

from app.utils.log_formatter import JsonFormatter, configure_logging, redact_text

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def emit(message, *args, **kwargs):
    """Format one log call the way the app would and parse the JSON"""
    record = logging.getLogger("test").makeRecord(
        "test", logging.INFO, __file__, 1, message, args,
        kwargs.get("exc_info"), extra=kwargs.get("extra"),
    )
    return json.loads(JsonFormatter().format(record))


def test_importing_does_not_configure_the_root_logger():
    # A fresh interpreter, since pytest installs its own root handlers
    code = (
        "import logging, app.utils.log_formatter; "
        "root = logging.getLogger(); "
        "print(len(root.handlers), root.level)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=PROJECT_ROOT, capture_output=True, text=True, check=True,
    )
    assert result.stdout.split() == ["0", str(logging.WARNING)]


def test_configure_logging_adds_one_json_handler_however_often_called():
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    try:
        root.handlers = []
        configure_logging()
        configure_logging()

        assert len(root.handlers) == 1
        assert isinstance(root.handlers[0].formatter, JsonFormatter)
        assert root.level == logging.INFO
    finally:
        root.handlers, root.level = handlers, level


def test_password_hash_passed_as_a_field_is_redacted():
    line = emit("user loaded", extra={"password_hash": "s3cret", "email": "a@b.com"})

    assert line["password_hash"] == "[REDACTED]"
    assert line["email"] == "a@b.com"


def test_nested_sensitive_fields_are_redacted():
    line = emit(
        "request",
        extra={"payload": {"headers": [{"Authorization": "Bearer s3cret"}], "page": 2}},
    )

    assert line["payload"] == {"headers": [{"Authorization": "[REDACTED]"}], "page": 2}


@pytest.mark.parametrize(
    "text",
    [
        "password=s3cret",
        "password_hash=$pbkdf2-sha256$29000$s3cret/abc.def",
        "{'password_hash': 's3cret', 'role': 'viewer'}",
        '{"password": "s3cret with spaces"}',
        "Row(email='a@b.com', hashed_password='s3cret')",
        "Authorization: Bearer s3cret",
        "GET /x?token=s3cret&page=2",
        "access_token: s3cret",
        "sent Bearer aaa.s3cret.ccc to server",
    ],
)
def test_secrets_in_message_text_are_redacted(text):
    result = redact_text(text)

    assert "s3cret" not in result
    assert "[REDACTED]" in result


@pytest.mark.parametrize(
    "text",
    [
        "Password changed for a@b.com",
        "Invalid or expired token",
        "GET /api/v1/datasets?page=2",
    ],
)
def test_ordinary_messages_are_unchanged(text):
    assert redact_text(text) == text


def test_message_arguments_are_redacted():
    line = emit("login payload: %s", {"email": "a@b.com", "password": "s3cret"})

    assert "s3cret" not in line["message"]
    assert "a@b.com" in line["message"]


def test_traceback_is_included_and_redacted():
    try:
        raise ValueError("bad row password_hash=s3cret")
    except ValueError:
        line = emit("failed", exc_info=sys.exc_info())

    assert "ValueError" in line["exception"]
    assert "s3cret" not in line["exception"]
