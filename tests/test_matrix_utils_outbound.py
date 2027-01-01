"""Direct tests for the shared outbound room-encryption proof."""

import asyncio
import subprocess  # nosec B404 - test helper runs a fixed interpreter argv
import sys
import textwrap
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientConnectionError
from nio import (
    RoomGetStateEventError,
    RoomGetStateEventResponse,
    RoomSendResponse,
    UploadResponse,
)

import mmrelay.matrix_utils
from mmrelay.matrix import outbound
from mmrelay.matrix.outbound import OutboundPolicyError, confirmed_room_encryption

pytestmark = pytest.mark.usefixtures("reset_matrix_utils_globals")

ROOM_ID = "!room:matrix.org"


def upload_with(content_uri, status):
    """Build an upload response carrying the SDK's transport-reply evidence."""
    response = UploadResponse(content_uri)
    response.transport_response = SimpleNamespace(status=status)
    return response


_WORKING_OLM = object()


def _active_client(encrypted=None, *, e2ee_enabled=True, olm=_WORKING_OLM):
    """Build a mock client registered as the active Matrix client."""
    client = MagicMock()
    if encrypted is None:
        client.rooms = {}
    else:
        client.rooms = {ROOM_ID: SimpleNamespace(encrypted=encrypted)}
    client.e2ee_enabled = e2ee_enabled
    client.olm = olm
    client.room_get_state_event = AsyncMock(return_value=None)
    mmrelay.matrix_utils.matrix_client = client
    return client


def _absent_encryption_event(room_id=ROOM_ID):
    """Build the room-specific typed 404 produced by the SDK for absent state."""
    response = RoomGetStateEventError.from_dict(
        {"errcode": "M_NOT_FOUND", "error": "Event not found"}, room_id
    )
    response.http_status = 404
    return response


def _present_encryption_event(room_id=ROOM_ID, status=200):
    """Build the typed 2xx state response proving an encryption event exists."""
    response = RoomGetStateEventResponse(
        {"algorithm": "m.megolm.v1.aes-sha2"},
        "m.room.encryption",
        "",
        room_id,
    )
    response.transport_response = SimpleNamespace(status=status)
    return response


async def test_accepts_cached_encrypted_room_without_state_query():
    """A boolean cached encrypted flag is never downgraded and skips the query."""
    client = _active_client(encrypted=True)

    result = await confirmed_room_encryption(client, ROOM_ID)

    assert result is True
    client.room_get_state_event.assert_not_awaited()


async def test_accepts_typed_404_plaintext_with_single_state_read():
    """A typed 404 for the same room proves plaintext with one state read."""
    client = _active_client(encrypted=False)
    client.room_get_state_event = AsyncMock(return_value=_absent_encryption_event())

    result = await confirmed_room_encryption(client, ROOM_ID)

    assert result is False
    client.room_get_state_event.assert_awaited_once_with(ROOM_ID, "m.room.encryption")


async def test_accepts_transport_only_404_evidence():
    """Transport-status 404 evidence is read through the shared status helper."""
    client = _active_client(encrypted=False)
    state = RoomGetStateEventError.from_dict(
        {"errcode": "M_NOT_FOUND", "error": "Event not found"}, ROOM_ID
    )
    state.transport_response = SimpleNamespace(status=404)
    client.room_get_state_event = AsyncMock(return_value=state)

    result = await confirmed_room_encryption(client, ROOM_ID)

    assert result is False


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_same_room_transient_state_error_is_retryable_unconfirmable(status):
    """A typed same-room 429/5xx state read reports unconfirmable_state, not proof.

    The response is server-side failure evidence about the read itself, so
    the refusal carries the retryable reason and the server's cooldown
    instead of the terminal plaintext_unproven, and never authorizes a send.
    """
    client = _active_client(encrypted=False)
    state = RoomGetStateEventError.from_dict(
        {"errcode": "M_UNKNOWN", "error": "busy", "retry_after_ms": 2500}, ROOM_ID
    )
    state.http_status = status
    state.transport_response = SimpleNamespace(status=status)
    state.retry_after_ms = 2500
    client.room_get_state_event = AsyncMock(return_value=state)

    with pytest.raises(OutboundPolicyError) as exc:
        await confirmed_room_encryption(client, ROOM_ID)

    assert exc.value.reason == "unconfirmable_state"
    assert exc.value.retry_after == 2.5


