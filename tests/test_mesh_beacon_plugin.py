from __future__ import annotations

import asyncio
import base64
import json
import re
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from nio import RoomSendError, RoomSendResponse

from mmrelay.matrix_utils import ImageUploadError
from mmrelay.plugins.mesh_beacon_plugin import (
    MeshBeaconCapabilityError,
    Plugin,
    _age_text,
    _BeaconRecord,
    _channel_number,
    _clean_text,
    _enum_name,
    _has_offer,
    _has_optional_field,
    _is_mesh_beacon_portnum,
    _markdown_text,
    _matrix_room_entries,
    _optional_float,
    _psk_config_value,
)


class _EnumValue:
    def __init__(self, name: str) -> None:
        self.name = name


class _EnumDescriptor:
    def __init__(self, values: dict[int, str]) -> None:
        self.values_by_number = {
            number: _EnumValue(name) for number, name in values.items()
        }


class _FieldDescriptor:
    def __init__(self, values: dict[int, str]) -> None:
        self.enum_type = _EnumDescriptor(values)


class _ModuleSettings:
    def __init__(self, position_precision: int = 0) -> None:
        self.position_precision = position_precision


class _ChannelSettings:
    def __init__(self, name: str = "LongFast", psk: bytes = b"secret") -> None:
        self.name = name
        self.psk = psk
        self.module_settings = _ModuleSettings(12)


class _FakeBeacon:
    DESCRIPTOR = SimpleNamespace(
        fields_by_name={
            "offer_region": _FieldDescriptor({0: "UNSET", 1: "US"}),
            "offer_preset": _FieldDescriptor({0: "LONG_FAST", 16: "MEDIUM_TURBO"}),
        }
    )

    def __init__(
        self,
        *,
        message: str = "Join us",
        name: str = "LongFast",
        psk: bytes = b"secret",
        region: int = 1,
        preset: int | None = 0,
        frequency_slot: int | None = None,
        has_offer: bool = True,
    ) -> None:
        self.message = message
        self.offer_channel = _ChannelSettings(name, psk)
        self.offer_region = region
        self.offer_preset = preset or 0
        self.offer_frequency_slot = frequency_slot or 0
        self._preset_present = preset is not None
        self._frequency_present = frequency_slot is not None
        self._has_offer = has_offer

    def HasField(self, name: str) -> bool:
        if name == "offer_channel":
            return self._has_offer
        if name == "offer_region":
            return True
        if name == "offer_preset":
            return self._preset_present
        if name == "offer_frequency_slot":
            return self._frequency_present
        if name == "module_settings":
            return True
        raise ValueError(name)

    def SerializeToString(self) -> bytes:
        return json.dumps(
            {
                "message": self.message,
                "name": self.offer_channel.name,
                "psk": base64.b64encode(self.offer_channel.psk).decode(),
                "region": self.offer_region,
                "preset": self.offer_preset if self._preset_present else None,
                "frequency_slot": (
                    self.offer_frequency_slot if self._frequency_present else None
                ),
                "has_offer": self._has_offer,
            },
            sort_keys=True,
        ).encode()

    @classmethod
    def FromString(cls, payload: bytes) -> _FakeBeacon:
        value = json.loads(payload)
        return cls(
            message=value["message"],
            name=value["name"],
            psk=base64.b64decode(value["psk"]),
            region=value["region"],
            preset=value["preset"],
            frequency_slot=value["frequency_slot"],
            has_offer=value["has_offer"],
        )


class _ModuleConfig:
    DESCRIPTOR = SimpleNamespace(fields_by_name={"mesh_beacon": object()})

    def __init__(self, flags: int = 0, supported: bool = True) -> None:
        self.mesh_beacon = SimpleNamespace(flags=flags)
        self.supported = supported

    def HasField(self, name: str) -> bool:
        if name != "mesh_beacon":
            raise ValueError(name)
        return self.supported


class _Interface:
    def __init__(self, flags: int = 0, supported: bool = True) -> None:
        self.localNode = SimpleNamespace(
            moduleConfig=_ModuleConfig(flags, supported),
            localConfig=SimpleNamespace(
                lora=SimpleNamespace(use_preset=True, region=1, modem_preset=0)
            ),
            writeConfig=MagicMock(),
        )


def _pin_lazy_mock_attributes(target: Any, *names: str) -> None:
    """Pin a mock double's lazily-created child attributes into its __dict__.

    MonkeyPatch.setattr (pytest 9.2.0+) records the pre-patch value from the
    instance __dict__, where lazily-created mock children are absent, so
    teardown would delete the attribute instead of restoring it. mock marks
    deleted children permanently inaccessible, which would make later
    ``from meshtastic.protobuf import ...`` statements against the double
    fail with ImportError. Pinning each child first keeps teardown restoring
    the child instead of deleting it.
    """
    for name in names:
        if name not in vars(target):
            setattr(target, name, getattr(target, name))


def _install_fake_beacon_proto(monkeypatch: pytest.MonkeyPatch) -> None:
    module = SimpleNamespace(MeshBeacon=_FakeBeacon)
    monkeypatch.setitem(sys.modules, "meshtastic.protobuf.mesh_beacon_pb2", module)
    double = sys.modules["meshtastic.protobuf"]
    _pin_lazy_mock_attributes(double, "mesh_beacon_pb2")
    monkeypatch.setattr(double, "mesh_beacon_pb2", module, raising=False)
    monkeypatch.setattr(
        sys.modules["meshtastic.protobuf.portnums_pb2"].PortNum,
        "MESH_BEACON_APP",
        37,
        raising=False,
    )


def _plugin(**config: Any) -> Plugin:
    plugin = Plugin()
    plugin.config = {"active": True, **config}
    plugin.logger = MagicMock()
    plugin.set_node_data = MagicMock()
    plugin.get_node_data = MagicMock(return_value=[])
    plugin.get_my_node_id = MagicMock(return_value=999)
    return plugin


def _confirmed_response(room_id: str = "!mesh:example") -> Any:
    """A typed, confirmed room-send response as the SDK returns on 2xx."""
    response = RoomSendResponse("$beacon-confirmed", room_id)
    response.transport_response = SimpleNamespace(status=200)
    return response


def _unconfirmed_response(room_id: str = "!mesh:example", status: int = 503) -> Any:
    """A success-shaped response whose hard HTTP status does not confirm delivery."""
    response = RoomSendResponse("$beacon-unconfirmed", room_id)
    response.transport_response = SimpleNamespace(status=status)
    return response


def _packet(
    beacon: _FakeBeacon, *, sender: int = 123, channel: int = 0
) -> dict[str, Any]:
    return {
        "from": sender,
        "fromId": "!0000007b",
        "channel": channel,
        "rxRssi": -88,
        "rxSnr": 6.25,
        "decoded": {
            "portnum": 37,
            "meshbeacon": {"raw": beacon},
        },
    }


def _record(beacon: _FakeBeacon | None = None, *, channel: int = 0) -> _BeaconRecord:
    beacon = beacon or _FakeBeacon()
    return _BeaconRecord(
        sender_key="123",
        sender="Some Node",
        payload_b64=base64.b64encode(beacon.SerializeToString()).decode(),
        source_channel=channel,
        first_seen=100,
        last_seen=200,
        rssi=-88,
        snr=6.25,
        fallback_region=1,
        fallback_preset=0,
    )


def _matrix_client(*, encrypted: bool = False) -> Any:
    return SimpleNamespace(
        rooms={"!room:example": SimpleNamespace(encrypted=encrypted)},
        upload=AsyncMock(),
        room_send=AsyncMock(return_value=_confirmed_response("!room:example")),
    )


def _room(room_id: str = "!room:example", *, can_redact: bool = False) -> Any:
    return SimpleNamespace(
        room_id=room_id,
        power_levels=SimpleNamespace(
            can_user_redact=MagicMock(return_value=can_redact)
        ),
    )


def _event(sender: str = "@user:example") -> Any:
    return SimpleNamespace(sender=sender)


