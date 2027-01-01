"""Real-provider contracts, isolated from the suite's global nio doubles."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess  # nosec B404 - test helper runs a fixed interpreter argv
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

# The ordinary nio store acquires its lifetime lease with an unconditional
# ``fcntl`` import, so every subprocess below that opens an encrypted store
# fails before its assertions on platforms without fcntl (Windows).
_HAS_FCNTL = importlib.util.find_spec("fcntl") is not None
_SKIP_WITHOUT_FCNTL = pytest.mark.skipif(
    not _HAS_FCNTL,
    reason="nio's ordinary-store lease requires fcntl; the leased store cannot open without it",
)


def run_sdk(source: str, path: Path, executable: str = sys.executable) -> str:
    result = subprocess.run(  # nosec B603
        [executable, "-W", "error", "-c", textwrap.dedent(source), str(path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_real_provider_capabilities_and_client_configuration(tmp_path: Path) -> None:
    run_sdk(
        """
        from importlib import metadata
        from mmrelay.matrix.compat import detect_matrix_capabilities
        from mmrelay.matrix.client_config import build_matrix_client_config

        capabilities = detect_matrix_capabilities()
        assert capabilities.provider_distribution == "mindroom-nio"
        assert capabilities.provider_version == metadata.version("mindroom-nio")
        assert capabilities.crypto_backend == "vodozemac"
        assert capabilities.encryption_available
        assert capabilities.supports_stop_sync_forever
        assert capabilities.supports_authenticated_media
        config = build_matrix_client_config(e2ee_enabled=True, max_limit_exceeded=0, max_timeouts=0)
        assert config.encryption_enabled
        assert config.store_sync_tokens
        assert config.max_timeouts == 0
        assert config.replace_rotated_device_keys
    """,
        tmp_path,
    )


def test_real_provider_sends_restored_session_and_plaintext_message(
    tmp_path: Path,
) -> None:
    run_sdk(
        """
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from nio import AsyncClient, MatrixRoom, RoomSendResponse, WhoamiResponse
        from mmrelay.matrix.client_config import build_matrix_client_config

        async def main():
            client = AsyncClient("https://matrix.example.com", config=build_matrix_client_config(e2ee_enabled=False))
            client.restore_login("@relay:example.com", "SDK-DEVICE", "test-sdk-access")
            responses = [
                {"user_id": client.user_id, "device_id": client.device_id, "is_guest": False},
                {"event_id": "$sdk-message"},
            ]
            async def request(*args, **kwargs):
                return SimpleNamespace(status=200, content_type="application/json", content_disposition=None, json=AsyncMock(return_value=responses.pop(0)))
            http = AsyncMock(side_effect=request)
            client.client_session = SimpleNamespace(request=http, close=AsyncMock(), closed=False)
            try:
                whoami = await client.whoami()
                assert isinstance(whoami, WhoamiResponse)
                assert whoami.device_id == "SDK-DEVICE"
                room_id = "!sdk:example.com"
                client.rooms[room_id] = MatrixRoom(room_id, client.user_id)
                sent = await client.room_send(room_id, "m.room.message", {"msgtype": "m.text", "body": "SDK contract"})
                assert isinstance(sent, RoomSendResponse)
                assert sent.event_id == "$sdk-message"
                assert http.await_count == 2
                for call in http.call_args_list:
                    assert call.kwargs["headers"]["Authorization"] == "Bearer test-sdk-access"
                    assert "access_token=" not in call.args[1]
            finally:
                await client.close()
        asyncio.run(main())
    """,
        tmp_path,
    )


def test_real_sdk_room_send_acceptance_requires_typed_2xx(tmp_path: Path) -> None:
    """The real parser turns a success-shaped 503 body into RoomSendResponse.

    ``AsyncClient.create_matrix_response`` leaves a parsed success response
    without an explicit ``http_status`` and keeps the transport reply, so a
    success-shaped body over 503 is a ``RoomSendResponse`` carrying a 503
    transport status. ``accepted_event_id`` must accept the parsed 200
    response and reject the 503 one — never fake-only parsing evidence.
    """
    run_sdk(
        """
        import asyncio
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from nio import AsyncClient, RoomSendResponse

        import mmrelay.matrix_utils  # facade must load before matrix.outbound
        from mmrelay.matrix.outbound import accepted_event_id

        async def main():
            client = AsyncClient("https://matrix.example.com")
            client.restore_login("@relay:example.com", "SDK-DEVICE", "test-sdk-access")
            room_id = "!sdk:example.com"
            evidence = {}
            try:
                for label, status, body in (
                    ("confirmed", 200, {"event_id": "$sdk-confirmed"}),
                    ("phantom", 503, {"event_id": "$sdk-phantom"}),
                ):
                    transport = SimpleNamespace(
                        status=status,
                        content_type="application/json",
                        content_disposition=None,
                        json=AsyncMock(return_value=dict(body)),
                    )
                    parsed = await client.create_matrix_response(
                        RoomSendResponse, transport, (room_id,)
                    )
                    evidence[label] = {
                        "type": type(parsed).__name__,
                        "event_id": parsed.event_id,
                        "explicit_http_status": getattr(parsed, "http_status", None),
                        "accepted": accepted_event_id(parsed, room_id),
                    }
            finally:
                await client.close()
            assert evidence["confirmed"]["type"] == "RoomSendResponse"
            assert evidence["confirmed"]["explicit_http_status"] is None
            assert evidence["confirmed"]["accepted"] == "$sdk-confirmed"
            assert evidence["phantom"]["type"] == "RoomSendResponse"
            assert evidence["phantom"]["accepted"] is None
            print(json.dumps(evidence))
        asyncio.run(main())
    """,
        tmp_path,
    )


def test_real_sdk_room_get_state_event_404_shape_matches_policy_contract(
    tmp_path: Path,
) -> None:
    """The SDK's parsed 404 for an absent m.room.encryption event carries every field the outbound proof requires.

    The outbound helper refuses plaintext unless the state read is a typed
    RoomGetStateEventError for the same room with status_code M_NOT_FOUND
    and a consistent 404 HTTP status. This pins that shape against the real
    SDK instead of the suite's doubles.
    """
    run_sdk(
        """
        import asyncio
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from nio import AsyncClient, RoomGetStateEventError

        from mmrelay.matrix.response import http_status

        async def main():
            client = AsyncClient("https://matrix.example.com")
            client.restore_login("@relay:example.com", "SDK-DEVICE", "test-sdk-access")
            responses = [
                SimpleNamespace(
                    status=404,
                    content_type="application/json",
                    content_disposition=None,
                    json=AsyncMock(return_value={"errcode": "M_NOT_FOUND", "error": "Event not found"}),
                ),
            ]

            async def request(*args, **kwargs):
                return responses.pop(0)

            client.client_session = SimpleNamespace(request=AsyncMock(side_effect=request), close=AsyncMock(), closed=False)
            try:
                room_id = "!sdk:example.com"
                state = await client.room_get_state_event(room_id, "m.room.encryption")
                assert isinstance(state, RoomGetStateEventError)
                assert state.room_id == room_id
                assert state.status_code == "M_NOT_FOUND"
                assert http_status(state) == 404
                print(json.dumps({
                    "type": type(state).__name__,
                    "room_id": state.room_id,
                    "status_code": state.status_code,
                    "http_status": http_status(state),
                }))
            finally:
                await client.close()
        asyncio.run(main())
    """,
        tmp_path,
    )


def test_real_provider_delivers_classic_sync_callbacks_in_order(tmp_path: Path) -> None:
    run_sdk(
        """
        import asyncio
        from nio import AsyncClient, RoomMessageText, SyncResponse
        from mmrelay.matrix.client_config import build_matrix_client_config

        async def main():
            client = AsyncClient("https://matrix.example.com", config=build_matrix_client_config(e2ee_enabled=False))
            client.restore_login("@relay:example.com", "SDK-DEVICE", "test-sdk-access")
            seen = []
            async def callback(room, event):
                await asyncio.sleep(0)
                seen.append((room.room_id, event.event_id, event.body))
            client.add_event_callback(callback, RoomMessageText)
            events = [
                {"type": "m.room.message", "event_id": "$sdk-1", "sender": "@peer:example.com", "origin_server_ts": 1, "content": {"msgtype": "m.text", "body": "one"}},
                {"type": "m.room.message", "event_id": "$sdk-2", "sender": "@peer:example.com", "origin_server_ts": 2, "content": {"msgtype": "m.text", "body": "two"}},
            ]
            response = SyncResponse.from_dict({"next_batch": "sdk-cursor", "rooms": {"join": {"!sdk:example.com": {"state": {"events": []}, "timeline": {"events": events, "limited": False, "prev_batch": "previous"}, "ephemeral": {"events": []}, "account_data": {"events": []}}}}})
            assert isinstance(response, SyncResponse)
            try:
                await client.receive_response(response)
                assert seen == [("!sdk:example.com", "$sdk-1", "one"), ("!sdk:example.com", "$sdk-2", "two")]
                assert client.next_batch == "sdk-cursor"
                await client.receive_response(response)
                assert len(seen) == 2
            finally:
                await client.close()
        asyncio.run(main())
    """,
        tmp_path,
    )


@_SKIP_WITHOUT_FCNTL
def test_real_sdk_sync_error_callback_raises_and_drains_children(
    tmp_path: Path,
) -> None:
    """A response callback that raises unwinds sync_forever with children drained.

    Against the real SDK: a 503 sync poll is delivered to the registered
    ``SyncError`` response callback as a returned error, MMRelay's
    ``on_sync_error`` raises ``SyncPollFailed`` carrying the sanitized HTTP
    status and errcode, ``sync_forever`` re-raises it, and a pending child
    task (a hanging to-device send) is cancelled before the exception
    leaves the coroutine.
    """
    run_sdk(
        """
        import asyncio
        import json
        import sys
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from nio import AsyncClient, SyncError

        from mmrelay.matrix.client_config import build_matrix_client_config
        from mmrelay.matrix.sync_failure import SyncPollFailed, on_sync_error

        ERROR_BODY_503 = {"errcode": "M_UNKNOWN", "error": "simulated homeserver failure"}
        SUCCESS_BODY = {
            "next_batch": "sdk-drain-cursor",
            "rooms": {"join": {}},
            "to_device": {"events": []},
        }

        class _DummyToDeviceMessage:
            type = "m.dummy"

            def as_dict(self):
                return {"content": {}}

        async def main():
            events = []
            sync_count = {"n": 0}

            async def request(*args, **kwargs):
                path = args[1]
                if "/sendToDevice" in path:
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        events.append("child-to-device-cancelled")
                        raise
                if "/sync" in path:
                    sync_count["n"] += 1
                    if sync_count["n"] > 1:
                        return SimpleNamespace(
                            status=503,
                            content_type="application/json",
                            content_disposition=None,
                            json=AsyncMock(return_value=dict(ERROR_BODY_503)),
                        )
                return SimpleNamespace(
                    status=200,
                    content_type="application/json",
                    content_disposition=None,
                    json=AsyncMock(return_value=dict(SUCCESS_BODY)),
                )

            client = AsyncClient(
                "https://matrix.example.com",
                store_path=str(sys.argv[1]),
                config=build_matrix_client_config(e2ee_enabled=True),
            )
            client.restore_login("@relay:example.com", "SDK-DEVICE", "test-sdk-access")
            client.client_session = SimpleNamespace(
                request=AsyncMock(side_effect=request), close=AsyncMock(), closed=False
            )
            assert client.olm is not None
            client.olm.outgoing_to_device_messages.append(_DummyToDeviceMessage())
            client.add_response_callback(on_sync_error, SyncError)

            exit_exception = None
            try:
                await asyncio.wait_for(client.sync_forever(timeout=30000), timeout=20)
                exit_exception = "sync_forever returned"
            except asyncio.TimeoutError:
                exit_exception = "sync_forever kept running"
            except SyncPollFailed as exc:
                exit_exception = {
                    "type": type(exc).__name__,
                    "status": exc.status,
                    "errcode": exc.errcode,
                    "retry_after": exc.retry_after,
                }
            except BaseException as exc:
                exit_exception = f"{type(exc).__name__}: {exc}"
            finally:
                await client.close()
                if client.store is not None:
                    client.store.database.close()
                events.append("observation-complete")

            assert not isinstance(exit_exception, str), exit_exception
            assert exit_exception["status"] == 503, exit_exception
            assert exit_exception["errcode"] == "M_UNKNOWN", exit_exception
            assert exit_exception["retry_after"] is None, exit_exception
            assert events == [
                "child-to-device-cancelled",
                "observation-complete",
            ], events
            print(json.dumps({"exit": "SyncPollFailed", "events": events}))
        asyncio.run(main())
    """,
        tmp_path,
    )


def test_real_sdk_parse_of_beyond_float_retry_after_reaches_callback(
    tmp_path: Path,
) -> None:
    """An unbounded retry_after_ms integer parses through the SDK and surfaces.

    The error schema types retry_after_ms as an unbounded integer, so a JSON
    integer literal beyond float range arrives as a Python int. The callback
    must raise SyncPollFailed with the unusable delay dropped — never
    OverflowError — while a huge but float-representable delay stays
    representable evidence.
    """
    run_sdk(
        """
        import asyncio
        import json

        from nio import SyncError

        from mmrelay.matrix.sync_failure import SyncPollFailed, on_sync_error

        async def main():
            beyond_float = int("9" * 400)
            body = {
                "errcode": "M_LIMIT_EXCEEDED",
                "error": "simulated rate limit",
                "retry_after_ms": beyond_float,
            }
            response = SyncError.from_dict(json.loads(json.dumps(body)))
            assert isinstance(response, SyncError)
            assert response.retry_after_ms == beyond_float

            raised = None
            try:
                await on_sync_error(response)
            except SyncPollFailed as exc:
                raised = exc
            except BaseException as exc:  # noqa: BLE001 - pin the raised type
                raised = exc
            assert isinstance(raised, SyncPollFailed), repr(raised)
            assert raised.status is None, raised.status
            assert raised.errcode == "M_LIMIT_EXCEEDED", raised.errcode
            assert raised.retry_after is None, raised.retry_after

            representable = 10**300
            body["retry_after_ms"] = representable
            response = SyncError.from_dict(json.loads(json.dumps(body)))
            raised = None
            try:
                await on_sync_error(response)
            except SyncPollFailed as exc:
                raised = exc
            except BaseException as exc:  # noqa: BLE001 - pin the raised type
                raised = exc
            assert isinstance(raised, SyncPollFailed), repr(raised)
            assert raised.retry_after == representable / 1000.0, raised.retry_after
        asyncio.run(main())
    """,
        tmp_path,
    )


def test_real_initial_sync_invite_safe_retry_preserves_joined_room_encryption(
    tmp_path: Path,
) -> None:
    """A non-compliant first sync payload routes the invite-safe retry with full_state=true, the same since cursor, and full joined-room state."""
    run_sdk(
        """
        import asyncio
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from urllib.parse import parse_qs, urlparse

        from nio import AsyncClient, SyncResponse

        import mmrelay.matrix_utils  # facade must load before sync_bootstrap
        from mmrelay.matrix.client_config import build_matrix_client_config
        from mmrelay.matrix.sync_bootstrap import _perform_initial_sync

        async def main():
            client = AsyncClient("https://matrix.example.com", config=build_matrix_client_config(e2ee_enabled=False))
            client.restore_login("@relay:example.com", "SDK-DEVICE", "test-sdk-access")
            client.loaded_sync_token = "sdk-saved-cursor"
            # The room key deliberately does not match nio's room-id pattern, so
            # the top-level sync schema passes and the malformed invite_state
            # raises from inside SyncResponse.from_dict, exactly like a
            # non-compliant homeserver or proxy response.
            broken_invite = {"next_batch": "sdk-cursor-1", "rooms": {"invite": {"malformed-invite-key": {"invite_state": {"events": "not-a-list"}}}}}
            joined_encrypted = {"next_batch": "sdk-cursor-2", "rooms": {"join": {"!room:example.org": {"state": {"events": [{"type": "m.room.encryption", "sender": "@peer:example.org", "state_key": "", "origin_server_ts": 1, "event_id": "$enc-1", "content": {"algorithm": "m.megolm.v1.aes-sha2"}}]}, "timeline": {"events": [], "limited": False, "prev_batch": "sdk-prev"}, "ephemeral": {"events": []}, "account_data": {"events": []}}}}, "to_device": {"events": []}}
            payloads = [broken_invite, joined_encrypted]
            request_paths = []

            async def request(*args, **kwargs):
                request_paths.append(args[1])
                return SimpleNamespace(status=200, content_type="application/json", content_disposition=None, json=AsyncMock(return_value=payloads.pop(0)))

            http = AsyncMock(side_effect=request)
            client.client_session = SimpleNamespace(request=http, close=AsyncMock(), closed=False)
            try:
                result = await _perform_initial_sync(client, "https://matrix.example.com")
                assert isinstance(result, SyncResponse)
                assert http.await_count == 2
                first, retry = (parse_qs(urlparse(path).query) for path in request_paths)
                assert first["since"] == ["sdk-saved-cursor"]
                assert first["full_state"] == ["true"]
                assert "filter" not in first
                assert retry["since"] == ["sdk-saved-cursor"]
                assert retry["full_state"] == ["true"]
                assert json.loads(retry["filter"][0]) == {"room": {"invite": {"limit": 0}}}
                room = client.rooms["!room:example.org"]
                assert room.encrypted is True
                assert client.loaded_sync_token == "sdk-saved-cursor"
            finally:
                await client.close()
        asyncio.run(main())
    """,
        tmp_path,
    )


_STORE_WRITER = """
    import asyncio
    import base64
    import json
    import sys
    from pathlib import Path
    from nio import AsyncClient, AsyncClientConfig
    from nio.crypto import OlmAccount, OlmDevice
    from nio.crypto.sessions import InboundGroupSession, InboundSession, OutboundGroupSession, OutboundSession
    from nio.crypto.cross_signing import CrossSigningIdentity, cross_signing_sidecar_path

    async def main():
        root = Path(sys.argv[1])
        root.mkdir(parents=True, exist_ok=True)
        client = AsyncClient("https://matrix.example.com", store_path=str(root), config=AsyncClientConfig(encryption_enabled=True, store_sync_tokens=True))
        client.restore_login("@relay:example.com", "SDK-DEVICE", "test-sdk-access")
        peer = OlmAccount()
        device = OlmDevice("@peer:example.com", "SDK-PEER", peer.identity_keys)
        client.device_store.add(device)
        client.store.save_device_keys(client.device_store)
        assert client.verify_device(device)
        # Persist populated sessions, then decrypt their pending messages after restart.
        account = client.olm.account
        account.generate_one_time_keys(1)
        one_time_key = next(iter(account.one_time_keys["curve25519"].values()))
        remote = OutboundSession(peer, account.identity_keys["curve25519"], one_time_key)
        first_message = remote.encrypt("olm handshake")
        inbound = InboundSession(account, first_message, device.curve25519)
        assert inbound.decrypt(first_message) == "olm handshake"
        client.store.save_session(device.curve25519, inbound)
        message_type, ciphertext = remote.encrypt("persisted olm message").to_parts()

        group = OutboundGroupSession()
        group.mark_as_shared()
        room_id = "!sdk:example.com"
        inbound_group = InboundGroupSession(group.session_key, device.ed25519, device.curve25519, room_id)
        client.store.save_inbound_group_session(inbound_group)
        (root / "encrypted-messages.json").write_text(json.dumps({
            "sender_key": device.curve25519,
            "olm_session_id": inbound.id,
            "olm_message_type": message_type,
            "olm_ciphertext": base64.b64encode(ciphertext).decode(),
            "room_id": room_id,
            "megolm_session_id": group.id,
            "megolm_ciphertext": group.encrypt("persisted megolm message"),
        }), encoding="utf-8")
        client.store.save_sync_token("sdk-persisted-cursor")
        identity = CrossSigningIdentity.generate(client.user_id)
        identity.uploaded = True
        identity.signed_devices = [client.device_id]
        identity.save(cross_signing_sidecar_path(str(root), client.user_id))
        print(json.dumps({"account_keys": client.olm.account.identity_keys, "master_public_key": identity.master_public_key, "self_signing_public_key": identity.self_signing_public_key}))
        await client.close()
        client.store.database.close()
    asyncio.run(main())
