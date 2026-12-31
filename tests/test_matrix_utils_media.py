import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientConnectionError
from nio import (
    RoomGetStateEventError,
    RoomSendError,
    RoomSendResponse,
    UploadResponse,
)

import mmrelay.matrix_utils
from mmrelay.constants.domain import MATRIX_EVENT_TYPE_ROOM_MESSAGE
from mmrelay.matrix_utils import (
    ImageUploadError,
    send_image,
    send_room_image,
    upload_image,
)

pytestmark = pytest.mark.usefixtures("reset_matrix_utils_globals")


def upload_with(content_uri, status):
    """Build an upload response carrying the SDK's transport-reply evidence."""
    response = UploadResponse(content_uri)
    response.transport_response = SimpleNamespace(status=status)
    return response


def absent_encryption_event(room_id):
    """Build the room-specific 404 produced by the SDK for absent state."""
    response = RoomGetStateEventError.from_dict(
        {"errcode": "M_NOT_FOUND", "error": "Event not found"}, room_id
    )
    response.http_status = 404
    return response


def confirmed_send(room_id, event_id="$sent", status=200):
    response = RoomSendResponse(event_id, room_id)
    response.transport_response = SimpleNamespace(status=status)
    return response


def setup_plain_room(client, room_id):
    client.rooms = {room_id: SimpleNamespace(encrypted=False)}
    client.room_get_state_event = AsyncMock(
        return_value=absent_encryption_event(room_id)
    )
    mmrelay.matrix_utils.matrix_client = client


@pytest.mark.asyncio
async def test_send_room_image_raises_on_room_send_error():
    mock_client = MagicMock()
    error_resp = RoomSendError(message="forbidden", status_code="M_FORBIDDEN")
    mock_client.room_send = AsyncMock(return_value=error_resp)
    setup_plain_room(mock_client, "!room:matrix.org")

    mock_upload = upload_with("mxc://example.com/test", 200)
    mock_upload.encryption_info = None

    with pytest.raises(ImageUploadError, match="forbidden") as exc:
        await send_room_image(mock_client, "!room:matrix.org", mock_upload, "test.png")
    assert exc.value.upload_response is error_resp
    assert exc.value.upload_response.status_code == "M_FORBIDDEN"
    mock_client.room_send.assert_awaited_once()


@patch("mmrelay.matrix_utils.io.BytesIO")
async def test_upload_image(mock_bytesio):
    """
    Test that the `upload_image` function correctly uploads an image to Matrix and returns the upload response.
    This test mocks the PIL Image object, a BytesIO buffer, and the Matrix client to verify that the image is saved, uploaded, and the expected response is returned.
    """
    from PIL import Image

    # Mock PIL Image
    mock_image = MagicMock(spec=Image.Image)
    mock_buffer = MagicMock()
    mock_bytesio.return_value = mock_buffer
    mock_buffer.getvalue.return_value = b"fake_image_data"

    # Mock Matrix client - use MagicMock to prevent coroutine warnings
    mock_client = MagicMock()
    mock_client.upload = AsyncMock()
    mock_upload_response = upload_with("mxc://matrix.org/test123", 200)
    mock_client.upload.return_value = (mock_upload_response, None)

    result = await upload_image(mock_client, mock_image, "test.png")

    # Verify image was saved and uploaded
    mock_image.save.assert_called_once()
    mock_client.upload.assert_called_once()
    assert result == mock_upload_response


async def test_send_room_image():
    """
    Test that an uploaded image is correctly sent to a Matrix room using the provided client and upload response.
    """
    # Use MagicMock to prevent coroutine warnings
    mock_client = MagicMock()
    mock_client.room_send = AsyncMock(return_value=confirmed_send("!room:matrix.org"))
    setup_plain_room(mock_client, "!room:matrix.org")
    mock_upload_response = upload_with("mxc://matrix.org/test123", 200)
    mock_upload_response.encryption_info = None

    await send_room_image(
        mock_client, "!room:matrix.org", mock_upload_response, "test.png"
    )

    # Verify room_send was called with correct parameters
    mock_client.room_send.assert_called_once()
    call_args = mock_client.room_send.call_args
    assert call_args[1]["room_id"] == "!room:matrix.org"
    assert call_args[1]["message_type"] == MATRIX_EVENT_TYPE_ROOM_MESSAGE
    content = call_args[1]["content"]
    assert content["msgtype"] == "m.image"
    assert content["url"] == "mxc://matrix.org/test123"
    assert content["body"] == "test.png"
    assert content["info"]["mimetype"] == "image/png"


async def test_send_room_image_raises_on_missing_content_uri():
    """
    Ensure send_room_image raises a clear error when upload_response lacks a content_uri.
    """
    mock_client = MagicMock()
    mock_client.room_send = AsyncMock()
    mock_upload_response = MagicMock()
    mock_upload_response.content_uri = None
    mock_upload_response.encryption_info = None

    with pytest.raises(ImageUploadError):
        await send_room_image(
            mock_client, "!room:matrix.org", mock_upload_response, "test.png"
        )