async def test_same_room_transient_state_error_without_cooldown_has_no_retry_after():
    """A 503 state read without retry_after_ms still retries on backoff."""
    client = _active_client(encrypted=False)
    state = RoomGetStateEventError.from_dict(
        {"errcode": "M_UNKNOWN", "error": "busy"}, ROOM_ID
    )
    state.http_status = 503
    client.room_get_state_event = AsyncMock(return_value=state)

    with pytest.raises(OutboundPolicyError) as exc:
        await confirmed_room_encryption(client, ROOM_ID)

    assert exc.value.reason == "unconfirmable_state"
    assert exc.value.retry_after is None


@pytest.mark.parametrize(
    "room_name, status",
    [("foreign_5xx", 503), ("same_room_403", 403), ("same_room_404_wrong_room", 404)],
)
async def test_non_retryable_state_errors_stay_terminal(room_name, status):
    """Foreign-room 5xx and non-429/5xx same-room errors remain terminal policy refusals."""
    client = _active_client(encrypted=False)
    other_room = "!other:matrix.org" if room_name != "same_room_403" else ROOM_ID
    state = RoomGetStateEventError.from_dict(
        {"errcode": "M_FORBIDDEN", "error": "no"}, other_room
    )
    state.http_status = status
    state.transport_response = SimpleNamespace(status=status)
    client.room_get_state_event = AsyncMock(return_value=state)

    with pytest.raises(OutboundPolicyError) as exc:
        await confirmed_room_encryption(client, ROOM_ID)

    assert exc.value.reason == "plaintext_unproven"


async def test_raises_for_encrypted_room_without_olm():
    """An encrypted room without an Olm machine refuses with e2ee_unavailable."""
    client = _active_client(encrypted=True, olm=None)

    with pytest.raises(OutboundPolicyError) as exc:
        await confirmed_room_encryption(client, ROOM_ID)

    assert exc.value.reason == "e2ee_unavailable"


async def test_raises_for_encrypted_room_without_e2ee():
    """An encrypted room with E2EE disabled refuses with e2ee_unavailable."""
    client = _active_client(encrypted=True, e2ee_enabled=False)

    with pytest.raises(OutboundPolicyError) as exc:
        await confirmed_room_encryption(client, ROOM_ID)

    assert exc.value.reason == "e2ee_unavailable"


async def test_raises_for_unknown_cached_state():
    """A non-boolean cached flag is unknown state and fails closed."""
    client = _active_client(encrypted="maybe")

    with pytest.raises(OutboundPolicyError) as exc:
        await confirmed_room_encryption(client, ROOM_ID)

    assert exc.value.reason == "unknown_state"


async def test_missing_room_is_proven_plaintext_by_typed_state_read():
    """A mapped room absent from client.rooms (for example right after a join) is proven by a typed 404."""
    client = _active_client()
    client.room_get_state_event = AsyncMock(return_value=_absent_encryption_event())

    result = await confirmed_room_encryption(client, ROOM_ID)

    assert result is False
    client.room_get_state_event.assert_awaited_once_with(ROOM_ID, "m.room.encryption")


async def test_missing_room_is_proven_encrypted_by_typed_state_response():
    """A typed 2xx encryption state response proves an uncached room encrypted."""
    client = _active_client()
    client.room_get_state_event = AsyncMock(return_value=_present_encryption_event())

    result = await confirmed_room_encryption(client, ROOM_ID)

    assert result is True


async def test_missing_room_encrypted_proof_requires_e2ee():
    """A proved-encrypted uncached room still requires working E2EE."""
    client = _active_client(olm=None)
    client.room_get_state_event = AsyncMock(return_value=_present_encryption_event())

    with pytest.raises(OutboundPolicyError) as exc:
        await confirmed_room_encryption(client, ROOM_ID)

    assert exc.value.reason == "e2ee_unavailable"


async def test_missing_room_refuses_unproven_state_answer():
    """An uncached room with no typed plaintext or encrypted proof fails closed."""
    client = _active_client()
    client.room_get_state_event = AsyncMock(return_value=None)

    with pytest.raises(OutboundPolicyError) as exc:
        await confirmed_room_encryption(client, ROOM_ID)

    assert exc.value.reason == "plaintext_unproven"