"""

_STORE_READER = """
    import asyncio
    import base64
    import json
    import sys
    from pathlib import Path
    from nio import AsyncClient
    from vodozemac import AnyOlmMessage
    from mmrelay.matrix.client_config import build_matrix_client_config
    from mmrelay.matrix.e2ee_identity import _inspect_cross_signing_provider

    async def main():
        client = AsyncClient("https://matrix.example.com", store_path=sys.argv[1], config=build_matrix_client_config(e2ee_enabled=True))
        client.restore_login("@relay:example.com", "SDK-DEVICE", "test-sdk-access")
        assert client.loaded_sync_token == "sdk-persisted-cursor"
        device = client.device_store["@peer:example.com"]["SDK-PEER"]
        assert device.verified
        pending = json.loads((Path(sys.argv[1]) / "encrypted-messages.json").read_text(encoding="utf-8"))
        olm_session = client.olm.session_store.get(pending["sender_key"])
        assert olm_session is not None
        assert olm_session.id == pending["olm_session_id"]
        olm_message = AnyOlmMessage.from_parts(pending["olm_message_type"], base64.b64decode(pending["olm_ciphertext"]))
        assert olm_session.decrypt(olm_message) == "persisted olm message"
        megolm_session = client.olm.inbound_group_store.get(pending["room_id"], pending["sender_key"], pending["megolm_session_id"])
        assert megolm_session is not None
        assert megolm_session.decrypt(pending["megolm_ciphertext"]) == ("persisted megolm message", 0)
        provider = _inspect_cross_signing_provider(client)
        assert provider is not None
        identity = client.cross_signing_identity
        assert identity is not None
        assert identity.uploaded
        assert identity.signed_devices == [client.device_id]
        assert await client.ensure_cross_signing() == "already_signed"
        print(json.dumps({"account_keys": client.olm.account.identity_keys, "master_public_key": identity.master_public_key, "self_signing_public_key": identity.self_signing_public_key}))
        await client.close()
        client.store.database.close()
    asyncio.run(main())
