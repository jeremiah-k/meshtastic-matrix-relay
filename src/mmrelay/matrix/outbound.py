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

The module also holds the single acceptance predicate for room-send
responses: :func:`accepted_event_id` returns the event id only when a
typed response proves the homeserver accepted the send, so callers can
distinguish a delivered message from a merely attempted one.
"""

from __future__ import annotations

import asyncio
from typing import Any

from aiohttp import ClientError
from nio import AsyncClient, RoomGetStateEventError, RoomSendResponse

import mmrelay.matrix_utils as facade
from mmrelay.constants.network import MATRIX_ROOM_SEND_TIMEOUT
from mmrelay.matrix.response import http_status

__all__ = [
    "OutboundPolicyError",
    "accepted_event_id",
    "confirmed_room_encryption",
]

_EVENT_ID_MIN_LENGTH = 2
_EVENT_ID_MAX_LENGTH = 255

_OUTBOUND_COMM_EXCEPTIONS: tuple[type[BaseException], ...] = (
    *facade.NIO_COMM_EXCEPTIONS,
    ClientError,
)


class OutboundPolicyError(RuntimeError):
    """Raised when an outbound send cannot prove the room's encryption state.

    Attributes:
        reason: Stable, content-free refusal class (for example
            ``"unknown_state"``). Diagnostics may log it together with the
            room id; never log message content, keys or session ids.
    """

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


def _is_active_client(client: AsyncClient) -> bool:
    """Return whether the client is the one recorded as active by connect_matrix."""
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
    ``404`` HTTP status. An encrypted room additionally requires working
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
        except _OUTBOUND_COMM_EXCEPTIONS as exc:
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
