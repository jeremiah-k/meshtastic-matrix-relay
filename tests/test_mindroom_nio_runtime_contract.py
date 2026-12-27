"""Installed-provider contract tests for MMRelay's Matrix E2EE dependency."""

from __future__ import annotations

import subprocess  # nosec B404 - runs contract check script with hardcoded args in isolated mode
import sys
import textwrap
import tomllib
from pathlib import Path

from packaging.requirements import Requirement

from tests.constants import MINDROOM_STORE_VERSION
from tests.helpers import select_mindroom_requirements

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = ROOT / "pyproject.toml"


def _single_mindroom_requirement(
    dependencies: list[str], *, expected_extras: frozenset[str]
) -> Requirement:
    """
    Find the active `mindroom-nio` requirement matching the requested extras.

    Parameters:
        dependencies (list[str]): Dependency requirement strings to inspect.
        expected_extras (frozenset[str]): Extras that the matching requirement must specify.

    Returns:
        Requirement: The matching `mindroom-nio` requirement.
    """
    matches = [
        requirement
        for requirement in select_mindroom_requirements(dependencies)
        if frozenset(requirement.extras) == expected_extras
    ]

    assert len(matches) == 1, matches
    return matches[0]


def _exact_pin(requirement: Requirement) -> str:
    """Return an exact version pin and reject version ranges."""
    specifiers = list(requirement.specifier)
    assert len(specifiers) == 1, specifiers
    specifier = specifiers[0]
    assert specifier.operator == "=="
    return specifier.version


def _mindroom_pin() -> str:
    """
    Determine the pinned version shared by the base and E2EE `mindroom-nio` dependencies.

    Returns:
        str: The shared pinned `mindroom-nio` version.
    """
    with PYPROJECT.open("rb") as handle:
        project = tomllib.load(handle)["project"]

    base_requirement = _single_mindroom_requirement(
        project["dependencies"], expected_extras=frozenset()
    )
    e2e_requirement = _single_mindroom_requirement(
        project["optional-dependencies"]["e2e"],
        expected_extras=frozenset({"e2e"}),
    )

    base_version = _exact_pin(base_requirement)
    e2e_version = _exact_pin(e2e_requirement)
    assert e2e_version == base_version
    return base_version