"""


@_SKIP_WITHOUT_FCNTL
def test_real_provider_retains_crypto_trust_cursor_and_identity_on_restart(
    tmp_path: Path,
) -> None:
    before = json.loads(run_sdk(_STORE_WRITER, tmp_path))
    after = json.loads(run_sdk(_STORE_READER, tmp_path))
    assert after == before


_REQUEST_ROOM_KEY_PROOF = """
    import asyncio
    import json
    import sys
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from nio import (
        AsyncClient,
        AsyncClientConfig,
        MegolmEvent,
        RoomKeyRequestError,
        RoomKeyRequestResponse,
        ToDeviceResponse,
    )

    import mmrelay.matrix_utils  # facade must load before matrix submodules

    USER = "@relay:example.com"
    DEVICE = "SDK-DEVICE"
    ROOM_ID = "!sdk:example.com"

    def megolm_event(session_id, event_id):
        event = MegolmEvent(
            {
                "type": "m.room.encrypted",
                "sender": "@peer:example.com",
                "origin_server_ts": 1,
                "event_id": event_id,
                "room_id": ROOM_ID,
            },
            device_id="SDK-PEER",
            ciphertext="cHJvb2Y=",
            algorithm="m.megolm.v1.aes-sha2",
            room_id=ROOM_ID,
        )
        event.sender_key = "proof-sender-key"
        event.session_id = session_id
        return event

    def transport(status, body):
        return SimpleNamespace(
            status=status,
            content_type="application/json",
            content_disposition=None,
            json=AsyncMock(return_value=dict(body)),
        )

    async def main():
        client = AsyncClient(
            "https://matrix.example.com",
            store_path=sys.argv[1],
            config=AsyncClientConfig(
                encryption_enabled=True,
                store_sync_tokens=True,
                max_limit_exceeded=0,
                max_timeouts=0,
            ),
        )
        client.restore_login(USER, DEVICE, "test-sdk-access")
        send_paths = []

        async def request(*args, **kwargs):
            send_paths.append(args[1])
            return transport(200, {})

        client.client_session = SimpleNamespace(
            request=AsyncMock(side_effect=request), close=AsyncMock(), closed=False
        )
        evidence = {}
        try:
            # The SDK API records the request once the success response lands.
            response = await client.request_room_key(
                megolm_event("proof-session-a", "$megolm-proof-a"), tx_id="proof-tx-a"
            )
            assert isinstance(response, RoomKeyRequestResponse), type(response).__name__
            recorded = client.outgoing_key_requests.get("proof-session-a")
            assert recorded is not None
            evidence["recorded"] = {
                "request_id": recorded.request_id,
                "session_id": recorded.session_id,
                "room_id": recorded.room_id,
                "algorithm": recorded.algorithm,
            }
            evidence["persisted_request_ids"] = sorted(
                client.store.load_outgoing_key_requests()
            )

            # An unqueued manual to_device send of the same message is not
            # recorded as a pending request anywhere.
            manual_message = megolm_event(
                "proof-session-b", "$megolm-proof-b"
            ).as_key_request(client.user_id, client.device_id)
            manual = await client.to_device(manual_message)
            assert isinstance(manual, ToDeviceResponse), type(manual).__name__
            evidence["manual_to_device"] = {
                "recorded": "proof-session-b" in client.outgoing_key_requests,
                "persisted": "proof-session-b"
                in client.store.load_outgoing_key_requests(),
                "recipient": manual_message.recipient,
                "recipient_device": manual_message.recipient_device,
            }

            # An error body parses as the error kind and records nothing.
            async def failing_request(*args, **kwargs):
                send_paths.append(args[1])
                return transport(
                    503,
                    {"errcode": "M_LIMIT_EXCEEDED", "error": "rate limited proof"},
                )

            client.client_session = SimpleNamespace(
                request=AsyncMock(side_effect=failing_request),
                close=AsyncMock(),
                closed=False,
            )
            error_response = await client.request_room_key(
                megolm_event("proof-session-c", "$megolm-proof-c"), tx_id="proof-tx-c"
            )
            assert isinstance(error_response, RoomKeyRequestError), type(
                error_response
            ).__name__
            evidence["error_response"] = {
                "type": type(error_response).__name__,
                "status_code": error_response.status_code,
                "http_status": error_response.http_status,
                "recorded": "proof-session-c" in client.outgoing_key_requests,
            }

            # Recipient contrast: explicit own-device requests target our own
            # user on every device, while the SDK's wedged-sender re-requests
            # (built the way olm_machine does for a wedged Olm session) target
            # the sender's specific device.
            own_request = megolm_event("proof-session-d", "$d").as_key_request(
                client.user_id, client.device_id
            )
            wedged_request = megolm_event("proof-session-d", "$d").as_key_request(
                "@peer:example.com", client.device_id, "proof-session-d", "SDK-PEER"
            )
            evidence["recipients"] = {
                "own_request": [own_request.recipient, own_request.recipient_device],
                "wedged_sender_request": [
                    wedged_request.recipient,
                    wedged_request.recipient_device,
                ],
            }
        finally:
            await client.close()
            client.store.database.close()
        print(json.dumps(evidence))
    asyncio.run(main())
