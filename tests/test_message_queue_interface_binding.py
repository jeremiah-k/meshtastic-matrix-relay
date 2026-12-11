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
import time
import unittest
from concurrent.futures import Executor, ThreadPoolExecutor
from typing import Any, Callable
from unittest.mock import patch

import mmrelay.meshtastic_utils as meshtastic_utils
import mmrelay.message_queue as message_queue_module
from mmrelay.message_queue import MessageQueue, SendOperation

TEST_CHANNEL_INDEX = 1


class FakeMeshtasticInterface:
    """
    Minimal stand-in for a Meshtastic interface client.

    Records sendText/sendData calls so tests can assert which interface
    instance actually transmitted.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self.sent_text: list[dict[str, Any]] = []
        self.sent_data: list[dict[str, Any]] = []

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

        self.original_client = meshtastic_utils.meshtastic_client
        self.client_a = FakeMeshtasticInterface("radio-a")
        self.client_b = FakeMeshtasticInterface("radio-b")
        meshtastic_utils.meshtastic_client = self.client_a

        self.queue = self._make_ready_queue()

    def tearDown(self) -> None:
        """
        Restore the global client and the loop's executor hook, shut down the
        queue executor, and close the dedicated event loop.
        """
        meshtastic_utils.meshtastic_client = self.original_client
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
            if ticks["count"] >= max_ticks:
                queue._running = False

        with patch("mmrelay.message_queue.asyncio.sleep", side_effect=_fake_sleep):
            await queue._process_queue()
        queue._running = True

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
        with patch("mmrelay.meshtastic.messaging.send_text_reply") as mock_reply:
            self.loop.run_until_complete(self._drain())

        mock_reply.assert_called_once()
        self.assertIs(mock_reply.call_args.args[0], self.client_b)
        self.assertEqual(mock_reply.call_args.kwargs["text"], "reply body")
        self.assertEqual(mock_reply.call_args.kwargs["reply_id"], 42)
        self.assertEqual(
            mock_reply.call_args.kwargs["channelIndex"], TEST_CHANNEL_INDEX
        )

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
        with patch("mmrelay.meshtastic.messaging.send_text_reply") as mock_reply:
            self.loop.run_until_complete(self._drain())

        mock_reply.assert_called_once()
        self.assertIs(mock_reply.call_args.args[0], self.client_b)
        self.assertEqual(mock_reply.call_args.kwargs["reply_id"], 7)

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

        self.original_client = meshtastic_utils.meshtastic_client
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
        meshtastic_utils.meshtastic_client = self.original_client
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
            if ticks["count"] >= max_ticks:
                queue._running = False

        with patch("mmrelay.message_queue.asyncio.sleep", side_effect=_fake_sleep):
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

        self.original_client = meshtastic_utils.meshtastic_client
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
        meshtastic_utils.meshtastic_client = self.original_client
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
            if on_tick is not None:
                on_tick(ticks["count"])
            if ticks["count"] >= max_ticks:
                queue._running = False

        with patch("mmrelay.message_queue.asyncio.sleep", side_effect=_fake_sleep):
            await queue._process_queue()
        queue._running = True

    def test_connection_failures_are_bounded_then_drop_unblocks_queue(self) -> None:
        """
        A send that fails with a connection error on every attempt is dropped
        after the retry budget instead of requeueing forever, and messages
        behind it still transmit.
        """
        attempts = {"count": 0}

        def always_fails(**_kwargs: Any) -> dict[str, Any]:
            attempts["count"] += 1
            raise ConnectionError("radio reset by teardown")

        completed: list[str] = []

        def succeeds(**kwargs: Any) -> dict[str, Any]:
            completed.append(kwargs["text"])
            return {"id": 1}

        self.assertTrue(
            self.queue.enqueue(always_fails, text="poison", description="poisoned send")
        )
        self.assertTrue(
            self.queue.enqueue(
                succeeds, text="after poison", description="follower send"
            )
        )

        with patch.object(message_queue_module, "MAX_SEND_ATTEMPTS", 3):
            self.loop.run_until_complete(self._drain())

        self.assertEqual(attempts["count"], 3)
        self.assertEqual(completed, ["after poison"])
        self.assertEqual(self.queue.get_queue_size(), 0)
        self.assertGreaterEqual(self.queue._dropped_messages, 1)

    def test_readiness_waits_do_not_consume_the_retry_budget(self) -> None:
        """
        Polls that find the connection not ready never count as failed send
        attempts; only executed-and-failed sends consume the budget.
        """
        attempts = {"count": 0}

        def always_fails(**_kwargs: Any) -> dict[str, Any]:
            attempts["count"] += 1
            raise TimeoutError("radio write timed out")

        gate_results = [True, False, False, False, True, True, True, True]

        def _gate() -> bool:
            if gate_results:
                return gate_results.pop(0)
            return True

        self.queue._should_send_message = _gate
        self.assertTrue(
            self.queue.enqueue(
                always_fails, text="budget probe", description="budget probe"
            )
        )

        with patch.object(message_queue_module, "MAX_SEND_ATTEMPTS", 2):
            self.loop.run_until_complete(self._drain())

        self.assertEqual(attempts["count"], 2)
        self.assertGreaterEqual(self.queue._dropped_messages, 1)

    def test_stale_pending_message_is_dropped_at_dequeue(self) -> None:
        """
        A message pending beyond the age budget is dropped without a send
        attempt, and younger messages behind it still transmit.
        """
        sent: list[str] = []

        def succeeds(**kwargs: Any) -> dict[str, Any]:
            sent.append(kwargs["text"])
            return {"id": 1}

        self.assertTrue(
            self.queue.enqueue(succeeds, text="stale body", description="stale send")
        )
        self.queue._queue[0].queued_at_mono = time.monotonic() - 10**9

        self.assertTrue(
            self.queue.enqueue(succeeds, text="fresh body", description="fresh send")
        )

        self.loop.run_until_complete(self._drain())

        self.assertEqual(sent, ["fresh body"])
        self.assertEqual(self.queue.get_queue_size(), 0)
        self.assertGreaterEqual(self.queue._dropped_messages, 1)

    def test_none_result_is_terminal_and_skips_mapping(self) -> None:
        """
        A send that returns None is an uncertain outcome: it is logged, never
        requeued, and its message mapping is not stored.
        """
        send_calls = {"count": 0}

        def returns_none(**_kwargs: Any) -> None:
            send_calls["count"] += 1
            return None

        mapping_info = {
            "matrix_event_id": "$evt-one:matrix.example.org",
            "room_id": "!room:matrix.example.org",
            "text": "uncertain body",
        }

        self.assertTrue(
            self.queue.enqueue(
                returns_none,
                text="uncertain body",
                description="uncertain send",
                mapping_info=mapping_info,
            )
        )

        with (
            patch("mmrelay.db_utils.async_store_message_map") as mock_store,
            patch("mmrelay.db_utils.async_prune_message_map") as mock_prune,
            self.assertLogs("MessageQueue", level="WARNING") as captured,
        ):
            self.loop.run_until_complete(self._drain())

        self.assertEqual(send_calls["count"], 1)
        mock_store.assert_not_called()
        mock_prune.assert_not_called()
        self.assertEqual(self.queue.get_queue_size(), 0)
        self.assertTrue(any("returned None" in line for line in captured.output))

    def test_cancelled_in_flight_send_is_dropped_not_requeued(self) -> None:
        """
        Cancelling the processor while a send is in flight never requeues the
        message: the executor may still have transmitted it.
        """

        async def run_test() -> None:
            pending_future = self.loop.create_future()

            def pending_run_in_executor(
                executor: Executor | None, func: Callable[..., Any], *args: Any
            ) -> asyncio.Future[Any]:
                return pending_future

            self.loop.run_in_executor = pending_run_in_executor

            self.assertTrue(
                self.queue.enqueue(
                    lambda **_kw: {"id": 1},
                    description="in-flight during cancel",
                )
            )
            task = self.queue._processor_task
            self.assertIsNotNone(task)
            async with asyncio.timeout(2):
                while not self.queue._in_flight:
                    await asyncio.sleep(0.001)

            with self.assertLogs("MessageQueue", level="WARNING") as captured:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)

            self.assertEqual(self.queue.get_queue_size(), 0)
            self.assertTrue(
                any("in flight was dropped" in line for line in captured.output)
            )

        self.loop.run_until_complete(run_test())

    def test_pre_submission_admission_failure_is_requeued(self) -> None:
        """
        An admission failure that happens before the send reaches the executor
        requeues the message; it transmits once admission succeeds.
        """
        sent: list[str] = []

        def succeeds(**kwargs: Any) -> dict[str, Any]:
            sent.append(kwargs["text"])
            return {"id": 1}

        self.assertTrue(
            self.queue.enqueue(
                succeeds, text="admission survivor", description="admission test"
            )
        )

        # The first admission attempt loses its executor; the sleep callback
        # restores one before the requeued message is retried.
        def restore_executor(tick: int) -> None:
            if tick == 1 and self.queue._executor is None:
                self.queue._executor = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="MessageQueueBudgetRestore"
                )

        self.queue._executor = None
        self.loop.run_until_complete(self._drain(on_tick=restore_executor))

        self.assertEqual(sent, ["admission survivor"])
        self.assertEqual(self.queue._dropped_messages, 0)


if __name__ == "__main__":
    unittest.main()
