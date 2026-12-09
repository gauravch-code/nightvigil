"""Best-effort removal of secrets from text that is shown to a model or stored in an incident."""
from __future__ import annotations

import re

_SECRET = re.compile(r"(?i)(password|passwd|secret|token|api[-_]?key|authorization)([\"']?\s*[=:]?\s*)"
                     r"((?:bearer|basic)\s+)?[\"']?[^\s\"',}]+")
_URL_PW = re.compile(r"(://[^:/\s]+:)[^@\s]+@")


def redact(text: str) -> str:
    return _URL_PW.sub(lambda m: m[1] + "[redacted]@", _SECRET.sub(lambda m: m[1] + m[2] + "[redacted]", text))
