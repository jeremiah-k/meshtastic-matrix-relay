"""Browser cross-signing approval stays bounded and never uses password UIA."""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mmrelay.matrix.oauth import OAuthError
from mmrelay.matrix.oauth_e2ee import approval_sender

_UPLOAD = "/_matrix/client/v3/keys/device_signing/upload"
_URL = "https://auth.example.com/account?action=org.matrix.cross_signing_reset"
_KEYS = {"master_key": {"keys": {"ed25519:test": "test-public-key"}}}


def challenge(stage: str = "m.oauth") -> dict[str, Any]:
    return {
        "session": "test-uia-session",
        "flows": [{"stages": [stage]}],
        "params": {stage: {"url": _URL}},
    }


class Response:
    def __init__(self, status: int, body: object) -> None:
        self.status = status
        self.raw = json.dumps(body).encode()
        self.content = self
        self.released = False

    async def iter_chunked(self, size: int) -> AsyncIterator[bytes]:
        for start in range(0, len(self.raw), size):
            yield self.raw[start : start + size]

    def release(self) -> None:
        self.released = True


class Server:
    def __init__(self, responses: list[Response]) -> None:
        self.responses = responses
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.sleeps: list[float] = []
        self.now = 0.0

    async def send(
        self,
        method: str,
        path: str,
        data: str,
        headers: object = None,
        trace_context: object = None,
        timeout: object = None,
    ) -> Response:
        self.requests.append((method, path, json.loads(data)))
        return self.responses.pop(0)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def sender(self, *, reset: bool = True) -> Callable[..., Awaitable[Response]]:
        return approval_sender(
            self.send,
            "https://auth.example.com/",
            reset_cross_signing=reset,
            clock=lambda: self.now,
            sleep=self.sleep,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["m.oauth", "org.matrix.cross_signing_reset"])
async def test_browser_approval_retries_same_keys_with_only_uia_session(
    stage: str, capsys
) -> None:
    server = Server(
        [
            Response(401, challenge(stage)),
            Response(401, challenge(stage)),
            Response(200, {}),
        ]
    )

    result = await server.sender()("POST", _UPLOAD, json.dumps(_KEYS))

    assert result.status == 200
    assert server.sleeps == [5.0, 5.0]
    assert server.requests[0][2] == _KEYS
    assert all(
        body == {**_KEYS, "auth": {"session": "test-uia-session"}}
        for _, _, body in server.requests[1:]
    )
    assert all(path == _UPLOAD for _, path, _ in server.requests)
    output = capsys.readouterr().out
    assert _URL in output
    assert "test-uia-session" not in output


@pytest.mark.asyncio
async def test_upload_challenge_requires_explicit_identity_reset() -> None:
    server = Server([Response(401, challenge())])

    with pytest.raises(OAuthError, match="explicitly"):
        await server.sender(reset=False)("POST", _UPLOAD, json.dumps(_KEYS))

    assert len(server.requests) == 1
    assert server.sleeps == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://auth.example.com/account",
        "https://untrusted.example.com/account",
        "https://user:secret@auth.example.com/account",
        "https://auth.example.com/account\nunsafe",
    ],
)
async def test_invalid_approval_url_is_not_displayed(url: str, capsys) -> None:
    body = challenge()
    body["params"]["m.oauth"]["url"] = url
    server = Server([Response(401, body)])

    with pytest.raises(OAuthError):
        await server.sender()("POST", _UPLOAD, json.dumps(_KEYS))

    assert capsys.readouterr().out == ""
    assert len(server.requests) == 1


