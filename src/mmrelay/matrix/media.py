import base64
import binascii
import io
import mimetypes
import os
from types import SimpleNamespace
from typing import Any, cast

from aiohttp import ClientError
from nio import (
    AsyncClient,
    RoomGetStateEventError,
    RoomSendError,
    RoomSendResponse,
    UploadError,
    UploadResponse,
)
from PIL import Image

import mmrelay.matrix_utils as facade
from mmrelay.constants.domain import MATRIX_EVENT_TYPE_ROOM_MESSAGE

__all__ = [
    "ImageUploadError",
    "upload_image",
    "send_room_image",
    "send_image",
]

_MEDIA_COMM_EXCEPTIONS: tuple[type[BaseException], ...] = (
    *facade.NIO_COMM_EXCEPTIONS,
    ClientError,
)


class ImageUploadError(RuntimeError):
    """Raised when Matrix image upload fails."""

    def __init__(
        self,
        upload_response: (
            UploadError | UploadResponse | RoomSendError | SimpleNamespace | str | None
        ),
    ):
        """
        Create an ImageUploadError and attach the underlying upload response or error.

        Parameters:
            upload_response: The underlying upload error or response object, a plain
                failure message, or None. If present, its `message`
                attribute will be included in the exception text and the object will be stored on the instance as
                `upload_response`.

        """
        message = (
            upload_response
            if isinstance(upload_response, str)
            else getattr(upload_response, "message", "Unknown error")
        )
        super().__init__(f"Image upload failed: {message}")
        self.upload_response = upload_response


async def upload_image(
    client: AsyncClient, image: Image.Image, filename: str, encrypt: bool = False
) -> UploadResponse | UploadError | SimpleNamespace:
    """
    Upload an image to the Matrix content repository and return the upload result.

    Parameters:
        client (AsyncClient): Matrix nio client used to perform the upload.
        image (PIL.Image.Image): Pillow image to upload.
        filename (str): Filename used to infer the image MIME type and as the uploaded filename.
        encrypt (bool): Encrypt the image bytes before uploading. Required for
            attachments sent to encrypted rooms; on success the returned object
            then carries the decryption metadata in an `encryption_info` attribute.

    Returns:
        UploadResponse on success (contains `content_uri`, `image_mimetype`, plus `encryption_info`
        when `encrypt` is True and encryption metadata was produced).
        On failure, a SimpleNamespace-like object with `message` and optional `status_code` attributes describing the error.
    """
    image_format = os.path.splitext(filename)[1][1:].upper() or "PNG"
    if image_format == "JPG":
        image_format = "JPEG"

    buffer = io.BytesIO()
    try:
        # Do not label a successfully encoded but unmapped format as PNG.
        content_type = facade._MIME_TYPE_MAP[image_format]
        image.save(buffer, format=image_format)
    except (ValueError, KeyError, OSError):
        facade.logger.warning(
            f"Unsupported image format '{image_format}' for {filename}. Falling back to PNG."
        )
        buffer.seek(0)
        buffer.truncate(0)
        image.save(buffer, format="PNG")
        content_type = "image/png"

    image_data = buffer.getvalue()

    try:
        response, encryption_info = await client.upload(
            io.BytesIO(image_data),
            content_type=content_type,
            filename=filename,
            filesize=len(image_data),
            encrypt=encrypt,
        )
    except _MEDIA_COMM_EXCEPTIONS as e:
        facade.logger.exception("Image upload failed due to a network error")
        return SimpleNamespace(message=str(e), status_code=None)
    else:
        if isinstance(getattr(response, "content_uri", None), str):
            cast(Any, response).image_mimetype = content_type
            if encrypt:
                cast(Any, response).encryption_info = encryption_info
        return response


def _image_mimetype(filename: str) -> str | None:
    """Infer a separately uploaded image's MIME type without inventing a format."""
    mimetype, _encoding = mimetypes.guess_type(filename)
    return mimetype


def _room_encryption_enabled(client: AsyncClient, room_id: str) -> bool:
    """
    Return whether the room requires encrypted attachments.

    Reads the room's encryption flag from the client's joined-room state, and
    only trusts that state when the client is the active one recorded by
    connect_matrix: a room object held by any other client instance may be a
    snapshot from a superseded connection. Raises ImageUploadError when the
    client is not the active one or the state cannot be determined, so
    callers fail closed instead of uploading plaintext into an encrypted
    room.
    """
    if client is not facade.matrix_client:
        facade.logger.error(
            "Refusing image upload to %s: client is not the active Matrix client",
            room_id,
        )
        raise ImageUploadError(
            SimpleNamespace(message="Client is not the active Matrix client")
        )
    rooms = getattr(client, "rooms", None)
    room = rooms.get(room_id) if isinstance(rooms, dict) else None
    encrypted = getattr(room, "encrypted", None)
    if not isinstance(encrypted, bool):
        facade.logger.error(
            "Room encryption state unavailable for %s; refusing image upload",
            room_id,
        )
        raise ImageUploadError(
            SimpleNamespace(message="Room encryption state unavailable")
        )
    return encrypted