def test_installed_mindroom_nio_exposes_mmrelay_e2ee_contract() -> None:
    """Exercise the real provider outside MMRelay's in-process dependency mocks."""

    expected_version = _mindroom_pin()
    script = textwrap.dedent(f"""
        from importlib import metadata
        from inspect import Parameter, iscoroutinefunction, signature

        import vodozemac
        from nio import AsyncClient, AsyncClientConfig
        from nio.api import Api
        from nio.crypto import ENCRYPTION_ENABLED
        from nio.crypto.cross_signing import CrossSigningIdentity
        from nio.store import MatrixStore, SqliteStore

        assert metadata.version("mindroom-nio") == {expected_version!r}
        try:
            metadata.version("matrix-nio")
        except metadata.PackageNotFoundError:
            pass
        else:
            raise AssertionError("matrix-nio and mindroom-nio must not be co-installed")

        assert ENCRYPTION_ENABLED is True
        assert vodozemac.__name__ == "vodozemac"
        assert SqliteStore is not None
        assert MatrixStore.store_version == {MINDROOM_STORE_VERSION!r}

        default_config = AsyncClientConfig()
        assert default_config.replace_rotated_device_keys is False
        config = AsyncClientConfig(
            encryption_enabled=True,
            store_sync_tokens=True,
            replace_rotated_device_keys=True,
        )
        assert config.encryption_enabled is True
        assert config.store_sync_tokens is True
        assert config.replace_rotated_device_keys is True
        for provider_config in (default_config, config):
            assert not hasattr(provider_config, "backfill_limited_timelines")
            assert not hasattr(provider_config, "backfill_persist_recovery")
            assert not hasattr(provider_config, "backfill_sliding_seed_rooms")

        ensure_parameters = signature(AsyncClient.ensure_cross_signing).parameters
        password = ensure_parameters["password"]
        assert password.kind in (Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY)
        assert password.default is None

        send_parameters = signature(AsyncClient.send).parameters
        for parameter in ("method", "path", "data", "headers"):
            assert parameter in send_parameters, parameter

        assert isinstance(AsyncClient.cross_signing_identity, property)
        assert iscoroutinefunction(AsyncClient.close)
        for capability in ("ensure_cross_signing", "stop_sync_forever"):
            assert callable(getattr(AsyncClient, capability, None)), capability

        upload_own_device_signature = getattr(
            AsyncClient, "_upload_own_device_signature", None
        )
        assert iscoroutinefunction(upload_own_device_signature)
        upload_parameters = signature(upload_own_device_signature).parameters
        assert "identity" in upload_parameters

        identity = CrossSigningIdentity.generate("@bot:example.org")
        self_signing = identity.self_signing_key_payload()
        signature_b64 = self_signing["signatures"][identity.user_id][
            f"ed25519:{{identity.master_public_key}}"
        ]
        unsigned = {{
            key: value
            for key, value in self_signing.items()
            if key not in ("signatures", "unsigned")
        }}
        message = Api.to_canonical_json(unsigned).encode("utf-8")
        public_key = vodozemac.Ed25519PublicKey.from_base64(
            identity.master_public_key
        )
        signature_value = vodozemac.Ed25519Signature.from_base64(signature_b64)
        public_key.verify_signature(message, signature_value)
        """)

    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )  # nosec B603

    assert result.returncode == 0, result.stderr or result.stdout


def test_installed_mindroom_nio_parses_attachment_room_state_evidence() -> None:
    """A real SDK, not the in-process nio mock, must supply the HTTP evidence."""
    expected_version = _mindroom_pin()
    script = textwrap.dedent(f"""
        import asyncio
        from importlib.metadata import version
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from nio import (
            AsyncClient, RoomGetStateEventError, RoomGetStateEventResponse,
            RoomSendResponse,
        )

        assert version("mindroom-nio") == {expected_version!r}
        room_id = "!room:example.org"

        async def check():
            client = AsyncClient("https://example.org", "@bot:example.org")
            try:
                for status in (404, 403, 500):
                    transport = SimpleNamespace(
                        status=status, content_type="application/json",
                        content_disposition=None,
                        json=AsyncMock(return_value={{
                            "errcode": "M_NOT_FOUND", "error": "not found",
                        }}),
                    )
                    result = await client.create_matrix_response(
                        RoomGetStateEventResponse, transport,
                        ("m.room.encryption", "", room_id),
                    )
                    assert isinstance(result, RoomGetStateEventError), result
                    assert result.room_id == room_id
                    assert result.status_code == "M_NOT_FOUND"
                    assert result.http_status == status
                    assert result.transport_response is transport

                transport = SimpleNamespace(
                    status=200, content_type="application/json",
                    content_disposition=None,
                    json=AsyncMock(return_value={{"event_id": "$image"}}),
                )
                result = await client.create_matrix_response(
                    RoomSendResponse, transport, (room_id,),
                )
                assert isinstance(result, RoomSendResponse), result
                assert result.room_id == room_id and result.event_id == "$image"
                assert result.transport_response.status == 200
            finally:
                await client.close()

        asyncio.run(check())
        """)
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )  # nosec B603
    assert result.returncode == 0, result.stderr or result.stdout