@pytest.fixture(autouse=True)
def fake_beacon_proto(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_beacon_proto(monkeypatch)


@pytest.mark.parametrize("region", [None, 0])
def test_repeated_offer_preserves_explicit_zero_receiver_region(
    monkeypatch: pytest.MonkeyPatch, region: int | None
) -> None:
    plugin = _plugin()
    record = _record()
    plugin._received_beacons = [record]
    monkeypatch.setattr(plugin, "_receiver_radio_fallback", lambda: (region, 0))

    updated, _ = plugin._store_received_beacon(
        sender=record.sender,
        sender_key=record.sender_key,
        beacon=record.beacon(),
        source_channel=0,
        rssi=None,
        snr=None,
    )

    assert updated.fallback_region == (1 if region is None else 0)


@pytest.mark.no_global_mocks
@pytest.mark.asyncio
async def test_node_lookup_does_not_block_async_beacon_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    plugin = _plugin(announce=False)
    loop_thread = threading.get_ident()
    lookup_threads: list[int] = []

    def lookup() -> int:
        lookup_threads.append(threading.get_ident())
        return 999

    monkeypatch.setattr(plugin, "get_my_node_id", lookup)

    await plugin.handle_meshtastic_message(_packet(_FakeBeacon()), None, None, None)

    assert lookup_threads and lookup_threads[0] != loop_thread
    assert len(plugin._received_beacons) == 1


def test_enables_only_listener_flag() -> None:
    interface = _Interface(flags=0b110)
    plugin = _plugin()

    assert plugin.ensure_listening(interface) is True

    assert interface.localNode.moduleConfig.mesh_beacon.flags == 0b111
    interface.localNode.writeConfig.assert_called_once_with("mesh_beacon")


def test_listener_enablement_is_idempotent() -> None:
    interface = _Interface(flags=0b101)
    plugin = _plugin()

    assert plugin.ensure_listening(interface) is False
    interface.localNode.writeConfig.assert_not_called()


def test_listener_write_failure_restores_cached_flags() -> None:
    interface = _Interface(flags=0b010)
    interface.localNode.writeConfig.side_effect = RuntimeError("transport failed")

    with pytest.raises(RuntimeError, match="transport failed"):
        _plugin().ensure_listening(interface)

    assert interface.localNode.moduleConfig.mesh_beacon.flags == 0b010


@pytest.mark.parametrize(
    "mutation",
    ["no_node", "no_module", "client_schema", "firmware"],
)
def test_listener_capability_checks_fail_closed(mutation: str) -> None:
    interface = _Interface()
    if mutation == "no_node":
        interface.localNode = None
    elif mutation == "no_module":
        interface.localNode.moduleConfig = None
    elif mutation == "client_schema":
        interface.localNode.moduleConfig.DESCRIPTOR = SimpleNamespace(fields_by_name={})
    else:
        interface.localNode.moduleConfig.supported = False

    with pytest.raises(MeshBeaconCapabilityError):
        _plugin().ensure_listening(interface)


def test_start_uses_ready_event_and_existing_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    interface = _Interface(flags=1)
    pub = MagicMock()
    monkeypatch.setattr("mmrelay.plugins.mesh_beacon_plugin.pub", pub)
    monkeypatch.setattr("mmrelay.meshtastic_utils.meshtastic_client", interface)
    plugin._ensure_listening_safely = MagicMock()

    plugin.start()
    plugin.start()

    pub.subscribe.assert_called_once()
    assert plugin._ensure_listening_safely.call_count == 2
    plugin.on_stop()
    pub.unsubscribe.assert_called_once()


@pytest.mark.asyncio
async def test_non_beacon_packet_is_not_claimed() -> None:
    assert (
        await _plugin().handle_meshtastic_message(
            {"decoded": {"portnum": 1}}, None, None, None
        )
        is False
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [None, {"error": "decode-failed"}, {"raw": _FakeBeacon(has_offer=False)}],
)
async def test_unusable_beacons_are_consumed_without_history(payload: object) -> None:
    plugin = _plugin()
    packet = {"decoded": {"portnum": 37, "meshbeacon": payload}}

    assert await plugin.handle_meshtastic_message(packet, None, None, None) is True
    assert plugin._received_beacons == []


@pytest.mark.asyncio
async def test_own_beacon_is_ignored() -> None:
    plugin = _plugin()
    plugin.get_my_node_id = MagicMock(return_value=123)

    assert await plugin.handle_meshtastic_message(
        _packet(_FakeBeacon()), None, None, None
    )
    assert plugin._received_beacons == []


@pytest.mark.asyncio
async def test_new_invitation_is_saved_and_announced_without_psk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )
    beacon = _FakeBeacon(message="**join** <now>", psk=b"super-secret")

    assert await plugin.handle_meshtastic_message(
        _packet(beacon), None, "Alice", "mesh"
    )

    assert len(plugin._received_beacons) == 1
    record = plugin._received_beacons[0]
    assert record.count == 1
    assert record.fallback_region == 1
    assert record.fallback_preset == 0
    body = plugin.send_matrix_message.await_args.args[1]
    assert "super-secret" not in body
    assert r"\*\*join\*\*" in body
    assert "&lt;now&gt;" in body
    assert record.record_id in body
    assert record.announced_rooms == ["!mesh:example"]
    assert plugin.set_node_data.call_count >= 1


@pytest.mark.asyncio
async def test_periodic_repeat_refreshes_history_without_reannouncing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )
    packet = _packet(_FakeBeacon())

    await plugin.handle_meshtastic_message(packet, None, "Alice", None)
    await plugin.handle_meshtastic_message(packet, None, "Alice", None)

    assert len(plugin._received_beacons) == 1
    assert plugin._received_beacons[0].count == 2
    assert plugin.send_matrix_message.await_count == 1


@pytest.mark.asyncio
async def test_changed_invitation_is_announced_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )

    await plugin.handle_meshtastic_message(
        _packet(_FakeBeacon(message="one")), None, "A", None
    )
    await plugin.handle_meshtastic_message(
        _packet(_FakeBeacon(message="two")), None, "A", None
    )

    assert plugin.send_matrix_message.await_count == 2
    assert plugin._received_beacons[0].count == 2


@pytest.mark.asyncio
async def test_failed_room_delivery_remains_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin.send_matrix_message = AsyncMock(
        side_effect=[
            _confirmed_response("!one:example"),
            None,
            _confirmed_response("!two:example"),
        ]
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [
            {"id": "!one:example", "meshtastic_channel": 0},
            {"id": "!two:example", "meshtastic_channel": 0},
        ],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )
    packet = _packet(_FakeBeacon())

    await plugin.handle_meshtastic_message(packet, None, "Alice", None)
    await plugin.handle_meshtastic_message(packet, None, "Alice", None)

    assert plugin.send_matrix_message.await_count == 3
    assert plugin._received_beacons[0].announced_rooms == [
        "!one:example",
        "!two:example",
    ]