async def _confirmed_room_encryption(client: AsyncClient, room_id: str) -> bool:
    """Confirm plaintext on the server before allowing an unencrypted upload.

    A newly joined room can be visible before its encryption event is applied.
    Do not wait for a sync here: image commands may run inside a sync callback.
    """
    encrypted = _room_encryption_enabled(client, room_id)
    if not encrypted:
        try:
            state = await client.room_get_state_event(room_id, "m.room.encryption")
        except _MEDIA_COMM_EXCEPTIONS as exc:
            raise ImageUploadError(
                SimpleNamespace(message="Cannot confirm room encryption state")
            ) from exc
        encrypted = _room_encryption_enabled(client, room_id)
        if not encrypted and not (
            isinstance(state, RoomGetStateEventError)
            and state.room_id == room_id
            and state.status_code == "M_NOT_FOUND"
            and getattr(state, "http_status", None) == 404
        ):
            raise ImageUploadError(
                SimpleNamespace(message="Cannot confirm plaintext room state")
            )
    if encrypted and (
        getattr(client, "e2ee_enabled", False) is not True
        or getattr(client, "olm", None) is None
    ):
        raise ImageUploadError(
            SimpleNamespace(message="Encrypted image requires working Matrix E2EE")
        )
    return encrypted


def _is_complete_encryption_info(encryption_info: Any) -> bool:
    """
    Return whether decryption metadata carries every field a client needs to
    decrypt the attachment: the schema version, session key, initialization
    vector, and integrity hashes as emitted for encrypted uploads. A merely
    nonempty dict can be missing any of these and would produce an event no
    client can decrypt.
    """
    if not isinstance(encryption_info, dict):
        return False
    key = encryption_info.get("key")
    hashes = encryption_info.get("hashes")

    def has_decoded_length(value: Any, length: int, *, urlsafe: bool = False) -> bool:
        if not isinstance(value, str) or not value:
            return False
        try:
            decoded = base64.b64decode(
                value + "=" * (-len(value) % 4),
                altchars=b"-_" if urlsafe else None,
                validate=True,
            )
        except (ValueError, binascii.Error):
            return False
        return len(decoded) == length

    return (
        encryption_info.get("v") == "v2"
        and isinstance(key, dict)
        and key.get("kty") == "oct"
        and key.get("alg") == "A256CTR"
        and key.get("ext") is True
        and isinstance(key.get("key_ops"), list)
        and "decrypt" in key["key_ops"]
        and has_decoded_length(key.get("k"), 32, urlsafe=True)
        and has_decoded_length(encryption_info.get("iv"), 16)
        and isinstance(hashes, dict)
        and has_decoded_length(hashes.get("sha256"), 32)
    )