async def test_raises_when_client_is_not_active():
    """A superseded client cannot vouch for a room's encryption state."""
    client = _active_client(encrypted=False)
    client.room_get_state_event = AsyncMock(return_value=_absent_encryption_event())
    mmrelay.matrix_utils.matrix_client = MagicMock()

    with pytest.raises(OutboundPolicyError) as exc:
        await confirmed_room_encryption(client, ROOM_ID)

    assert exc.value.reason == "inactive_client"


async def test_raises_for_conflicting_explicit_and_transport_status():
    """Differing explicit and transport statuses reject the plaintext proof."""
    client = _active_client(encrypted=False)
    state = _absent_encryption_event()
    state.http_status = 500
    state.transport_response = SimpleNamespace(status=404)
    client.room_get_state_event = AsyncMock(return_value=state)

    with pytest.raises(OutboundPolicyError) as exc:
        await confirmed_room_encryption(client, ROOM_ID)

    assert exc.value.reason == "plaintext_unproven"


@pytest.mark.parametrize(
    "mutation",
    ["wrong_room", "wrong_errcode", "wrong_http_status", "not_an_error"],
)
async def test_rejects_state_answers_that_do_not_prove_plaintext(mutation):
    """Only the room's own typed 404 authorizes plaintext; anything else refuses."""
    client = _active_client(encrypted=False)
    state = _absent_encryption_event()
    if mutation == "wrong_room":
        state = _absent_encryption_event("!other:matrix.org")
    elif mutation == "wrong_errcode":
        state = RoomGetStateEventError.from_dict(
            {"errcode": "M_UNKNOWN", "error": "Event not found"}, ROOM_ID
        )
        state.http_status = 404
    elif mutation == "wrong_http_status":
        # A non-transient status cannot satisfy the 404 proof; a 429/5xx
        # state read is the separate retryable unconfirmable_state case.
        state.http_status = 403
    else:
        state = SimpleNamespace(content={"algorithm": "m.megolm.v1.aes-sha2"})
    client.room_get_state_event = AsyncMock(return_value=state)

    with pytest.raises(OutboundPolicyError) as exc:
        await confirmed_room_encryption(client, ROOM_ID)

    assert exc.value.reason == "plaintext_unproven"


async def test_wraps_transport_errors_during_state_read():
    """A transport failure during the state read fails closed."""
    client = _active_client(encrypted=False)
    client.room_get_state_event = AsyncMock(side_effect=ClientConnectionError("lost"))

    with pytest.raises(OutboundPolicyError) as exc:
        await confirmed_room_encryption(client, ROOM_ID)

    assert exc.value.reason == "unconfirmable_state"


async def test_bounds_the_state_read_with_the_send_timeout(monkeypatch):
    """The state read cannot outlive MATRIX_ROOM_SEND_TIMEOUT."""
    monkeypatch.setattr(outbound, "MATRIX_ROOM_SEND_TIMEOUT", 0.05)
    client = _active_client(encrypted=False)

    async def hang(*_args, **_kwargs):
        await asyncio.sleep(5)

    client.room_get_state_event = hang

    with pytest.raises(OutboundPolicyError) as exc:
        await confirmed_room_encryption(client, ROOM_ID)

    assert exc.value.reason == "unconfirmable_state"


async def test_recheck_after_query_rejects_replaced_client():
    """A client replaced while the state read was in flight cannot carry the decision."""
    client = _active_client(encrypted=False)

    async def replace_active(*_args, **_kwargs):
        mmrelay.matrix_utils.matrix_client = MagicMock()
        return _absent_encryption_event()

    client.room_get_state_event = replace_active

    with pytest.raises(OutboundPolicyError) as exc:
        await confirmed_room_encryption(client, ROOM_ID)

    assert exc.value.reason == "inactive_client"