@pytest.mark.asyncio
async def test_unconfirmed_announcement_is_not_recorded_and_is_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A success-shaped non-2xx send records nothing and is attempted again.

    Only an accepted event id proves the announcement was delivered: an
    unconfirmed send stays retryable, so a later beacon from the node
    announces again instead of being skipped as already announced.
    """
    plugin = _plugin()
    phantom = RoomSendResponse("$phantom-announcement", "!mesh:example")
    phantom.transport_response = SimpleNamespace(status=503)
    plugin.send_matrix_message = AsyncMock(return_value=phantom)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )
    packet = _packet(_FakeBeacon())

    await plugin.handle_meshtastic_message(packet, None, "Alice", None)

    record = plugin._received_beacons[0]
    assert record.announced_rooms == []
    failure_warnings = [
        call
        for call in plugin.logger.warning.call_args_list
        if call.args
        and "Failed to announce Mesh Beacon in Matrix room" in str(call.args[0])
    ]
    assert len(failure_warnings) == 1
    # The unconfirmed announcement must not persist history: one persist for
    # the stored beacon, none for the announcement.
    assert plugin.set_node_data.call_count == 1

    await plugin.handle_meshtastic_message(packet, None, "Alice", None)

    assert plugin.send_matrix_message.await_count == 2
    assert record.announced_rooms == []
    assert plugin.set_node_data.call_count == 2


@pytest.mark.asyncio
async def test_unconfirmed_retries_reuse_scoped_tx_id_per_room(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    calls: list[tuple[str, str]] = []
    responses = [
        _unconfirmed_response("!one:example"),
        _unconfirmed_response("!two:example"),
        _confirmed_response("!one:example"),
        _confirmed_response("!two:example"),
    ]

    async def send(room_id: str, _body: str, **kwargs: Any) -> Any:
        calls.append((room_id, kwargs["transaction_id"]))
        return responses.pop(0)

    plugin.send_matrix_message = AsyncMock(side_effect=send)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [
            {"id": "!one:example", "meshtastic_channel": 0},
            {"id": "!two:example", "meshtastic_channel": 0},
        ],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )
    packet = _packet(_FakeBeacon())

    await plugin.handle_meshtastic_message(packet, None, "Alice", None)
    await plugin.handle_meshtastic_message(packet, None, "Alice", None)

    assert [room for room, _ in calls] == [
        "!one:example",
        "!two:example",
        "!one:example",
        "!two:example",
    ]
    first_one, first_two, second_one, second_two = [tx for _, tx in calls]
    assert first_one == second_one
    assert first_two == second_two
    assert first_one != first_two
    for tx_id in (first_one, first_two):
        assert re.fullmatch(r"mmrelay-beacon-[0-9a-f]{32}", tx_id)
    record = plugin._received_beacons[0]
    assert record.announced_rooms == ["!one:example", "!two:example"]
    assert record.pending_announcements == {}


@pytest.mark.asyncio
async def test_announce_repeats_uses_distinct_tx_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin(announce_repeats=True)
    tx_ids: list[str] = []

    async def send(room_id: str, _body: str, **kwargs: Any) -> Any:
        tx_ids.append(kwargs["transaction_id"])
        return _confirmed_response(room_id)

    plugin.send_matrix_message = AsyncMock(side_effect=send)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [
            {"id": "!one:example", "meshtastic_channel": 0},
            {"id": "!two:example", "meshtastic_channel": 0},
        ],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )
    packet = _packet(_FakeBeacon())

    await plugin.handle_meshtastic_message(packet, None, "Alice", None)
    await plugin.handle_meshtastic_message(packet, None, "Alice", None)

    assert len(tx_ids) == 4
    assert len(set(tx_ids)) == 4
    assert all(re.fullmatch(r"mmrelay-beacon-[0-9a-f]{32}", tx) for tx in tx_ids)
    record = plugin._received_beacons[0]
    assert record.announced_rooms == ["!one:example", "!two:example"]
    assert record.pending_announcements == {}


@pytest.mark.asyncio
async def test_changed_offer_and_new_sender_get_new_tx_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    calls: list[tuple[str, str, str]] = []

    async def send(room_id: str, body: str, **kwargs: Any) -> Any:
        calls.append((room_id, body, kwargs["transaction_id"]))
        return _unconfirmed_response(room_id)

    plugin.send_matrix_message = AsyncMock(side_effect=send)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )

    await plugin.handle_meshtastic_message(
        _packet(_FakeBeacon(message="one")), None, "Alice", None
    )
    await plugin.handle_meshtastic_message(
        _packet(_FakeBeacon(message="two")), None, "Alice", None
    )
    await plugin.handle_meshtastic_message(
        _packet(_FakeBeacon(message="two"), sender=456), None, "Bob", None
    )

    assert len(calls) == 3
    tx_ids = [transaction_id for _room, _body, transaction_id in calls]
    assert len(set(tx_ids)) == 3
    assert all(room == "!mesh:example" for room, _body, _tx in calls)
    # Each new transaction id pairs with the announcement it belongs to:
    # the changed offer and the new sender each get their own body.
    assert "from **Alice**" in calls[0][1] and "> one" in calls[0][1]
    assert "from **Alice**" in calls[1][1] and "> two" in calls[1][1]
    assert "from **Bob**" in calls[2][1] and "> two" in calls[2][1]
    new_record, old_record = plugin._received_beacons
    assert old_record.pending_announcements == {"!mesh:example": tx_ids[1]}
    assert new_record.pending_announcements == {"!mesh:example": tx_ids[2]}


@pytest.mark.asyncio
async def test_pending_tx_id_survives_reload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin.send_matrix_message = AsyncMock(return_value=_unconfirmed_response())
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )
    packet = _packet(_FakeBeacon())

    await plugin.handle_meshtastic_message(packet, None, "Alice", None)
    record = plugin._received_beacons[0]
    tx_id = record.pending_announcements["!mesh:example"]
    stored = plugin.set_node_data.call_args_list[-1].args[1]

    reloaded = _plugin()
    reloaded.get_node_data = MagicMock(return_value=stored)
    reloaded.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    reloaded._load_history()

    await reloaded.handle_meshtastic_message(packet, None, "Alice", None)

    assert reloaded.send_matrix_message.await_args.kwargs["transaction_id"] == tx_id
    reloaded_record = reloaded._received_beacons[0]
    assert reloaded_record.announced_rooms == ["!mesh:example"]
    assert reloaded_record.pending_announcements == {}


@pytest.mark.asyncio
async def test_send_exception_reuses_pending_tx_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    tx_ids: list[str] = []

    async def send(room_id: str, _body: str, **kwargs: Any) -> Any:
        tx_ids.append(kwargs["transaction_id"])
        if len(tx_ids) == 1:
            raise RuntimeError("send failed")
        return _confirmed_response(room_id)

    plugin.send_matrix_message = AsyncMock(side_effect=send)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )
    packet = _packet(_FakeBeacon())

    await plugin.handle_meshtastic_message(packet, None, "Alice", None)
    await plugin.handle_meshtastic_message(packet, None, "Alice", None)

    assert len(tx_ids) == 2
    assert tx_ids[0] == tx_ids[1]
    plugin.logger.exception.assert_called_once()
    record = plugin._received_beacons[0]
    assert record.announced_rooms == ["!mesh:example"]
    assert record.pending_announcements == {}


@pytest.mark.asyncio
async def test_pending_tx_id_is_persisted_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, Any]] = []
    plugin = _plugin()

    def save(
        _key: str, snapshot: list[dict[str, Any]], *, raise_on_error: bool
    ) -> None:
        events.append(("save", snapshot))

    async def send(room_id: str, _body: str, **kwargs: Any) -> Any:
        events.append(("send", kwargs["transaction_id"]))
        return _confirmed_response(room_id)

    plugin.set_node_data = save
    plugin.send_matrix_message = AsyncMock(side_effect=send)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )

    await plugin.handle_meshtastic_message(_packet(_FakeBeacon()), None, "Alice", None)

    assert events[0][0] == "save"
    pending = events[0][1][0]["pending_announcements"]
    assert list(pending) == ["!mesh:example"]
    assert events[1] == ("send", pending["!mesh:example"])


@pytest.mark.asyncio
async def test_announcement_skipped_when_history_save_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin._persist_history = AsyncMock(return_value=False)
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )

    assert (
        await plugin.handle_meshtastic_message(
            _packet(_FakeBeacon()), None, "Alice", None
        )
        is True
    )

    plugin.send_matrix_message.assert_not_awaited()
    assert plugin.logger.warning.call_count == 1
    assert "saved state could not be updated" in str(
        plugin.logger.warning.call_args.args[0]
    )


@pytest.mark.asyncio
async def test_stale_in_flight_offer_replacement_does_not_corrupt_new_offer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()

    async def send(room_id: str, _body: str, **kwargs: Any) -> Any:
        plugin._store_received_beacon(
            sender="Alice",
            sender_key="123",
            beacon=_FakeBeacon(message="new"),
            source_channel=0,
            rssi=None,
            snr=None,
        )
        return _confirmed_response(room_id)

    plugin.send_matrix_message = AsyncMock(side_effect=send)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )

    await plugin.handle_meshtastic_message(
        _packet(_FakeBeacon(message="old")), None, "Alice", None
    )

    record = plugin._received_beacons[0]
    assert record.beacon().message == "new"
    assert record.announced_rooms == []
    assert record.pending_announcements == {}


@pytest.mark.asyncio
async def test_pending_rooms_are_pruned_when_mapping_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin.send_matrix_message = AsyncMock(return_value=_unconfirmed_response())
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!one:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )
    packet = _packet(_FakeBeacon())

    await plugin.handle_meshtastic_message(packet, None, "Alice", None)
    record = plugin._received_beacons[0]
    old_tx = record.pending_announcements["!one:example"]

    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!two:example", "meshtastic_channel": 0}],
    )
    plugin.send_matrix_message = AsyncMock(
        return_value=_unconfirmed_response("!two:example")
    )
    await plugin.handle_meshtastic_message(packet, None, "Alice", None)

    assert list(record.pending_announcements) == ["!two:example"]
    assert record.pending_announcements["!two:example"] != old_tx

    monkeypatch.setattr("mmrelay.matrix_utils.matrix_rooms", [])
    await plugin.handle_meshtastic_message(packet, None, "Alice", None)

    assert record.pending_announcements == {}


@pytest.mark.asyncio
async def test_channel_flip_keeps_the_pending_announcement_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transport-channel flip must not retire still-mapped pending ids.

    The record identity ignores the transport channel, so one beacon
    arriving on another channel changes the record's source channel. The
    pending id survives rooms that stay mapped, and the mapped channel
    reuses it instead of minting a fresh id the homeserver would not
    deduplicate.
    """
    plugin = _plugin()
    plugin.send_matrix_message = AsyncMock(return_value=_unconfirmed_response())
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )
    beacon = _FakeBeacon()

    await plugin.handle_meshtastic_message(
        _packet(beacon, channel=0), None, "Alice", None
    )
    record = plugin._received_beacons[0]
    first_tx = record.pending_announcements["!mesh:example"]

    # The same beacon arrives flipped onto an unmapped transport channel.
    await plugin.handle_meshtastic_message(
        _packet(beacon, channel=1), None, "Alice", None
    )
    assert record.source_channel == 1
    assert record.pending_announcements == {"!mesh:example": first_tx}

    # Back on the mapped channel, the same id is reused, not reminted: the
    # unconfirmed announcement retries the id the homeserver already saw.
    await plugin.handle_meshtastic_message(
        _packet(beacon, channel=0), None, "Alice", None
    )
    assert plugin.send_matrix_message.await_count == 2
    assert all(
        call.kwargs["transaction_id"] == first_tx
        for call in plugin.send_matrix_message.call_args_list
    )


@pytest.mark.asyncio
async def test_tx_id_is_opaque_and_logs_omit_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin.send_matrix_message = AsyncMock(return_value=_unconfirmed_response())
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )
    beacon = _FakeBeacon(message="private message", psk=b"top-secret-psk")

    # Pin the random token source so the sender-key substring check cannot
    # fail by accident: secrets.token_hex(16) can legitimately produce
    # "123", and the assertion must stay deterministic.
    monkeypatch.setattr(
        "mmrelay.plugins.mesh_beacon_plugin.secrets.token_hex",
        lambda _n: "9c8b7a6d5e4f0a1b2c3d4e5f6a7b8c9d",
    )

    await plugin.handle_meshtastic_message(_packet(beacon), None, "Alice", None)

    tx_id = plugin._received_beacons[0].pending_announcements["!mesh:example"]
    assert re.fullmatch(r"mmrelay-beacon-[0-9a-f]{32}", tx_id)
    for forbidden in (
        "top-secret-psk",
        "private message",
        "123",
        "LongFast",
        "!mesh:example",
    ):
        assert forbidden not in tx_id
    logged = " ".join(str(call) for call in plugin.logger.warning.call_args_list)
    assert tx_id not in logged
    assert "top-secret-psk" not in logged
    assert "private message" not in logged