async def test_send_room_image_with_reply_to_event_id():
    """
    Test that send_room_image includes m.relates_to in-reply-to when reply_to_event_id is provided.
    """
    mock_client = MagicMock()
    mock_client.room_send = AsyncMock(return_value=confirmed_send("!room:matrix.org"))
    setup_plain_room(mock_client, "!room:matrix.org")
    mock_upload_response = upload_with("mxc://matrix.org/test123", 200)
    mock_upload_response.encryption_info = None

    await send_room_image(
        mock_client,
        "!room:matrix.org",
        mock_upload_response,
        "test.png",
        reply_to_event_id="$event",
    )

    mock_client.room_send.assert_called_once()
    call_args = mock_client.room_send.call_args
    assert call_args[1]["room_id"] == "!room:matrix.org"
    assert call_args[1]["message_type"] == MATRIX_EVENT_TYPE_ROOM_MESSAGE
    content = call_args[1]["content"]
    assert content["msgtype"] == "m.image"
    assert content["url"] == "mxc://matrix.org/test123"
    assert content["body"] == "test.png"
    assert content["info"]["mimetype"] == "image/png"
    assert content["m.relates_to"] == {"m.in_reply_to": {"event_id": "$event"}}


async def test_send_image():
    """
    Test that send_image combines upload_image and send_room_image correctly.
    """
    mock_client = MagicMock()
    mock_client.room_send = AsyncMock()
    mock_client.rooms = {"!room:matrix.org": SimpleNamespace(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_image = MagicMock()
    mock_upload_response = MagicMock()
    mock_upload_response.content_uri = "mxc://matrix.org/test123"
    mock_upload_response.encryption_info = None

    with patch(
        "mmrelay.matrix_utils.upload_image", return_value=mock_upload_response
    ) as mock_upload:
        with patch(
            "mmrelay.matrix_utils.send_room_image", return_value=None
        ) as mock_send:
            await send_image(mock_client, "!room:matrix.org", mock_image, "test.png")

            # Verify upload_image was called with correct parameters
            mock_upload.assert_awaited_once_with(
                client=mock_client,
                image=mock_image,
                filename="test.png",
                encrypt=False,
            )

            # Verify send_room_image was called with correct parameters
            mock_send.assert_awaited_once_with(
                mock_client,
                "!room:matrix.org",
                upload_response=mock_upload_response,
                filename="test.png",
                reply_to_event_id=None,
                encryption_info=None,
            )


async def test_upload_image_sets_content_type_and_uses_filename():
    """Upload should honor detected image content type from filename."""
    uploaded = {}

    class FakeImage:
        def save(self, buffer, _format=None, **kwargs):
            """
            Write JPEG-encoded image data into a binary writable buffer.

            Parameters:
                buffer: A binary writable file-like object that will receive the image bytes.
                _format: Optional image format hint; accepted but not used by this implementation.
            """
            _format = kwargs.get("format", _format)
            buffer.write(b"jpgbytes")

    async def fake_upload(
        _file_obj, content_type=None, filename=None, filesize=None, encrypt=False
    ):
        """
        Simulate a file upload for tests and record the provided metadata.

        Records the provided content_type, filename, and filesize into the shared `uploaded` mapping
        and sets the same attributes on `mock_upload_response` to emulate an upload result.

        Parameters:
            _file_obj: The file-like object to "upload" (ignored by this fake).
            content_type (str|None): MIME type to assign to the upload result.
            filename (str|None): Filename to assign to the upload result.
            filesize (int|None): File size in bytes to assign to the upload result.
            encrypt (bool): Whether the upload bytes were requested encrypted.

        Returns:
            tuple: `(upload_response, None)` where `upload_response` has `content_type`, `filename`,
            and `filesize` attributes set to the provided values.
        """
        uploaded["content_type"] = content_type
        uploaded["filename"] = filename
        uploaded["filesize"] = filesize
        uploaded["encrypt"] = encrypt
        mock_upload_response.content_type = content_type
        mock_upload_response.filename = filename
        mock_upload_response.filesize = filesize
        return mock_upload_response, None

    mock_client = MagicMock()
    mock_upload_response = upload_with("mxc://example.org/photo", 200)
    mock_client.upload = AsyncMock(side_effect=fake_upload)

    result = await upload_image(mock_client, FakeImage(), "photo.jpg")  # type: ignore[arg-type]

    assert result == mock_upload_response
    assert mock_upload_response.content_type == "image/jpeg"
    assert mock_upload_response.filename == "photo.jpg"
    assert mock_upload_response.filesize == len(b"jpgbytes")


async def test_upload_image_fallbacks_to_png_on_save_error():
    """Upload should fall back to PNG and set content_type accordingly when initial save fails."""
    calls = []

    class FakeImage:
        def __init__(self):
            """
            Initialize the instance and mark it as the first-run.

            Sets the internal `_first` attribute to True to indicate the instance has not
            performed its primary action yet.
            """
            self._first = True

        def save(self, buffer, _format=None, **kwargs):
            """
            Write image data into a binary buffer; on the first call this implementation raises a ValueError, thereafter it writes PNG bytes.

            Parameters:
                buffer: A binary file-like object with a write(bytes) method that will receive the image data.
                _format (str | None): Optional format hint (ignored by this implementation).

            Raises:
                ValueError: If this is the first invocation and the instance's `_first` flag is set.
            """
            _format = kwargs.get("format", _format)
            calls.append(_format)
            if self._first:
                self._first = False
                raise ValueError("bad format")
            buffer.write(b"pngbytes")

    uploaded = {}

    async def fake_upload(
        _file_obj, content_type=None, filename=None, filesize=None, encrypt=False
    ):
        """
        Test helper that simulates uploading a file and records upload metadata.

        Parameters:
            _file_obj: Ignored file-like object (kept for signature compatibility).
            content_type (str | None): MIME type recorded to the shared `uploaded` mapping.
            filename (str | None): Filename recorded to the shared `uploaded` mapping.
            filesize (int | None): File size recorded to the shared `uploaded` mapping.
            encrypt (bool): Whether the upload bytes were requested encrypted.

        Returns:
            tuple: A pair (upload_result, content_uri) where `upload_result` is an empty
            SimpleNamespace placeholder and `content_uri` is `None`.
        """
        uploaded["content_type"] = content_type
        uploaded["filename"] = filename
        uploaded["filesize"] = filesize
        uploaded["encrypt"] = encrypt
        return SimpleNamespace(), None

    mock_client = MagicMock()
    mock_client.upload = AsyncMock(side_effect=fake_upload)

    await upload_image(mock_client, FakeImage(), "photo.webp")  # type: ignore[arg-type]

    # First attempt uses WEBP, then PNG fallback
    assert calls == ["WEBP", "PNG"]
    assert uploaded["content_type"] == "image/png"
    assert uploaded["filename"] == "photo.webp"
    assert uploaded["filesize"] == len(b"pngbytes")


async def test_upload_image_fallbacks_to_png_on_oserror():
    """Upload should fall back to PNG when Pillow raises OSError (e.g., RGBA as JPEG)."""
    calls = []

    class FakeImage:
        def __init__(self):
            """
            Initialize the instance and mark it as the first-run.

            Sets the internal `_first` attribute to True to indicate the instance has not
            performed its primary action yet.
            """
            self._first = True

        def save(self, buffer, _format=None, **kwargs):
            """
            Write image data into a binary buffer; on the first call this implementation raises OSError, thereafter it writes PNG bytes.

            Parameters:
                buffer: A binary file-like object with a write(bytes) method that will receive the image data.
                _format (str | None): Optional format hint (ignored by this implementation).

            Raises:
                OSError: If this is the first invocation and the instance's `_first` flag is set.
            """
            _format = kwargs.get("format", _format)
            calls.append(_format)
            if self._first:
                self._first = False
                raise OSError("cannot write mode RGBA as JPEG")
            buffer.write(b"pngbytes")

    uploaded = {}

    async def fake_upload(
        _file_obj, content_type=None, filename=None, filesize=None, encrypt=False
    ):
        """
        Test helper that simulates uploading a file and records upload metadata.

        Parameters:
            _file_obj: Ignored file-like object (kept for signature compatibility).
            content_type (str | None): MIME type recorded to the shared `uploaded` mapping.
            filename (str | None): Filename recorded to the shared `uploaded` mapping.
            filesize (int | None): File size recorded to the shared `uploaded` mapping.
            encrypt (bool): Whether the upload bytes were requested encrypted.

        Returns:
            tuple: A pair (upload_result, content_uri) where `upload_result` is an empty
            SimpleNamespace placeholder and `content_uri` is `None`.
        """
        uploaded["content_type"] = content_type
        uploaded["filename"] = filename
        uploaded["filesize"] = filesize
        uploaded["encrypt"] = encrypt
        return SimpleNamespace(), None

    mock_client = MagicMock()
    mock_client.upload = AsyncMock(side_effect=fake_upload)

    await upload_image(mock_client, FakeImage(), "photo.jpg")  # type: ignore[arg-type]

    # First attempt uses JPEG, then PNG fallback
    assert calls == ["JPEG", "PNG"]
    assert uploaded["content_type"] == "image/png"
    assert uploaded["filename"] == "photo.jpg"
    assert uploaded["filesize"] == len(b"pngbytes")


async def test_upload_image_defaults_to_png_when_mimetype_unknown():
    """Unknown extensions should default to image/png even when save succeeds."""

    class FakeImage:
        def save(self, buffer, _format=None, **kwargs):
            """
            Write a default placeholder byte sequence into the provided writable binary buffer.

            Parameters:
                buffer: A writable binary file-like object with a write(bytes) method; receives the placeholder bytes.
                _format (str, optional): Ignored by this implementation.
            """
            _format = kwargs.get("format", _format)
            buffer.write(b"defaultbytes")

    uploaded = {}

    async def fake_upload(
        _file_obj, content_type=None, filename=None, filesize=None, encrypt=False
    ):
        """
        Test helper that simulates uploading a file and records upload metadata.

        Parameters:
            _file_obj: Ignored file-like object (kept for signature compatibility).
            content_type (str | None): MIME type recorded to the shared `uploaded` mapping.
            filename (str | None): Filename recorded to the shared `uploaded` mapping.
            filesize (int | None): File size recorded to the shared `uploaded` mapping.
            encrypt (bool): Whether the upload bytes were requested encrypted.

        Returns:
            tuple: A pair (upload_result, content_uri) where `upload_result` is an empty
            SimpleNamespace placeholder and `content_uri` is `None`.
        """
        uploaded["content_type"] = content_type
        uploaded["filename"] = filename
        uploaded["filesize"] = filesize
        uploaded["encrypt"] = encrypt
        return SimpleNamespace(), None

    mock_client = MagicMock()
    mock_client.upload = AsyncMock(side_effect=fake_upload)

    await upload_image(mock_client, FakeImage(), "noext")  # type: ignore[arg-type]

    assert uploaded["content_type"] == "image/png"
    assert uploaded["filename"] == "noext"
    assert uploaded["filesize"] == len(b"defaultbytes")


async def test_upload_image_returns_upload_error_on_network_exception():
    """Network errors during upload should be wrapped in UploadError with a safe status_code."""

    class FakeImage:
        def save(self, buffer, _format=None, **kwargs):
            buffer.write(b"pngbytes")

        # Make it compatible with PIL.Image type checking
        @property
        def format(self):
            return "PNG"

    mock_client = MagicMock()
    mock_client.upload = AsyncMock(side_effect=asyncio.TimeoutError("boom"))

    class LocalUploadError:
        def __init__(
            self, message, status_code=None, retry_after_ms=None, soft_logout=False
        ):
            self.message = message
            self.status_code = status_code
            self.retry_after_ms = retry_after_ms
            self.soft_logout = soft_logout

    result = await upload_image(
        mock_client,
        FakeImage(),  # type: ignore[arg-type]
        "photo.png",
    )

    assert hasattr(result, "message")
    assert hasattr(result, "status_code")
    assert result.message == "boom"  # type: ignore[attr-defined]
    assert result.status_code is None  # type: ignore[attr-defined]
    mock_client.upload.assert_awaited_once()


class FakePngImage:
    """Minimal stand-in for a Pillow image that encodes as PNG bytes."""

    def save(self, buffer, _format=None, **kwargs):
        """
        Write a placeholder PNG byte sequence into the provided writable binary buffer.
        """
        _format = kwargs.get("format", _format)
        assert _format == "PNG"
        buffer.write(b"pngbytes")


_ENCRYPTION_INFO = {
    "v": "v2",
    "key": {
        "k": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
        "ext": True,
        "kty": "oct",
        "alg": "A256CTR",
        "key_ops": ["encrypt", "decrypt"],
    },
    "iv": "AAAAAAAAAAAAAAAAAAAAAA",
    "hashes": {"sha256": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"},
}

_INCOMPLETE_ENCRYPTION_INFO = [
    {},
    {"v": "v2"},
    {"key": {"k": "example-key-material", "ext": True, "kty": "oct"}},
    {"iv": "example-iv"},
    {"hashes": {"sha256": "example-hash"}},
    {
        "v": "v2",
        "key": {"ext": True, "kty": "oct"},
        "iv": "example-iv",
        "hashes": {"sha256": "example-hash"},
    },
    {
        "v": "",
        "key": {"k": "example-key-material"},
        "iv": "example-iv",
        "hashes": {"sha256": "example-hash"},
    },
    {
        "v": "v2",
        "key": {"k": ""},
        "iv": "example-iv",
        "hashes": {"sha256": "example-hash"},
    },
    {
        "v": "v2",
        "key": {"k": "example-key-material"},
        "iv": "",
        "hashes": {"sha256": "example-hash"},
    },
    {
        "v": "v2",
        "key": {"k": "example-key-material"},
        "iv": "example-iv",
        "hashes": {"sha256": ""},
    },
    {
        "v": "v2",
        "key": {"k": "example-key-material"},
        "iv": "example-iv",
        "hashes": {},
    },
]


def _encrypted_room_client(upload_result, encryption=None):
    """
    Build a fake Matrix client whose target room reports itself as encrypted
    and register it as the active client for send_image's policy checks.
    """
    client = MagicMock()
    client.rooms = {"!room:example.org": SimpleNamespace(encrypted=True)}
    client.e2ee_enabled = True
    client.olm = object()
    client.upload = AsyncMock(return_value=(upload_result, encryption))
    client.room_send = AsyncMock(return_value=confirmed_send("!room:example.org"))
    mmrelay.matrix_utils.matrix_client = client
    return client


def _plain_room_client(upload_result, encryption=None, *, encrypted=False):
    """
    Build a fake Matrix client whose target room reports itself as unencrypted
    and register it as the active client for send_image's policy checks.
    """
    client = _encrypted_room_client(upload_result, encryption)
    client.rooms = {"!room:example.org": SimpleNamespace(encrypted=encrypted)}
    client.room_get_state_event = AsyncMock(
        return_value=absent_encryption_event("!room:example.org")
    )
    return client


async def test_send_image_encrypted_room_sends_file_content_without_plain_url():
    """
    In an encrypted room, send_image uploads with encryption and sends an m.image
    carrying the encryption metadata in a `file` object, with no top-level `url`.
    """
    upload_response = upload_with("mxc://example.org/encrypted", 200)
    client = _encrypted_room_client(upload_response, dict(_ENCRYPTION_INFO))

    await send_image(client, "!room:example.org", FakePngImage(), "location.png")

    client.upload.assert_awaited_once()
    upload_kwargs = client.upload.await_args.kwargs
    assert upload_kwargs["encrypt"] is True
    assert upload_kwargs["filename"] == "location.png"

    client.room_send.assert_awaited_once()
    content = client.room_send.await_args.kwargs["content"]
    assert content["msgtype"] == "m.image"
    assert content["body"] == "location.png"
    assert content["file"]["url"] == "mxc://example.org/encrypted"
    for key, value in _ENCRYPTION_INFO.items():
        assert content["file"][key] == value
    assert "url" not in content
    assert content["info"]["mimetype"] == "image/png"


@pytest.mark.parametrize(
    "fallback, expected", [(False, "image/jpeg"), (True, "image/png")]
)
async def test_encrypted_attachment_uses_actual_encoded_mimetype(fallback, expected):
    class EncodedImage:
        def save(self, buffer, format):
            if format == "JPEG" and fallback:
                buffer.write(b"partial")
                raise OSError("JPEG encoder failed")
            buffer.write(b"png" if format == "PNG" else b"jpeg")

    upload_response = upload_with("mxc://example.org/encrypted", 200)
    client = _encrypted_room_client(upload_response, dict(_ENCRYPTION_INFO))
    await send_image(client, "!room:example.org", EncodedImage(), "photo.jpg")
    assert client.upload.await_args.kwargs["content_type"] == expected
    assert client.upload.await_args.args[0].getvalue() == (
        b"png" if fallback else b"jpeg"
    )
    assert client.room_send.await_args.kwargs["content"]["info"]["mimetype"] == expected


async def test_send_image_encrypted_room_reply_still_relates_to_event():
    """
    Encrypted attachments keep the in-reply-to relation alongside the `file` object.
    """
    upload_response = upload_with("mxc://example.org/encrypted", 200)
    client = _encrypted_room_client(upload_response, dict(_ENCRYPTION_INFO))

    await send_image(
        client,
        "!room:example.org",
        FakePngImage(),
        "location.png",
        reply_to_event_id="$triggering",
    )

    content = client.room_send.await_args.kwargs["content"]
    assert content["file"]["url"] == "mxc://example.org/encrypted"
    assert content["m.relates_to"] == {"m.in_reply_to": {"event_id": "$triggering"}}


async def test_send_image_encrypted_room_upload_error_never_sends_plain_url():
    """
    A failed upload in an encrypted room raises instead of sending any event.
    """
    upload_error = SimpleNamespace(message="upload rejected", status_code=500)
    client = _encrypted_room_client(upload_error, None)

    with pytest.raises(ImageUploadError):
        await send_image(client, "!room:example.org", FakePngImage(), "location.png")

    client.room_send.assert_not_awaited()


async def test_send_image_encrypted_room_missing_encryption_info_fails_closed():
    """
    A ciphertext-less upload result in an encrypted room must not fall back to a
    plaintext `url` event.
    """
    upload_response = SimpleNamespace(content_uri="mxc://example.org/plaintext")
    client = _encrypted_room_client(upload_response, None)

    with pytest.raises(ImageUploadError):
        await send_image(client, "!room:example.org", FakePngImage(), "location.png")

    client.room_send.assert_not_awaited()
    assert client.upload.await_args.kwargs["encrypt"] is True


@pytest.mark.parametrize("incomplete_info", _INCOMPLETE_ENCRYPTION_INFO)
async def test_send_image_encrypted_room_refuses_incomplete_decryption_metadata(
    incomplete_info,
):
    """
    Metadata that is missing any field a client needs to decrypt must not be
    sent in an encrypted room as if it were usable.
    """
    upload_response = SimpleNamespace(content_uri="mxc://example.org/encrypted")
    client = _encrypted_room_client(upload_response, dict(incomplete_info))

    with pytest.raises(ImageUploadError):
        await send_image(client, "!room:example.org", FakePngImage(), "location.png")

    client.room_send.assert_not_awaited()


async def test_send_image_unencrypted_room_keeps_plaintext_url():
    """
    A confirmed-unencrypted room keeps the plaintext upload and `url` event shape.
    """
    upload_response = upload_with("mxc://example.org/plain", 200)
    client = _plain_room_client(upload_response)

    await send_image(client, "!room:example.org", FakePngImage(), "location.png")

    client.upload.assert_awaited_once()
    assert client.upload.await_args.kwargs["encrypt"] is False

    content = client.room_send.await_args.kwargs["content"]
    assert content["url"] == "mxc://example.org/plain"
    assert "file" not in content
    assert content["info"]["mimetype"] == "image/png"


async def test_send_image_unknown_encryption_state_fails_before_upload():
    """
    A non-boolean cached room encryption state refuses the send before any bytes leave.
    """
    client = _encrypted_room_client(SimpleNamespace(content_uri="mxc://x"))
    client.rooms = {"!room:example.org": SimpleNamespace(encrypted="maybe")}

    with pytest.raises(ImageUploadError):
        await send_image(client, "!room:example.org", FakePngImage(), "location.png")

    client.upload.assert_not_awaited()
    client.room_send.assert_not_awaited()


async def test_send_image_missing_room_is_proven_plaintext_before_upload():
    """A room joined before the first sync is proven plaintext by its typed state answer."""
    upload_response = upload_with("mxc://example.org/plain", 200)
    client = _plain_room_client(upload_response)
    client.rooms = {}

    await send_image(client, "!room:example.org", FakePngImage(), "location.png")

    client.room_get_state_event.assert_awaited_with(
        "!room:example.org", "m.room.encryption"
    )
    assert client.room_get_state_event.await_count == 2
    client.upload.assert_awaited_once()
    assert client.upload.await_args.kwargs["encrypt"] is False
    client.room_send.assert_awaited_once()


async def test_send_image_missing_room_unproven_state_fails_before_upload():
    """A missing room whose state read proves nothing still refuses before upload."""
    upload_response = upload_with("mxc://example.org/plain", 200)
    client = _plain_room_client(upload_response)
    client.rooms = {}
    client.room_get_state_event = AsyncMock(return_value=None)

    with pytest.raises(ImageUploadError):
        await send_image(client, "!room:example.org", FakePngImage(), "location.png")

    client.upload.assert_not_awaited()
    client.room_send.assert_not_awaited()


async def test_send_image_refuses_room_state_from_non_active_client():
    """
    A client other than the active one cannot vouch for a plain-room
    decision, even when its rooms report the flag as a bool.
    """
    stranger = MagicMock()
    stranger.rooms = {"!room:example.org": SimpleNamespace(encrypted=False)}
    stranger.upload = AsyncMock(
        return_value=SimpleNamespace(content_uri="mxc://example.org/plain")
    )
    stranger.room_send = AsyncMock(return_value=SimpleNamespace())
    mmrelay.matrix_utils.matrix_client = MagicMock()

    with pytest.raises(ImageUploadError):
        await send_image(stranger, "!room:example.org", FakePngImage(), "location.png")

    stranger.upload.assert_not_awaited()
    stranger.room_send.assert_not_awaited()


async def test_send_image_refuses_client_replaced_during_encrypted_upload():
    """
    A connection replaced while the upload was in flight cannot carry the
    send produced from its predecessor's state.
    """
    upload_response = upload_with("mxc://example.org/encrypted", 200)
    client = _encrypted_room_client(upload_response, dict(_ENCRYPTION_INFO))

    async def replace_active_client(*_args, **_kwargs):
        mmrelay.matrix_utils.matrix_client = MagicMock()
        return upload_response, dict(_ENCRYPTION_INFO)

    client.upload = replace_active_client

    with pytest.raises(ImageUploadError):
        await send_image(client, "!room:example.org", FakePngImage(), "location.png")

    client.room_send.assert_not_awaited()


async def test_send_image_refuses_room_that_turned_encrypted_before_send():
    """
    A room that turns encrypted while the plaintext upload is in flight must
    not receive the plaintext url event.
    """
    upload_response = upload_with("mxc://example.org/plain", 200)
    client = _plain_room_client(upload_response)
    room = client.rooms["!room:example.org"]

    async def encrypt_room_during_upload(*_args, **_kwargs):
        room.encrypted = True
        return upload_response, None

    client.upload = encrypt_room_during_upload

    with pytest.raises(ImageUploadError):
        await send_image(client, "!room:example.org", FakePngImage(), "location.png")

    client.room_send.assert_not_awaited()


async def test_send_image_refuses_room_state_lost_before_send():
    """
    Encrypted state that disappears from the active client while the plaintext
    proof now contradicts the encrypted attachment, so nothing is sent.
    """
    upload_response = upload_with("mxc://example.org/encrypted", 200)
    client = _encrypted_room_client(upload_response, dict(_ENCRYPTION_INFO))
    client.room_get_state_event = AsyncMock(
        return_value=absent_encryption_event("!room:example.org")
    )

    uploads: list[tuple[object, object]] = []

    async def drop_room_during_upload(*_args, **_kwargs):
        client.rooms.clear()
        uploaded = (upload_response, dict(_ENCRYPTION_INFO))
        uploads.append(uploaded)
        return uploaded

    client.upload = drop_room_during_upload

    with pytest.raises(ImageUploadError):
        await send_image(client, "!room:example.org", FakePngImage(), "location.png")

    assert len(uploads) == 1
    client.room_send.assert_not_awaited()


async def test_send_image_encrypted_room_send_failure_fails_closed():
    """
    A rejected room send in an encrypted room surfaces as an error and no
    further event leaves the relay.
    """
    upload_response = upload_with("mxc://example.org/encrypted", 200)
    client = _encrypted_room_client(upload_response, dict(_ENCRYPTION_INFO))
    client.room_send = AsyncMock(
        return_value=RoomSendError(message="denied", status_code="M_FORBIDDEN")
    )

    with pytest.raises(ImageUploadError):
        await send_image(client, "!room:example.org", FakePngImage(), "location.png")

    client.upload.assert_awaited_once()


async def test_send_room_image_encrypted_content_from_response_attribute():
    """
    send_room_image sends `file` content when the upload response carries
    encryption metadata, with no top-level `url`.
    """
    upload_response = upload_with("mxc://example.org/encrypted", 200)
    upload_response.encryption_info = dict(_ENCRYPTION_INFO)
    client = _encrypted_room_client(upload_response)

    await send_room_image(client, "!room:example.org", upload_response, "location.png")

    content = client.room_send.await_args.kwargs["content"]
    assert content["file"]["url"] == "mxc://example.org/encrypted"
    assert content["file"]["key"] == _ENCRYPTION_INFO["key"]
    assert "url" not in content
    assert content["info"]["mimetype"] == "image/png"
    assert client.room_send.await_args.kwargs["ignore_unverified_devices"] is True


@pytest.mark.parametrize("incomplete_info", _INCOMPLETE_ENCRYPTION_INFO)
async def test_send_room_image_refuses_incomplete_decryption_metadata(incomplete_info):
    """
    send_room_image refuses metadata that is present but missing fields a
    client needs to decrypt; the send is the last line before an
    undecryptable attachment event leaves the relay.
    """
    client = MagicMock()
    client.room_send = AsyncMock(return_value=SimpleNamespace())
    upload_response = SimpleNamespace(
        content_uri="mxc://example.org/encrypted",
        encryption_info=dict(incomplete_info),
    )

    with pytest.raises(ImageUploadError):
        await send_room_image(
            client, "!room:example.org", upload_response, "location.png"
        )

    client.room_send.assert_not_awaited()


async def test_upload_image_encrypt_true_attaches_encryption_info():
    """
    upload_image with encrypt=True forwards the flag and attaches the returned
    encryption metadata to the response.
    """
    client = MagicMock()
    upload_response = upload_with("mxc://example.org/encrypted", 200)
    client.upload = AsyncMock(return_value=(upload_response, dict(_ENCRYPTION_INFO)))

    result = await upload_image(client, FakePngImage(), "photo.png", encrypt=True)

    client.upload.assert_awaited_once()
    assert client.upload.await_args.kwargs["encrypt"] is True
    assert result.content_uri == "mxc://example.org/encrypted"
    assert result.encryption_info == _ENCRYPTION_INFO


async def test_upload_image_default_keeps_plaintext_contract():
    """
    upload_image without encrypt uploads plaintext bytes and attaches no
    encryption metadata.
    """
    client = MagicMock()
    upload_response = upload_with("mxc://example.org/plain", 200)
    client.upload = AsyncMock(return_value=(upload_response, None))

    result = await upload_image(client, FakePngImage(), "photo.png")

    assert client.upload.await_args.kwargs["encrypt"] is False
    assert result == upload_response
    assert getattr(result, "encryption_info", None) is None


async def test_upload_image_attaches_metadata_only_for_confirmed_uploads():
    """
    Upload metadata rides only on a confirmed upload: a typed response over
    a non-2xx transport status, or a 200 whose content URI is malformed,
    carries no mimetype or decryption metadata a caller could forward,
    while a confirmed 200 upload carries both.
    """
    client = MagicMock()
    unconfirmed = upload_with("mxc://example.org/encrypted", 503)
    client.upload = AsyncMock(return_value=(unconfirmed, dict(_ENCRYPTION_INFO)))

    result = await upload_image(client, FakePngImage(), "photo.png", encrypt=True)

    assert result is unconfirmed
    assert not hasattr(result, "image_mimetype")
    assert getattr(result, "encryption_info", None) is None

    malformed = upload_with("mxc://example.org/../evil", 200)
    client.upload = AsyncMock(return_value=(malformed, dict(_ENCRYPTION_INFO)))

    result = await upload_image(client, FakePngImage(), "photo.png", encrypt=True)

    assert result is malformed
    assert not hasattr(result, "image_mimetype")
    assert getattr(result, "encryption_info", None) is None

    confirmed = upload_with("mxc://example.org/encrypted", 200)
    client.upload = AsyncMock(return_value=(confirmed, dict(_ENCRYPTION_INFO)))

    result = await upload_image(client, FakePngImage(), "photo.png", encrypt=True)

    assert result.image_mimetype == "image/png"
    assert result.encryption_info == _ENCRYPTION_INFO


@pytest.mark.parametrize("metadata", ["not a dict", [], 42])
async def test_send_room_image_refuses_malformed_metadata(metadata):
    client = MagicMock()
    client.room_send = AsyncMock()
    response = SimpleNamespace(
        content_uri="mxc://example.org/ciphertext", encryption_info=metadata
    )
    with pytest.raises(ImageUploadError):
        await send_room_image(client, "!room:example.org", response)
    client.room_send.assert_not_awaited()


@pytest.mark.parametrize("state", [None, "wrong_status", "wrong_room", "present"])
async def test_plaintext_image_requires_confirmed_absence_of_encryption(state):
    client = _plain_room_client(SimpleNamespace(content_uri="mxc://example.org/plain"))
    response = absent_encryption_event("!room:example.org")
    if state == "wrong_status":
        response.http_status = 500
    elif state == "wrong_room":
        response.room_id = "!other:example.org"
    elif state == "present":
        response = SimpleNamespace(content={"algorithm": "m.megolm.v1.aes-sha2"})
    else:
        response = None
    client.room_get_state_event.return_value = response

    with pytest.raises(ImageUploadError):
        await send_image(client, "!room:example.org", FakePngImage())
    client.upload.assert_not_awaited()
    client.room_send.assert_not_awaited()


@pytest.mark.parametrize("change", ["encrypted", "replaced"])
async def test_image_encryption_rechecks_client_and_room_after_query(change):
    client = _plain_room_client(SimpleNamespace(content_uri="mxc://example.org/image"))
    client.e2ee_enabled = False

    async def query(*args):
        if change == "encrypted":
            client.rooms["!room:example.org"].encrypted = True
        else:
            mmrelay.matrix_utils.matrix_client = MagicMock()
        return absent_encryption_event("!room:example.org")

    client.room_get_state_event.side_effect = query
    with pytest.raises(ImageUploadError):
        await send_image(client, "!room:example.org", FakePngImage())
    client.upload.assert_not_awaited()
    client.room_send.assert_not_awaited()


async def test_plaintext_confirmation_wraps_transport_errors():
    client = _plain_room_client(SimpleNamespace(content_uri="mxc://example.org/image"))
    client.room_get_state_event.side_effect = ClientConnectionError(
        "homeserver disconnected"
    )

    with pytest.raises(ImageUploadError):
        await send_image(client, "!room:example.org", FakePngImage())
    client.upload.assert_not_awaited()
    client.room_send.assert_not_awaited()


@pytest.mark.parametrize("enabled, olm", [(False, object()), (True, None)])
async def test_encrypted_image_requires_working_crypto_before_upload(enabled, olm):
    client = _encrypted_room_client(
        SimpleNamespace(content_uri="mxc://example.org/image")
    )
    client.e2ee_enabled = enabled
    client.olm = olm
    with pytest.raises(ImageUploadError):
        await send_image(client, "!room:example.org", FakePngImage())
    client.upload.assert_not_awaited()
    client.room_send.assert_not_awaited()


async def test_plaintext_image_refuses_encrypted_upload_metadata():
    response = upload_with("mxc://example.org/image", 200)
    response.encryption_info = dict(_ENCRYPTION_INFO)
    client = _plain_room_client(response)
    with pytest.raises(ImageUploadError):
        await send_image(client, "!room:example.org", FakePngImage())
    client.room_send.assert_not_awaited()


@pytest.mark.parametrize(
    "response",
    [
        None,
        confirmed_send("!other:example.org"),
        confirmed_send("!room:example.org", event_id=""),
        confirmed_send("!room:example.org", status=500),
    ],
)
async def test_image_send_requires_delivery_confirmation(response):
    client = _plain_room_client(upload_with("mxc://example.org/image", 200))
    client.room_send.return_value = response
    with pytest.raises(ImageUploadError, match="not confirmed"):
        await send_image(client, "!room:example.org", FakePngImage())
    client.room_send.assert_awaited_once()


@pytest.mark.parametrize("explicit, transport", [(500, 200), (200, 503)])
async def test_image_send_rejects_contradictory_status(explicit, transport):
    """Explicit and transport statuses that disagree never confirm delivery."""
    room_id = "!room:example.org"
    client = _plain_room_client(upload_with("mxc://example.org/image", 200))
    response = confirmed_send(room_id)
    response.http_status = explicit
    response.transport_response = SimpleNamespace(status=transport)
    client.room_send.return_value = response
    with pytest.raises(ImageUploadError, match="not confirmed"):
        await send_image(client, room_id, FakePngImage())
    client.room_send.assert_awaited_once()


async def test_direct_image_send_refuses_plaintext_in_encrypted_room():
    client = _encrypted_room_client(None)
    response = upload_with("mxc://example.org/plain", 200)
    with pytest.raises(ImageUploadError):
        await send_room_image(client, "!room:example.org", response)
    client.room_send.assert_not_awaited()


@pytest.mark.parametrize("event_id", ["$", "$bad id", "$bad\n", "$é", "$" + "x" * 255])
async def test_image_send_rejects_malformed_confirmation_identity(event_id):
    room_id = "!room:matrix.org"
    client = MagicMock()
    setup_plain_room(client, room_id)
    client.room_send = AsyncMock(return_value=confirmed_send(room_id, event_id))
    response = upload_with("mxc://example.org/image", 200)
    with pytest.raises(ImageUploadError, match="not confirmed"):
        await send_room_image(client, room_id, response)
    client.room_send.assert_awaited_once()


@pytest.mark.parametrize("encrypted", [False, True])
@pytest.mark.parametrize(
    "filename, actual, expected",
    [
        ("scan.tif", None, "image/tiff"),
        ("scan.TIFF", None, "image/tiff"),
        ("scan.tif", "image/png", "image/png"),
        ("scan.unknown-mmrelay-format", None, None),
        ("scan", None, None),
    ],
)
async def test_separate_image_upload_preserves_known_mimetype_only(
    encrypted, filename, actual, expected
):
    room_id = "!room:example.org"
    response = upload_with("mxc://example.org/image", 200)
    if actual is not None:
        response.image_mimetype = actual
    if encrypted:
        client = _encrypted_room_client(None)
        response.encryption_info = dict(_ENCRYPTION_INFO)
    else:
        client = _plain_room_client(None)

    await send_room_image(client, room_id, response, filename)

    content = client.room_send.await_args.kwargs["content"]
    if expected is None:
        assert "info" not in content
    else:
        assert content["info"] == {"mimetype": expected}
    assert ("file" in content) is encrypted
    assert ("url" in content) is not encrypted


def test_image_upload_error_keeps_plain_message():
    error = ImageUploadError("Matrix client unavailable")
    assert str(error) == "Image upload failed: Matrix client unavailable"


@pytest.mark.parametrize("encrypted", [False, True])
async def test_image_send_transport_failure_is_unconfirmed(encrypted):
    response = upload_with("mxc://example.org/image", 200)
    client = (
        _encrypted_room_client(response, dict(_ENCRYPTION_INFO))
        if encrypted
        else _plain_room_client(response)
    )
    failure = ClientConnectionError("connection lost")
    client.room_send.side_effect = failure

    with pytest.raises(ImageUploadError, match="not confirmed") as exc:
        await send_image(client, "!room:example.org", FakePngImage())

    assert exc.value.__cause__ is failure
    client.upload.assert_awaited_once()
    client.room_send.assert_awaited_once()


async def test_image_upload_transport_failure_stops_before_room_send():
    client = _plain_room_client(None)
    client.upload.side_effect = ClientConnectionError("connection lost")
    with pytest.raises(ImageUploadError, match="connection lost"):
        await send_image(client, "!room:example.org", FakePngImage())
    client.room_send.assert_not_awaited()


async def test_image_send_cancellation_propagates():
    client = _plain_room_client(upload_with("mxc://example.org/image", 200))
    client.room_send.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await send_image(client, "!room:example.org", FakePngImage())
    client.room_send.assert_awaited_once()


async def test_send_image_rejects_success_shaped_5xx_upload_before_room_send():
    """A success-shaped body over a 503 upload is unconfirmed: nothing is sent."""
    room_id = "!room:example.org"
    client = _plain_room_client(upload_with("mxc://example.org/image", 503))

    with pytest.raises(ImageUploadError):
        await send_image(client, room_id, FakePngImage())

    client.room_send.assert_not_awaited()


async def test_send_room_image_rejects_plain_simple_namespace_upload():
    """A bare stand-in carrying a content URI is not upload evidence."""
    room_id = "!room:matrix.org"
    client = MagicMock()
    setup_plain_room(client, room_id)
    client.room_send = AsyncMock(return_value=confirmed_send(room_id))

    with pytest.raises(ImageUploadError):
        await send_room_image(
            client,
            room_id,
            SimpleNamespace(content_uri="mxc://example.org/image"),
            "test.png",
        )

    client.room_send.assert_not_awaited()