def test_real_login_error_keeps_http_status_separate() -> None:
    """A real SDK parse keeps the integer HTTP status distinct from the errcode."""
    expected_version = _mindroom_pin()
    script = textwrap.dedent(f"""
        import asyncio
        from importlib.metadata import version
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from nio import AsyncClient, LoginError, SyncError

        assert version("mindroom-nio") == {expected_version!r}

        async def check():
            client = AsyncClient("https://example.org", "@bot:example.org")
            try:
                transport = SimpleNamespace(
                    status=503, content_type="application/json",
                    content_disposition=None,
                    json=AsyncMock(return_value={{
                        "errcode": "M_FORBIDDEN", "error": "Invalid password",
                    }}),
                )
                login_error = await client.create_matrix_response(LoginError, transport)
                assert isinstance(login_error, LoginError), login_error
                assert login_error.status_code == "M_FORBIDDEN"
                assert type(login_error.http_status) is int
                assert login_error.http_status == 503
                assert login_error.transport_response is transport

                sync_error = await client.create_matrix_response(SyncError, transport)
                assert isinstance(sync_error, SyncError), sync_error
                assert sync_error.status_code == "M_FORBIDDEN"
                assert sync_error.http_status == 503

                from mmrelay.matrix.response import http_status, matrix_errcode
                assert http_status(login_error) == 503
                assert matrix_errcode(login_error) == "M_FORBIDDEN"
                assert http_status(sync_error) == 503
                assert matrix_errcode(sync_error) == "M_FORBIDDEN"
            finally:
                await client.close()

        asyncio.run(check())
        """)
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )  # nosec B603
    assert result.returncode == 0, result.stderr or result.stdout


def test_real_logout_responses_carry_http_status_evidence() -> None:
    """A real SDK parse must separate logout HTTP status from the errcode."""
    expected_version = _mindroom_pin()
    script = textwrap.dedent(f"""
        import asyncio
        from importlib.metadata import version
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from nio import AsyncClient, LogoutError, LogoutResponse

        assert version("mindroom-nio") == {expected_version!r}

        async def check():
            client = AsyncClient("https://example.org", "@bot:example.org")
            try:
                success_transport = SimpleNamespace(
                    status=200, content_type="application/json",
                    content_disposition=None,
                    json=AsyncMock(return_value={{}},),
                )
                logout_ok = await client.create_matrix_response(
                    LogoutResponse, success_transport,
                )
                assert isinstance(logout_ok, LogoutResponse), logout_ok
                assert logout_ok.transport_response.status == 200

                unknown_token_transport = SimpleNamespace(
                    status=401, content_type="application/json",
                    content_disposition=None,
                    json=AsyncMock(return_value={{
                        "errcode": "M_UNKNOWN_TOKEN", "error": "Unknown token",
                    }},),
                )
                logout_401 = await client.create_matrix_response(
                    LogoutError, unknown_token_transport,
                )
                assert isinstance(logout_401, LogoutError), logout_401
                assert logout_401.status_code == "M_UNKNOWN_TOKEN"
                assert type(logout_401.http_status) is int
                assert logout_401.http_status == 401
                assert logout_401.soft_logout is False
                assert logout_401.transport_response is unknown_token_transport

                proxy_transport = SimpleNamespace(
                    status=503, content_type="application/json",
                    content_disposition=None,
                    json=AsyncMock(return_value={{
                        "errcode": "M_UNKNOWN_TOKEN", "error": "Unknown token",
                    }},),
                )
                logout_503 = await client.create_matrix_response(
                    LogoutError, proxy_transport,
                )
                assert isinstance(logout_503, LogoutError), logout_503
                assert logout_503.status_code == "M_UNKNOWN_TOKEN"
                assert logout_503.http_status == 503

                from mmrelay.matrix.response import http_status, matrix_errcode
                assert http_status(logout_ok) == 200
                assert http_status(logout_401) == 401
                assert matrix_errcode(logout_401) == "M_UNKNOWN_TOKEN"
                assert http_status(logout_503) == 503
                assert matrix_errcode(logout_503) == "M_UNKNOWN_TOKEN"
            finally:
                await client.close()

        asyncio.run(check())
        """)
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )  # nosec B603
    assert result.returncode == 0, result.stderr or result.stdout