@pytest.mark.asyncio
async def test_dispatch_sends_only_the_id_this_callback_saved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interleaved failed save never makes an earlier callback send an unsaved id.

    Packet A saves tx1 and begins dispatching. Before its dispatch loop
    runs, packet B and a second packet A replace the pending id twice, and
    both of their saves fail, so neither id becomes durable. The first
    callback must skip the room instead of sending an unsaved id, and a
    later packet must reuse the still-pending id once a save succeeds.
    """
    plugin = _plugin()
    plugin.send_matrix_message = AsyncMock(return_value=_unconfirmed_response())
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )

    save_calls: list[int] = []

    def scripted_set_node_data(
        _key: str, _value: Any, raise_on_error: bool = True
    ) -> bool:
        save_calls.append(1)
        if len(save_calls) == 1:
            return True
        raise RuntimeError("save failed on purpose")

    plugin.set_node_data = scripted_set_node_data

    # The suite's autouse mock runs to_thread inline, so the callback has no
    # await between its save and its dispatch loop. One yielding wrapper
    # around the save re-opens the scheduler window: the interleaved
    # packets run to completion while the first callback sits between its
    # successful save and its dispatch.
    original_persist = plugin._persist_history

    async def persist_then_yield() -> bool:
        saved = await original_persist()
        # Two yields: the first parks this callback behind the scheduler
        # pass that runs the interleaved packets, the second behind their
        # own resumptions, so dispatch sees the replaced pending ids.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return saved

    plugin._persist_history = persist_then_yield

    beacon_a = _FakeBeacon(message="offer A", psk=b"psk-a")
    beacon_b = _FakeBeacon(message="offer B", psk=b"psk-b")

    first = asyncio.create_task(
        plugin.handle_meshtastic_message(_packet(beacon_a), None, "Alice", None)
    )
    # One scheduler pass: the first callback stores packet A, saves its id,
    # and parks on the wrapper's yield before dispatching.
    await asyncio.sleep(0)
    record = plugin._received_beacons[0]
    saved_tx = record.pending_announcements["!mesh:example"]
    assert re.fullmatch(r"mmrelay-beacon-[0-9a-f]{32}", saved_tx)

    # Now the interleaved packets replace the pending id twice while the
    # first callback is still parked between save and dispatch.
    second = asyncio.create_task(
        plugin.handle_meshtastic_message(_packet(beacon_b), None, "Alice", None)
    )
    third = asyncio.create_task(
        plugin.handle_meshtastic_message(_packet(beacon_a), None, "Alice", None)
    )
    await asyncio.wait_for(asyncio.gather(first, second, third), timeout=5)

    unsaved_tx = record.pending_announcements["!mesh:example"]
    assert unsaved_tx != saved_tx
    # The first callback dispatched nothing: the latest pending id is the
    # later callback's, and that id never survived a save.
    assert plugin.send_matrix_message.await_count == 0
    # Both interleaved callbacks reported their failed saves.
    skipped = [
        call
        for call in plugin.logger.warning.call_args_list
        if "saved state could not be updated" in str(call)
    ]
    assert len(skipped) == 2

    # A later packet with a successful save dispatches the still-pending id.
    plugin.set_node_data = MagicMock(return_value=True)
    await plugin.handle_meshtastic_message(_packet(beacon_a), None, "Alice", None)
    assert plugin.send_matrix_message.await_count == 1
    assert plugin.send_matrix_message.call_args.kwargs["transaction_id"] == unsaved_tx


def test_dismissal_and_clear_drop_pending_announcements() -> None:
    record = _record()
    record.pending_announcements = {
        "!one:example": "tx-one",
        "!two:example": "tx-two",
    }
    plugin = _plugin()

    plugin._dismiss_record(record, "!one:example")

    assert record.pending_announcements == {"!two:example": "tx-two"}
    assert plugin._clear_visible_records([record], "!two:example") == 1
    assert record.pending_announcements == {}


def test_pending_announcement_loader_sanitizes_legacy_and_malformed_data() -> None:
    plugin = _plugin()
    legacy = _record().to_dict()
    legacy.pop("pending_announcements")
    plugin.get_node_data = MagicMock(return_value=[legacy])

    plugin._load_history()

    assert plugin._received_beacons[0].pending_announcements == {}

    stored = _record().to_dict()
    stored["pending_announcements"] = {
        "!room:example": "tx-ok",
        "": "empty-room",
        "!bad:example": "",
        "!nonstr:example": 5,
    }
    record = _BeaconRecord.from_dict(stored)
    assert record is not None
    assert record.pending_announcements == {"!room:example": "tx-ok"}

    for bad in ("not-a-mapping", ["!room:example"], {"!room:example": 5}):
        stored = _record().to_dict()
        stored["pending_announcements"] = bad
        loaded = _BeaconRecord.from_dict(stored)
        assert loaded is not None
        assert loaded.pending_announcements == {}


@pytest.mark.asyncio
async def test_room_send_error_is_never_recorded_as_announced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A typed RoomSendError fails the announcement without recording it."""
    plugin = _plugin()
    plugin.send_matrix_message = AsyncMock(
        return_value=RoomSendError(message="send rejected", status_code="M_UNKNOWN")
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )

    assert await plugin.handle_meshtastic_message(
        _packet(_FakeBeacon()), None, "Alice", None
    )

    assert plugin._received_beacons[0].announced_rooms == []
    failure_warnings = [
        call
        for call in plugin.logger.warning.call_args_list
        if call.args
        and "Failed to announce Mesh Beacon in Matrix room" in str(call.args[0])
    ]
    assert len(failure_warnings) == 1


@pytest.mark.asyncio
async def test_announce_repeats_posts_every_packet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin(announce_repeats=True)
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )
    packet = _packet(_FakeBeacon())

    await plugin.handle_meshtastic_message(packet, None, "Alice", None)
    await plugin.handle_meshtastic_message(packet, None, "Alice", None)

    assert plugin.send_matrix_message.await_count == 2


@pytest.mark.asyncio
async def test_room_dismissal_suppresses_unchanged_ambient_repeats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin(announce_repeats=True)
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )
    packet = _packet(_FakeBeacon())

    await plugin.handle_meshtastic_message(packet, None, "Alice", None)
    record = plugin._received_beacons[0]
    plugin._dismiss_record(record, "!mesh:example")
    await plugin.handle_meshtastic_message(packet, None, "Alice", None)

    assert plugin.send_matrix_message.await_count == 1
    assert record.dismissed_rooms == ["!mesh:example"]


@pytest.mark.asyncio
async def test_invalid_relay_channel_fails_closed_for_ambient_announcements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin(relay_channel="not-a-channel")
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!zero:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )

    await plugin.handle_meshtastic_message(_packet(_FakeBeacon()), None, "Alice", None)

    plugin.send_matrix_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_relay_channel_routes_ambient_announcements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin(relay_channel=2)
    plugin.send_matrix_message = AsyncMock(
        return_value=_confirmed_response("!two:example")
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [
            {"id": "!zero:example", "meshtastic_channel": 0},
            {"id": "!two:example", "meshtastic_channel": 2},
        ],
    )
    monkeypatch.setattr(
        "mmrelay.meshtastic_utils.meshtastic_client", _Interface(flags=1)
    )

    await plugin.handle_meshtastic_message(_packet(_FakeBeacon()), None, "Alice", None)

    assert plugin.send_matrix_message.await_args.args[0] == "!two:example"


def test_history_is_bounded_and_deduplicated() -> None:
    plugin = _plugin()
    for sender in range(25):
        plugin._store_received_beacon(
            sender=f"Node {sender}",
            sender_key=str(sender),
            beacon=_FakeBeacon(name=f"Mesh {sender}"),
            source_channel=0,
            rssi=None,
            snr=None,
        )

    assert len(plugin._received_beacons) == 20
    assert plugin._received_beacons[0].sender_key == "24"


def test_history_loader_rejects_corrupt_and_duplicate_rows() -> None:
    record = _record()
    plugin = _plugin()
    plugin.get_node_data = MagicMock(
        return_value=[record.to_dict(), record.to_dict(), {"payload_b64": "%%%"}]
    )

    plugin._load_history()

    assert len(plugin._received_beacons) == 1
    assert plugin._received_beacons[0].record_id == record.record_id


@pytest.mark.no_global_mocks
@pytest.mark.asyncio
async def test_persistence_cannot_land_an_older_snapshot_last() -> None:
    plugin = _plugin()
    record = _record(channel=0)
    plugin._received_beacons = [record]
    first_write_started = threading.Event()
    release_first_write = threading.Event()
    writes: list[list[dict[str, Any]]] = []
    write_calls = 0
    call_lock = threading.Lock()

    def store(
        _key: str, snapshot: list[dict[str, Any]], *, raise_on_error: bool = False
    ) -> None:
        nonlocal write_calls
        with call_lock:
            index = write_calls
            write_calls += 1
        if index == 0:
            first_write_started.set()
            assert release_first_write.wait(timeout=2)
        writes.append(snapshot)

    plugin.set_node_data = store  # type: ignore[method-assign]
    first = asyncio.create_task(plugin._persist_history())
    for _ in range(200):
        if first_write_started.is_set():
            break
        await asyncio.sleep(0.01)
    assert first_write_started.is_set()

    record.count = 2
    record.dismissed_rooms.append("!room:example")
    second = asyncio.create_task(plugin._persist_history())
    await asyncio.sleep(0.05)
    release_first_write.set()
    await asyncio.gather(first, second)

    assert len(writes) == 2
    assert writes[-1][0]["count"] == 2
    assert writes[-1][0]["dismissed_rooms"] == ["!room:example"]


def test_markdown_escape_treats_radio_text_as_data() -> None:
    assert _markdown_text("**bold** [x](https://bad) <tag>") == (
        r"\*\*bold\*\* \[x\](https://bad) &lt;tag&gt;"
    )
    assert _markdown_text("LABBEACON-1797349065-328593") == (
        "LABBEACON-1797349065-328593"
    )
    assert _markdown_text("- list item") == r"\- list item"
    assert _markdown_text("1. list item") == r"1\. list item"


def test_room_visibility_follows_channel_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin._received_beacons = [
        _record(channel=0),
        _record(_FakeBeacon(name="Other"), channel=1),
    ]
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [
            {"id": "!zero:example", "meshtastic_channel": 0},
            {"id": "!one:example", "meshtastic_channel": 1},
        ],
    )

    assert [r.source_channel for r in plugin._visible_records("!zero:example")] == [0]
    assert [r.source_channel for r in plugin._visible_records("!one:example")] == [1]


def test_relay_room_can_recall_all_channels(monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = _plugin(relay_channel=2)
    plugin._received_beacons = [
        _record(channel=0),
        _record(_FakeBeacon(name="Other"), channel=1),
    ]
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!inbox:example", "meshtastic_channel": 2}],
    )

    assert len(plugin._visible_records("!inbox:example")) == 2


@pytest.mark.parametrize(
    ("psk", "expected"),
    [
        (b"", "none"),
        (b"\x00", "none"),
        (b"\x01", "default"),
        (b"\x17", "simple22"),
        (b"top-secret", "base64:dG9wLXNlY3JldA=="),
    ],
)
def test_psk_config_value_uses_meshtastic_cli_forms(psk: bytes, expected: str) -> None:
    assert _psk_config_value(psk) == expected


def test_detail_renders_public_invitation_psk() -> None:
    plugin = _plugin()
    record = _record(_FakeBeacon(psk=b"top-secret"))

    detail = plugin._beacon_detail_text(record)

    assert "**PSK:** `base64:dG9wLXNlY3JldA==`" in detail
    assert "top-secret" not in detail