"""

_REQUEST_ROOM_KEY_DEDUP_READER = """
    import asyncio
    import json
    import sys
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from nio import (
        AsyncClient,
        AsyncClientConfig,
        LocalProtocolError,
        MegolmEvent,
    )

    import mmrelay.matrix_utils  # facade must load before matrix submodules

    ROOM_ID = "!sdk:example.com"

    def megolm_event(session_id, event_id):
        event = MegolmEvent(
            {
                "type": "m.room.encrypted",
                "sender": "@peer:example.com",
                "origin_server_ts": 1,
                "event_id": event_id,
                "room_id": ROOM_ID,
            },
            device_id="SDK-PEER",
            ciphertext="cHJvb2Y=",
            algorithm="m.megolm.v1.aes-sha2",
            room_id=ROOM_ID,
        )
        event.sender_key = "proof-sender-key"
        event.session_id = session_id
        return event

    async def main():
        client = AsyncClient(
            "https://matrix.example.com",
            store_path=sys.argv[1],
            config=AsyncClientConfig(
                encryption_enabled=True,
                store_sync_tokens=True,
                max_limit_exceeded=0,
                max_timeouts=0,
            ),
        )
        client.restore_login("@relay:example.com", "SDK-DEVICE", "test-sdk-access")

        async def request(*args, **kwargs):
            return SimpleNamespace(
                status=200,
                content_type="application/json",
                content_disposition=None,
                json=AsyncMock(return_value={}),
            )

        http = AsyncMock(side_effect=request)
        client.client_session = SimpleNamespace(
            request=http, close=AsyncMock(), closed=False
        )
        evidence = {}
        try:
            # Restart dedup premise: the request the writer phase sent is
            # already outstanding before any local action.
            evidence["pending_on_load"] = "proof-session-a" in client.outgoing_key_requests
            queue_before = list(client.olm.outgoing_to_device_messages)
            http_calls_before = http.await_count
            raised = None
            try:
                await client.request_room_key(
                    megolm_event("proof-session-a", "$megolm-proof-restart"),
                    tx_id="proof-tx-restart",
                )
            except LocalProtocolError as exc:
                raised = str(exc)
            evidence["raised"] = raised
            evidence["http_calls_during_dedup"] = http.await_count - http_calls_before
            evidence["queue_unchanged"] = (
                list(client.olm.outgoing_to_device_messages) == queue_before
            )
            evidence["still_persisted"] = (
                "proof-session-a" in client.store.load_outgoing_key_requests()
            )
            evidence["http_total"] = http.await_count
        finally:
            await client.close()
            client.store.database.close()
        print(json.dumps(evidence))
    asyncio.run(main())
