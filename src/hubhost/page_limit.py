"""The length every vault page must fit: one read through the reader tool."""

from __future__ import annotations

# The runtime caps the JSON payload, including escaping, at 50,000 characters.
READ_LIMIT_CHARS = 40_000
# One copy of escaped text leaves room for headers, footers and the JSON envelope.
READ_LIMIT_ESCAPED_CHARS = 42_000