def test_list_uses_stable_ids() -> None:
    record = _record()
    text = _plugin()._beacon_list_text([record])

    assert record.record_id in text
    assert "!beacons url ID" in text


def test_url_output_is_explicit_about_seturl_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    record = _record()
    monkeypatch.setattr(
        plugin, "_beacon_join_url", lambda _record: "https://meshtastic.org/e/#abc"
    )

    text = plugin._beacon_url_text(record)

    assert "meshtastic --seturl 'https://meshtastic.org/e/#abc'" in text
    assert "replaces the channel set" in text


@pytest.mark.asyncio
async def test_room_commands_use_scoped_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin._received_beacons = [
        _record(channel=0),
        _record(_FakeBeacon(name="Private"), channel=1),
    ]
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    plugin.get_matching_matrix_command_with_args = MagicMock(
        return_value=("beacons", "list")
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!room:example", "meshtastic_channel": 0}],
    )
    room = SimpleNamespace(room_id="!room:example")

    assert await plugin.handle_room_message(room, object(), "!beacons") is True

    body = plugin.send_matrix_message.await_args.args[1]
    assert "LongFast" in body
    assert "Private" not in body


@pytest.mark.asyncio
async def test_clear_dismisses_only_room_visible_records_for_moderator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    first = _record(channel=0)
    second = _record(_FakeBeacon(name="Other"), channel=1)
    plugin._received_beacons = [first, second]
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    plugin.get_matching_matrix_command_with_args = MagicMock(
        return_value=("beacons", "clear")
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!room:example", "meshtastic_channel": 0}],
    )

    await plugin.handle_room_message(_room(can_redact=True), _event("@mod:example"), "")

    assert [record.key for record in plugin._received_beacons] == [
        first.key,
        second.key,
    ]
    assert first.dismissed_rooms == ["!room:example"]
    assert second.dismissed_rooms == []
    assert plugin._visible_records("!room:example") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["clear", "dismiss 1"])
async def test_destructive_commands_require_room_moderation_permission(
    monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    plugin = _plugin()
    record = _record(channel=0)
    plugin._received_beacons = [record]
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    plugin.get_matching_matrix_command_with_args = MagicMock(
        return_value=("beacons", command)
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!room:example", "meshtastic_channel": 0}],
    )

    await plugin.handle_room_message(_room(can_redact=False), _event(), "")

    assert record.dismissed_rooms == []
    plugin.set_node_data.assert_not_called()
    body = plugin.send_matrix_message.await_args.args[1]
    assert "requires Matrix room moderation permission" in body


def test_room_scoped_dismissal_does_not_hide_other_rooms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    record = _record(channel=0)
    plugin._received_beacons = [record]
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [
            {"id": "!one:example", "meshtastic_channel": 0},
            {"id": "!two:example", "meshtastic_channel": 0},
        ],
    )

    plugin._dismiss_record(record, "!one:example")

    assert plugin._visible_records("!one:example") == []
    assert plugin._visible_records("!two:example") == [record]


def test_changed_offer_revives_room_dismissal() -> None:
    plugin = _plugin()
    record, _ = plugin._store_received_beacon(
        sender="Some Node",
        sender_key="123",
        beacon=_FakeBeacon(message="one"),
        source_channel=0,
        rssi=None,
        snr=None,
    )
    record.dismissed_rooms.append("!room:example")

    refreshed, _ = plugin._store_received_beacon(
        sender="Some Node",
        sender_key="123",
        beacon=_FakeBeacon(message="two"),
        source_channel=0,
        rssi=None,
        snr=None,
    )

    assert refreshed is record
    assert record.dismissed_rooms == []


def test_history_loader_accepts_records_without_dismissal_metadata() -> None:
    record = _record()
    stored = record.to_dict()
    stored.pop("dismissed_rooms")
    plugin = _plugin()
    plugin.get_node_data = MagicMock(return_value=[stored])

    plugin._load_history()

    assert plugin._received_beacons[0].dismissed_rooms == []


@pytest.mark.asyncio
async def test_qr_command_posts_caption_and_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    record = _record()
    plugin._received_beacons = [record]
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    plugin.get_matching_matrix_command_with_args = MagicMock(
        return_value=("beacons", f"qr {record.record_id}")
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!room:example", "meshtastic_channel": 0}],
    )
    monkeypatch.setattr(
        plugin, "_beacon_join_url", lambda _record: "https://meshtastic.org/e/#abc"
    )
    monkeypatch.setattr(
        "mmrelay.plugins.mesh_beacon_plugin._qr_image",
        lambda _url, label=None: object(),
    )
    matrix_client = _matrix_client()
    connect = AsyncMock(return_value=matrix_client)
    send_image = AsyncMock()
    monkeypatch.setattr("mmrelay.matrix_utils.connect_matrix", connect)
    monkeypatch.setattr("mmrelay.matrix_utils.send_image", send_image)

    assert await plugin.handle_room_message(
        SimpleNamespace(room_id="!room:example"), object(), ""
    )

    send_image.assert_awaited_once()
    assert send_image.await_args.args[0] is matrix_client
    assert record.record_id in send_image.await_args.kwargs["filename"]


@pytest.mark.asyncio
async def test_qr_unexpected_upload_failure_falls_back_to_url_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    record = _record()
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    monkeypatch.setattr(
        plugin, "_beacon_join_url", lambda _record: "https://meshtastic.org/e/#abc"
    )
    monkeypatch.setattr(
        "mmrelay.plugins.mesh_beacon_plugin._qr_image",
        lambda _url, label=None: object(),
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.connect_matrix", AsyncMock(return_value=_matrix_client())
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.send_image",
        AsyncMock(side_effect=RuntimeError("upload failed")),
    )

    await plugin._send_beacon_qr("!room:example", record)

    assert plugin.send_matrix_message.await_count == 2
    assert "!beacons url ID" in plugin.send_matrix_message.await_args.args[1]


# --- Codecov patch-coverage gap tests ------------------------------------------
#
# These tests target the exact lines the CI coverage upload reports as missed
# for this plugin: helper fail-closed arms, readiness lifecycle outcomes,
# storage failure handling, announce validation and delivery failures, command
# dispatch branches, and the real ChannelSet join-URL construction.


def test_record_loader_rejects_non_mapping_and_offerless_rows() -> None:
    assert _BeaconRecord.from_dict("junk") is None
    assert _BeaconRecord.from_dict(None) is None
    offerless = _record(_FakeBeacon(has_offer=False)).to_dict()
    assert _BeaconRecord.from_dict(offerless) is None


@pytest.mark.parametrize("unusable", ["nope", 5, {"a": 1}])
def test_record_loader_resets_unusable_room_lists(unusable: object) -> None:
    stored = _record().to_dict()
    stored["announced_rooms"] = unusable
    stored["dismissed_rooms"] = unusable

    record = _BeaconRecord.from_dict(stored)

    assert record is not None
    assert record.announced_rooms == []
    assert record.dismissed_rooms == []


def test_optional_float_ignores_none_bool_and_junk() -> None:
    assert _optional_float(None) is None
    assert _optional_float(True) is None
    assert _optional_float("not-a-number") is None
    assert _optional_float("-42.5") == -42.5


def test_channel_number_rejects_bools_negatives_and_junk() -> None:
    assert _channel_number(True) is None
    assert _channel_number(-1) is None
    assert _channel_number("-3") is None
    assert _channel_number("junk") is None
    assert _channel_number(1.5) is None
    assert _channel_number(" 7 ") == 7


def test_portnum_matching_accepts_names_and_numeric_strings() -> None:
    assert _is_mesh_beacon_portnum("mesh_beacon_app") is True
    assert _is_mesh_beacon_portnum("MESH_BEACON_APP") is True
    assert _is_mesh_beacon_portnum("37") is True
    assert _is_mesh_beacon_portnum(37) is True
    assert _is_mesh_beacon_portnum(True) is False
    assert _is_mesh_beacon_portnum(None) is False
    assert _is_mesh_beacon_portnum("nope") is False


def test_proto_field_helpers_fail_closed_on_plain_objects() -> None:
    plain = object()

    assert _has_offer(plain) is False
    assert _has_optional_field(plain, "offer_preset") is False
    assert _enum_name(plain, "offer_region", 1) is None
    assert _enum_name(_FakeBeacon(region=0), "offer_region", 0) is None


def test_clean_text_treats_non_strings_as_empty() -> None:
    assert _clean_text(42) == ""
    assert _clean_text("a\x00b\t c") == "a b c"


def test_psk_config_value_reports_unavailable_for_non_bytes() -> None:
    assert _psk_config_value(None) == "unavailable"
    assert _psk_config_value("key") == "unavailable"


def test_matrix_room_entries_reads_dict_shaped_room_maps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import mmrelay.matrix_utils as matrix_utils

    room = {"id": "!a:example", "meshtastic_channel": 0}
    monkeypatch.setattr(matrix_utils, "matrix_rooms", {"first": room})
    assert _matrix_room_entries() == [room]
    monkeypatch.setattr(matrix_utils, "matrix_rooms", "junk")
    assert _matrix_room_entries() == []


def test_age_text_reports_relative_buckets() -> None:
    now = time.time()
    assert _age_text(now - 30) == "just now"
    assert _age_text(now - 90) == "1m ago"
    assert _age_text(now - 3 * 3600) == "3h ago"
    assert _age_text(now - 72 * 3600) == "3d ago"