@pytest.mark.asyncio
async def test_password_challenge_does_not_fall_back_to_password() -> None:
    server = Server([Response(401, challenge("m.login.password"))])

    with pytest.raises(OAuthError, match="does not offer OAuth"):
        await server.sender()("POST", _UPLOAD, json.dumps(_KEYS))

    assert len(server.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_denied_browser_approval_stops_without_more_polling(status: int) -> None:
    server = Server(
        [
            Response(401, challenge()),
            Response(status, {"errcode": "M_FORBIDDEN", "error": "test-secret"}),
        ]
    )

    with pytest.raises(OAuthError, match="rejected") as error:
        await server.sender()("POST", _UPLOAD, json.dumps(_KEYS))

    assert "test-secret" not in str(error.value)
    assert len(server.requests) == 2
    assert server.sleeps == [5.0]


@pytest.mark.asyncio
async def test_browser_approval_deadline_stops_pending_responses() -> None:
    server = Server([Response(401, challenge()) for _ in range(30)])

    with pytest.raises(OAuthError, match="expired"):
        await server.sender()("POST", _UPLOAD, json.dumps(_KEYS))

    assert sum(server.sleeps) == 120.0
    assert len(server.requests) == 24


@pytest.mark.asyncio
async def test_changed_browser_challenge_stops_polling() -> None:
    replacement = challenge()
    replacement["session"] = "other-session"
    server = Server([Response(401, challenge()), Response(401, replacement)])

    with pytest.raises(OAuthError, match="changed"):
        await server.sender()("POST", _UPLOAD, json.dumps(_KEYS))

    assert len(server.requests) == 2


@pytest.mark.asyncio
async def test_oversized_challenge_releases_response_without_display(capsys) -> None:
    response = Response(401, {**challenge(), "extra": "X" * 65536})
    server = Server([response])

    with pytest.raises(OAuthError, match="exceeds"):
        await server.sender()("POST", _UPLOAD, json.dumps(_KEYS))

    assert response.released
    assert capsys.readouterr().out == ""


@pytest.mark.asyncio
async def test_browser_approval_cancellation_does_not_submit_more_keys() -> None:
    server = Server([Response(401, challenge())])

    async def cancel(seconds: float) -> None:
        raise asyncio.CancelledError

    sender = approval_sender(
        server.send,
        "https://auth.example.com/",
        reset_cross_signing=True,
        sleep=cancel,
    )
    with pytest.raises(asyncio.CancelledError):
        await sender("POST", _UPLOAD, json.dumps(_KEYS))

    assert len(server.requests) == 1


@pytest.mark.asyncio
async def test_unrelated_401_is_returned_without_uia_replay() -> None:
    response = Response(401, challenge())
    server = Server([response])

    result = await server.sender()("POST", "/_matrix/client/v3/keys/query", "{}")

    assert result is response
    assert len(server.requests) == 1
    assert server.sleeps == []


@pytest.mark.asyncio
async def test_upload_with_sdk_query_token_still_prompts_for_approval() -> None:
    server = Server([Response(401, challenge()), Response(200, {})])
    path = _UPLOAD + "?access_token=old"
    response = await server.sender()("POST", path, json.dumps(_KEYS))
    assert response.status == 200
    assert [request[1] for request in server.requests] == [path, path]


@pytest.mark.asyncio
async def test_approval_url_fragment_is_rejected(capsys) -> None:
    body = challenge()
    body["params"]["m.oauth"]["url"] = _URL + "#hidden"
    server = Server([Response(401, body)])
    with pytest.raises(OAuthError):
        await server.sender()("POST", _UPLOAD, json.dumps(_KEYS))
    assert capsys.readouterr().out == ""


@pytest.mark.asyncio
async def test_oauth_reset_has_more_time_than_browser_approval(monkeypatch) -> None:
    import mmrelay.matrix.e2ee_identity as identity

    recorded = []
    original_timeout = asyncio.timeout

    def track_timeout(seconds):
        recorded.append(seconds)
        return original_timeout(seconds)

    monkeypatch.setattr(identity.asyncio, "timeout", track_timeout)
    monkeypatch.setattr(
        identity,
        "_inspect_cross_signing_provider",
        lambda client: (AsyncMock(return_value="already_signed"), None),
    )
    monkeypatch.setattr(
        identity,
        "_resolve_cross_signing_reset_policy",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        identity,
        "_verify_cross_signing_postcondition",
        AsyncMock(return_value=True),
    )
    client = type("Client", (), {"device_id": "DEVICE"})()
    result = await identity._ensure_own_device_cross_signed(
        client, oauth_authenticated=True, reset_cross_signing=True
    )
    assert result == "already_signed"
    assert recorded == [300.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("body_text", ["[]", "not-json", None])
async def test_malformed_signing_upload_stays_a_safe_oauth_error(body_text) -> None:

    original = AsyncMock(return_value=Response(401, challenge()))
    guarded = approval_sender(
        original, "https://auth.example.com", reset_cross_signing=True
    )
    with pytest.raises(OAuthError, match="malformed"):
        await guarded("POST", _UPLOAD, body_text)
    original.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_phase", ["request", "challenge_body"])
async def test_browser_retry_deadline_includes_http_and_challenge_body(
    monkeypatch, blocked_phase
):
    from types import SimpleNamespace

    import mmrelay.matrix.oauth_e2ee as module

    class BlockedContent:
        async def iter_chunked(self, size):
            await asyncio.Event().wait()
            yield b"unreachable"

    calls = []

    async def original(*args):
        calls.append(args)
        if len(calls) == 1:
            return Response(401, challenge())
        if blocked_phase == "request":
            await asyncio.Event().wait()
        return SimpleNamespace(status=401, content=BlockedContent())

    monkeypatch.setattr(
        module, "asyncio", SimpleNamespace(timeout=lambda _: asyncio.timeout(0))
    )
    server = Server([])
    with pytest.raises(OAuthError, match="timed out"):
        await module.approval_sender(
            original,
            "https://auth.example.com",
            reset_cross_signing=True,
            clock=lambda: server.now,
            sleep=server.sleep,
        )("POST", _UPLOAD, json.dumps(_KEYS))
    assert len(calls) == 2


class _FakeStoreDatabase:
    """Recorder standing in for the SDK's leased SQLite store database."""

    def __init__(self) -> None:
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True


def _fabricated_oauth_session() -> Any:
    from mmrelay.matrix.oauth import OAuthSession

    return OAuthSession(
        homeserver="https://matrix.example.com",
        user_id="@bot:example.com",
        device_id="TEST-DEVICE",
        issuer="https://issuer.example.com",
        token_endpoint="https://issuer.example.com/token",
        revocation_endpoint="https://issuer.example.com/revoke",
        client_id="mmrelay-test-client",
        access_token="test-access-token",
        refresh_token="test-refresh-token",
        expires_at=9.0e9,
        refresh_at=8.0e9,
        scope="openid",
    )


async def _run_self_sign_device(
    tmp_path: Any,
    cross_signing: AsyncMock,
) -> tuple[Any, AsyncMock, _FakeStoreDatabase]:
    from types import SimpleNamespace

    from mmrelay.matrix.oauth_e2ee import self_sign_device
    from mmrelay.matrix.oauth_store import OAuthStore

    database = _FakeStoreDatabase()
    client = AsyncMock()
    client.restore_login = MagicMock()
    client.store = SimpleNamespace(database=database)
    client.homeserver = "https://matrix.example.com"

    with (
        patch(
            "mmrelay.matrix_utils._configure_e2ee",
            AsyncMock(return_value=(True, str(tmp_path / "store"))),
        ),
        patch(
            "mmrelay.matrix_utils._initialize_matrix_client",
            return_value=client,
        ),
        patch(
            "mmrelay.matrix_utils._maybe_upload_e2ee_keys",
            AsyncMock(return_value=None),
        ),
        patch(
            "mmrelay.matrix_utils._ensure_own_device_cross_signed",
            cross_signing,
        ),
        patch("mmrelay.matrix.oauth_e2ee.OAuthSessionManager", MagicMock()),
    ):
        session = _fabricated_oauth_session()
        store = OAuthStore(tmp_path / "oauth-credentials.json")
        result = await self_sign_device(session, store, {"matrix": {}})
    return result, client, database


@pytest.mark.asyncio
async def test_oauth_self_signing_releases_crypto_store(tmp_path) -> None:
    """Self-signing cleanup releases the crypto store after the provider close."""
    cross_signing = AsyncMock(return_value="already_signed")
    result, client, database = await _run_self_sign_device(tmp_path, cross_signing)

    assert result == "already_signed"
    assert database.closed
    client.close.assert_awaited_once()
    cross_signing.assert_awaited_once_with(
        client, reset_cross_signing=False, oauth_authenticated=True
    )


@pytest.mark.asyncio
async def test_oauth_self_signing_cancellation_still_releases_store(tmp_path) -> None:
    """Cancellation during self-signing propagates and still releases the store."""
    from types import SimpleNamespace

    from mmrelay.matrix.oauth_e2ee import self_sign_device
    from mmrelay.matrix.oauth_store import OAuthStore

    database = _FakeStoreDatabase()
    client = AsyncMock()
    client.restore_login = MagicMock()
    client.store = SimpleNamespace(database=database)
    client.homeserver = "https://matrix.example.com"
    cross_signing = AsyncMock(side_effect=asyncio.CancelledError())

    with (
        patch(
            "mmrelay.matrix_utils._configure_e2ee",
            AsyncMock(return_value=(True, str(tmp_path / "store"))),
        ),
        patch(
            "mmrelay.matrix_utils._initialize_matrix_client",
            return_value=client,
        ),
        patch(
            "mmrelay.matrix_utils._maybe_upload_e2ee_keys",
            AsyncMock(return_value=None),
        ),
        patch(
            "mmrelay.matrix_utils._ensure_own_device_cross_signed",
            cross_signing,
        ),
        patch("mmrelay.matrix.oauth_e2ee.OAuthSessionManager", MagicMock()),
    ):
        session = _fabricated_oauth_session()
        store = OAuthStore(tmp_path / "oauth-credentials.json")
        with pytest.raises(asyncio.CancelledError):
            await self_sign_device(session, store, {"matrix": {}})

    assert database.closed
    client.close.assert_awaited_once()
    cross_signing.assert_awaited_once_with(
        client, reset_cross_signing=False, oauth_authenticated=True
    )
