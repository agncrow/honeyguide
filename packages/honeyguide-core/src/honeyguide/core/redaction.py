"""Redaction: keep secrets out of traces.

A :class:`Redactor` masks values under sensitive keys and values that look like
credentials. The runtime applies it to call inputs at the moment they are written to the
journal, and to everything when a trace is exported.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

__all__ = ["DEFAULT_SENSITIVE_KEYS", "PII_PATTERNS", "SECRET_PATTERNS", "Redactor"]

DEFAULT_SENSITIVE_KEYS = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "client_secret",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "api_key",
        "apikey",
        "authorization",
        "private_key",
        "ssn",
        "credit_card",
        "card_number",
        "cvv",
    }
)

SECRET_PATTERNS: dict[str, str] = {
    "bearer": r"Bearer\s+[A-Za-z0-9._~+/\-]{16,}=*",
    "api_key": r"\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{20,}\b",
    "aws_access_key": r"\bAKIA[0-9A-Z]{16}\b",
    "jwt": r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\b",
}

PII_PATTERNS: dict[str, str] = {
    # The first part keeps a match from starting inside a run of address characters. Without
    # it the search of a long run with no "@" takes time that grows with its length squared.
    "email": r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b",
    "us_ssn": r"\b\d{3}-\d{2}-\d{4}\b",
    "phone": r"(?<!\d)(?:\+?\d{1,3}[\s.\-]?)?(?:\(\d{3}\)|\d{3})[\s.\-]\d{3}[\s.\-]\d{4}(?!\d)",
}


class Redactor:
    """Masks sensitive values in JSON-like data.

    ``keys`` are matched case-insensitively against dictionary keys; the whole value under
    a matching key is replaced. ``patterns`` are regular expressions applied to every
    string; each match is replaced by ``[REDACTED:<name>]``.
    """

    def __init__(
        self,
        *,
        keys: Iterable[str] = DEFAULT_SENSITIVE_KEYS,
        patterns: Mapping[str, str] | None = None,
        replacement: str = "[REDACTED]",
    ) -> None:
        self._keys = frozenset(k.lower() for k in keys)
        source = SECRET_PATTERNS if patterns is None else patterns
        self._patterns = [(name, re.compile(pattern)) for name, pattern in source.items()]
        self._replacement = replacement

    @classmethod
    def with_pii(cls, *, keys: Iterable[str] = DEFAULT_SENSITIVE_KEYS) -> Redactor:
        """A redactor that also masks e-mail addresses, phone numbers and US social security numbers."""
        return cls(keys=keys, patterns={**SECRET_PATTERNS, **PII_PATTERNS})

    @classmethod
    def disabled(cls) -> Redactor:
        return cls(keys=(), patterns={})

    def redact(self, value: Any) -> Any:
        """Return a copy of ``value`` with sensitive data masked. The input is not modified."""
        if isinstance(value, Mapping):
            result: dict[str, Any] = {}
            for key, item in value.items():
                if isinstance(key, str) and key.lower() in self._keys and item not in (None, ""):
                    result[key] = self._replacement
                else:
                    result[key] = self.redact(item)
            return result
        if isinstance(value, list | tuple):
            return [self.redact(item) for item in value]
        if isinstance(value, str):
            return self.redact_text(value)
        return value

    def redact_text(self, text: str) -> str:
        for name, pattern in self._patterns:
            text = pattern.sub(f"[REDACTED:{name}]", text)
        return text
