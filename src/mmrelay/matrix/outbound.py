"""Confirmed room-encryption proof and send acceptance for outbound traffic.

Ordinary ``m.room.message`` sends must not trust a local snapshot of a
room's encryption state: an event that arrived after the relay's last
sync, or an encrypted room with a broken Olm machine, would otherwise
receive plaintext. This module holds the single policy the media path
already applies (active client, boolean cached state, a typed
``404 + M_NOT_FOUND`` state read before trusting plaintext, and working
E2EE plus ``olm`` for encrypted rooms) so text senders can fail closed
the same way. Callers raise nothing themselves: the helper refuses by
raising :class:`OutboundPolicyError`, whose ``reason`` is a stable,
content-free class safe for diagnostics.

The module also holds the single acceptance predicates for outbound
responses: :func:`accepted_event_id` returns the event id only when a
typed response proves the homeserver accepted the send, and
:func:`accepted_upload_uri` returns the MXC URI only when a typed upload
response proves the homeserver stored the media, so callers can
distinguish a delivered message from a merely attempted one and a
stored upload from a merely attempted one.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
from typing import Any

from aiohttp import ClientError
from nio import (
    AsyncClient,
    RoomGetStateEventError,
    RoomSendResponse,
    UploadResponse,
)

from mmrelay.constants.network import MATRIX_ROOM_SEND_TIMEOUT
from mmrelay.matrix.response import http_status, retry_after_seconds

__all__ = [
    "OutboundPolicyError",
    "accepted_event_id",
    "accepted_upload_uri",
    "confirmed_room_encryption",
]

_EVENT_ID_MIN_LENGTH = 2
_EVENT_ID_MAX_LENGTH = 255

# Explicit MXC locator grammar (fullmatch on both ends): ``mxc://`` plus a
# bracketed IPv6 host (payload validated with ``ipaddress.IPv6Address``
# below) or DNS/IPv4 server-name labels like the adapter's strict locator,
# an optional 1-5 digit port bounded to 1..65535 in code, and exactly one
# opaque media-id segment of ``[A-Za-z0-9_-]``. The character classes leave
# no room for userinfo, query, fragment, percent escapes, backslashes,
# control characters, whitespace, or extra path segments.
_MXC_URI_PATTERN = re.compile(
    r"mxc://"
    r"(?:\[(?P<ipv6>[0-9A-Fa-f:.]+)\]|(?P<server_name>[A-Za-z0-9.\-]+))"
    r"(?::(?P<port>[0-9]{1,5}))?"
    r"/(?P<media_id>[A-Za-z0-9_\-]+)"
)
_MXC_SERVER_LABEL_PATTERN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?")


def _outbound_comm_exceptions() -> tuple[type[BaseException], ...]:
    """Communication failures that leave the room's encryption state unconfirmable.

    The facade import is deferred so this leaf module stays importable
    first: ``mmrelay.matrix_utils`` imports the relay and media modules,
    which import this one at their own module level.
    """
    import mmrelay.matrix_utils as facade

    return (*facade.NIO_COMM_EXCEPTIONS, ClientError)


class OutboundPolicyError(RuntimeError):
    """Raised when an outbound send cannot prove the room's encryption state.

    Attributes:
        reason: Stable, content-free refusal class (for example
            ``"unknown_state"``). Diagnostics may log it together with the
            room id; never log message content, keys or session ids.
        retry_after: The server's cooldown in seconds when the state read
            carried ``retry_after_ms`` evidence, else ``None``. Only
            ``"unconfirmable_state"`` refusals from a transient 429/5xx
            state read carry it; the send loop may honor it within its
            retry cap or stop when it exceeds the cap.
    """

    def __init__(
        self, reason: str, detail: str, *, retry_after: float | None = None
    ) -> None:
        super().__init__(detail)
        self.reason = reason
        self.retry_after = retry_after


def _is_active_client(client: AsyncClient) -> bool:
    """Return whether the client is the one recorded as active by connect_matrix."""
    import mmrelay.matrix_utils as facade

    return client is facade.matrix_client


def _cached_encrypted(client: AsyncClient, room_id: str) -> bool | None:
    """Return the room's cached encryption flag only when it is a boolean."""
    rooms = getattr(client, "rooms", None)
    room = rooms.get(room_id) if isinstance(rooms, dict) else None
    encrypted = getattr(room, "encrypted", None)
    if isinstance(encrypted, bool):
        return encrypted
    return None