def test_qr_image_render_pipeline_produces_an_image(monkeypatch) -> None:
    import segno

    from mmrelay.plugins.mesh_beacon_plugin import _qr_image

    # The suite doubles PIL session-wide, so pin the render contract on the
    # real segno call: the compact default saves at scale 4 with a 4-module
    # quiet zone (a full offer URL lands near 260 px on a side).
    captured: list[dict[str, object]] = []
    real_save = segno.QRCode.save

    def spy_save(self: object, target: object, **save_kwargs: object):
        captured.append(save_kwargs)
        return real_save(self, target, **save_kwargs)

    monkeypatch.setattr(segno.QRCode, "save", spy_save)

    image = _qr_image("https://meshtastic.org/e/#abc123")

    assert image is not None
    assert image.load is not None
    assert captured == [{"kind": "png", "scale": 4, "border": 4}]


def test_qr_label_composes_advertised_offer_fields(monkeypatch) -> None:
    _apponly_pb2, _config_pb2, mesh_beacon_pb2 = _real_join_protobuf(monkeypatch)
    from mmrelay.plugins.mesh_beacon_plugin import _qr_label

    record = _real_beacon_record(
        mesh_beacon_pb2, name="MEDRE-LAB", region=1, preset=16, slot=20
    )

    assert _qr_label(record) == "MEDRE-LAB · US / MEDIUM_TURBO · slot 20"


def test_qr_label_omits_unadvertised_fields(monkeypatch) -> None:
    _apponly_pb2, _config_pb2, mesh_beacon_pb2 = _real_join_protobuf(monkeypatch)
    from mmrelay.plugins.mesh_beacon_plugin import _qr_label

    named_only = _real_beacon_record(
        mesh_beacon_pb2,
        name="Solo",
        region=None,
        preset=None,
        fallback_region=None,
        fallback_preset=None,
    )
    unparseable = _record()
    unparseable.payload_b64 = "not-base64!!"

    assert _qr_label(named_only) == "Solo"
    assert _qr_label(unparseable) is None


@pytest.mark.asyncio
async def test_qr_label_config_gates_caption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    record = _record()
    plugin._received_beacons = [record]
    monkeypatch.setattr(
        plugin, "_beacon_join_url", lambda _record: "https://meshtastic.org/e/#abc"
    )
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    captured: dict[str, object] = {}

    def fake_qr_image(url: str, label: str | None = None) -> object:
        captured["label"] = label
        return object()

    monkeypatch.setattr("mmrelay.plugins.mesh_beacon_plugin._qr_image", fake_qr_image)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.connect_matrix",
        AsyncMock(return_value=_matrix_client()),
    )
    monkeypatch.setattr("mmrelay.matrix_utils.send_image", AsyncMock())

    await plugin._send_beacon_qr("!room:example", record)
    assert captured["label"] is not None

    plugin.config = {"qr_label": False}
    await plugin._send_beacon_qr("!room:example", record)
    assert captured["label"] is None


@pytest.mark.asyncio
async def test_qr_label_config_rejects_non_bool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin(qr_label="yes")
    record = _record()
    plugin._received_beacons = [record]
    monkeypatch.setattr(
        plugin, "_beacon_join_url", lambda _record: "https://meshtastic.org/e/#abc"
    )
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    captured: dict[str, object] = {}

    def fake_qr_image(url: str, label: str | None = None) -> object:
        captured["label"] = label
        return object()

    monkeypatch.setattr("mmrelay.plugins.mesh_beacon_plugin._qr_image", fake_qr_image)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.connect_matrix",
        AsyncMock(return_value=_matrix_client()),
    )
    monkeypatch.setattr("mmrelay.matrix_utils.send_image", AsyncMock())

    await plugin._send_beacon_qr("!room:example", record)

    assert captured["label"] is None
    plugin.logger.error.assert_any_call("mesh_beacon.qr_label must be true or false")


def test_plugin_metadata_surfaces_beacon_commands() -> None:
    plugin = _plugin()

    assert plugin.description
    assert plugin.get_matrix_commands() == ["beacons", "mesh_beacon"]


def test_stop_without_subscription_and_repeated_stop_are_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import mmrelay.plugins.mesh_beacon_plugin as plugin_module

    plugin = _plugin()
    plugin.on_stop()

    pub = MagicMock()
    pub.unsubscribe.side_effect = ValueError("no listener for topic")
    monkeypatch.setattr(plugin_module, "pub", pub)
    plugin._connection_subscribed = True

    plugin.on_stop()

    plugin.logger.debug.assert_called_once()
    assert plugin._connection_subscribed is False


@pytest.mark.parametrize(
    ("flags", "supported", "write_error", "expected_log", "expected_writes"),
    [
        (0, True, None, "info", 1),
        (1, True, None, "debug", 0),
        (0, False, None, "warning", 0),
        (0, True, RuntimeError("write failed"), "exception", 1),
    ],
)
def test_ready_event_enables_listening_with_operator_visible_outcome(
    monkeypatch: pytest.MonkeyPatch,
    flags: int,
    supported: bool,
    write_error: RuntimeError | None,
    expected_log: str,
    expected_writes: int,
) -> None:
    plugin = _plugin()
    interface = _Interface(flags=flags, supported=supported)
    if write_error is not None:
        interface.localNode.writeConfig.side_effect = write_error
    monkeypatch.setattr("mmrelay.meshtastic_utils.meshtastic_client", None)

    plugin.start()
    plugin._on_meshtastic_ready(interface)
    plugin.on_stop()

    def _listener_mentions(level: str) -> list[Any]:
        calls = getattr(plugin.logger, level).call_args_list
        return [
            call
            for call in calls
            if any("Mesh Beacon" in str(argument) for argument in call.args)
        ]

    assert len(_listener_mentions(expected_log)) == 1
    for level in ("info", "debug", "warning", "exception"):
        if level != expected_log:
            assert _listener_mentions(level) == []
    assert interface.localNode.writeConfig.call_count == expected_writes


def test_listener_capability_reports_unreadable_module_config() -> None:
    interface = _Interface()
    interface.localNode.moduleConfig.HasField = MagicMock(
        side_effect=ValueError("unreadable")
    )

    with pytest.raises(MeshBeaconCapabilityError, match="did not expose"):
        _plugin().ensure_listening(interface)


def test_history_loader_survives_storage_failures() -> None:
    failing = _plugin()
    failing.get_node_data = MagicMock(side_effect=RuntimeError("db closed"))
    failing._load_history()
    failing.logger.exception.assert_called_once()
    assert failing._received_beacons == []

    junk = _plugin()
    junk.get_node_data = MagicMock(return_value={"not": "a list"})
    junk._load_history()
    assert junk._received_beacons == []


def test_history_loader_caps_restored_rows() -> None:
    rows = [
        {**_record().to_dict(), "sender_key": str(100 + index)} for index in range(30)
    ]
    plugin = _plugin()
    plugin.get_node_data = MagicMock(return_value=rows)

    plugin._load_history()

    assert len(plugin._received_beacons) == 20


@pytest.mark.asyncio
async def test_persist_history_logs_failures_without_raising() -> None:
    plugin = _plugin()
    plugin.set_node_data = MagicMock(side_effect=RuntimeError("disk full"))

    assert await plugin._persist_history() is False

    plugin.logger.exception.assert_called_once()


@pytest.mark.asyncio
async def test_beacon_without_protobuf_payload_is_consumed() -> None:
    plugin = _plugin()
    packet = {"decoded": {"portnum": 37, "meshbeacon": {"raw": "not-a-beacon"}}}

    assert await plugin.handle_meshtastic_message(packet, None, None, None) is True

    plugin.logger.warning.assert_called_once()
    assert plugin._received_beacons == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config", "expected_sends"),
    [
        ({"announce": "yes"}, 0),
        ({"announce": False}, 0),
        ({"announce_repeats": "yes"}, 1),
    ],
)
async def test_announce_settings_are_validated(
    monkeypatch: pytest.MonkeyPatch,
    config: dict[str, Any],
    expected_sends: int,
) -> None:
    plugin = _plugin(**config)
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )

    assert (
        await plugin.handle_meshtastic_message(
            _packet(_FakeBeacon()), "Node", None, None
        )
        is True
    )

    assert plugin.send_matrix_message.await_count == expected_sends
    assert len(plugin._received_beacons) == 1
    assert plugin.logger.error.call_count == (
        1 if any(isinstance(value, str) for value in config.values()) else 0
    )


@pytest.mark.asyncio
async def test_announce_send_exception_does_not_block_other_rooms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin.send_matrix_message = AsyncMock(
        side_effect=[RuntimeError("send failed"), _confirmed_response("!two:example")]
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [
            {"id": "!one:example", "meshtastic_channel": 0},
            {"id": "!two:example", "meshtastic_channel": 0},
        ],
    )

    assert (
        await plugin.handle_meshtastic_message(
            _packet(_FakeBeacon()), "Node", None, None
        )
        is True
    )

    assert plugin.send_matrix_message.await_count == 2
    plugin.logger.exception.assert_called_once()
    assert plugin._received_beacons[0].announced_rooms == ["!two:example"]


@pytest.mark.asyncio
async def test_packet_without_channel_defaults_to_primary_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mesh:example", "meshtastic_channel": 0}],
    )
    packet = _packet(_FakeBeacon())
    packet.pop("channel")

    assert await plugin.handle_meshtastic_message(packet, None, None, None) is True

    assert len(plugin._received_beacons) == 1
    assert plugin._received_beacons[0].source_channel == 0
    plugin.send_matrix_message.assert_awaited_once()
    assert plugin.send_matrix_message.await_args.args[0] == "!mesh:example"


def test_room_channel_is_none_for_unmapped_rooms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("mmrelay.matrix_utils.matrix_rooms", [])
    assert _plugin()._room_channel("!unknown:example") is None


def test_unmapped_room_cannot_recall_legacy_unknown_channel_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin._received_beacons = [_record(channel=None)]
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!mapped:example", "meshtastic_channel": 0}],
    )

    assert plugin._visible_records("!unmapped:example") == []