async def test_flag_flip_to_encrypted_during_read_takes_encrypted_path():
    """A cached flag flipping to True during the read lands on the encrypted branch.

    The post-read re-read must observe the flip: the helper returns True for a
    now-encrypted room with working E2EE instead of trusting the typed 404 for
    the plaintext path.
    """
    client = _active_client(encrypted=False)

    async def flip_during_read(*_args, **_kwargs):
        client.rooms[ROOM_ID].encrypted = True
        return _absent_encryption_event()

    client.room_get_state_event = AsyncMock(side_effect=flip_during_read)

    result = await confirmed_room_encryption(client, ROOM_ID)

    assert result is True
    client.room_get_state_event.assert_awaited_once()


async def test_flag_flip_to_encrypted_during_read_requires_e2ee():
    """A mid-read flip to encrypted still demands working E2EE for the send."""
    client = _active_client(encrypted=False, olm=None)

    async def flip_during_read(*_args, **_kwargs):
        client.rooms[ROOM_ID].encrypted = True
        return _absent_encryption_event()

    client.room_get_state_event = AsyncMock(side_effect=flip_during_read)

    with pytest.raises(OutboundPolicyError) as exc:
        await confirmed_room_encryption(client, ROOM_ID)

    assert exc.value.reason == "e2ee_unavailable"


def with_status(response, status):
    """Attach a transport reply status like the SDK's parsed room-send answer."""
    response.transport_response = SimpleNamespace(status=status)
    return response


def test_accepted_event_id_rejects_bad_shapes():
    """Only a typed, confirmed send response proves an accepted event id.

    The helper import stays inside the test so this file remains collectible
    while the acceptance predicate does not exist yet.
    """
    from mmrelay.matrix.outbound import accepted_event_id

    assert accepted_event_id(RoomSendResponse("$ok", ROOM_ID), ROOM_ID) is None
    assert (
        accepted_event_id(with_status(RoomSendResponse("$ok", ROOM_ID), 503), ROOM_ID)
        is None
    )
    assert (
        accepted_event_id(with_status(RoomSendResponse("$ok", ROOM_ID), 200), ROOM_ID)
        == "$ok"
    )
    assert accepted_event_id(None, ROOM_ID) is None
    assert (
        accepted_event_id(
            SimpleNamespace(
                event_id="$ok",
                room_id=ROOM_ID,
                transport_response=SimpleNamespace(status=200),
            ),
            ROOM_ID,
        )
        is None
    )
    assert (
        accepted_event_id(
            with_status(RoomSendResponse("$ok", "!other:example.org"), 200), ROOM_ID
        )
        is None
    )
    for bad_id in ("", "$", "$bad id", "$bad\nid", "$é", 123, "$" + "x" * 255):
        assert (
            accepted_event_id(
                with_status(RoomSendResponse(bad_id, ROOM_ID), 200), ROOM_ID
            )
            is None
        )
    long_id = "$" + "x" * 254
    assert (
        accepted_event_id(with_status(RoomSendResponse(long_id, ROOM_ID), 200), ROOM_ID)
        == long_id
    )


def test_accepted_event_id_rejects_contradictory_status():
    """Explicit and transport statuses that disagree are conflicting evidence."""
    from mmrelay.matrix.outbound import accepted_event_id

    response = RoomSendResponse("$ok", ROOM_ID)
    response.http_status = 500
    response.transport_response = SimpleNamespace(status=200)
    assert accepted_event_id(response, ROOM_ID) is None

    flipped = RoomSendResponse("$ok", ROOM_ID)
    flipped.http_status = 200
    flipped.transport_response = SimpleNamespace(status=503)
    assert accepted_event_id(flipped, ROOM_ID) is None


def test_upload_requires_typed_2xx_and_valid_mxc():
    """Only a typed 2xx upload response with a well-formed MXC URI is proof.

    The helper import stays inside the test so this file remains collectible
    while the upload acceptance predicate does not exist yet.
    """
    from mmrelay.matrix.outbound import accepted_upload_uri

    assert accepted_upload_uri(upload_with("mxc://hs/media", 200)) == "mxc://hs/media"
    assert accepted_upload_uri(upload_with("mxc://hs/media", 299)) == "mxc://hs/media"
    assert accepted_upload_uri(upload_with("mxc://hs/media", 503)) is None
    assert accepted_upload_uri(upload_with("mxc://hs/media", 300)) is None
    # A bool transport status is not a hard HTTP status.
    assert accepted_upload_uri(upload_with("mxc://hs/media", True)) is None
    # A missing transport status is no status evidence at all.
    assert accepted_upload_uri(UploadResponse("mxc://hs/media")) is None
    # Differing explicit and transport statuses are conflicting evidence.
    conflicting = upload_with("mxc://hs/media", 200)
    conflicting.http_status = 500
    assert accepted_upload_uri(conflicting) is None
    # A bare stand-in is not an upload response.
    assert (
        accepted_upload_uri(
            SimpleNamespace(
                content_uri="mxc://hs/media",
                transport_response=SimpleNamespace(status=200),
            )
        )
        is None
    )
    # An empty or missing content URI proves nothing.
    assert accepted_upload_uri(upload_with("", 200)) is None