"""


@_SKIP_WITHOUT_FCNTL
def test_real_sdk_request_room_key_records_and_persists(tmp_path: Path) -> None:
    """The SDK API records and persists a key request; a manual to_device does not.

    Against the real SDK with a disposable store: request_room_key() returns
    RoomKeyRequestResponse, records the session in outgoing_key_requests and
    persists it in the store; an unqueued manual to_device of the same
    message records nothing; an error body parses as RoomKeyRequestError
    with its status and records nothing; and explicit own-device requests
    differ from the SDK's wedged-sender re-requests in recipients.
    """
    evidence = json.loads(run_sdk(_REQUEST_ROOM_KEY_PROOF, tmp_path))
    assert evidence["recorded"] == {
        "request_id": "proof-session-a",
        "session_id": "proof-session-a",
        "room_id": "!sdk:example.com",
        "algorithm": "m.megolm.v1.aes-sha2",
    }
    assert evidence["persisted_request_ids"] == ["proof-session-a"]
    assert evidence["manual_to_device"]["recorded"] is False
    assert evidence["manual_to_device"]["persisted"] is False
    assert evidence["manual_to_device"]["recipient"] == "@relay:example.com"
    assert evidence["manual_to_device"]["recipient_device"] == "*"
    assert evidence["error_response"]["type"] == "RoomKeyRequestError"
    assert evidence["error_response"]["status_code"] == "M_LIMIT_EXCEEDED"
    assert evidence["error_response"]["http_status"] == 503
    assert evidence["error_response"]["recorded"] is False
    assert evidence["recipients"]["own_request"] == ["@relay:example.com", "*"]
    assert evidence["recipients"]["wedged_sender_request"] == [
        "@peer:example.com",
        "SDK-PEER",
    ]


@_SKIP_WITHOUT_FCNTL
def test_real_sdk_pending_room_key_request_dedups_restart(tmp_path: Path) -> None:
    """An SDK-pending key request survives restart and dedups without side effects.

    Against the real SDK with a disposable store: a request sent by a prior
    process is already outstanding on load; a second request_room_key() for
    the same session raises LocalProtocolError without an HTTP call, without
    queueing or mutating any to-device message, and without expiring the
    persisted request.
    """
    json.loads(run_sdk(_REQUEST_ROOM_KEY_PROOF, tmp_path))
    evidence = json.loads(run_sdk(_REQUEST_ROOM_KEY_DEDUP_READER, tmp_path))
    assert evidence["pending_on_load"] is True
    assert evidence["raised"] == (
        "A key sharing request is already sent out for this session id."
    )
    assert evidence["http_calls_during_dedup"] == 0
    assert evidence["queue_unchanged"] is True
    assert evidence["still_persisted"] is True
    assert evidence["http_total"] == 0


_REQUEST_ROOM_KEY_TRANSPORT_RETRY = """
    import asyncio
    import json
    import logging
    import sys
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import aiohttp
    from nio import AsyncClient, MegolmEvent
    from nio.exceptions import LocalTransportError, RemoteTransportError

    import mmrelay.matrix_utils  # facade must load before matrix submodules
    from mmrelay.matrix.client_config import build_matrix_client_config
    import mmrelay.matrix.key_recovery as key_recovery

    ROOM_ID = "!sdk:example.com"

    def megolm_event(session_id, event_id):
        event = MegolmEvent(
            {
                "type": "m.room.encrypted",
                "sender": "@peer:example.com",
                "origin_server_ts": 1,
                "event_id": event_id,
                "room_id": ROOM_ID,
            },
            device_id="SDK-PEER",
            ciphertext="cHJvb2Y=",
            algorithm="m.megolm.v1.aes-sha2",
            room_id=ROOM_ID,
        )
        event.sender_key = "proof-sender-key"
        event.session_id = session_id
        return event

    async def main():
        # Retry backoff must not sleep real seconds in a contract probe.
        key_recovery.E2EE_KEY_REQUEST_BASE_DELAY = 0.01
        key_recovery.E2EE_KEY_REQUEST_MAX_DELAY = 0.02
        client = AsyncClient(
            "https://matrix.example.com",
            store_path=sys.argv[1],
            config=build_matrix_client_config(
                e2ee_enabled=True, max_limit_exceeded=0, max_timeouts=0
            ),
        )
        client.restore_login("@relay:example.com", "SDK-DEVICE", "test-sdk-access")

        def transport(status, body):
            return SimpleNamespace(
                status=status,
                content_type="application/json",
                content_disposition=None,
                json=AsyncMock(return_value=dict(body)),
            )

        calls = []
        fail_next = {"v": False}

        async def request(*args, **kwargs):
            calls.append(args[1])
            if fail_next["v"]:
                fail_next["v"] = False
                raise aiohttp.ClientConnectionError(
                    "connection dropped mid key request"
                )
            return transport(200, {})

        client.client_session = SimpleNamespace(
            request=AsyncMock(side_effect=request), close=AsyncMock(), closed=False
        )
        try:
            # Pin the SDK class: with MMRelay's production limits a dropped
            # connection surfaces as raw aiohttp.ClientConnectionError.
            fail_next["v"] = True
            raised = None
            try:
                await client.request_room_key(
                    megolm_event("session-t", "$transport-t"), tx_id="tx-t"
                )
            except BaseException as exc:
                raised = exc
            assert isinstance(raised, aiohttp.ClientConnectionError), repr(raised)
            assert not isinstance(raised, (LocalTransportError, RemoteTransportError))
            # The failed attempt recorded nothing anywhere.
            recorded_after_error = "session-t" in client.outgoing_key_requests
            persisted_after_error = sorted(client.store.load_outgoing_key_requests())

            # The scheduler's first attempt hits the same dropped connection
            # and must retry the same session and succeed.
            fail_next["v"] = True
            recovery = key_recovery.get_recovery(
                client, logging.getLogger("mmrelay.matrix.key_recovery")
            )
            assert recovery is not None
            recovery.request(megolm_event("session-u", "$transport-u"), ROOM_ID)
            for _ in range(20000):
                if "session-u" in client.outgoing_key_requests:
                    break
                # Loop-yield poll: the retry backoff delays are patched
                # above, so readiness never waits on the wall clock.
                await asyncio.sleep(0)
            else:
                raise AssertionError("session-u never became SDK-pending")
            evidence = {
                "raised": type(raised).__name__,
                "recorded_after_error": recorded_after_error,
                "persisted_after_error": persisted_after_error,
                "recovered": "session-u" in client.outgoing_key_requests,
                "http_calls": len(calls),
            }
            assert evidence["recorded_after_error"] is False
            assert evidence["persisted_after_error"] == []
            assert evidence["recovered"]
            assert evidence["http_calls"] == 3
        finally:
            await key_recovery.drain_missing_session_recovery(client)
            await client.close()
            client.store.database.close()
        print(json.dumps(evidence))
    asyncio.run(main())
