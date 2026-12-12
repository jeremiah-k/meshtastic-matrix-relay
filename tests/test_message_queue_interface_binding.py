#!/usr/bin/env python3
"""
Test suite for binding queued radio sends to the live Meshtastic interface.

Covers the queue-ownership contract for Matrix-to-radio traffic:

- Core sends (chat text, structured replies, detection data) are stored as
  descriptions of what to send, never as callables bound to a specific
  interface instance.
- At send admission, descriptions resolve against the live interface, so a
  queued message survives a disconnect/reconnect and transmits on the
  replacement interface (including a different radio or channel layout).
- The intended channel is revalidated when interface ownership changes.
- Plugin-supplied callables that cannot be rebound keep their exact
  compatibility behavior.
"""

import asyncio
import contextlib
import unittest
from concurrent.futures import Executor, ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import patch

import pytest

import mmrelay.meshtastic_utils as meshtastic_utils
from mmrelay.message_queue import MessageQueue, SendOperation

pytestmark = pytest.mark.usefixtures("reset_meshtastic_globals")

TEST_CHANNEL_INDEX = 1


class FakeMeshtasticInterface:
    """
    Minimal stand-in for a Meshtastic interface client.

    Records sendText/sendData calls so tests can assert which interface
    instance actually transmitted.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self.localNode = SimpleNamespace(
            channels=[self.channel(0, b"primary"), self.channel(1, b"secondary")],
            localConfig=SimpleNamespace(
                lora=SimpleNamespace(SerializeToString=lambda **_: b"same-rf-config")
            ),
        )
        self.sent_packets = []
        self.sent_text: list[dict[str, Any]] = []
        self.sent_data: list[dict[str, Any]] = []

    @staticmethod
    def channel(index, settings, role=None):
        return SimpleNamespace(
            index=index,
            role=role if role is not None else (1 if index == 0 else 2),
            HasField=lambda field: field == "settings",
            settings=SimpleNamespace(SerializeToString=lambda **_: settings),
        )

    def _generatePacketId(self):
        return 123

    def _sendPacket(self, packet, **kwargs):
        self.sent_packets.append(packet)
        return packet

    def sendText(self, text: str, channelIndex: int = 0, **kwargs: Any) -> dict:
        """
        Simulate a radio text broadcast and record the call.

        Parameters:
            text (str): Message body to transmit.
            channelIndex (int): Mesh channel index the message targets.
            **kwargs: Additional send arguments to record.

        Returns:
            dict: A fabricated send result carrying a per-interface id.
        """
        self.sent_text.append({"text": text, "channelIndex": channelIndex, **kwargs})
        return {"id": f"{self.name}-t{len(self.sent_text)}"}

    def sendData(
        self, data: bytes, channelIndex: int = 0, **kwargs: Any
    ) -> dict[str, Any]:
        """
        Simulate a radio data packet and record the call.

        Parameters:
            data (bytes): Payload bytes to transmit.
            channelIndex (int): Mesh channel index the packet targets.
            **kwargs: Additional send arguments to record.

        Returns:
            dict: A fabricated send result carrying a per-interface id.
        """
        self.sent_data.append({"data": data, "channelIndex": channelIndex, **kwargs})
        return {"id": f"{self.name}-d{len(self.sent_data)}"}


class TestDescriptionBasedQueueItems(unittest.TestCase):
    """Core sends are queued as descriptions, not interface-bound callables."""

    def setUp(self) -> None:
        """
        Create a deterministic queue, a dedicated event loop, and a live fake
        interface registered as the global Meshtastic client.

        The loop's run_in_executor is replaced with a synchronous wrapper so
        queued sends execute inline while preserving the awaitable contract.
        """
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.original_run_in_executor = self.loop.run_in_executor

        def sync_run_in_executor(
            executor: Executor | None, func: Callable[..., Any], *args: Any
        ) -> asyncio.Future[Any]:
            """
            Execute the callable inline and return a completed Future.

            Parameters:
                executor: Executor argument (unused; execution is inline).
                func: Callable to execute.
                *args: Positional arguments passed to the callable.

            Returns:
                asyncio.Future: Future completed with the result or exception.
            """
            fut = self.loop.create_future()
            try:
                fut.set_result(func(*args))
            except Exception as exc:
                fut.set_exception(exc)
            return fut

        self.loop.run_in_executor = sync_run_in_executor

        self.client_a = FakeMeshtasticInterface("radio-a")
        self.client_b = FakeMeshtasticInterface("radio-b")
        meshtastic_utils.meshtastic_client = self.client_a

        self.queue = self._make_ready_queue()

    def tearDown(self) -> None:
        """
        Restore the global client and the loop's executor hook, shut down the
        queue executor, and close the dedicated event loop.
        """
        self.queue._running = False
        if self.queue._executor is not None:
            self.queue._executor.shutdown(wait=False, cancel_futures=True)
            self.queue._executor = None
        self.loop.run_in_executor = self.original_run_in_executor
        if not self.loop.is_closed():
            self.loop.close()
        with contextlib.suppress(Exception):
            asyncio.set_event_loop(None)

    def _make_ready_queue(self) -> MessageQueue:
        """
        Build a MessageQueue marked running with an executor, but without a
        background processor task so tests drive _process_queue directly.

        Returns:
            MessageQueue: Queue prepared for deterministic in-test draining.
        """
        queue = MessageQueue()
        queue._running = True
        queue._message_delay = 0.1
        queue._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="MessageQueueBindingTest"
        )
        return queue

    async def _drain(self, max_ticks: int = 20) -> None:
        """
        Run the queue processor until it goes idle.

        The processor loop sleeps whenever it has nothing to send; each fake
        sleep keeps the loop alive for a bounded number of ticks and resets
        rate-limit state so multi-message drains never wait out the real
        inter-message delay.

        Parameters:
            max_ticks (int): Maximum number of idle polls before stopping.
        """
        ticks = {"count": 0}
        queue = self.queue

        async def _fake_sleep(_seconds: float) -> None:
            ticks["count"] += 1
            queue._last_send_mono = 0.0
            queue._last_attempt_mono = 0.0
            if ticks["count"] >= max_ticks:
                queue._running = False

        with (
            patch.object(queue, "ensure_processor_started"),
            patch("mmrelay.message_queue.asyncio.sleep", side_effect=_fake_sleep),
        ):
            await queue._process_queue()
        queue._running = True

    def _assert_rebound_reply(self, reply_id):
        class Decoded(SimpleNamespace):
            def CopyFrom(self, data):
                self.__dict__.update(data.__dict__)

        protobuf = SimpleNamespace(
            Data=SimpleNamespace,
            MeshPacket=lambda: SimpleNamespace(decoded=Decoded()),
        )
        with patch.object(meshtastic_utils, "mesh_pb2", protobuf):
            self.loop.run_until_complete(self._drain())
        self.assertEqual(self.client_a.sent_packets, [])
        self.assertEqual(len(self.client_b.sent_packets), 1)
        packet = self.client_b.sent_packets[0]
        self.assertEqual(packet.channel, TEST_CHANNEL_INDEX)
        self.assertEqual(packet.decoded.reply_id, reply_id)

    def test_stale_explicit_owner_rebinds_after_swap_before_enqueue(self):
        meshtastic_utils.meshtastic_client = self.client_b
        self.assertTrue(
            self.queue.enqueue(
                self.client_a.sendText,
                text="late producer",
                channelIndex=1,
                radio_interface=self.client_a,
            )
        )
        self.loop.run_until_complete(self._drain())
        self.assertEqual(self.client_a.sent_text, [])
        self.assertEqual(len(self.client_b.sent_text), 1)

    def test_replacement_channel_identity_mismatch_drops(self):
        self.assertTrue(
            self.queue.enqueue(self.client_a.sendText, text="private", channelIndex=1)
        )
        self.client_b.localNode.channels[1] = self.client_b.channel(1, b"different-key")
        meshtastic_utils.meshtastic_client = self.client_b
        self.loop.run_until_complete(self._drain())
        self.assertEqual(self.client_a.sent_text, [])
        self.assertEqual(self.client_b.sent_text, [])
        self.assertEqual(self.queue._dropped_messages, 1)

    def test_replacement_channel_identity_resolves_unique_moved_slot(self):
        self.assertTrue(
            self.queue.enqueue(self.client_a.sendText, text="private", channelIndex=1)
        )
        self.client_b.localNode.channels[1] = self.client_b.channel(3, b"secondary")
        meshtastic_utils.meshtastic_client = self.client_b
        self.loop.run_until_complete(self._drain())
        self.assertEqual(self.client_a.sent_text, [])
        self.assertEqual(self.client_b.sent_text[0]["channelIndex"], 3)

    def test_replacement_channel_identity_ambiguous_drops(self):
        self.assertTrue(
            self.queue.enqueue(self.client_a.sendText, text="private", channelIndex=1)
        )
        self.client_b.localNode.channels.append(self.client_b.channel(3, b"secondary"))
        meshtastic_utils.meshtastic_client = self.client_b
        self.loop.run_until_complete(self._drain())
        self.assertEqual(self.client_b.sent_text, [])
        self.assertEqual(self.queue._dropped_messages, 1)

    def test_invalid_positional_reply_channel_drops(self):
        from mmrelay.meshtastic.messaging import send_text_reply

        self.assertTrue(
            self.queue.enqueue(
                send_text_reply, self.client_a, "reply", 42, 0, False, -1
            )
        )
        meshtastic_utils.meshtastic_client = self.client_b
        self.loop.run_until_complete(self._drain())
        self.assertEqual(self.client_b.sent_packets, [])
        self.assertEqual(self.queue._dropped_messages, 1)

    def test_chat_send_is_stored_as_description_not_bound_method(self) -> None:
        """
        Ordinary Matrix chat enqueued via the live interface's sendText is
        stored as a TEXT description with the owning interface id, and the
        queue never retains the bound method for transmission.
        """
        accepted = self.queue.enqueue(
            self.client_a.sendText,
            text="hello mesh",
            channelIndex=TEST_CHANNEL_INDEX,
            description="Message from @alice:matrix.example.org",
        )

        self.assertTrue(accepted)
        message = self.queue._queue[0]
        self.assertIs(message.operation, SendOperation.TEXT)
        self.assertIsNone(message.send_function)
        self.assertEqual(message.interface_id, id(self.client_a))
        self.assertEqual(message.kwargs["text"], "hello mesh")
        self.assertEqual(message.kwargs["channelIndex"], TEST_CHANNEL_INDEX)

    def test_chat_send_rebinds_to_replacement_interface_after_reconnect(self) -> None:
        """
        A chat message queued during one session transmits on the replacement
        interface after a reconnect; the retired interface never sends it.
        """
        self.assertTrue(
            self.queue.enqueue(
                self.client_a.sendText,
                text="hello mesh",
                channelIndex=TEST_CHANNEL_INDEX,
                description="Message from @alice:matrix.example.org",
            )
        )

        # Disconnect cleared the old client and the replacement connected.
        meshtastic_utils.meshtastic_client = self.client_b
        self.loop.run_until_complete(self._drain())

        self.assertEqual(self.client_a.sent_text, [])
        self.assertEqual(len(self.client_b.sent_text), 1)
        self.assertEqual(self.client_b.sent_text[0]["text"], "hello mesh")
        self.assertEqual(self.client_b.sent_text[0]["channelIndex"], TEST_CHANNEL_INDEX)

    def test_reply_send_rebinds_with_positional_interface(self) -> None:
        """
        A structured reply queued with the interface as the first positional
        argument (the reply-path shape) rebinds to the replacement interface.
        """
        from mmrelay.meshtastic.messaging import send_text_reply

        self.assertTrue(
            self.queue.enqueue(
                send_text_reply,
                self.client_a,
                text="reply body",
                reply_id=42,
                channelIndex=TEST_CHANNEL_INDEX,
                description="Reply from @bob:matrix.example.org to message 42",
            )
        )

        message = self.queue._queue[0]
        self.assertIs(message.operation, SendOperation.REPLY)
        self.assertEqual(message.interface_id, id(self.client_a))
        self.assertNotIn("interface", message.kwargs)

        meshtastic_utils.meshtastic_client = self.client_b
        self._assert_rebound_reply(42)

    def test_reaction_reply_send_rebinds_with_interface_kwarg(self) -> None:
        """
        A reaction relayed as a structured reply with an interface keyword
        (the reaction-path shape) rebinds to the replacement interface.
        """
        from mmrelay.meshtastic.messaging import send_text_reply

        self.assertTrue(
            self.queue.enqueue(
                send_text_reply,
                interface=self.client_a,
                text="@carol reacted 👍",
                reply_id=7,
                channelIndex=TEST_CHANNEL_INDEX,
                description="Local reaction from @carol:matrix.example.org",
            )
        )

        message = self.queue._queue[0]
        self.assertIs(message.operation, SendOperation.REPLY)
        self.assertEqual(message.kwargs.get("interface"), None)

        meshtastic_utils.meshtastic_client = self.client_b
        self._assert_rebound_reply(7)

    def test_detection_packet_send_rebinds_to_replacement_interface(self) -> None:
        """
        A detection-sensor data packet queued via sendData on the live
        interface transmits on the replacement interface after reconnect.
        """
        self.assertTrue(
            self.queue.enqueue(
                self.client_a.sendData,
                data=b"detection-ping",
                channelIndex=TEST_CHANNEL_INDEX,
                portNum="DETECTION_SENSOR_APP",
                description="Detection sensor data from @dave:matrix.example.org",
            )
        )

        message = self.queue._queue[0]
        self.assertIs(message.operation, SendOperation.DATA)

        meshtastic_utils.meshtastic_client = self.client_b
        self.loop.run_until_complete(self._drain())

        self.assertEqual(self.client_a.sent_data, [])
        self.assertEqual(len(self.client_b.sent_data), 1)
        self.assertEqual(self.client_b.sent_data[0]["data"], b"detection-ping")
        self.assertEqual(self.client_b.sent_data[0]["portNum"], "DETECTION_SENSOR_APP")

    def test_ownership_change_revalidates_channel_index(self) -> None:
        """
        When interface ownership changes, a description whose channel index no
        longer satisfies the validated contract is dropped instead of sent,
        while a valid sibling message still rebinds and transmits.
        """
        self.assertTrue(
            self.queue.enqueue(
                self.client_a.sendText,
                text="invalid after rebind",
                channelIndex=0,
                description="Message from @eve:matrix.example.org",
            )
        )
        # Model a channel layout the replacement radio cannot honor: the
        # stored description no longer carries a validated channel index.
        self.queue._queue[0].kwargs["channelIndex"] = -1

        self.assertTrue(
            self.queue.enqueue(
                self.client_a.sendText,
                text="valid after rebind",
                channelIndex=0,
                description="Message from @frank:matrix.example.org",
            )
        )

        meshtastic_utils.meshtastic_client = self.client_b
        self.loop.run_until_complete(self._drain())

        self.assertEqual(len(self.client_b.sent_text), 1)
        self.assertEqual(self.client_b.sent_text[0]["text"], "valid after rebind")
        self.assertGreaterEqual(self.queue._dropped_messages, 1)


class TestPluginCallableCompatibility(unittest.TestCase):
    """Callables that cannot be rebound keep the verbatim legacy behavior."""

    def setUp(self) -> None:
        """Mirror the description-test harness for a fresh queue and loop."""
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.original_run_in_executor = self.loop.run_in_executor

        def sync_run_in_executor(
            executor: Executor | None, func: Callable[..., Any], *args: Any
        ) -> asyncio.Future[Any]:
            fut = self.loop.create_future()
            try:
                fut.set_result(func(*args))
            except Exception as exc:
                fut.set_exception(exc)
            return fut

        self.loop.run_in_executor = sync_run_in_executor

        self.client_a = FakeMeshtasticInterface("radio-a")
        meshtastic_utils.meshtastic_client = self.client_a

        self.queue = MessageQueue()
        self.queue._running = True
        self.queue._message_delay = 0.1
        self.queue._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="MessageQueueCompatTest"
        )

    def tearDown(self) -> None:
        """Restore globals and loop state after each compatibility test."""
        self.queue._running = False
        if self.queue._executor is not None:
            self.queue._executor.shutdown(wait=False, cancel_futures=True)
            self.queue._executor = None
        self.loop.run_in_executor = self.original_run_in_executor
        if not self.loop.is_closed():
            self.loop.close()
        with contextlib.suppress(Exception):
            asyncio.set_event_loop(None)

    async def _drain(self, max_ticks: int = 20) -> None:
        """Run the processor until idle, keeping rate-limit state neutral."""
        ticks = {"count": 0}
        queue = self.queue

        async def _fake_sleep(_seconds: float) -> None:
            ticks["count"] += 1
            queue._last_send_mono = 0.0
            queue._last_attempt_mono = 0.0
            if ticks["count"] >= max_ticks:
                queue._running = False

        with (
            patch.object(queue, "ensure_processor_started"),
            patch("mmrelay.message_queue.asyncio.sleep", side_effect=_fake_sleep),
        ):
            await queue._process_queue()
        queue._running = True

    def test_plugin_function_is_kept_verbatim(self) -> None:
        """
        A plugin-supplied function outside the core send shapes executes with
        its exact original callable and arguments.
        """
        calls: list[dict[str, Any]] = []

        def plugin_send(*args: Any, **kwargs: Any) -> dict[str, Any]:
            calls.append({"args": args, "kwargs": kwargs})
            return {"id": 1}

        self.assertTrue(
            self.queue.enqueue(
                plugin_send,
                "positional",
                custom_kwarg="value",
                description="Plugin custom send",
            )
        )

        message = self.queue._queue[0]
        self.assertIsNone(message.operation)

        self.loop.run_until_complete(self._drain())

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["args"], ("positional",))
        self.assertEqual(calls[0]["kwargs"], {"custom_kwarg": "value"})

    def test_plugin_radio_interface_keyword_is_forwarded_verbatim(self):
        calls = []

        def plugin_send(*, radio_interface):
            calls.append(radio_interface)
            return {"id": 1}

        self.assertTrue(self.queue.enqueue(plugin_send, radio_interface=None))
        self.assertTrue(self.queue.enqueue(plugin_send, radio_interface="plugin-owner"))
        self.loop.run_until_complete(self._drain())
        self.assertEqual(calls, [None, "plugin-owner"])

    def test_bound_sendtext_of_foreign_object_is_kept_verbatim(self) -> None:
        """
        A sendText bound to an object that is not the live Meshtastic client
        is not rebound; it executes on the object it was bound to.
        """
        foreign = FakeMeshtasticInterface("plugin-private-interface")

        self.assertTrue(
            self.queue.enqueue(
                foreign.sendText,
                text="plugin payload",
                channelIndex=0,
                description="Plugin interface send",
            )
        )

        message = self.queue._queue[0]
        self.assertIsNone(message.operation)

        self.loop.run_until_complete(self._drain())

        self.assertEqual(len(foreign.sent_text), 1)
        self.assertEqual(foreign.sent_text[0]["text"], "plugin payload")
        self.assertEqual(self.client_a.sent_text, [])


class TestRetryBudgetsAndOutcomeStates(unittest.TestCase):
    """
    Failed sends cannot hold the queue indefinitely, and uncertain outcomes
    are terminal states rather than silent retries.
    """

    def setUp(self) -> None:
        """Mirror the description-test harness for a fresh queue and loop."""
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.original_run_in_executor = self.loop.run_in_executor

        def sync_run_in_executor(
            executor: Executor | None, func: Callable[..., Any], *args: Any
        ) -> asyncio.Future[Any]:
            fut = self.loop.create_future()
            try:
                fut.set_result(func(*args))
            except Exception as exc:
                fut.set_exception(exc)
            return fut

        self.loop.run_in_executor = sync_run_in_executor

        self.client_a = FakeMeshtasticInterface("radio-a")
        meshtastic_utils.meshtastic_client = self.client_a

        self.queue = MessageQueue()
        self.queue._running = True
        self.queue._message_delay = 0.1
        self.queue._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="MessageQueueBudgetTest"
        )

    def tearDown(self) -> None:
        """Restore globals and loop state after each budget test."""
        self.queue._running = False
        if self.queue._executor is not None:
            self.queue._executor.shutdown(wait=False, cancel_futures=True)
            self.queue._executor = None
            self.queue._running = False
        self.loop.run_in_executor = self.original_run_in_executor
        if not self.loop.is_closed():
            self.loop.close()
        with contextlib.suppress(Exception):
            asyncio.set_event_loop(None)

    async def _drain(self, max_ticks: int = 30, on_tick: Any = None) -> None:
        """
        Run the processor until idle.

        Parameters:
            max_ticks (int): Maximum number of in-loop sleeps before stopping.
            on_tick: Optional callback invoked with the tick number before the
                stop check, letting tests mutate state between loop passes.
        """
        ticks = {"count": 0}
        queue = self.queue

        async def _fake_sleep(_seconds: float) -> None:
            ticks["count"] += 1
            queue._last_send_mono = 0.0
            queue._last_attempt_mono = 0.0
            if on_tick is not None:
                on_tick(ticks["count"])
            if ticks["count"] >= max_ticks:
                queue._running = False

        with (
            patch.object(queue, "ensure_processor_started"),
            patch("mmrelay.message_queue.asyncio.sleep", side_effect=_fake_sleep),
        ):
            await queue._process_queue()
        queue._running = True

    def test_replacement_after_preparation_transmits_once_on_live_interface(
        self,
    ) -> None:
        """
        Replacing the live interface between send preparation and executor
        admission invalidates the prepared callable: the live replacement
        transmits exactly once and the retired interface sends nothing.
        """
        client_b = FakeMeshtasticInterface("radio-b")

        def swap_client_after_preparation() -> asyncio.AbstractEventLoop:
            meshtastic_utils.meshtastic_client = client_b
            return self.loop

        self.assertTrue(
            self.queue.enqueue(
                self.client_a.sendText,
                text="prepared once",
                channelIndex=TEST_CHANNEL_INDEX,
                description="Message from @alice:matrix.example.org",
            )
        )

        with patch(
            "mmrelay.message_queue.asyncio.get_running_loop",
            swap_client_after_preparation,
        ):
            self.loop.run_until_complete(self._drain())

        self.assertEqual(self.client_a.sent_text, [])
        self.assertEqual(len(client_b.sent_text), 1)
        self.assertEqual(client_b.sent_text[0]["text"], "prepared once")
        self.assertEqual(self.queue._unknown_outcomes, 0)
        self.assertEqual(self.queue._dropped_messages, 0)

    def test_replacement_before_execution_transmits_once_on_admitted_interface(
        self,
    ) -> None:
        """
        Replacing the live interface after executor admission but before the
        callable runs cannot rebind the admitted send: the admitted interface
        transmits exactly once.
        """
        client_b = FakeMeshtasticInterface("radio-b")
        harness_run_in_executor = self.loop.run_in_executor

        def swap_client_before_execution(
            executor: Executor | None, func: Callable[..., Any], *args: Any
        ) -> asyncio.Future[Any]:
            meshtastic_utils.meshtastic_client = client_b
            return harness_run_in_executor(executor, func, *args)

        self.assertTrue(
            self.queue.enqueue(
                self.client_a.sendText,
                text="admitted once",
                channelIndex=TEST_CHANNEL_INDEX,
                description="Message from @bob:matrix.example.org",
            )
        )

        self.loop.run_in_executor = swap_client_before_execution
        self.loop.run_until_complete(self._drain())

        self.assertEqual(len(self.client_a.sent_text), 1)
        self.assertEqual(self.client_a.sent_text[0]["text"], "admitted once")
        self.assertEqual(client_b.sent_text, [])
        self.assertEqual(self.queue._unknown_outcomes, 0)
        self.assertEqual(self.queue._dropped_messages, 0)

    def test_replacement_after_admission_failure_is_not_replayed_on_replacement(
        self,
    ) -> None:
        """
        A recognized send that transmitted on the prepared interface and then
        raised is an unknown outcome: the replacement interface never replays
        it, and the follower still transmits.
        """
        client_b = FakeMeshtasticInterface("radio-b")
        original_send_text = self.client_a.sendText

        def send_then_lose(text: str, channelIndex: int = 0, **kwargs: Any) -> dict:
            original_send_text(text, channelIndex=channelIndex, **kwargs)
            raise ConnectionError("ack lost after transmission")

        self.assertTrue(
            self.queue.enqueue(
                self.client_a.sendText,
                text="sent on a",
                channelIndex=TEST_CHANNEL_INDEX,
                description="Message from @carol:matrix.example.org",
            )
        )
        # Admission resolves sendText from the live instance at preparation,
        # so the override installed here is what executes.
        self.client_a.sendText = send_then_lose

        harness_run_in_executor = self.loop.run_in_executor

        def swap_client_after_execution(
            executor: Executor | None, func: Callable[..., Any], *args: Any
        ) -> asyncio.Future[Any]:
            future = harness_run_in_executor(executor, func, *args)
            meshtastic_utils.meshtastic_client = client_b
            return future

        follower_sends: list[str] = []

        def succeeds(**kwargs: Any) -> dict[str, Any]:
            follower_sends.append(kwargs["text"])
            return {"id": 1}

        self.assertTrue(
            self.queue.enqueue(
                succeeds, text="after lost ack", description="follower send"
            )
        )

        self.loop.run_in_executor = swap_client_after_execution
        self.loop.run_until_complete(self._drain())

        self.assertEqual(len(self.client_a.sent_text), 1)
        self.assertEqual(self.client_a.sent_text[0]["text"], "sent on a")
        self.assertEqual(client_b.sent_text, [])
        self.assertEqual(follower_sends, ["after lost ack"])
        self.assertEqual(self.queue._unknown_outcomes, 1)
        self.assertEqual(self.queue.get_queue_size(), 0)


if __name__ == "__main__":
    unittest.main()