@pytest.mark.asyncio
async def test_non_command_message_is_ignored() -> None:
    plugin = _plugin()
    plugin.get_matching_matrix_command_with_args = MagicMock(return_value=None)

    assert (
        await plugin.handle_room_message(SimpleNamespace(room_id="!r"), _event(), "")
        is False
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command", ["show nope", "url nope", "qr nope", "dismiss nope"]
)
async def test_unknown_selectors_reply_with_guidance(
    monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    plugin = _plugin()
    plugin._received_beacons = [_record(channel=0)]
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    plugin.get_matching_matrix_command_with_args = MagicMock(
        return_value=("beacons", command)
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!room:example", "meshtastic_channel": 0}],
    )

    assert (
        await plugin.handle_room_message(_room(can_redact=True), _event(), "") is True
    )

    body = plugin.send_matrix_message.await_args.args[1]
    assert "No saved Mesh Beacon matches" in body


@pytest.mark.asyncio
async def test_dismiss_dispatch_persists_room_tombstone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    record = _record(channel=0)
    plugin._received_beacons = [record]
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    plugin.get_matching_matrix_command_with_args = MagicMock(
        return_value=("beacons", f"dismiss {record.record_id}")
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!room:example", "meshtastic_channel": 0}],
    )

    await plugin.handle_room_message(_room(can_redact=True), _event(), "")

    assert record.dismissed_rooms == ["!room:example"]
    plugin.set_node_data.assert_called_once()
    body = plugin.send_matrix_message.await_args.args[1]
    assert "Dismissed Mesh Beacon" in body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("argument", "expected_fragment"),
    [("show", "Usage: `!beacons"), ("frobnicate now", "Usage: `!beacons")],
)
async def test_incomplete_and_unknown_commands_show_usage(
    monkeypatch: pytest.MonkeyPatch, argument: str, expected_fragment: str
) -> None:
    plugin = _plugin()
    plugin._received_beacons = [_record(channel=0)]
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    plugin.get_matching_matrix_command_with_args = MagicMock(
        return_value=("beacons", argument)
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!room:example", "meshtastic_channel": 0}],
    )

    await plugin.handle_room_message(_room(can_redact=True), _event(), "")

    body = plugin.send_matrix_message.await_args.args[1]
    assert expected_fragment in body
    assert "moderator-only" in body


@pytest.mark.asyncio
async def test_bare_command_id_shows_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    record = _record(channel=0)
    plugin._received_beacons = [record]
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    plugin.get_matching_matrix_command_with_args = MagicMock(
        return_value=("beacons", record.record_id)
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!room:example", "meshtastic_channel": 0}],
    )

    await plugin.handle_room_message(
        SimpleNamespace(room_id="!room:example"), _event(), ""
    )

    body = plugin.send_matrix_message.await_args.args[1]
    assert record.record_id in body
    assert "**PSK:**" in body


@pytest.mark.asyncio
async def test_empty_list_reply_states_empty_inbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    plugin.get_matching_matrix_command_with_args = MagicMock(
        return_value=("beacons", "list")
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!room:example", "meshtastic_channel": 0}],
    )

    await plugin.handle_room_message(
        SimpleNamespace(room_id="!room:example"), _event(), ""
    )

    body = plugin.send_matrix_message.await_args.args[1]
    assert "No Mesh Beacon invitations have been captured here yet." in body


def test_find_beacon_record_rejects_junk_and_out_of_range() -> None:
    records = [_record()]

    assert Plugin._find_beacon_record("not-an-id", records) is None
    assert Plugin._find_beacon_record("5", records) is None
    assert Plugin._find_beacon_record("1", records) is records[0]


def test_detail_includes_frequency_slot_and_moderator_actions() -> None:
    record = _record(_FakeBeacon(frequency_slot=20))
    plugin = _plugin()

    detail = plugin._beacon_detail_text(record, can_manage=True)
    announcement = plugin._announcement_text(record)

    assert "**Frequency slot:** `20`" in detail
    assert "!beacons dismiss" in detail
    assert "slot `20`" in announcement


def _real_join_protobuf(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, Any]:
    """Expose the installed client's real protobuf modules for join-URL tests.

    The suite replaces the meshtastic namespace with doubles; briefly import the
    real descriptors, restore the doubles, and attach the real join-URL modules
    to the double parent so in-process calls exercise real serialization. The
    double's attributes are pinned first so monkeypatch teardown restores the
    mock children instead of deleting them.
    """
    saved = {
        name: module
        for name, module in sys.modules.items()
        if name == "meshtastic" or name.startswith("meshtastic.")
    }
    for name in saved:
        del sys.modules[name]
    try:
        from meshtastic.protobuf import (
            apponly_pb2,
            config_pb2,
            mesh_beacon_pb2,
        )
    finally:
        for name in [
            name
            for name in sys.modules
            if name == "meshtastic" or name.startswith("meshtastic.")
        ]:
            del sys.modules[name]
        sys.modules.update(saved)
    double = sys.modules["meshtastic.protobuf"]
    _pin_lazy_mock_attributes(double, "apponly_pb2", "config_pb2", "mesh_beacon_pb2")
    monkeypatch.setattr(double, "apponly_pb2", apponly_pb2, raising=False)
    monkeypatch.setattr(double, "config_pb2", config_pb2, raising=False)
    monkeypatch.setattr(double, "mesh_beacon_pb2", mesh_beacon_pb2, raising=False)
    return apponly_pb2, config_pb2, mesh_beacon_pb2


def _real_beacon_record(
    mesh_beacon_pb2: Any,
    *,
    name: str = "Community",
    psk: bytes = b"join-key",
    region: int | None = 1,
    preset: int | None = 0,
    slot: int | None = None,
    fallback_region: int | None = 1,
    fallback_preset: int | None = 0,
) -> _BeaconRecord:
    beacon = mesh_beacon_pb2.MeshBeacon()
    beacon.offer_channel.name = name
    beacon.offer_channel.psk = psk
    if region is not None:
        beacon.offer_region = region
    if preset is not None:
        beacon.offer_preset = preset
    if slot is not None and "offer_frequency_slot" in beacon.DESCRIPTOR.fields_by_name:
        beacon.offer_frequency_slot = slot
    return _BeaconRecord(
        sender_key="123",
        sender="Some Node",
        payload_b64=base64.b64encode(beacon.SerializeToString()).decode("ascii"),
        source_channel=0,
        first_seen=1,
        last_seen=2,
        rssi=None,
        snr=None,
        fallback_region=fallback_region,
        fallback_preset=fallback_preset,
    )


def test_join_url_encodes_slot_and_safe_radio_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apponly_pb2, _config_pb2, mesh_beacon_pb2 = _real_join_protobuf(monkeypatch)
    record = _real_beacon_record(mesh_beacon_pb2, slot=42)

    url = Plugin._beacon_join_url(record)

    assert url is not None and url.startswith("https://meshtastic.org/e/#")
    fragment = url.split("#", 1)[1]
    payload = base64.urlsafe_b64decode(fragment + "=" * (-len(fragment) % 4))
    shared = apponly_pb2.ChannelSet.FromString(payload)
    assert shared.settings[0].name == "Community"
    assert shared.settings[0].module_settings.position_precision == 0
    assert shared.lora_config.use_preset is True
    assert shared.lora_config.hop_limit == 3
    assert shared.lora_config.tx_enabled is True
    if "offer_frequency_slot" in mesh_beacon_pb2.MeshBeacon.DESCRIPTOR.fields_by_name:
        assert shared.lora_config.channel_num == 42


def test_join_url_uses_receiver_snapshot_when_beacon_omits_radio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apponly_pb2, config_pb2, mesh_beacon_pb2 = _real_join_protobuf(monkeypatch)
    us = int(config_pb2.Config.LoRaConfig.US)
    long_fast = int(config_pb2.Config.LoRaConfig.LONG_FAST)
    record = _real_beacon_record(
        mesh_beacon_pb2,
        region=None,
        preset=None,
        fallback_region=us,
        fallback_preset=long_fast,
    )

    url = Plugin._beacon_join_url(record)

    assert url is not None
    fragment = url.split("#", 1)[1]
    payload = base64.urlsafe_b64decode(fragment + "=" * (-len(fragment) % 4))
    shared = apponly_pb2.ChannelSet.FromString(payload)
    assert shared.lora_config.region == us
    assert shared.lora_config.modem_preset == long_fast