"""


@_SKIP_WITHOUT_FCNTL
def test_real_sdk_connection_error_is_transient_for_recovery(tmp_path: Path) -> None:
    """A dropped connection is transient for the scheduler against the real SDK.

    With MMRelay's production retry limits, ``request_room_key`` raises the
    raw ``aiohttp.ClientConnectionError`` (never a nio transport class) and
    records nothing; the scheduler's first attempt hits the same dropped
    connection, classifies it as transient, retries the same session, and
    succeeds on its second HTTP call.
    """
    evidence = json.loads(run_sdk(_REQUEST_ROOM_KEY_TRANSPORT_RETRY, tmp_path))
    assert evidence["raised"] == "ClientConnectionError"
    assert evidence["recorded_after_error"] is False
    assert evidence["persisted_after_error"] == []
    assert evidence["recovered"] is True
    assert evidence["http_calls"] == 3


@_SKIP_WITHOUT_FCNTL
@pytest.mark.skipif(
    not os.environ.get("MMRELAY_PREVIOUS_SDK_PYTHON"),
    reason="Requires an isolated previous-SDK interpreter",
)
def test_previous_provider_store_reopens_without_identity_reset(tmp_path: Path) -> None:
    """Reopen a 0.40.0-written store with 1.3.0 without resetting identity."""
    reader_version = run_sdk(
        "from importlib.metadata import version; print(version('mindroom-nio'))",
        tmp_path,
    ).strip()
    # The reader interpreter runs the upgraded provider; the previous one ships
    # the 0.40.0 release that wrote stores on MMRelay 1.4.
    assert reader_version != "0.40.0"
    # Preserve the venv entry point; resolving its symlink selects base Python.
    previous = str(Path(os.environ["MMRELAY_PREVIOUS_SDK_PYTHON"]).absolute())
    run_sdk(
        "from importlib.metadata import version; assert version('mindroom-nio') == '0.40.0'",
        tmp_path,
        previous,
    )
    before = json.loads(run_sdk(_STORE_WRITER, tmp_path, previous))
    after = json.loads(run_sdk(_STORE_READER, tmp_path))
    assert after == before


_ROOM_SEND_CONNECTION_ERROR = """
    import asyncio
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import aiohttp
    from nio import AsyncClient
    from nio.exceptions import LocalTransportError, RemoteTransportError

    import mmrelay.matrix_utils  # facade must load before matrix submodules
    from mmrelay.matrix.client_config import build_matrix_client_config

    async def main():
        client = AsyncClient(
            "https://matrix.example.com",
            config=build_matrix_client_config(
                e2ee_enabled=False, max_limit_exceeded=0, max_timeouts=0
            ),
        )
        client.restore_login("@relay:example.com", "SDK-DEVICE", "test-sdk-access")

        def transport(status, body):
            return SimpleNamespace(
                status=status,
                content_type="application/json",
                content_disposition=None,
                json=AsyncMock(return_value=dict(body)),
            )

        calls = []
        fail_next = {"v": True}

        async def request(*args, **kwargs):
            calls.append(args[1])
            if fail_next["v"]:
                fail_next["v"] = False
                raise aiohttp.ClientConnectionError("connection dropped mid send")
            return transport(200, {"event_id": "$sdk-connection-retry"})

        client.client_session = SimpleNamespace(
            request=AsyncMock(side_effect=request), close=AsyncMock(), closed=False
        )
        try:
            room_id = "!sdk:example.com"
            raised = None
            try:
                await client.room_send(
                    room_id,
                    "m.room.message",
                    {"msgtype": "m.text", "body": "probe"},
                    tx_id="tx-probe",
                )
            except BaseException as exc:
                raised = exc
            assert isinstance(raised, aiohttp.ClientConnectionError), repr(raised)
            assert not isinstance(raised, (LocalTransportError, RemoteTransportError))
            # The relay's bounded retry catches that raw class and redelivers
            # the identical send under the same transaction id.
            redelivered = await client.room_send(
                room_id,
                "m.room.message",
                {"msgtype": "m.text", "body": "probe"},
                tx_id="tx-probe",
            )
            evidence = {
                "raised": type(raised).__name__,
                "not_nio_transport": not isinstance(
                    raised, (LocalTransportError, RemoteTransportError)
                ),
                "accepted_event_id": redelivered.event_id,
                "http_calls": len(calls),
            }
        finally:
            await client.close()
        print(json.dumps(evidence))
    asyncio.run(main())
"""


def test_real_sdk_room_send_connection_error_raises_raw_class(tmp_path: Path) -> None:
    """A dropped connection during room_send surfaces as the raw aiohttp class.

    Under MMRelay's production limits (``max_timeouts=0``) the SDK's own
    retry budget is empty, so a connection dropped mid-send propagates as
    the raw ``aiohttp.ClientConnectionError`` — never a nio transport
    class — and an immediate redelivery under the same transaction id is
    accepted. This pins the raised type against the real SDK instead of
    the suite's doubles.
    """
    evidence = json.loads(run_sdk(_ROOM_SEND_CONNECTION_ERROR, tmp_path))
    assert evidence["raised"] == "ClientConnectionError"
    assert evidence["not_nio_transport"] is True
    assert evidence["accepted_event_id"] == "$sdk-connection-retry"
    assert evidence["http_calls"] == 2


_CLOSE_HELPER_RELEASE = """
    import asyncio
    import fcntl
    import inspect
    import json
    import os
    import sys
    from pathlib import Path

    import mmrelay.matrix_utils  # facade must load before matrix submodules
    from mmrelay.matrix.client_lifecycle import close_matrix_client, close_matrix_store
    from nio import AsyncClient, AsyncClientConfig

    USER_ID = "@relay:example.com"
    DEVICE_ID = "SDK-DEVICE"

    def lease_path(store_dir):
        return str(store_dir / (USER_ID + "_" + DEVICE_ID + ".db")) + ".ingest.lock"

    def lease_holds(store_dir):
        fd = os.open(lease_path(store_dir), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)

    def open_client(store_dir):
        store_dir.mkdir(parents=True, exist_ok=True)
        client = AsyncClient(
            "https://matrix.example.com",
            store_path=str(store_dir),
            config=AsyncClientConfig(encryption_enabled=True, store_sync_tokens=True),
        )
        client.restore_login(USER_ID, DEVICE_ID, "test-sdk-access")
        return client

    async def main():
        root = Path(sys.argv[1])
        store_dir = root / "ordinary"
        client = open_client(store_dir)
        store = client.store
        assert store is not None
        database = store.database
        # Contract the close helper relies on: the ordinary store database is
        # a peewee SqliteDatabase released through a sync close() and
        # is_closed(), with no separate stop step. A future SDK that adds a
        # stop step to the ordinary database trips here instead of the helper
        # silently skipping it.
        assert callable(database.close)
        assert not inspect.iscoroutinefunction(database.close)
        assert callable(database.is_closed)
        assert not inspect.iscoroutinefunction(database.is_closed)
        assert not hasattr(database, "stop")
        assert not database.is_closed()
        assert lease_holds(store_dir)
        identity = client.olm.account.identity_keys
        client.store.save_sync_token("sdk-cleanup-cursor")
        await close_matrix_client(client)
        assert client.client_session is None
        assert database.is_closed()
        assert not lease_holds(store_dir)

        reopened = open_client(store_dir)
        assert reopened.olm.account.identity_keys == identity
        assert reopened.loaded_sync_token == "sdk-cleanup-cursor"
        reopened_database = reopened.store.database
        assert reopened_database is not database
        await close_matrix_client(reopened)
        assert reopened_database.is_closed()

        # A late duplicate close of the retired client must not touch a
        # replacement client opened on the same store.
        replacement = open_client(store_dir)
        close_matrix_store(client)
        assert not replacement.store.database.is_closed()
        await close_matrix_client(replacement)
        assert replacement.store.database.is_closed()

        # Supported plaintext deployments keep no store; the helper is a no-op.
        plaintext = AsyncClient(
            "https://matrix.example.com",
            config=AsyncClientConfig(encryption_enabled=False),
        )
        plaintext.restore_login(USER_ID, DEVICE_ID, "test-sdk-access")
        assert plaintext.store is None
        await close_matrix_client(plaintext)
        assert plaintext.store is None
        print(json.dumps({"released": True, "identity": "preserved"}))

    asyncio.run(main())