def test_installed_mindroom_nio_parses_upload_confirmation_shapes() -> None:
    """The real upload parser carries the exact evidence the URI gate consumes.

    ``AsyncClient.create_matrix_response`` builds the upload answer through
    ``UploadResponse.from_dict`` and the transport reply: a schema-valid
    success body parses as an ``UploadResponse`` regardless of the HTTP
    status, with the status only on ``transport_response`` and no explicit
    ``http_status`` on success, while an error-shaped body over 503 parses
    as an ``UploadError`` stamped with the transport status. The same run
    parses successful 200 and success-shaped 503 send bodies, so
    ``accepted_upload_uri`` must accept the confirmed upload and refuse the
    success-shaped 503 one, and ``accepted_event_id`` must do the same for
    the sends — never fake-only parsing evidence.
    """
    expected_version = _mindroom_pin()
    script = textwrap.dedent(f"""
        import asyncio
        from importlib.metadata import version
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from nio import AsyncClient, RoomSendResponse, UploadError, UploadResponse

        import mmrelay.matrix_utils  # facade must load before matrix.outbound

        assert version("mindroom-nio") == {expected_version!r}

        async def check():
            client = AsyncClient("https://example.org", "@bot:example.org")
            try:
                room_id = "!room:example.org"

                def transport(status, body):
                    return SimpleNamespace(
                        status=status,
                        content_type="application/json",
                        content_disposition=None,
                        json=AsyncMock(return_value=dict(body)),
                    )

                upload_ok = await client.create_matrix_response(
                    UploadResponse,
                    transport(200, {{"content_uri": "mxc://[2001:db8::1]:8448/AbC_123"}}),
                )
                assert isinstance(upload_ok, UploadResponse), upload_ok
                assert upload_ok.content_uri == "mxc://[2001:db8::1]:8448/AbC_123"
                assert upload_ok.transport_response.status == 200
                assert getattr(upload_ok, "http_status", None) is None

                upload_shaped = await client.create_matrix_response(
                    UploadResponse,
                    transport(503, {{"content_uri": "mxc://example.org/AbC_123"}}),
                )
                assert isinstance(upload_shaped, UploadResponse), upload_shaped
                assert upload_shaped.transport_response.status == 503

                upload_err = await client.create_matrix_response(
                    UploadResponse,
                    transport(
                        503,
                        {{"errcode": "M_UNKNOWN", "error": "storage unavailable"}},
                    ),
                )
                assert isinstance(upload_err, UploadError), upload_err
                assert upload_err.http_status == 503
                assert upload_err.status_code == "M_UNKNOWN"

                send_ok = await client.create_matrix_response(
                    RoomSendResponse,
                    transport(200, {{"event_id": "$confirmed"}}),
                    (room_id,),
                )
                assert isinstance(send_ok, RoomSendResponse), send_ok
                assert send_ok.event_id == "$confirmed"
                assert send_ok.room_id == room_id

                send_shaped = await client.create_matrix_response(
                    RoomSendResponse,
                    transport(503, {{"event_id": "$confirmed"}}),
                    (room_id,),
                )
                assert isinstance(send_shaped, RoomSendResponse), send_shaped
                assert send_shaped.transport_response.status == 503

                from mmrelay.matrix.outbound import (
                    accepted_event_id,
                    accepted_upload_uri,
                )
                assert (
                    accepted_upload_uri(upload_ok)
                    == "mxc://[2001:db8::1]:8448/AbC_123"
                )
                assert accepted_upload_uri(upload_shaped) is None
                assert accepted_upload_uri(upload_err) is None
                assert accepted_event_id(send_ok, room_id) == "$confirmed"
                assert accepted_event_id(send_shaped, room_id) is None
            finally:
                await client.close()

        asyncio.run(check())
        """)
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )  # nosec B603
    assert result.returncode == 0, result.stderr or result.stdout