def test_join_url_omits_lora_config_without_any_region(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apponly_pb2, _config_pb2, mesh_beacon_pb2 = _real_join_protobuf(monkeypatch)
    record = _real_beacon_record(
        mesh_beacon_pb2, region=None, preset=None, fallback_region=None
    )

    url = Plugin._beacon_join_url(record)

    assert url is not None
    fragment = url.split("#", 1)[1]
    payload = base64.urlsafe_b64decode(fragment + "=" * (-len(fragment) % 4))
    shared = apponly_pb2.ChannelSet.FromString(payload)
    assert not shared.HasField("lora_config")
    assert shared.settings[0].name == "Community"


def test_join_url_fails_closed_for_corrupt_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _real_join_protobuf(monkeypatch)
    record = _record()
    record.payload_b64 = "not base64!"

    assert Plugin._beacon_join_url(record) is None


@pytest.mark.asyncio
async def test_url_dispatch_replies_with_join_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _apponly_pb2, _config_pb2, mesh_beacon_pb2 = _real_join_protobuf(monkeypatch)
    plugin = _plugin()
    record = _real_beacon_record(mesh_beacon_pb2)
    plugin._received_beacons = [record]
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    plugin.get_matching_matrix_command_with_args = MagicMock(
        return_value=("beacons", f"url {record.record_id}")
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!room:example", "meshtastic_channel": 0}],
    )

    assert (
        await plugin.handle_room_message(
            SimpleNamespace(room_id="!room:example"), _event(), ""
        )
        is True
    )

    body = plugin.send_matrix_message.await_args.args[1]
    assert "meshtastic.org/e/#" in body
    assert "meshtastic --seturl" in body


@pytest.mark.asyncio
async def test_url_dispatch_reports_unencodable_invitations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    record = _record(_FakeBeacon(has_offer=False))
    plugin._received_beacons = [record]
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    plugin.get_matching_matrix_command_with_args = MagicMock(
        return_value=("beacons", f"url {record.record_id}")
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!room:example", "meshtastic_channel": 0}],
    )

    await plugin.handle_room_message(
        SimpleNamespace(room_id="!room:example"), _event(), ""
    )

    body = plugin.send_matrix_message.await_args.args[1]
    assert "could not be encoded as a safe ChannelSet" in body


@pytest.mark.asyncio
async def test_qr_dispatch_renders_real_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _apponly_pb2, _config_pb2, mesh_beacon_pb2 = _real_join_protobuf(monkeypatch)
    plugin = _plugin()
    record = _real_beacon_record(mesh_beacon_pb2)
    plugin._received_beacons = [record]
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    plugin.get_matching_matrix_command_with_args = MagicMock(
        return_value=("beacons", f"qr {record.record_id}")
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!room:example", "meshtastic_channel": 0}],
    )
    send_image = AsyncMock()
    monkeypatch.setattr(
        "mmrelay.matrix_utils.connect_matrix", AsyncMock(return_value=_matrix_client())
    )
    monkeypatch.setattr("mmrelay.matrix_utils.send_image", send_image)

    assert (
        await plugin.handle_room_message(
            SimpleNamespace(room_id="!room:example"), _event(), ""
        )
        is True
    )

    send_image.assert_awaited_once()
    assert record.record_id in send_image.await_args.kwargs["filename"]


@pytest.mark.asyncio
async def test_qr_unencodable_invitation_falls_back_to_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    record = _record()
    monkeypatch.setattr(plugin, "_beacon_join_url", lambda _record: None)

    await plugin._send_beacon_qr("!room:example", record)

    body = plugin.send_matrix_message.await_args.args[1]
    assert "could not be encoded as a QR invitation" in body


@pytest.mark.asyncio
async def test_qr_render_failure_falls_back_to_url_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    record = _record()
    monkeypatch.setattr(
        plugin, "_beacon_join_url", lambda _record: "https://meshtastic.org/e/#abc"
    )

    def _boom(_url: str, label: str | None = None) -> Any:
        raise ImportError("segno missing")

    monkeypatch.setattr("mmrelay.plugins.mesh_beacon_plugin._qr_image", _boom)

    await plugin._send_beacon_qr("!room:example", record)

    plugin.logger.exception.assert_called_once()
    body = plugin.send_matrix_message.await_args.args[1]
    assert "QR rendering failed" in body


@pytest.mark.asyncio
async def test_qr_upload_failure_falls_back_to_url_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    record = _record()
    monkeypatch.setattr(
        plugin, "_beacon_join_url", lambda _record: "https://meshtastic.org/e/#abc"
    )
    monkeypatch.setattr(
        "mmrelay.plugins.mesh_beacon_plugin._qr_image",
        lambda _url, label=None: object(),
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.connect_matrix", AsyncMock(return_value=_matrix_client())
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.send_image",
        AsyncMock(side_effect=ImageUploadError("upload rejected")),
    )

    await plugin._send_beacon_qr("!room:example", record)

    plugin.logger.exception.assert_called_once()
    body = plugin.send_matrix_message.await_args.args[1]
    assert "Failed to upload the QR image" in body


@pytest.mark.asyncio
async def test_qr_missing_matrix_client_falls_back_to_url_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin()
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    record = _record()
    monkeypatch.setattr(
        plugin, "_beacon_join_url", lambda _record: "https://meshtastic.org/e/#abc"
    )
    monkeypatch.setattr(
        "mmrelay.plugins.mesh_beacon_plugin._qr_image",
        lambda _url, label=None: object(),
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.connect_matrix", AsyncMock(return_value=None)
    )

    await plugin._send_beacon_qr("!room:example", record)

    plugin.logger.exception.assert_called_once()
    body = plugin.send_matrix_message.await_args.args[1]
    assert "Failed to upload the QR image" in body


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["dismiss 1", "clear"])
async def test_moderation_reports_database_failure_without_durable_success(
    monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    import sqlite3

    plugin = _plugin()
    record = _record()
    plugin._received_beacons = [record]
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    plugin.get_matching_matrix_command_with_args = MagicMock(
        return_value=("beacons", command)
    )
    # Exercise the plugin/base/database path, failing at the SQLite boundary.
    monkeypatch.setattr(plugin, "set_node_data", Plugin.set_node_data.__get__(plugin))
    manager = SimpleNamespace(
        run_sync=MagicMock(side_effect=sqlite3.OperationalError("disk full"))
    )
    monkeypatch.setattr("mmrelay.db_utils._get_db_manager", lambda: manager)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": "!room:example", "meshtastic_channel": 0}],
    )

    await plugin.handle_room_message(_room(can_redact=True), _event(), "")

    reply = plugin.send_matrix_message.await_args.args[1]
    assert "saving failed" in reply
    assert "may reappear after restart" in reply
    assert "Dismissed" not in reply and "Cleared" not in reply
    assert record.dismissed_rooms == ["!room:example"]
    manager.run_sync.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("encrypted", [False, True])
async def test_qr_send_delegates_to_send_image(
    monkeypatch: pytest.MonkeyPatch, encrypted: bool
) -> None:
    plugin = _plugin()
    record = _record()
    plugin.send_matrix_message = AsyncMock(return_value=_confirmed_response())
    monkeypatch.setattr(
        plugin, "_beacon_join_url", lambda _: "https://meshtastic.org/e/#abc"
    )
    image = object()
    monkeypatch.setattr(
        "mmrelay.plugins.mesh_beacon_plugin._qr_image",
        lambda _url, label=None: image,
    )
    client = _matrix_client(encrypted=encrypted)
    send_image = AsyncMock()
    monkeypatch.setattr(
        "mmrelay.matrix_utils.connect_matrix", AsyncMock(return_value=client)
    )
    monkeypatch.setattr("mmrelay.matrix_utils.send_image", send_image)

    await plugin._send_beacon_qr("!room:example", record)

    send_image.assert_awaited_once_with(
        client,
        "!room:example",
        image,
        filename=f"mesh-beacon-{record.record_id}.png",
    )
    client.upload.assert_not_awaited()
    client.room_send.assert_not_awaited()


def test_announcement_rooms_without_any_channel_is_empty() -> None:
    plugin = _plugin()

    assert plugin._announcement_rooms(None) == []


def test_announcement_text_omits_empty_message_and_metadata() -> None:
    plugin = _plugin()
    record = _record(_FakeBeacon(message="", region=0, preset=None, frequency_slot=0))
    record.rssi = None
    record.snr = None

    text = plugin._announcement_text(record)

    assert "Saved as" in text
    assert "Join us" not in text
    assert "\n> " not in text
    assert "slot" not in text
    assert "UNSET" not in text
    assert "RSSI" not in text
    assert "SNR" not in text


def test_detail_text_omits_absent_fields_and_reports_partial_signal() -> None:
    plugin = _plugin()
    beacon = _FakeBeacon(message="", region=0, preset=None, frequency_slot=0)
    record = _BeaconRecord(
        sender_key="123",
        sender="Some Node",
        payload_b64=base64.b64encode(beacon.SerializeToString()).decode(),
        source_channel=None,
        first_seen=100,
        last_seen=200,
        rssi=None,
        snr=6.25,
        fallback_region=1,
        fallback_preset=0,
    )

    detail = plugin._beacon_detail_text(record)

    assert "**Signal:** SNR 6.25 dB" in detail
    assert "**Message:**" not in detail
    assert "**Region:**" not in detail
    assert "**Preset:**" not in detail
    assert "**Frequency slot:**" not in detail
    assert "Received on local channel" not in detail
    assert "RSSI" not in detail


def test_detail_text_reports_rssi_without_snr() -> None:
    plugin = _plugin()
    record = _record()
    record.snr = None

    detail = plugin._beacon_detail_text(record)

    assert "**Signal:** RSSI -88 dBm" in detail
    assert "SNR" not in detail


def test_detail_text_omits_signal_line_without_rf_metadata() -> None:
    record = _record()
    record.rssi = None
    record.snr = None

    assert "**Signal:**" not in _plugin()._beacon_detail_text(record)


def test_dismiss_record_is_idempotent() -> None:
    plugin = _plugin()
    record = _record()

    plugin._dismiss_record(record, "!room:example")
    plugin._dismiss_record(record, "!room:example")

    assert record.dismissed_rooms == ["!room:example"]


def test_clear_visible_records_skips_already_dismissed_rooms() -> None:
    plugin = _plugin()
    record = _record()
    record.dismissed_rooms.append("!room:example")

    count = plugin._clear_visible_records([record], "!room:example")

    assert count == 1
    assert record.dismissed_rooms == ["!room:example"]


def test_usage_text_hides_moderator_commands_without_permission() -> None:
    usage = Plugin._usage_text()

    assert "Usage: `!beacons [list]`" in usage
    assert "moderator-only" not in usage


def test_join_url_ignores_zero_frequency_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apponly_pb2, _config_pb2, mesh_beacon_pb2 = _real_join_protobuf(monkeypatch)
    record = _real_beacon_record(mesh_beacon_pb2, slot=0)

    url = Plugin._beacon_join_url(record)

    assert url is not None
    fragment = url.split("#", 1)[1]
    payload = base64.urlsafe_b64decode(fragment + "=" * (-len(fragment) % 4))
    shared = apponly_pb2.ChannelSet.FromString(payload)
    assert shared.lora_config.use_preset is True
    if "offer_frequency_slot" in mesh_beacon_pb2.MeshBeacon.DESCRIPTOR.fields_by_name:
        assert shared.lora_config.channel_num == 0