"""

_CLOSE_HELPER_FAILED_HTTP_CLOSE = """
    import asyncio
    import json
    import sys
    from pathlib import Path

    import mmrelay.matrix_utils  # facade must load before matrix submodules
    from mmrelay.matrix.client_lifecycle import close_matrix_client
    from nio import AsyncClient, AsyncClientConfig

    async def main():
        store_dir = Path(sys.argv[1]) / "failed-close"
        store_dir.mkdir(parents=True, exist_ok=True)
        client = AsyncClient(
            "https://matrix.example.com",
            store_path=str(store_dir),
            config=AsyncClientConfig(encryption_enabled=True, store_sync_tokens=True),
        )
        client.restore_login("@relay:example.com", "SDK-DEVICE", "test-sdk-access")

        async def failing_close():
            raise RuntimeError("provider close failed")

        client.close = failing_close
        raised = None
        try:
            await close_matrix_client(client)
        except RuntimeError as exc:
            raised = exc
        assert isinstance(raised, RuntimeError)
        assert client.store.database.is_closed()
        print(json.dumps({"raised": "RuntimeError", "store": "closed"}))

    asyncio.run(main())
"""

_CLOSE_HELPER_CANCELLATION = """
    import asyncio
    import json
    import sys
    from pathlib import Path

    import mmrelay.matrix_utils  # facade must load before matrix submodules
    from mmrelay.matrix.client_lifecycle import close_matrix_client
    from nio import AsyncClient, AsyncClientConfig

    async def main():
        store_dir = Path(sys.argv[1]) / "cancelled"
        store_dir.mkdir(parents=True, exist_ok=True)
        client = AsyncClient(
            "https://matrix.example.com",
            store_path=str(store_dir),
            config=AsyncClientConfig(encryption_enabled=True, store_sync_tokens=True),
        )
        client.restore_login("@relay:example.com", "SDK-DEVICE", "test-sdk-access")

        async def hanging_close():
            await asyncio.Future()

        client.close = hanging_close
        task = asyncio.create_task(close_matrix_client(client))
        await asyncio.sleep(0)
        task.cancel()
        cancelled = False
        try:
            await task
        except asyncio.CancelledError:
            cancelled = True
        assert cancelled
        assert client.store.database.is_closed()
        print(json.dumps({"cancelled": True, "store": "closed"}))

    asyncio.run(main())
"""


_CLOSE_HELPER_CANCELLED_DURING_DRAIN = """
    import asyncio
    import fcntl
    import json
    import os
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    import mmrelay.matrix_utils  # facade must load before matrix submodules
    from mmrelay.matrix.client_lifecycle import close_matrix_client
    from mmrelay.matrix.key_recovery import get_recovery
    from nio import AsyncClient, AsyncClientConfig

    USER_ID = "@relay:example.com"
    DEVICE_ID = "SDK-DEVICE"

    def lease_path(store_dir):
        return str(store_dir / (USER_ID + "_" + DEVICE_ID + ".db")) + ".ingest.lock"

    def lease_holds(store_dir):
        fd = os.open(lease_path(store_dir), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)

    async def main():
        store_dir = Path(sys.argv[1]) / "cancelled-drain"
        store_dir.mkdir(parents=True, exist_ok=True)
        client = AsyncClient(
            "https://matrix.example.com",
            store_path=str(store_dir),
            config=AsyncClientConfig(encryption_enabled=True, store_sync_tokens=True),
        )
        client.restore_login(USER_ID, DEVICE_ID, "test-sdk-access")
        database = client.store.database
        assert not database.is_closed()
        assert lease_holds(store_dir)

        unwind_started = asyncio.Event()
        request_entered = asyncio.Event()
        release_hold = asyncio.Event()
        provider_close_calls = []

        async def slow_request(event, tx_id=None):
            # Announce entry, then after cancellation resist like a real
            # HTTP call releasing its response: the hold waits on an event
            # nothing ever sets, so no wall clock runs anywhere.
            request_entered.set()
            try:
                await asyncio.sleep(3600)
            finally:
                unwind_started.set()
                await asyncio.shield(release_hold.wait())

        client.request_room_key = slow_request

        async def scripted_close():
            provider_close_calls.append("close")
            await asyncio.sleep(0)

        client.close = scripted_close

        recovery = get_recovery(client)
        assert recovery is not None
        recovery.request(
            SimpleNamespace(event_id="$cancel-drain", session_id="cancel-drain"),
            "!sdk:example.com",
        )
        # Bounded readiness instead of a wall-clock startup sleep: the
        # request fake announces its own entry.
        await asyncio.wait_for(request_entered.wait(), timeout=5)

        cleanup = asyncio.create_task(close_matrix_client(client))
        # Cancel only once the request fake has begun unwinding: the cleanup
        # is then provably parked inside the drain's gather, before any
        # provider close.
        await asyncio.wait_for(unwind_started.wait(), timeout=2)
        cleanup.cancel()
        cancelled = False
        try:
            await cleanup
        except asyncio.CancelledError:
            cancelled = True
        evidence = {
            "cancelled": cancelled,
            "store_closed": database.is_closed(),
            "lease_released": not lease_holds(store_dir),
            "provider_close_calls": len(provider_close_calls),
        }
        assert cancelled
        assert evidence["store_closed"]
        assert evidence["lease_released"]
        assert evidence["provider_close_calls"] == 0
        print(json.dumps(evidence))

    asyncio.run(main())