async def confirmed_room_encryption(client: AsyncClient, room_id: str) -> bool:
    """Prove the room's encryption state before an ordinary text send.

    Requires the active Matrix client recorded by connect_matrix (a room
    object held by any other client instance may be a snapshot from a
    superseded connection), a boolean cached ``room.encrypted`` flag, and —
    before trusting plaintext — a typed ``RoomGetStateEventError`` for the
    same room with ``status_code == "M_NOT_FOUND"`` and a consistent
    ``404`` HTTP status. A typed, same-room state-read error whose hard
    HTTP status is 429 or 5xx is a transient server failure rather than
    proof about the room: it refuses with ``unconfirmable_state`` (carrying
    ``retry_after`` when the reply has ``retry_after_ms`` evidence) so the
    send loop can retry the proof, and never authorizes plaintext. An
    encrypted room additionally requires working
    E2EE and an Olm machine; a cached ``encrypted=True`` is never
    downgraded. A room missing from ``client.rooms`` fails closed,
    including right after a join: the SDK's join does not populate
    ``rooms`` before a sync.

    The state read is bounded by ``MATRIX_ROOM_SEND_TIMEOUT`` and the
    helper never calls ``sync()``. A plaintext check costs one state read
    per send attempt and gives no atomic guarantee across the read and the
    subsequent send.

    Returns:
        ``True`` when the room is known encrypted, ``False`` when
        plaintext was proven on the server.

    Raises:
        OutboundPolicyError: When the active-client rule, the boolean
            state rule, the typed plaintext proof, or the encrypted-room
            crypto requirement cannot be satisfied.
    """
    if not _is_active_client(client):
        raise OutboundPolicyError(
            "inactive_client", "Client is not the active Matrix client"
        )
    encrypted = _cached_encrypted(client, room_id)
    if encrypted is None:
        raise OutboundPolicyError("unknown_state", "Room encryption state unavailable")
    if not encrypted:
        try:
            state: Any = await asyncio.wait_for(
                client.room_get_state_event(room_id, "m.room.encryption"),
                timeout=MATRIX_ROOM_SEND_TIMEOUT,
            )
        except asyncio.TimeoutError:
            raise OutboundPolicyError(
                "unconfirmable_state", "Cannot confirm room encryption state"
            ) from None
        except _outbound_comm_exceptions() as exc:
            raise OutboundPolicyError(
                "unconfirmable_state", "Cannot confirm room encryption state"
            ) from exc
        if not _is_active_client(client):
            raise OutboundPolicyError(
                "inactive_client", "Client is not the active Matrix client"
            )
        encrypted = _cached_encrypted(client, room_id)
        if encrypted is None:
            raise OutboundPolicyError(
                "unknown_state", "Room encryption state unavailable"
            )
        if not encrypted and not (
            isinstance(state, RoomGetStateEventError)
            and getattr(state, "room_id", None) == room_id
            and getattr(state, "status_code", None) == "M_NOT_FOUND"
            and http_status(state) == 404
        ):
            status = http_status(state)
            if (
                isinstance(state, RoomGetStateEventError)
                and getattr(state, "room_id", None) == room_id
                and status is not None
                and (status == 429 or 500 <= status < 600)
            ):
                # A typed, same-room 429/5xx is a transient server failure on
                # the state read itself, not proof about the room: report it
                # as unconfirmable so the send loop retries the proof within
                # its bounded budget (honoring retry_after_ms when present).
                raise OutboundPolicyError(
                    "unconfirmable_state",
                    "Cannot confirm room encryption state",
                    retry_after=retry_after_seconds(state),
                )
            raise OutboundPolicyError(
                "plaintext_unproven", "Cannot confirm plaintext room state"
            )
    if encrypted and (
        getattr(client, "e2ee_enabled", False) is not True
        or getattr(client, "olm", None) is None
    ):
        raise OutboundPolicyError(
            "e2ee_unavailable", "Encrypted room requires working Matrix E2EE"
        )
    return encrypted


