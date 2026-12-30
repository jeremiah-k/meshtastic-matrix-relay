"""Typed response evidence helpers for Matrix SDK responses.

The Matrix SDK reports the Matrix errcode (an ``M_*`` string) in
``status_code`` and the HTTP status separately, as the integer ``http_status``
or as ``transport_response.status`` when the response was parsed from a
transport reply. Diagnostics that read ``status_code`` as an HTTP status — or
classify the error body by substring — can report a hostile response such as
a 503 carrying ``M_FORBIDDEN`` as bad credentials. These helpers keep the two
kinds of evidence apart for every diagnostic consumer.
"""

from __future__ import annotations

import math
import re

_ERRCODE_ATTRIBUTES = ("status_code", "errcode")

# The homeserver controls the errcode field, so only a well-formed ``M_*``
# label is evidence: anything else (embedded newlines, spaces, lowercase)
# is malformed and treated like an absent errcode.
_ERRCODE_SHAPE = re.compile(r"M_[A-Z0-9_]+")


def _integer_evidence(value: object) -> int | None:
    """Return ``value`` only when it is a plain integer; bools are rejected."""
    if type(value) is int:
        return value
    return None


def _transport_status(response: object) -> int | None:
    """Return the integer ``status`` of the response's transport reply, if any."""
    transport = getattr(response, "transport_response", None)
    return _integer_evidence(getattr(transport, "status", None))


def http_status_conflict(response: object) -> bool:
    """Return True when explicit and transport hard statuses both exist and differ."""
    explicit = _integer_evidence(getattr(response, "http_status", None))
    transport_status = _transport_status(response)
    return (
        explicit is not None
        and transport_status is not None
        and explicit != transport_status
    )


def http_status(response: object) -> int | None:
    """Return the hard HTTP status carried by a Matrix response, or ``None``.

    Reads ordered, type-safe integer evidence from ``http_status`` and then
    ``transport_response.status``. Differing explicit and transport statuses
    are conflicting evidence and yield ``None``; booleans and malformed
    values are never accepted as a status.
    """
    if http_status_conflict(response):
        return None
    explicit = _integer_evidence(getattr(response, "http_status", None))
    if explicit is not None:
        return explicit
    return _transport_status(response)


def matrix_errcode(response: object) -> str | None:
    """Return the Matrix ``M_*`` errcode carried by a response, or ``None``.

    Reads ``status_code`` and then ``errcode``; the SDK reports the errcode
    as a string, so numeric legacy values are not returned here. A value
    must full-match ``M_`` followed by uppercase letters, digits, and
    underscores; malformed or hostile values return ``None`` like absent
    ones, so no consumer can log a forged errcode line. Errcode evidence
    is advisory for diagnostics and never proves success or authorizes
    credential removal on its own.
    """
    for attribute in _ERRCODE_ATTRIBUTES:
        value = getattr(response, attribute, None)
        if isinstance(value, str) and _ERRCODE_SHAPE.fullmatch(value):
            return value
    return None


def retry_after_seconds(response: object) -> float | None:
    """Return the server-requested retry cooldown in seconds, or ``None``.

    Usable evidence is a plain ``int`` or ``float`` ``retry_after_ms`` that
    is non-negative, not a bool, and has a finite float representation; the
    returned float may exceed a caller's retry cap, in which case the caller
    must stop rather than shorten the server cooldown. A non-negative
    integer without a float representation — the error schema types the
    field as an unbounded integer and ``ErrorResponse.from_dict`` passes it
    through unvalidated — is reported as ``math.inf`` so an over-cap
    comparison stops. Anything else (absent, bool, negative, or a non-finite
    float) is no usable cooldown: the result is ``None``, and this function
    never raises.
    """
    value = getattr(response, "retry_after_ms", None)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0:
        return None
    try:
        seconds = value / 1000.0
    except OverflowError:
        return math.inf
    if not math.isfinite(seconds):
        return None
    return seconds