def test_mxc_uri_accepts_bracketed_ipv6_host():
    """A bracketed IPv6 host with or without a port is a valid MXC locator.

    The helper import stays inside the test so this file remains collectible
    while the upload acceptance predicate does not exist yet.
    """
    from mmrelay.matrix.outbound import accepted_upload_uri

    uri = "mxc://[2001:db8::1]:8448/AbC_123"
    assert accepted_upload_uri(upload_with(uri, 200)) == uri
    bare = "mxc://[2001:db8::1]/AbC_123"
    assert accepted_upload_uri(upload_with(bare, 200)) == bare
    full = "mxc://[2001:0db8:0000:0000:0000:0000:0000:0001]:8448/AbC_123"
    assert accepted_upload_uri(upload_with(full, 200)) == full


@pytest.mark.parametrize(
    "uri",
    [
        "mxc://user@hs/media",  # userinfo
        "mxc://user:pass@hs/media",  # userinfo with secret
        "mxc://hs/media?x=1",  # query
        "mxc://hs/media#frag",  # fragment
        "mxc://hs/../media",  # traversal
        "mxc://hs/a/b",  # extra path segment
        "mxc://hs/a..b",  # ambiguous media id
        "mxc://hs/med\x00ia",  # control character
        " mxc://hs/media",  # leading whitespace
        "mxc://hs/media ",  # trailing whitespace
        "mxc://hs/me dia",  # embedded whitespace
        "mxc://hs/media\n",  # trailing newline
        "mxc://hs:0/media",  # port zero
        "mxc://hs:65536/media",  # port above range
        "mxc://hs:port/media",  # non-numeric port
        "mxc://hs:123456/media",  # more than five digits
        "mxc://[999.1.1.1]/media",  # invalid bracketed host
        "mxc://[2001:db8::1:]/media",  # malformed IPv6 (trailing colon)
        "mxc://[fe80::1%25eth0]/media",  # IPv6 zone escape
        "mxc://hs/med%69a",  # percent escape
        "mxc://hs/med\\ia",  # backslash
        "mxc://a..b/media",  # empty DNS label
        "mxc://-hs/media",  # label starting with a hyphen
        "mxc://hs./media",  # trailing-dot label
        "mxc://hs/",  # empty media id
        "",  # empty URI
        "https://hs/media",  # wrong scheme
    ],
)
def test_upload_rejects_malformed_mxc_uris(uri):
    """The MXC grammar is fail-closed: only the canonical locator shape passes.

    The helper import stays inside the test so this file remains collectible
    while the upload acceptance predicate does not exist yet.
    """
    from mmrelay.matrix.outbound import accepted_upload_uri

    assert accepted_upload_uri(upload_with(uri, 200)) is None


def test_outbound_imports_first_in_a_fresh_interpreter():
    """A fresh interpreter can import ``mmrelay.matrix.outbound`` first.

    The facade import is deferred into the helpers that use it, so loading
    the leaf module must not initialize ``mmrelay.matrix_utils`` — that
    module imports relay and media, which import outbound at their own
    module level and would cycle.
    """
    script = textwrap.dedent("""
        import sys

        import mmrelay.matrix.outbound as outbound

        assert "mmrelay.matrix_utils" not in sys.modules
        assert issubclass(outbound.OutboundPolicyError, RuntimeError)
        assert callable(outbound.confirmed_room_encryption)
        assert callable(outbound.accepted_event_id)
        assert callable(outbound.accepted_upload_uri)
        """)
    result = subprocess.run(  # nosec B603
        [sys.executable, "-W", "error", "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