async def send_room_image(
    client: AsyncClient,
    room_id: str,
    upload_response: UploadResponse | UploadError | SimpleNamespace | None,
    filename: str = "image.png",
    reply_to_event_id: str | None = None,
    encryption_info: dict[str, Any] | None = None,
) -> None:
    """
    Send an uploaded image to a Matrix room.

    If `upload_response` exposes a `content_uri`, sends an `m.image` message referencing that URI and using `filename` as the body. If `content_uri` is missing, logs an error and raises ImageUploadError.

    Confirm the active room state immediately before sending. Encrypted rooms
    require complete attachment metadata; plaintext rooms require a plaintext
    upload. Callers uploading separately must confirm state before uploading as
    well. Only a confirmed room-send response counts as success.

    Parameters:
        client (AsyncClient): Matrix client used to send the message.
        room_id (str): Target Matrix room ID.
        upload_response (UploadResponse | UploadError | SimpleNamespace | None): Result from an upload operation; must provide a `content_uri` attribute on success.
        filename (str): Filename to include as the message body (defaults to "image.png").
        reply_to_event_id (str | None): Optional event ID to reply to.
        encryption_info (dict | None): Decryption metadata produced by an encrypted upload.

    Raises:
        ImageUploadError: If the upload is invalid, the room state does not match
            the attachment, or delivery is not confirmed.
    """
    if encryption_info is None:
        encryption_info = getattr(upload_response, "encryption_info", None)
    if encryption_info is not None and not _is_complete_encryption_info(
        encryption_info
    ):
        facade.logger.error(
            "Refusing to send image to %s with incomplete decryption metadata",
            room_id,
        )
        raise ImageUploadError(
            SimpleNamespace(message="Incomplete image decryption metadata")
        )
    content_uri = getattr(upload_response, "content_uri", None)
    if isinstance(content_uri, str) and content_uri:
        room_encrypted = await _confirmed_room_encryption(client, room_id)
        if room_encrypted != (encryption_info is not None):
            raise ImageUploadError(
                SimpleNamespace(
                    message="Attachment does not match room encryption state"
                )
            )
        mimetype = getattr(upload_response, "image_mimetype", None)
        if not isinstance(mimetype, str) or not mimetype:
            mimetype = _image_mimetype(filename)
        if encryption_info:
            content: dict[str, Any] = {
                "msgtype": "m.image",
                "body": filename,
                "file": {**encryption_info, "url": content_uri},
            }
        else:
            content = {
                "msgtype": "m.image",
                "url": content_uri,
                "body": filename,
            }
        if mimetype is not None:
            content["info"] = {"mimetype": mimetype}
        if reply_to_event_id:
            content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to_event_id}}
        try:
            send_response = await client.room_send(
                room_id=room_id,
                message_type=MATRIX_EVENT_TYPE_ROOM_MESSAGE,
                content=content,
                ignore_unverified_devices=True,
            )
        except _MEDIA_COMM_EXCEPTIONS as exc:
            # A transport failure cannot establish whether the send reached
            # the server. Never turn it into a refusal or retry it here.
            raise ImageUploadError("Image delivery was not confirmed") from exc
        http_status = getattr(
            getattr(send_response, "transport_response", None), "status", None
        )
        if not (
            isinstance(send_response, RoomSendResponse)
            and send_response.room_id == room_id
            and isinstance(send_response.event_id, str)
            and send_response.event_id.startswith("$")
            and 2 <= len(send_response.event_id) <= 255
            and send_response.event_id.isascii()
            and send_response.event_id.isprintable()
            and " " not in send_response.event_id
            and type(http_status) is int
            and 200 <= http_status < 300
        ):
            if isinstance(send_response, RoomSendError):
                facade.logger.error(
                    "Image delivery to room %s was not confirmed (%s): %r",
                    room_id,
                    send_response.status_code,
                    send_response.message,
                )
                raise ImageUploadError(send_response)
            facade.logger.error(
                "Image delivery to room %s was not confirmed (%s)",
                room_id,
                type(send_response).__name__,
            )
            raise ImageUploadError(
                SimpleNamespace(message="Image delivery was not confirmed")
            )
    else:
        facade.logger.error(
            f"Upload failed: {getattr(upload_response, 'message', 'Unknown error')}"
        )
        raise ImageUploadError(upload_response)


async def send_image(
    client: AsyncClient,
    room_id: str,
    image: Image.Image,
    filename: str = "image.png",
    reply_to_event_id: str | None = None,
) -> None:
    """
    Upload a Pillow Image to the Matrix content repository and send it to a room.

    Confirm room encryption before upload and again before sending. A local
    false flag alone does not authorize plaintext: the server must confirm that
    the encryption event is absent. Encrypted rooms require working E2EE and
    complete attachment metadata. Refuse unknown state, superseded clients,
    and state changes during upload.

    Parameters:
        reply_to_event_id (str | None): Optional event ID to reply to.

    Raises:
        ImageUploadError: If the room's encryption state is unavailable, or the upload or send operation fails.
    """
    room_encrypted = await _confirmed_room_encryption(client, room_id)
    response = await facade.upload_image(
        client=client, image=image, filename=filename, encrypt=room_encrypted
    )
    encryption_info = getattr(response, "encryption_info", None)
    if not room_encrypted and encryption_info is not None:
        raise ImageUploadError(
            SimpleNamespace(
                message="Unexpected encryption metadata for plaintext upload"
            )
        )
    if room_encrypted:
        content_uri = getattr(response, "content_uri", None)
        if (
            not isinstance(content_uri, str)
            or not content_uri
            or not _is_complete_encryption_info(encryption_info)
        ):
            facade.logger.error(
                "Encrypted upload for room %s did not produce ciphertext and "
                "complete decryption metadata; refusing to send a plaintext "
                "attachment",
                room_id,
            )
            raise ImageUploadError(response)
    await facade.send_room_image(
        client,
        room_id,
        upload_response=response,
        filename=filename,
        reply_to_event_id=reply_to_event_id,
        encryption_info=encryption_info if room_encrypted else None,
    )