def accepted_event_id(response: object, room_id: str) -> str | None:
    """Return the event id a room-send response proves accepted, or ``None``.

    Acceptance requires a typed ``RoomSendResponse`` for the exact room whose
    ``event_id`` is a printable-ASCII ``$``-prefixed string of 2..255
    characters without spaces, and whose hard HTTP status — read through
    :func:`mmrelay.matrix.response.http_status`, so an explicit
    ``http_status`` contradicting the transport status is conflicting
    evidence — is a plain integer in 2xx. A ``RoomSendError``, a bare
    object, a foreign room, a malformed or absent id, or a success-shaped
    non-2xx body returns ``None``: the send is unconfirmed, and callers must
    not log success, store mappings, prune, or replay it.
    """
    if not isinstance(response, RoomSendResponse):
        return None
    if getattr(response, "room_id", None) != room_id:
        return None
    event_id = getattr(response, "event_id", None)
    if (
        not isinstance(event_id, str)
        or not event_id.startswith("$")
        or not _EVENT_ID_MIN_LENGTH <= len(event_id) <= _EVENT_ID_MAX_LENGTH
        or not event_id.isascii()
        or not event_id.isprintable()
        or " " in event_id
    ):
        return None
    status = http_status(response)
    if type(status) is not int or not 200 <= status <= 299:
        return None
    return event_id


def _valid_mxc_uri(uri: object) -> str | None:
    """Return ``uri`` only when it is a canonical ``mxc://`` locator.

    Full-matches the explicit grammar: a bracketed IPv6 host validated
    with :class:`ipaddress.IPv6Address`, or DNS/IPv4 server-name labels
    (nonempty, each starting and ending with an alphanumeric, hyphens
    allowed inside), an optional 1..5 digit port bounded to 1..65535, and
    exactly one opaque media-id segment. Userinfo, query, fragment,
    ``..`` traversal, ambiguous or extra path segments, percent escapes,
    backslashes, control characters, and surrounding or embedded
    whitespace cannot full-match the pattern, so they are rejected.
    """
    if not isinstance(uri, str):
        return None
    match = _MXC_URI_PATTERN.fullmatch(uri)
    if match is None:
        return None
    ipv6 = match.group("ipv6")
    if ipv6 is not None:
        try:
            ipaddress.IPv6Address(ipv6)
        except ValueError:
            return None
    else:
        server_name = match.group("server_name")
        if not all(
            _MXC_SERVER_LABEL_PATTERN.fullmatch(label)
            for label in server_name.split(".")
        ):
            return None
    port = match.group("port")
    if port is not None and not 1 <= int(port) <= 65535:
        return None
    return uri


def accepted_upload_uri(response: object) -> str | None:
    """Return the MXC URI an upload response proves was stored, or ``None``.

    Acceptance requires a typed ``UploadResponse`` whose hard HTTP status —
    read through :func:`mmrelay.matrix.response.http_status`, so an explicit
    ``http_status`` contradicting the transport status is conflicting
    evidence — is a plain integer in 2xx, and whose ``content_uri``
    full-matches the explicit MXC grammar. The SDK's parsed success
    response carries its status only on ``transport_response``; the parser
    returns an ``UploadResponse`` for any schema-valid body regardless of
    the transport status, so a success-shaped body over a non-2xx reply is
    refused here by that status check. An ``UploadError``, a bare stand-in,
    a missing transport status, or a malformed or empty ``content_uri``
    returns ``None``: the upload is unconfirmed, and callers must not
    attach metadata to it or forward the image.
    """
    if not isinstance(response, UploadResponse):
        return None
    status = http_status(response)
    if type(status) is not int or not 200 <= status <= 299:
        return None
    return _valid_mxc_uri(getattr(response, "content_uri", None))
