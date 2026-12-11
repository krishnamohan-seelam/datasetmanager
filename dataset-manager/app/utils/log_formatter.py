"""
JSON log formatting with secret redaction.

Importing this module changes nothing; the application entry point calls
`configure_logging()` once.
"""

import json
import logging
import re

REDACTED = "[REDACTED]"

_SENSITIVE_KEYS = (
    "password",
    "password_hash",
    "hashed_password",
    "authorization",
    "token",
    "access_token",
)
_KEY_PATTERN = "|".join(sorted(_SENSITIVE_KEYS, key=len, reverse=True))

# `key=value`, `key: value`, `'key': 'value'` and `"key": "value"` in free text
_KEY_VALUE = re.compile(
    rf"""(?P<key>(?<![A-Za-z0-9])(?:{_KEY_PATTERN}))
         (?P<sep>["']?\s*[:=]\s*)
         (?P<value>
             "(?:\\.|[^"\\])*"
           | '(?:\\.|[^'\\])*'
           | (?:bearer|basic)\s+[^\s,;'"}}\])]+
           | [^\s,;&'"}}\])]+
         )""",
    re.IGNORECASE | re.VERBOSE,
)
# A JWT quoted without any key name in front of it
_BEARER_JWT = re.compile(r"\b(Bearer\s+)[\w-]+\.[\w-]+\.[\w-]+", re.IGNORECASE)

# Attributes every LogRecord has; anything else was passed through `extra=`
_STANDARD_ATTRS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime"}


def redact_text(text: str) -> str:
    """Mask the values of sensitive keys found in a string"""

    def mask(match: re.Match) -> str:
        value = match["value"]
        quote = value[0] if value[0] in "\"'" else ""
        return f"{match['key']}{match['sep']}{quote}{REDACTED}{quote}"

    return _BEARER_JWT.sub(rf"\1{REDACTED}", _KEY_VALUE.sub(mask, text))


def redact(value, key: str = ""):
    """Mask a structured log field, descending into dicts and lists"""
    if key.lower() in _SENSITIVE_KEYS:
        return REDACTED
    if isinstance(value, dict):
        return {str(k): redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_text(str(value))


class JsonFormatter(logging.Formatter):
    def format(self, record):
        log_record = {
            "level": record.levelname,
            "time": self.formatTime(record, self.datefmt),
            "message": redact_text(record.getMessage()),
            "name": record.name,
            "pathname": record.pathname,
            "lineno": record.lineno,
        }
        for key, value in vars(record).items():
            if key not in _STANDARD_ATTRS and key not in log_record:
                log_record[key] = redact(value, key)
        if record.exc_info:
            log_record["exception"] = redact_text(
                self.formatException(record.exc_info)
            )
        return json.dumps(log_record)


def configure_logging(level: int = logging.INFO) -> None:
    """Send root logger output to stderr as JSON. Safe to call more than once.

    Uvicorn's own loggers have their own handlers and are left as they are.
    """
    root = logging.getLogger()
    root.setLevel(level)
    if any(isinstance(h.formatter, JsonFormatter) for h in root.handlers):
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)


app_logger = logging.getLogger("datasetmanager")