"""


@_SKIP_WITHOUT_FCNTL
def test_close_matrix_client_releases_store_and_lease(tmp_path: Path) -> None:
    """Client cleanup releases the ordinary crypto store database and lease.

    Against the real SDK with a disposable SQLite store: the database is
    closed and the lease released independently of the HTTP close outcome,
    an immediate reopen preserves the identity and cursor, a healthy
    plaintext client without a store is tolerated, a failed provider close
    still closes the store, cancellation propagates while the store still
    closes, and a late close of a retired client leaves a replacement
    client's database untouched.
    """
    run_sdk(_CLOSE_HELPER_RELEASE, tmp_path)
    run_sdk(_CLOSE_HELPER_FAILED_HTTP_CLOSE, tmp_path)
    run_sdk(_CLOSE_HELPER_CANCELLATION, tmp_path)
    run_sdk(_CLOSE_HELPER_CANCELLED_DURING_DRAIN, tmp_path)


class _FailingCloseStoreDatabase:
    """Store database whose close() always fails, for the never-mask contract."""

    def __init__(self) -> None:
        self.close_calls = 0

    def is_closed(self) -> bool:
        return False

    def close(self) -> None:
        self.close_calls += 1
        raise RuntimeError("store close failed")


def test_close_matrix_client_swallows_failing_store_close() -> None:
    """A failing store close is logged once with exception info and never escapes."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from mmrelay.matrix.client_lifecycle import close_matrix_client

    async def run() -> None:
        client = MagicMock()
        client.close = AsyncMock()
        database = _FailingCloseStoreDatabase()
        client.store = SimpleNamespace(database=database)
        logger = MagicMock()

        await close_matrix_client(client, logger)

        assert database.close_calls == 1
        logger.warning.assert_called_once()
        call = logger.warning.call_args
        assert call.args[0] == "Matrix crypto store close failed"
        assert call.kwargs["exc_info"]

    asyncio.run(run())


def test_close_matrix_client_provider_error_survives_failing_store_close() -> None:
    """The provider close's original exception propagates when the store close fails."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from mmrelay.matrix.client_lifecycle import close_matrix_client

    async def run() -> None:
        client = MagicMock()

        async def failing_provider_close() -> None:
            raise OSError("provider close failed")

        client.close = failing_provider_close
        database = _FailingCloseStoreDatabase()
        client.store = SimpleNamespace(database=database)
        logger = MagicMock()

        with pytest.raises(OSError, match="provider close failed"):
            await close_matrix_client(client, logger)

        assert database.close_calls == 1
        logger.warning.assert_called_once()

    asyncio.run(run())


def test_close_matrix_client_cancellation_survives_failing_store_close() -> None:
    """Cancellation during the provider close is not displaced by a failing store close."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from mmrelay.matrix.client_lifecycle import close_matrix_client

    async def run() -> None:
        client = MagicMock()

        async def cancelling_provider_close() -> None:
            raise asyncio.CancelledError

        client.close = cancelling_provider_close
        database = _FailingCloseStoreDatabase()
        client.store = SimpleNamespace(database=database)
        logger = MagicMock()

        with pytest.raises(asyncio.CancelledError):
            await close_matrix_client(client, logger)

        assert database.close_calls == 1

    asyncio.run(run())


_REQUEST_ROOM_KEY_HTML_503_RETRY = """
    import asyncio
    import json
    import logging
    import sys
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import aiohttp
    from nio import AsyncClient, MegolmEvent

    import mmrelay.matrix_utils  # facade must load before matrix submodules
    from mmrelay.matrix.client_config import build_matrix_client_config
    import mmrelay.matrix.key_recovery as key_recovery

    ROOM_ID = "!sdk:example.com"

    def megolm_event(session_id, event_id):
        event = MegolmEvent(
            {
                "type": "m.room.encrypted",
                "sender": "@peer:example.com",
                "origin_server_ts": 1,
                "event_id": event_id,
                "room_id": ROOM_ID,
            },
            device_id="SDK-PEER",
            ciphertext="cHJvb2Y=",
            algorithm="m.megolm.v1.aes-sha2",
            room_id=ROOM_ID,
        )
        event.sender_key = "proof-sender-key"
        event.session_id = session_id
        return event

    async def main():
        # Retry backoff must not sleep real seconds in a contract probe.
        key_recovery.E2EE_KEY_REQUEST_BASE_DELAY = 0.01
        key_recovery.E2EE_KEY_REQUEST_MAX_DELAY = 0.02
        client = AsyncClient(
            "https://matrix.example.com",
            store_path=sys.argv[1],
            config=build_matrix_client_config(
                e2ee_enabled=True, max_limit_exceeded=0, max_timeouts=0
            ),
        )
        client.restore_login("@relay:example.com", "SDK-DEVICE", "test-sdk-access")

        def html_transport(status):
            return SimpleNamespace(
                status=status,
                content_type="text/html",
                content_disposition=None,
                json=AsyncMock(side_effect=aiohttp.ContentTypeError(None, None)),
                text=AsyncMock(
                    return_value="<html><body>503 Service Unavailable</body></html>"
                ),
            )

        def json_transport(status, body):
            return SimpleNamespace(
                status=status,
                content_type="application/json",
                content_disposition=None,
                json=AsyncMock(return_value=dict(body)),
                text=AsyncMock(return_value=json.dumps(body)),
            )

        calls = []

        async def request(*args, **kwargs):
            calls.append(args[1])
            if len(calls) == 1:
                return html_transport(503)
            return json_transport(200, {})

        client.client_session = SimpleNamespace(
            request=AsyncMock(side_effect=request), close=AsyncMock(), closed=False
        )
        try:
            recovery = key_recovery.get_recovery(
                client, logging.getLogger("mmrelay.matrix.key_recovery")
            )
            assert recovery is not None
            recovery.request(megolm_event("session-html-503", "$html-503"), ROOM_ID)
            for _ in range(20000):
                if (
                    len(calls) >= 2
                    and "session-html-503" in client.outgoing_key_requests
                ):
                    break
                await asyncio.sleep(0)
            else:
                raise AssertionError("recovery never settled")
            evidence = {
                "http_calls": len(calls),
                "same_transaction_path": len(calls) == 2 and calls[0] == calls[1],
                "recorded_room": getattr(
                    client.outgoing_key_requests.get("session-html-503"),
                    "room_id",
                    None,
                ),
                "persisted": sorted(client.store.load_outgoing_key_requests()),
            }
        finally:
            await key_recovery.drain_missing_session_recovery(client)
            await client.close()
            client.store.database.close()
        print(json.dumps(evidence))
    asyncio.run(main())
"""


@_SKIP_WITHOUT_FCNTL
def test_real_sdk_html_503_retries_with_same_transaction_id(tmp_path: Path) -> None:
    """A 5xx HTML page does not poison the SDK registry against the retry.

    The pinned SDK parses a 503 HTML reply as a success-typed
    RoomKeyRequestResponse and persists the session as pending. The scheduler
    must discard that false entry so the retry reaches the server: two HTTP
    requests under one transaction id, and only the real 200 is recorded.
    """
    evidence = json.loads(run_sdk(_REQUEST_ROOM_KEY_HTML_503_RETRY, tmp_path))
    assert evidence["http_calls"] == 2
    assert evidence["same_transaction_path"] is True
    assert evidence["recorded_room"] == "!sdk:example.com"
    assert evidence["persisted"] == ["session-html-503"]
