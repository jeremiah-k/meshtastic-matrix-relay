import contextlib
import functools
import importlib
import inspect
import math
import os
import ssl
import threading
import urllib.parse
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Final, Literal, NoReturn

import mmrelay.meshtastic_utils as facade
from mmrelay.constants.config import (
    CONFIG_KEY_CONNECT_PROBE_ENABLED,
    CONFIG_KEY_ENABLED,
    CONFIG_KEY_HEALTH_CHECK,
    CONFIG_KEY_PROBE_TIMEOUT,
    CONFIG_SECTION_MESHTASTIC,
    DEFAULT_HEALTH_CHECK_ENABLED,
)
from mmrelay.constants.meshtastic import MESHTASTIC_READY_TOPIC
from mmrelay.constants.network import (
    BLE_INTERFACE_CREATE_TIMEOUT_FLOOR_SECS,
    BLE_TROUBLESHOOTING_GUIDANCE,
    CONFIG_KEY_BLE_ADDRESS,
    CONFIG_KEY_CONNECTION_TYPE,
    CONFIG_KEY_HOST,
    CONFIG_KEY_PORT,
    CONFIG_KEY_SERIAL_PORT,
    CONFIG_KEY_TIMEOUT,
    CONFIG_KEY_WEBSOCKET_CA,
    CONFIG_KEY_WEBSOCKET_URL,
    CONNECTION_TYPE_BLE,
    CONNECTION_TYPE_NETWORK,
    CONNECTION_TYPE_SERIAL,
    CONNECTION_TYPE_TCP,
    CONNECTION_TYPE_WEBSOCKET,
    DEFAULT_MESHTASTIC_OPERATION_TIMEOUT,
    DEFAULT_MESHTASTIC_TIMEOUT,
    DEFAULT_TCP_PORT,
)
from mmrelay.meshtastic.cancellation import construct_interface
from mmrelay.meshtastic.websocket_url import (
    is_valid_websocket_url,
    redact_websocket_url,
)

__all__ = [
    "_connect_meshtastic_impl",
    "_log_ble_shutdown_state",
    "_get_connection_retry_wait_time",
    "_get_connect_time_probe_settings",
    "_rollback_connect_attempt_state",
    "_schedule_connect_time_calibration_probe",
    "ConnectionCompletedWithoutClientError",
    "MissingTransportDependencyError",
    "connect_meshtastic",
    "serial_port_exists",
]

CONNECT_PROBE_POST_STABILIZATION_DELAY_SECS: float = 2.0

WEBSOCKET_MODULE_NAME: Final[str] = "meshtastic.websocket_interface"

# Upper bound for the client library's WebSocket open handshake, matching its
# built-in default; the connect path caps it at the configured operation
# timeout so the handshake never outlives the caller's budget.
WEBSOCKET_CONNECT_TIMEOUT_SECS: Final[float] = 10.0

# Shown when the installed client library cannot provide the WebSocket
# transport. The pinned client-library release includes the transport, so
# reaching this hint means the installation is broken or partial: either
# the module is absent or its session dependency failed to import.
WEBSOCKET_DEPENDENCY_HINT: Final[str] = (
    "Meshtastic WebSocket transport unavailable: the installed Meshtastic "
    f"client library does not provide {WEBSOCKET_MODULE_NAME}. "
    "Reinstall mmrelay so its pinned Meshtastic client library (mtjk) "
    "installs intact; the pinned release includes the WebSocket transport, "
    "so this error indicates a broken or partial installation."
)


class BLEDiscoveryTransientError(Exception):
    """Retryable BLE discovery/setup failure that should not consume timeout budget."""


class MissingTransportDependencyError(Exception):
    """The configured transport's client-library dependency is absent.

    Retrying cannot make a missing dependency appear, so this error must
    not enter the connection retry loop.
    """


def _load_websocket_interface_class() -> Any:
    """
    Resolve the WebSocket interface class from the installed client library.

    The transport module may be absent from older client-library releases,
    so the import happens at connection time. An ImportError there raises
    MissingTransportDependencyError instead of an import failure that
    callers could mistake for a retryable radio problem.

    Returns:
        The WebSocketInterface class exposed by the client library.
    """
    try:
        module = importlib.import_module(WEBSOCKET_MODULE_NAME)
    except ImportError as exc:
        raise MissingTransportDependencyError(WEBSOCKET_DEPENDENCY_HINT) from exc
    interface_class = getattr(module, "WebSocketInterface", None)
    if interface_class is None:
        raise MissingTransportDependencyError(WEBSOCKET_DEPENDENCY_HINT)
    return interface_class


def _construct_websocket_interface(
    websocket_url: str,
    tls_context: ssl.SSLContext | None,
    timeout: int,
) -> Any:
    """
    Construct the WebSocket interface, normalizing missing-dependency failures.

    The client library signals an unusable transport with an ImportError,
    either a plain ImportError or a class that also inherits from its
    stream-interface error base; both are matched by type and become
    MissingTransportDependencyError. Radio-side construction failures keep
    their original type and stay retryable.

    Parameters:
        websocket_url (str): Radio WebSocket endpoint (ws:// or wss://).
        tls_context (ssl.SSLContext | None): TLS context for wss:// endpoints.
        timeout (int): Meshtastic operation timeout in seconds.

    Returns:
        A connected WebSocketInterface instance.
    """
    interface_class = _load_websocket_interface_class()
    try:
        return construct_interface(
            interface_class,
            url=websocket_url,
            timeout=timeout,
            connectTimeout=min(WEBSOCKET_CONNECT_TIMEOUT_SECS, timeout),
            tlsContext=tls_context,
        )
    except ImportError as exc:
        raise MissingTransportDependencyError(WEBSOCKET_DEPENDENCY_HINT) from exc


class ConnectionCompletedWithoutClientError(ConnectionError):
    """Connection path returned without producing a usable client."""


class _NoTypedBleError(Exception):
    """Sentinel used when an optional typed BLE exception is unavailable."""


def _optional_exception_type(candidate: object) -> type[BaseException]:
    if isinstance(candidate, type) and issubclass(candidate, BaseException):
        return candidate
    return _NoTypedBleError


def _optional_exception_tuple(*candidates: object) -> tuple[type[BaseException], ...]:
    exception_types = tuple(
        candidate
        for candidate in candidates
        if isinstance(candidate, type) and issubclass(candidate, BaseException)
    )
    return exception_types or (_NoTypedBleError,)


def _modern_ble_library_owns_stale_cleanup() -> bool:
    """Return whether BLE library capabilities indicate internal stale cleanup.

    Uses typed BLE exception presence as the proxy. When modern mtjk exports
    typed BLE exceptions, the library owns targeted stale BlueZ cleanup and
    mmrelay skips its app-level pre-cleanup.
    """
    return any(
        isinstance(candidate, type) and issubclass(candidate, BaseException)
        for candidate in (
            facade.MeshtasticBLEError,
            facade.BLEDiscoveryError,
            facade.BLEDeviceNotFoundError,
            facade.BLEConnectionTimeoutError,
            facade.BLEConnectionSuppressedError,
            facade.BLEAddressMismatchError,
            facade.BLEDBusTransportError,
        )
    )


def _handle_typed_ble_exception_after_rollback(
    err: BaseException,
    *,
    attempts: int,
    timeout_attempts: int,
    retry_limit: int,
    connection_type: str,
    ble_address: str | None,
) -> tuple[Literal["unhandled", "break", "continue", "return"], int, int]:
    """Handle optional mtjk typed BLE exceptions after common rollback."""
    if isinstance(err, _optional_exception_type(facade.BLEAddressMismatchError)):
        facade.logger.error(
            "Hard BLE explicit-target address mismatch; not retrying: %s",
            err,
        )
        return "return", attempts, timeout_attempts

    if facade.shutting_down:
        return "break", attempts, timeout_attempts

    if isinstance(
        err,
        _optional_exception_tuple(
            facade.BLEDiscoveryError,
            facade.BLEDeviceNotFoundError,
        ),
    ):
        attempts += 1
        if retry_limit == facade.INFINITE_RETRIES or attempts <= retry_limit:
            wait_time = facade._get_connection_retry_wait_time(attempts)
            facade.logger.warning(
                "Connection attempt %s hit BLE discovery/setup failure (%s). Retrying in %s seconds...",
                attempts,
                err,
                wait_time,
            )
            facade.time.sleep(wait_time)
            return "continue", attempts, timeout_attempts
        facade.logger.exception("Connection failed after %s attempts", attempts)
        return "return", attempts, timeout_attempts

    if isinstance(err, _optional_exception_type(facade.BLEConnectionTimeoutError)):
        facade.logger.warning("BLE library timeout: %s", err)
        if connection_type == CONNECTION_TYPE_BLE and ble_address:
            facade.logger.warning(
                BLE_TROUBLESHOOTING_GUIDANCE.format(ble_address=ble_address)
            )
        attempts += 1
        if retry_limit == facade.INFINITE_RETRIES:
            timeout_attempts += 1
            if timeout_attempts > facade.MAX_TIMEOUT_RETRIES_INFINITE:
                facade.logger.exception(
                    "Connection timed out after %s attempts (unlimited retries); aborting",
                    attempts,
                )
                return "return", attempts, timeout_attempts
        elif attempts > retry_limit:
            facade.logger.exception("Connection failed after %s attempts", attempts)
            return "return", attempts, timeout_attempts
        wait_time = facade._get_connection_retry_wait_time(attempts)
        facade.logger.warning(
            "Connection attempt %s timed out (%s). Retrying in %s seconds...",
            attempts,
            err,
            wait_time,
        )
        facade.time.sleep(wait_time)
        return "continue", attempts, timeout_attempts

    if isinstance(err, _optional_exception_type(facade.BLEDBusTransportError)):
        facade.logger.warning("BLE DBus transport error: %s", err)
        dbus_error_name = getattr(err, "dbus_error_name", None)
        dbus_error_body = getattr(err, "dbus_error_body", None)
        if dbus_error_name is not None or dbus_error_body is not None:
            facade.logger.debug(
                "BLE DBus diagnostics name=%r body=%r",
                dbus_error_name,
                dbus_error_body,
            )
        if connection_type == CONNECTION_TYPE_BLE and ble_address:
            facade.logger.warning(
                BLE_TROUBLESHOOTING_GUIDANCE.format(ble_address=ble_address)
            )
        attempts += 1
        if retry_limit == facade.INFINITE_RETRIES or attempts <= retry_limit:
            wait_time = facade._get_connection_retry_wait_time(attempts)
            facade.logger.warning(
                "Connection attempt %s hit BLE DBus transport failure. Retrying in %s seconds...",
                attempts,
                wait_time,
            )
            facade.time.sleep(wait_time)
            return "continue", attempts, timeout_attempts
        facade.logger.exception("Connection failed after %s attempts", attempts)
        return "return", attempts, timeout_attempts

    if isinstance(err, _optional_exception_type(facade.BLEConnectionSuppressedError)):
        if ble_address and not facade._reset_ble_connection_gate_state(
            ble_address,
            reason="typed connection suppression",
        ):
            facade.logger.debug(
                "BLE gate reset hook unavailable for %s; retrying without local reset",
                ble_address,
            )
        attempts += 1
        if retry_limit == facade.INFINITE_RETRIES or attempts <= retry_limit:
            wait_time = facade._get_connection_retry_wait_time(attempts)
            facade.logger.warning(
                "Connection attempt %s hit BLE connection suppression (%s). Retrying in %s seconds...",
                attempts,
                err,
                wait_time,
            )
            facade.time.sleep(wait_time)
            return "continue", attempts, timeout_attempts
        facade.logger.exception("Connection failed after %s attempts", attempts)
        return "return", attempts, timeout_attempts

    return "unhandled", attempts, timeout_attempts


def _get_typed_ble_timeout_error(err: BaseException) -> BaseException | None:
    """Return the direct or wrapped typed BLE timeout exception, if present."""
    timeout_type = _optional_exception_type(facade.BLEConnectionTimeoutError)
    if isinstance(err, timeout_type):
        return err
    cause = err.__cause__
    if isinstance(cause, timeout_type):
        return cause
    return None


def _raise_no_client(connection_type: str) -> NoReturn:
    """Raise ConnectionCompletedWithoutClientError for the given connection type."""
    raise ConnectionCompletedWithoutClientError(
        f"Meshtastic {connection_type} connection completed without a client."
    )


def serial_port_exists(port_name: str) -> bool:
    """
    Determine whether a serial port with the given device name exists on the system.

    Parameters:
        port_name (str): Device name to check (e.g., '/dev/ttyUSB0' on Unix or 'COM3' on Windows).

    Returns:
        `True` if a matching port device name is present, `False` otherwise.
    """
    # Linux udev aliases and explicitly mapped container devices need not be
    # listed by pyserial. Inspect the configured device itself before falling
    # back to enumeration, which remains necessary for Windows COM names.
    if "\x00" in port_name:
        return False
    if os.name == "posix":
        try:
            if Path(port_name).is_char_device():
                return True
        except (OSError, ValueError):
            pass
    try:
        ports = [p.device for p in facade.serial.tools.list_ports.comports()]
    except OSError as exc:
        facade.logger.warning(
            "%s enumerating serial ports; cannot verify %s exists: %s",
            type(exc).__name__,
            port_name,
            exc,
        )
        return False
    return port_name in ports


def _log_ble_shutdown_state(*, context: str) -> None:
    """Log in-flight BLE worker state at shutdown for diagnostics."""
    pending_ble_future: Future[Any] | None = None
    pending_ble_address: str | None = None
    pending_ble_started_at: float | None = None
    pending_ble_timeout_secs: float | None = None
    with facade._ble_executor_lock:
        pending_ble_future = facade._ble_future
        pending_ble_address = facade._ble_future_address
        pending_ble_started_at = facade._ble_future_started_at
        pending_ble_timeout_secs = facade._ble_future_timeout_secs
    if pending_ble_future is None or pending_ble_future.done():
        return
    elapsed_secs: float | None = None
    if pending_ble_started_at is not None:
        elapsed_secs = max(
            0.0,
            facade.time.monotonic() - pending_ble_started_at,
        )
    facade.logger.debug(
        "Meshtastic shutdown during %s with in-flight BLE worker for %s "
        "(elapsed=%ss, timeout=%ss)",
        context,
        pending_ble_address or "unknown",
        "unknown" if elapsed_secs is None else f"{elapsed_secs:.1f}",
        (
            "unknown"
            if pending_ble_timeout_secs is None
            else f"{pending_ble_timeout_secs:.1f}"
        ),
    )


def _get_connection_retry_wait_time(attempts: int) -> float:
    """Return capped exponential retry backoff without exponentiating past the cap."""
    if attempts <= 0 or facade.CONNECTION_RETRY_BACKOFF_MAX_SECS <= 0:
        return 0.0

    if facade.CONNECTION_RETRY_BACKOFF_BASE <= 1:
        return min(
            float(facade.CONNECTION_RETRY_BACKOFF_BASE**attempts),
            float(facade.CONNECTION_RETRY_BACKOFF_MAX_SECS),
        )

    max_capped_attempt = math.ceil(
        math.log(
            facade.CONNECTION_RETRY_BACKOFF_MAX_SECS,
            facade.CONNECTION_RETRY_BACKOFF_BASE,
        )
    )
    exponent = min(attempts, max_capped_attempt)
    return min(
        float(facade.CONNECTION_RETRY_BACKOFF_BASE**exponent),
        float(facade.CONNECTION_RETRY_BACKOFF_MAX_SECS),
    )


def _get_connect_time_probe_settings(
    active_config: dict[str, Any] | None, connection_type: str
) -> tuple[bool, float]:
    """
    Return connect-time probe enablement and timeout settings for a connection.
    """
    default_timeout = float(DEFAULT_MESHTASTIC_OPERATION_TIMEOUT)
    default_enabled = DEFAULT_HEALTH_CHECK_ENABLED
    if not isinstance(active_config, dict):
        return default_enabled, default_timeout

    meshtastic_cfg = active_config.get(CONFIG_SECTION_MESHTASTIC)
    if not isinstance(meshtastic_cfg, dict):
        return default_enabled, default_timeout

    health_cfg = meshtastic_cfg.get(CONFIG_KEY_HEALTH_CHECK)
    if not isinstance(health_cfg, dict):
        return default_enabled, default_timeout

    inherited_enabled = facade._coerce_bool(
        health_cfg.get(CONFIG_KEY_ENABLED, default_enabled),
        default_enabled,
        "meshtastic.health_check.enabled",
    )
    enabled = facade._coerce_bool(
        health_cfg.get(CONFIG_KEY_CONNECT_PROBE_ENABLED, inherited_enabled),
        inherited_enabled,
        "meshtastic.health_check.connect_probe_enabled",
    )
    timeout_secs = facade._coerce_positive_float(
        health_cfg.get(CONFIG_KEY_PROBE_TIMEOUT, default_timeout),
        default_timeout,
        "meshtastic.health_check.probe_timeout",
    )
    return enabled, timeout_secs


def _get_connect_probe_stabilization_deadline() -> tuple[float | None, str | None]:
    """Return the latest startup/reconnect deadline that should defer probe traffic.

    Connect-time metadata probes are backup calibration traffic. They should not
    compete with either the first-connect startup drain or the reconnect bootstrap
    window while the transport and firmware are settling.
    """
    with facade._relay_rx_time_clock_skew_lock:
        candidates = (
            ("startup drain", facade._relay_startup_drain_deadline_monotonic_secs),
            (
                "reconnect bootstrap",
                facade._relay_reconnect_prestart_bootstrap_deadline_monotonic_secs,
            ),
        )
    deadlines = [
        (name, float(deadline))
        for name, deadline in candidates
        if isinstance(deadline, (float, int))
    ]
    if not deadlines:
        return None, None
    name, deadline = max(deadlines, key=lambda item: item[1])
    return deadline, name


def _schedule_connect_time_calibration_probe(
    client: Any,
    *,
    connection_type: str,
    active_config: dict[str, Any] | None,
) -> None:
    """
    Best-effort one-shot metadata probe after connect for skew calibration backup.
    """
    enabled, timeout_secs = facade._get_connect_time_probe_settings(
        active_config, connection_type
    )
    if not enabled:
        facade.logger.debug("Connect-time metadata probe is disabled in configuration")
        return

    local_node = getattr(client, "localNode", None)
    if local_node is None or not callable(getattr(client, "sendData", None)):
        facade.logger.debug(
            "Skipping connect-time metadata probe; client lacks localNode/sendData support"
        )
        return

    def _submit_probe() -> None:
        try:
            probe_future = facade._submit_metadata_probe(
                functools.partial(
                    facade._probe_device_connection,
                    client,
                    timeout_secs,
                )
            )
        except facade.MetadataExecutorDegradedError:
            facade.logger.debug(
                "Skipping connect-time metadata probe; metadata executor is degraded"
            )
            return
        except RuntimeError as exc:
            facade.logger.debug(
                "Skipping connect-time metadata probe; submission failed",
                exc_info=exc,
            )
            return

        if probe_future is None:
            facade.logger.debug(
                "Skipping connect-time metadata probe; metadata probe already in progress"
            )
            return

        facade.logger.debug(
            "Scheduled one-shot connect-time metadata probe (timeout=%.1fs)",
            timeout_secs,
        )

    stabilization_deadline, stabilization_window = (
        _get_connect_probe_stabilization_deadline()
    )

    def _clear_pending_timer(timer: threading.Timer) -> bool:
        with facade._relay_rx_time_clock_skew_lock:
            if facade._pending_connect_time_probe_timer is not timer:
                return False
            facade._pending_connect_time_probe_timer = None
            return True

    def _arm_delayed_probe(delay: float, window: str | None) -> None:
        """Register a deferred probe, retaining only the latest timer owner."""
        facade.logger.debug(
            "Delaying connect-time metadata probe by %.1fs until after %s window",
            delay,
            window,
        )

        def _delayed_submit_with_stale_guard() -> None:
            with facade._relay_rx_time_clock_skew_lock:
                if facade._pending_connect_time_probe_timer is not timer:
                    return
            if facade.shutting_down:
                facade.logger.debug(
                    "Skipping delayed connect-time metadata probe; shutdown in progress"
                )
                _clear_pending_timer(timer)
                return
            active_client = facade.meshtastic_client
            active_client_id = facade._relay_active_client_id
            if active_client is not client and (
                active_client_id is None or active_client_id != id(client)
            ):
                facade.logger.debug(
                    "Skipping delayed connect-time metadata probe; active client changed since scheduling"
                )
                _clear_pending_timer(timer)
                return

            latest_deadline, latest_window = _get_connect_probe_stabilization_deadline()
            if latest_deadline is not None:
                latest_delay = (
                    latest_deadline
                    + CONNECT_PROBE_POST_STABILIZATION_DELAY_SECS
                    - facade.time.monotonic()
                )
                if latest_delay > 0:
                    _arm_delayed_probe(latest_delay, latest_window)
                    return

            if _clear_pending_timer(timer):
                _submit_probe()

        timer = threading.Timer(delay, _delayed_submit_with_stale_guard)
        timer.daemon = True
        old_timer = None
        with facade._relay_rx_time_clock_skew_lock:
            old_timer = facade._pending_connect_time_probe_timer
            facade._pending_connect_time_probe_timer = timer
        if old_timer is not None:
            with contextlib.suppress(Exception):
                old_timer.cancel()
        try:
            timer.start()
        except RuntimeError:
            # Thread.start() reports failed thread creation as RuntimeError.
            _clear_pending_timer(timer)
            facade.logger.warning(
                "Could not start delayed connect-time probe timer", exc_info=True
            )
        except Exception:
            _clear_pending_timer(timer)
            raise

    if stabilization_deadline is not None:
        delay = (
            stabilization_deadline
            + CONNECT_PROBE_POST_STABILIZATION_DELAY_SECS
            - facade.time.monotonic()
        )
        if delay > 0:
            _arm_delayed_probe(delay, stabilization_window)
            return

    _submit_probe()


def _rollback_connect_attempt_state(
    client: Any,
    client_assigned_for_this_connect: bool,
    startup_drain_armed_for_this_connect: bool,
    startup_drain_applied_for_this_connect: bool,
    reconnect_bootstrap_armed_for_this_connect: bool,
    lock_held: bool = False,
) -> bool:
    """
    Centralize cleanup of partially-assigned clients and timing state when a connect attempt fails.

    Returns the updated value for client_assigned_for_this_connect (always False after cleanup).
    """
    _lock_ctx = contextlib.nullcontext() if lock_held else facade.meshtastic_lock
    startup_drain_timer_to_cancel: Any = None
    if client is not None and (
        client_assigned_for_this_connect or client is facade.meshtastic_iface
    ):
        with _lock_ctx:
            if facade.meshtastic_client is client or client is facade.meshtastic_iface:
                try:
                    if client is facade.meshtastic_iface:
                        facade._disconnect_ble_interface(
                            facade.meshtastic_iface, reason="connect setup failed"
                        )
                        facade.meshtastic_iface = None
                    else:
                        client.close()
                except Exception as cleanup_error:  # noqa: BLE001 - best-effort cleanup
                    facade.logger.warning(
                        "Error closing Meshtastic client after setup failure: %s",
                        cleanup_error,
                    )
                finally:
                    if facade.meshtastic_client is client:
                        facade.meshtastic_client = None
                        facade._relay_active_client_id = None

    if (
        startup_drain_armed_for_this_connect
        or reconnect_bootstrap_armed_for_this_connect
    ):
        with facade._relay_rx_time_clock_skew_lock:
            if startup_drain_armed_for_this_connect:
                startup_drain_timer_to_cancel = facade._relay_startup_drain_expiry_timer
                facade._relay_startup_drain_expiry_timer = None
                facade._relay_startup_drain_deadline_monotonic_secs = None
                # Signal while holding the drain-state lock so a newer drain
                # cannot be armed between this rollback and its completion.
                startup_drain_complete_event = facade.get_startup_drain_complete_event()
                if startup_drain_complete_event is not None:
                    startup_drain_complete_event.set()
                if startup_drain_applied_for_this_connect:
                    facade._startup_packet_drain_applied = False
            if reconnect_bootstrap_armed_for_this_connect:
                facade._relay_reconnect_prestart_bootstrap_deadline_monotonic_secs = (
                    None
                )
    if startup_drain_timer_to_cancel is not None:
        with contextlib.suppress(AttributeError, RuntimeError, TypeError):
            startup_drain_timer_to_cancel.cancel()

    pending_probe_timer = None
    with facade._relay_rx_time_clock_skew_lock:
        pending_probe_timer = facade._pending_connect_time_probe_timer
        facade._pending_connect_time_probe_timer = None
    if pending_probe_timer is not None:
        with contextlib.suppress(Exception):
            pending_probe_timer.cancel()

    return False


def connect_meshtastic(
    passed_config: dict[str, Any] | None = None,
    force_connect: bool = False,
) -> Any:
    """
    Establish a Meshtastic connection while preventing overlapping attempts.

    This wrapper coordinates concurrent callers with an in-progress marker.
    Callers that arrive while another connect is running wait for that attempt
    to finish, then retry acquisition.
    """
    wait_budget_secs = facade._CONNECT_ATTEMPT_WAIT_MAX_SECS
    config_source = (
        passed_config
        if isinstance(passed_config, dict)
        else facade.config if isinstance(facade.config, dict) else None
    )
    if isinstance(config_source, dict):
        meshtastic_section = config_source.get(CONFIG_SECTION_MESHTASTIC)
        if isinstance(meshtastic_section, dict):
            connection_type = meshtastic_section.get(CONFIG_KEY_CONNECTION_TYPE)
            if connection_type == CONNECTION_TYPE_BLE:
                wait_budget_secs = max(
                    wait_budget_secs,
                    facade._CONNECT_ATTEMPT_BLE_WAIT_MAX_SECS,
                )

    wait_deadline = facade.time.monotonic() + wait_budget_secs

    while True:
        with facade._connect_attempt_condition:
            if not facade._connect_attempt_in_progress:
                facade._connect_attempt_in_progress = True
                break

            remaining_wait = wait_deadline - facade.time.monotonic()
            if remaining_wait <= 0:
                facade.logger.debug(
                    "Timed out waiting for active connect attempt; returning no client"
                )
                return None

            facade.logger.debug(
                "connect_meshtastic() already in progress; waiting for active attempt to finish"
            )

            while facade._connect_attempt_in_progress and not facade.shutting_down:
                remaining_wait = wait_deadline - facade.time.monotonic()
                if remaining_wait <= 0:
                    break
                facade._connect_attempt_condition.wait(
                    timeout=min(facade._CONNECT_ATTEMPT_WAIT_POLL_SECS, remaining_wait)
                )
            if facade.shutting_down:
                facade.logger.debug("Shutdown in progress. Not attempting to connect.")
                return None
            if (
                facade._connect_attempt_in_progress
                and facade.time.monotonic() >= wait_deadline
            ):
                facade.logger.debug(
                    "Timed out waiting for active connect attempt; returning no client"
                )
                return None

    try:
        return facade._connect_meshtastic_impl(
            passed_config=passed_config,
            force_connect=force_connect,
        )
    finally:
        with facade._connect_attempt_condition:
            facade._connect_attempt_in_progress = False
            facade._connect_attempt_condition.notify_all()


# The serial/BLE/TCP branches in one body exceed pyright's analysis budget;
# splitting them per transport is the real remedy, not an analyzer setting.
def _connect_meshtastic_impl(  # pyright: ignore[reportGeneralTypeIssues]
    passed_config: dict[str, Any] | None = None,
    force_connect: bool = False,
) -> Any:
    """
    Establishes a Meshtastic client connection using the configured connection type (serial, BLE, or TCP).

    On success updates the module-level client state (meshtastic_client), may update matrix_rooms when a config is provided, and subscribes to meshtastic receive and connection-lost events once for the process lifetime. Honors shutdown and reconnect state and will respect `force_connect` to replace an existing connection.

    Parameters:
        passed_config (dict[str, Any] | None): Optional configuration to use in place of the module-level config; if provided and contains "matrix_rooms", that value will be used to update module-level matrix_rooms.
        force_connect (bool): If True, forces creating a new connection even if a client already exists.

    Returns:
        The connected Meshtastic client instance on success, or `None` if a connection could not be established or shutdown is in progress.
    """
    if facade.shutting_down:
        facade.logger.debug("Shutdown in progress. Not attempting to connect.")
        return None

    if facade.reconnecting and not force_connect:
        facade.logger.debug(
            "Reconnection already in progress. Not attempting new connection."
        )
        return None

    # Update the global config if a config is passed
    if passed_config is not None:
        facade.config = passed_config

        # If config is valid, extract matrix_rooms
        if facade.config and "matrix_rooms" in facade.config:
            facade.matrix_rooms = facade.config["matrix_rooms"]

    with facade.meshtastic_lock:
        if facade.meshtastic_client and not force_connect:
            return facade.meshtastic_client

        # Close previous connection if exists
        if facade.meshtastic_client:
            try:
                if facade.meshtastic_client is facade.meshtastic_iface:
                    # BLE needs an explicit disconnect to release BlueZ state; a
                    # plain close() can leave the adapter "busy" for the next
                    # connect attempt.
                    facade._disconnect_ble_interface(
                        facade.meshtastic_iface, reason="reconnect"
                    )
                    facade.meshtastic_iface = None
                else:
                    facade.meshtastic_client.close()
            except Exception as e:
                facade.logger.warning(
                    "Error closing previous connection: %s", e, exc_info=True
                )
            facade.meshtastic_client = None
            facade._relay_active_client_id = None

        # Check if config is available
        if facade.config is None:
            facade.logger.error(
                "No configuration available. Cannot connect to Meshtastic."
            )
            return None

        # Check if meshtastic config section exists
        if (
            CONFIG_SECTION_MESHTASTIC not in facade.config
            or facade.config[CONFIG_SECTION_MESHTASTIC] is None
        ):
            facade.logger.error(
                "No Meshtastic configuration section found. Cannot connect to Meshtastic."
            )
            return None

        # Check if connection_type is specified
        if (
            CONFIG_KEY_CONNECTION_TYPE not in facade.config[CONFIG_SECTION_MESHTASTIC]
            or facade.config[CONFIG_SECTION_MESHTASTIC][CONFIG_KEY_CONNECTION_TYPE]
            is None
        ):
            facade.logger.error(
                "No connection type specified in Meshtastic configuration. Cannot connect to Meshtastic."
            )
            return None

        # Determine connection type and attempt connection
        connection_type = facade.config[CONFIG_SECTION_MESHTASTIC][
            CONFIG_KEY_CONNECTION_TYPE
        ]

        # Support legacy "network" connection type (now "tcp")
        if connection_type == CONNECTION_TYPE_NETWORK:
            connection_type = CONNECTION_TYPE_TCP
            facade.logger.warning(
                "Using 'network' connection type (legacy). 'tcp' is now the preferred name and 'network' will be deprecated in a future version."
            )

    # Move retry loop outside the lock to prevent blocking other threads
    meshtastic_settings = (
        facade.config.get(CONFIG_SECTION_MESHTASTIC, {}) if facade.config else {}
    )
    retry_limit_raw = meshtastic_settings.get("retries")
    if retry_limit_raw is None:
        retry_limit_raw = meshtastic_settings.get(
            "retry_limit", facade.INFINITE_RETRIES
        )
        if "retry_limit" in meshtastic_settings:
            facade.logger.warning(
                "'retry_limit' is deprecated in meshtastic config; use 'retries' instead"
            )
    try:
        retry_limit = int(retry_limit_raw)
    except (TypeError, ValueError):
        retry_limit = facade.INFINITE_RETRIES
    attempts = 0
    timeout_attempts = 0
    successful = False

    # Get timeout configuration (default: DEFAULT_MESHTASTIC_TIMEOUT)
    timeout_raw = meshtastic_settings.get(
        CONFIG_KEY_TIMEOUT, DEFAULT_MESHTASTIC_TIMEOUT
    )
    try:
        timeout = int(timeout_raw)
        if timeout <= 0:
            facade.logger.warning(
                "Non-positive meshtastic.timeout value %r; using %ss fallback.",
                timeout_raw,
                DEFAULT_MESHTASTIC_TIMEOUT,
            )
            timeout = DEFAULT_MESHTASTIC_TIMEOUT
    except (TypeError, ValueError):
        # None or invalid value - use default silently
        if timeout_raw is not None:
            facade.logger.warning(
                "Invalid meshtastic.timeout value %r; using %ss fallback.",
                timeout_raw,
                DEFAULT_MESHTASTIC_TIMEOUT,
            )
        timeout = DEFAULT_MESHTASTIC_TIMEOUT
    configured_timeout_secs = float(timeout)
    configured_timeout_arg = max(1, math.ceil(configured_timeout_secs))
    create_timeout_floor_secs = facade._coerce_positive_float(
        facade._ble_interface_create_timeout_secs,
        BLE_INTERFACE_CREATE_TIMEOUT_FLOOR_SECS,
        "_ble_interface_create_timeout_secs",
    )
    # Keep the BLE constructor watchdog independent from generic operation timeout.
    # meshtastic.timeout defaults to 300s and is used for mesh operations; reusing it
    # here can stall startup for minutes when BlueZ/DBus creation hangs.
    ble_create_timeout_secs = create_timeout_floor_secs

    while (
        not successful
        and (retry_limit == 0 or attempts <= retry_limit)
        and not facade.shutting_down
    ):
        # Initialize before try block to avoid unbound variable errors
        ble_address: str | None = None
        connect_generation: int | None = None
        supports_auto_reconnect = False
        fallback_to_compat_mode = False
        ble_connect_timeout_logged_for_attempt = False
        startup_drain_pending_for_this_connect = False
        startup_drain_armed_for_this_connect = False
        startup_drain_applied_for_this_connect = False
        reconnect_bootstrap_armed_for_this_connect = False
        client_assigned_for_this_connect = False

        client: Any | None = None
        try:
            if connection_type == CONNECTION_TYPE_SERIAL:
                # Serial connection
                serial_port = facade.config["meshtastic"].get(CONFIG_KEY_SERIAL_PORT)
                if not serial_port:
                    facade.logger.error(
                        "No serial port specified in Meshtastic configuration."
                    )
                    return None

                facade.logger.info(f"Connecting to serial port {serial_port}")

                # Check if serial port exists before connecting
                if not facade.serial_port_exists(serial_port):
                    raise facade.serial.SerialException(
                        f"Serial port {serial_port} does not exist or is not accessible."
                    )

                client = construct_interface(
                    facade.meshtastic.serial_interface.SerialInterface,
                    serial_port,
                    timeout=configured_timeout_arg,
                )

            elif connection_type == CONNECTION_TYPE_BLE:
                # BLE connection
                ble_address = facade.config["meshtastic"].get(CONFIG_KEY_BLE_ADDRESS)
                if ble_address:
                    connect_generation = facade._advance_ble_generation(
                        ble_address,
                        transition="connect-attempt",
                    )
                    facade.logger.info(f"Connecting to BLE address {ble_address}")
                    facade.logger.debug(
                        "BLE connect attempt generation=%s address=%s",
                        connect_generation,
                        ble_address,
                    )

                    iface = None
                    supports_auto_reconnect = False
                    late_creation_disposer_future: Future[Any] | None = None
                    with facade.meshtastic_iface_lock:
                        # If BLE address has changed, re-create the interface
                        if (
                            facade.meshtastic_iface
                            and not facade._validate_ble_connection_address(
                                facade.meshtastic_iface, ble_address
                            )
                        ):
                            old_address = getattr(
                                facade.meshtastic_iface, "address", "unknown"
                            )
                            facade.logger.info(
                                f"BLE address has changed from {old_address} to {ble_address}. "
                                "Disconnecting old interface and creating new one."
                            )
                            # Properly disconnect the old interface to ensure sequential connections
                            facade._disconnect_ble_interface(
                                facade.meshtastic_iface, reason="address change"
                            )
                            facade.meshtastic_iface = None

                        if facade.meshtastic_iface is None:
                            unresolved_teardown = (
                                facade._get_ble_unresolved_teardown_generations(
                                    ble_address
                                )
                            )
                            if unresolved_teardown:
                                facade.logger.warning(
                                    "Blocking BLE interface creation for %s generation=%s "
                                    "due to unresolved teardown workers=%s",
                                    ble_address,
                                    connect_generation,
                                    unresolved_teardown,
                                )
                                raise TimeoutError(
                                    "BLE teardown still unresolved for "
                                    f"{ble_address}; waiting before new interface creation."
                                )

                            # Create a single BLEInterface instance for process lifetime
                            sanitized_address = facade._sanitize_ble_address(
                                ble_address
                            )
                            facade.logger.debug(
                                f"Creating new BLE interface for {ble_address} (sanitized: {sanitized_address})"
                            )
                            ble_interface_attr = "BLEInterface"
                            ble_interface_cls = getattr(
                                facade.meshtastic.ble_interface,
                                ble_interface_attr,
                            )
                            # Detect whether this BLEInterface implementation supports
                            # explicit auto_reconnect control.
                            try:
                                ble_init_sig = inspect.signature(
                                    ble_interface_cls.__init__
                                )
                            except (TypeError, ValueError):
                                ble_init_sig = None
                                fallback_to_compat_mode = True
                                facade.logger.debug(
                                    "BLEInterface signature unavailable; using compatibility mode"
                                )
                            create_timeout_secs = ble_create_timeout_secs
                            create_timeout_arg = max(1, math.ceil(create_timeout_secs))
                            ble_kwargs = {
                                "address": ble_address,
                                "noProto": False,
                                "debugOut": None,
                                "noNodes": False,
                                # Constructor timeout sent to BLEInterface. Keep this separate
                                # from the outer watchdog timeout used by mmrelay.
                                "timeout": create_timeout_arg,
                            }

                            # Configure auto_reconnect only when supported.
                            supports_auto_reconnect = (
                                ble_init_sig is not None
                                and "auto_reconnect" in ble_init_sig.parameters
                            )
                            if supports_auto_reconnect:
                                ble_kwargs["auto_reconnect"] = False
                                # Auto-reconnect-capable interfaces (for example mtjk)
                                # may perform staged direct/discovery connect work inside
                                # __init__. Keep constructor timeout bounded, but allow a
                                # bounded extra watchdog budget so interface creation can
                                # complete without false-positive worker timeouts.
                                #
                                # Some implementations can spend additional time after the
                                # constructor timeout budget while finalizing BLE state, so
                                # enforce at least one BLE connect-timeout window of slack.
                                create_timeout_secs = max(
                                    create_timeout_secs,
                                    float(
                                        create_timeout_arg
                                        + facade.BLE_INTERFACE_CREATE_GRACE_SECS
                                    ),
                                    float(
                                        create_timeout_arg
                                        + facade.BLE_CONNECT_TIMEOUT_SECS
                                    ),
                                )
                                effective_grace_secs = max(
                                    0.0,
                                    create_timeout_secs - float(create_timeout_arg),
                                )
                                facade.logger.debug(
                                    "BLEInterface supports auto_reconnect; setting auto_reconnect=False "
                                    "to ensure sequential reconnection control"
                                )
                                facade.logger.debug(
                                    "Using BLE interface creation watchdog %.1fs for %s "
                                    "(constructor timeout=%ss, connect-grace=%ss)",
                                    create_timeout_secs,
                                    ble_address,
                                    create_timeout_arg,
                                    effective_grace_secs,
                                )
                            else:
                                facade.logger.debug(
                                    "BLEInterface auto_reconnect parameter not available; using compatibility mode"
                                )

                            if _modern_ble_library_owns_stale_cleanup():
                                facade.logger.debug(
                                    "Skipping app-level stale BlueZ pre-cleanup for %s; "
                                    "BLE library owns targeted cleanup",
                                    ble_address,
                                )
                            else:
                                # Legacy libraries do not own targeted stale BlueZ cleanup.
                                facade._disconnect_ble_by_address(ble_address)

                            # Create BLE interface with timeout protection to prevent indefinite hangs
                            # Run on the shared BLE executor with timeout protection, as BLEInterface.__init__
                            # can potentially block indefinitely if BlueZ is in a bad state.
                            construction_cancel = threading.Event()

                            def create_ble_interface(
                                kwargs: dict[str, Any],
                                interface_cls: Callable[
                                    ..., object
                                ] = ble_interface_cls,
                                cancel_signal: threading.Event = construction_cancel,
                            ) -> object:
                                """
                                Create a BLEInterface configured for Meshtastic BLE connections.

                                Parameters:
                                    kwargs (dict): Keyword arguments forwarded to the Meshtastic BLEInterface constructor (e.g., `address`, `adapter`, `auto_reconnect`, `timeout`). Valid keys depend on the Meshtastic BLEInterface implementation.

                                Returns:
                                    BLEInterface: A newly constructed Meshtastic BLEInterface instance.
                                """
                                return construct_interface(
                                    interface_cls,
                                    cancel_event=cancel_signal,
                                    **kwargs,
                                )

                            # Guard against overlapping BLE tasks: if a previous BLE operation is
                            # still running (often due to a hung BlueZ/DBus call), we skip queuing
                            # a new task. Raising TimeoutError here intentionally reuses the
                            # existing retry/backoff logic rather than silently proceeding.
                            if facade.shutting_down:
                                facade.logger.debug(
                                    "Skipping BLE interface creation for %s (shutting down)",
                                    ble_address,
                                )
                                raise facade.FutureWaitShutdownError(
                                    f"BLE interface creation cancelled for {ble_address} (shutting down)."
                                )

                            facade._ensure_ble_worker_available(
                                ble_address,
                                operation="interface creation",
                            )

                            future: Future[Any] | None = None
                            try:
                                with facade._ble_executor_lock:
                                    if (
                                        facade._ble_future
                                        and not facade._ble_future.done()
                                    ):
                                        facade.logger.debug(
                                            "BLE worker busy; skipping interface creation for %s",
                                            ble_address,
                                        )
                                        raise TimeoutError(
                                            f"BLE interface creation already in progress for {ble_address}."
                                        )
                                    if (
                                        ble_address
                                        in facade._ble_executor_degraded_addresses
                                    ):
                                        facade.logger.error(
                                            "BLE executor degraded for %s: too many orphaned workers. "
                                            "Reconnect or restart required to restore BLE connectivity.",
                                            ble_address,
                                        )
                                        raise facade.BleExecutorDegradedError(
                                            f"BLE executor degraded for {ble_address}; reset required"
                                        )
                                    try:
                                        future = facade._get_ble_executor().submit(
                                            create_ble_interface, ble_kwargs
                                        )
                                    except RuntimeError as exc:
                                        if facade.shutting_down:
                                            raise facade.FutureWaitShutdownError(
                                                "BLE interface creation submission interrupted by shutdown"
                                            ) from exc
                                        facade.logger.exception(
                                            "BLE interface creation submission failed for %s",
                                            ble_address,
                                        )
                                        raise TimeoutError(
                                            f"BLE interface creation could not be scheduled for {ble_address}."
                                        ) from exc
                                    facade._ble_future = future
                                    facade._ble_future_address = ble_address
                                    facade._ble_future_started_at = (
                                        facade.time.monotonic()
                                    )
                                    facade._ble_future_timeout_secs = (
                                        create_timeout_secs
                                    )
                                future.add_done_callback(facade._clear_ble_future)
                                try:
                                    facade.meshtastic_iface = (
                                        facade._wait_for_future_result_with_shutdown(
                                            future,
                                            timeout_seconds=create_timeout_secs,
                                        )
                                    )
                                    if facade.meshtastic_iface is None:
                                        facade._clear_ble_future(future)
                                        raise RuntimeError(
                                            "BLE interface creation returned no interface"
                                        )
                                    if connect_generation is not None:
                                        facade._register_ble_iface_generation(
                                            facade.meshtastic_iface,
                                            ble_address,
                                            connect_generation,
                                        )
                                    facade.logger.debug(
                                        "BLE interface created successfully for %s "
                                        "(generation=%s iface_id=%s client_id=%s)",
                                        ble_address,
                                        connect_generation,
                                        id(facade.meshtastic_iface),
                                        (
                                            id(
                                                getattr(
                                                    facade.meshtastic_iface,
                                                    "client",
                                                    None,
                                                )
                                            )
                                            if getattr(
                                                facade.meshtastic_iface,
                                                "client",
                                                None,
                                            )
                                            is not None
                                            else None
                                        ),
                                    )
                                    if not fallback_to_compat_mode and hasattr(
                                        facade.meshtastic_iface, "auto_reconnect"
                                    ):
                                        supports_auto_reconnect = True
                                    else:
                                        if fallback_to_compat_mode:
                                            facade.logger.debug(
                                                "Keeping BLE interface in compatibility mode for %s "
                                                "(signature introspection unavailable).",
                                                ble_address,
                                            )
                                        supports_auto_reconnect = False
                                        facade.reset_executor_degraded_state(
                                            ble_address=ble_address
                                        )
                                except facade.FutureWaitShutdownError:
                                    construction_cancel.set()
                                    facade.logger.debug(
                                        "BLE interface creation interrupted by shutdown for %s",
                                        ble_address,
                                    )
                                    if future is not None and future.cancel():
                                        facade._clear_ble_future(future)
                                    elif future is not None:
                                        facade._schedule_ble_future_cleanup(
                                            future,
                                            ble_address,
                                            reason="interface creation shutdown cancellation",
                                        )
                                        facade._attach_late_ble_interface_disposer(
                                            future,
                                            ble_address,
                                            reason="interface creation shutdown cancellation",
                                            generation=connect_generation,
                                        )
                                    facade.meshtastic_iface = None
                                    raise
                                except facade.FuturesTimeoutError as err:
                                    construction_cancel.set()
                                    facade.logger.error(
                                        "BLE interface creation timed out after %.1f seconds for %s.",
                                        create_timeout_secs,
                                        ble_address,
                                        exc_info=True,
                                    )
                                    facade.logger.warning(
                                        "This may indicate a stale BlueZ connection or Bluetooth adapter issue."
                                    )
                                    facade.logger.warning(
                                        BLE_TROUBLESHOOTING_GUIDANCE.format(
                                            ble_address=ble_address
                                        )
                                    )
                                    # Best-effort cancellation: if the worker is hung we cannot force
                                    # it to stop, but this signals intent and lets retries proceed
                                    # only if the future transitions to done/cancelled.
                                    if future is not None and future.cancel():
                                        facade._clear_ble_future(future)
                                    elif future is not None:
                                        facade._schedule_ble_future_cleanup(
                                            future,
                                            ble_address,
                                            reason="interface creation timeout",
                                        )
                                        facade._attach_late_ble_interface_disposer(
                                            future,
                                            ble_address,
                                            reason="interface creation timeout",
                                            generation=connect_generation,
                                        )
                                        late_creation_disposer_future = None
                                        timeout_count = facade._record_ble_timeout(
                                            ble_address
                                        )
                                        facade._maybe_reset_ble_executor(
                                            ble_address, timeout_count
                                        )
                                    facade.meshtastic_iface = None
                                    raise TimeoutError(
                                        f"BLE connection attempt timed out for {ble_address}."
                                    ) from err
                            except TimeoutError:
                                if facade.shutting_down:
                                    if future is not None and future.cancel():
                                        facade._clear_ble_future(future)
                                    elif future is not None:
                                        facade._schedule_ble_future_cleanup(
                                            future,
                                            ble_address,
                                            reason="interface creation shutdown cancellation",
                                        )
                                        facade._attach_late_ble_interface_disposer(
                                            future,
                                            ble_address,
                                            reason="interface creation shutdown cancellation",
                                            generation=connect_generation,
                                        )
                                    facade.meshtastic_iface = None
                                raise
                            except Exception as err:
                                # Late BLE worker failures can surface during shutdown
                                # after cancellation. Treat those as expected noise.
                                if facade.shutting_down:
                                    facade.logger.debug(
                                        "BLE interface creation ended during shutdown for %s",
                                        ble_address,
                                        exc_info=True,
                                    )
                                elif facade._is_ble_discovery_error(err):
                                    facade.logger.warning(
                                        "BLE interface creation transient failure for %s: %s",
                                        ble_address,
                                        err,
                                    )
                                    raise BLEDiscoveryTransientError(
                                        "BLE interface transient discovery/setup failure for "
                                        f"{ble_address}: {err}"
                                    ) from err
                                else:
                                    facade.logger.exception(
                                        "BLE interface creation failed"
                                    )
                                raise
                        else:
                            facade.logger.debug(
                                f"Reusing existing BLE interface for {ble_address}"
                            )
                            existing_sig = None
                            try:
                                existing_sig = inspect.signature(
                                    type(facade.meshtastic_iface).__init__
                                )
                            except (TypeError, ValueError):
                                fallback_to_compat_mode = True
                                facade.logger.debug(
                                    "Reused BLEInterface signature unavailable; keeping compatibility mode"
                                )
                            if not fallback_to_compat_mode and hasattr(
                                facade.meshtastic_iface, "auto_reconnect"
                            ):
                                supports_auto_reconnect = True
                            else:
                                supports_auto_reconnect = (
                                    existing_sig is not None
                                    and "auto_reconnect" in existing_sig.parameters
                                )

                        iface = facade.meshtastic_iface
                        if (
                            iface is not None
                            and connect_generation is not None
                            and ble_address is not None
                        ):
                            facade._register_ble_iface_generation(
                                iface,
                                ble_address,
                                connect_generation,
                            )

                    if late_creation_disposer_future is not None:
                        facade._attach_late_ble_interface_disposer(
                            late_creation_disposer_future,
                            ble_address,
                            reason="interface creation timeout",
                            generation=connect_generation,
                        )

                    # Connect outside singleton-creation lock to avoid blocking other threads.
                    # Interfaces that expose auto_reconnect support use explicit connect()
                    # here; compatibility mode relies on constructor-managed connection.
                    if (
                        iface is not None
                        and supports_auto_reconnect
                        and hasattr(iface, "connect")
                    ):
                        unresolved_teardown = (
                            facade._get_ble_unresolved_teardown_generations(ble_address)
                            if ble_address is not None
                            else []
                        )
                        if unresolved_teardown:
                            facade.logger.warning(
                                "Blocking BLE connect() for %s generation=%s due to "
                                "unresolved teardown workers=%s",
                                ble_address,
                                connect_generation,
                                unresolved_teardown,
                            )
                            # This barrier can trigger after publishing the interface
                            # singleton but before connect(). Hand ownership to the
                            # shared rollback path so teardown always clears the
                            # published interface and generation registration.
                            client = iface
                            raise TimeoutError(
                                f"BLE teardown still unresolved for {ble_address}; waiting before connect()."
                            )
                        iface_client_obj = getattr(iface, "client", None)
                        facade.logger.info(
                            "Initiating BLE connection to %s (sequential mode, generation=%s, iface_id=%s, client_id=%s)",
                            ble_address,
                            connect_generation,
                            id(iface),
                            (
                                id(iface_client_obj)
                                if iface_client_obj is not None
                                else None
                            ),
                        )

                        # Add timeout protection for connect() call to prevent indefinite hangs
                        # Use the shared BLE executor with a 30-second timeout (same as CONNECTION_TIMEOUT)
                        def connect_iface(iface_param: Any) -> None:
                            """
                            Establishes the given interface by invoking its no-argument `connect()` method.

                            Parameters:
                                iface_param (Any): An interface-like object whose `connect()` method will be called to open the underlying connection.
                            """
                            iface_param.connect()

                        # Check if shutting down before submitting connect() tasks
                        if facade.shutting_down:
                            facade.logger.debug(
                                "Skipping BLE connect() for %s (shutting down)",
                                ble_address,
                            )
                            # Hand ownership of the pre-client interface to the
                            # shared rollback path so shutdown disposes it.
                            client = iface
                            raise facade.FutureWaitShutdownError(
                                f"BLE connect cancelled for {ble_address} (shutting down)."
                            )

                        facade._ensure_ble_worker_available(
                            ble_address,
                            operation="connect",
                        )

                        connect_future: Future[Any] | None = None
                        with facade._ble_executor_lock:
                            if facade._ble_future and not facade._ble_future.done():
                                facade.logger.debug(
                                    "BLE worker busy; skipping connect() for %s",
                                    ble_address,
                                )
                                raise TimeoutError(
                                    f"BLE connect already in progress for {ble_address}."
                                )
                            if ble_address in facade._ble_executor_degraded_addresses:
                                facade.logger.error(
                                    "BLE executor degraded for %s: too many orphaned workers. "
                                    "Reconnect or restart required to restore BLE connectivity.",
                                    ble_address,
                                )
                                raise facade.BleExecutorDegradedError(
                                    f"BLE executor degraded for {ble_address}; reset required"
                                )
                            try:
                                connect_future = facade._get_ble_executor().submit(
                                    connect_iface, iface
                                )
                            except RuntimeError as exc:
                                if facade.shutting_down:
                                    # No task was scheduled; hand the published
                                    # interface to the shared rollback path.
                                    client = iface
                                    raise facade.FutureWaitShutdownError(
                                        "BLE connect() submission interrupted by shutdown"
                                    ) from exc
                                facade.logger.exception(
                                    "BLE connect() submission failed for %s",
                                    ble_address,
                                )
                                raise TimeoutError(
                                    f"BLE connect could not be scheduled for {ble_address}."
                                ) from exc
                            facade._ble_future = connect_future
                            facade._ble_future_address = ble_address
                            facade._ble_future_started_at = facade.time.monotonic()
                            facade._ble_future_timeout_secs = (
                                facade.BLE_CONNECT_TIMEOUT_SECS
                            )
                        connect_future.add_done_callback(facade._clear_ble_future)
                        try:
                            facade._wait_for_future_result_with_shutdown(
                                connect_future,
                                timeout_seconds=facade.BLE_CONNECT_TIMEOUT_SECS,
                            )
                            connected_client_obj = getattr(iface, "client", None)
                            facade.logger.info(
                                "BLE connection established to %s (generation=%s iface_id=%s client_id=%s)",
                                ble_address,
                                connect_generation,
                                id(iface),
                                (
                                    id(connected_client_obj)
                                    if connected_client_obj is not None
                                    else None
                                ),
                            )
                            facade.reset_executor_degraded_state(
                                ble_address=ble_address
                            )
                        except (
                            facade.FutureWaitShutdownError,
                            TimeoutError,
                            facade.FuturesTimeoutError,
                        ) as err:
                            if (
                                isinstance(err, facade.FutureWaitShutdownError)
                                or facade.shutting_down
                            ):
                                facade.logger.debug(
                                    "BLE connect() interrupted by shutdown for %s",
                                    ble_address,
                                )
                                shutdown_iface = iface
                                if (
                                    connect_future is not None
                                    and connect_future.cancel()
                                ):
                                    facade._clear_ble_future(connect_future)
                                    # The connect task never ran and the interface
                                    # is still published. Hand it to the shared
                                    # rollback path so shutdown disposes it.
                                    client = iface
                                elif connect_future is not None:
                                    facade._schedule_ble_future_cleanup(
                                        connect_future,
                                        ble_address,
                                        reason="connect shutdown cancellation",
                                    )
                                    facade._attach_late_ble_interface_disposer(
                                        connect_future,
                                        ble_address,
                                        reason="connect shutdown cancellation",
                                        fallback_iface=shutdown_iface,
                                        generation=connect_generation,
                                    )
                                    # A worker may still finish the connect;
                                    # unpublish so the late disposer owns it.
                                    iface = None
                                    facade.meshtastic_iface = None
                            else:
                                # Use logger.exception so timeouts include stack context (TRY400),
                                # but raise a short error and keep operator guidance in logs (TRY003).
                                ble_connect_timeout_logged_for_attempt = True
                                facade.logger.exception(
                                    "BLE connect() call timed out after %s seconds for %s.",
                                    facade.BLE_CONNECT_TIMEOUT_SECS,
                                    ble_address,
                                )
                                facade.logger.warning(
                                    "This may indicate a BlueZ or adapter issue."
                                )
                                facade.logger.warning(
                                    f"BlueZ may be in a bad state. {facade.BLE_TROUBLESHOOTING_GUIDANCE.format(ble_address=ble_address)}"
                                )
                                # Best-effort cancellation: a hung BLE connect blocks the worker
                                # thread, so we cancel to allow retries only if it completes.
                                if (
                                    connect_future is not None
                                    and connect_future.cancel()
                                ):
                                    facade._clear_ble_future(connect_future)
                                elif connect_future is not None:
                                    timed_out_iface = iface
                                    # Clear global/local references before attaching late
                                    # disposer so late completions cannot observe stale active
                                    # globals and skip cleanup.
                                    iface = None
                                    facade.meshtastic_iface = None
                                    facade._schedule_ble_future_cleanup(
                                        connect_future,
                                        ble_address,
                                        reason="connect timeout",
                                    )
                                    facade._attach_late_ble_interface_disposer(
                                        connect_future,
                                        ble_address,
                                        reason="connect timeout",
                                        fallback_iface=timed_out_iface,
                                        generation=connect_generation,
                                    )
                                    timeout_count = facade._record_ble_timeout(
                                        ble_address
                                    )
                                    facade._maybe_reset_ble_executor(
                                        ble_address, timeout_count
                                    )
                                # Don't use iface if connect() timed out - it may be in an inconsistent state
                                iface = None
                                facade.meshtastic_iface = None
                                raise TimeoutError(
                                    f"BLE connect() timed out for {ble_address}."
                                ) from err
                            raise
                    elif iface is not None and hasattr(iface, "connect"):
                        facade.logger.debug(
                            "Skipping explicit BLE connect in compatibility mode; "
                            "interface is expected to connect during initialization for %s",
                            ble_address,
                        )

                    client = iface
                else:
                    facade.logger.error("No BLE address provided.")
                    return None

            elif connection_type == CONNECTION_TYPE_TCP:
                # TCP connection
                target_host = facade.config["meshtastic"].get(CONFIG_KEY_HOST)
                if not target_host:
                    facade.logger.error(
                        "No host specified in Meshtastic configuration for TCP connection."
                    )
                    return None

                target_port = DEFAULT_TCP_PORT
                configured_port = facade.config["meshtastic"].get(CONFIG_KEY_PORT)
                if configured_port is not None:
                    try:
                        parsed_port = int(configured_port)
                        if parsed_port <= 0 or parsed_port > 65535:
                            raise ValueError
                        target_port = parsed_port
                    except (TypeError, ValueError):
                        facade.logger.warning(
                            "Invalid meshtastic.port value %r; using default TCP port %s",
                            configured_port,
                            DEFAULT_TCP_PORT,
                        )

                facade.logger.info(f"Connecting to host {target_host}:{target_port}")

                # Connect without progress indicator
                client = construct_interface(
                    facade.meshtastic.tcp_interface.TCPInterface,
                    hostname=target_host,
                    portNumber=target_port,
                    timeout=configured_timeout_arg,
                )
            elif connection_type == CONNECTION_TYPE_WEBSOCKET:
                # WebSocket connection to the radio's PhoneAPI endpoint
                websocket_url = facade.config["meshtastic"].get(
                    CONFIG_KEY_WEBSOCKET_URL
                )
                if not websocket_url:
                    facade.logger.error(
                        "No websocket_url specified in Meshtastic configuration for WebSocket connection."
                    )
                    return None

                # `mmrelay check` validates the endpoint, but startup does not
                # run the configuration check. A URL the client library
                # rejects raises ValueError during construction, and the
                # generic retry path would back off forever on a value no
                # retry can repair. Reject the same shapes the CLI rejects,
                # before any TLS or connection work.
                websocket_url_text = str(websocket_url)
                if not is_valid_websocket_url(websocket_url_text):
                    facade.logger.error(
                        "Invalid websocket_url %s for WebSocket connection. "
                        "websocket_url must be a ws:// or wss:// URL with a "
                        "host, without embedded credentials, query strings, "
                        "fragments, whitespace, or an explicit port 0. Fix "
                        "the configuration instead of retrying.",
                        redact_websocket_url(websocket_url_text),
                    )
                    return None

                websocket_ca = facade.config["meshtastic"].get(CONFIG_KEY_WEBSOCKET_CA)
                tls_context: ssl.SSLContext | None = None
                if websocket_ca:
                    if urllib.parse.urlsplit(str(websocket_url)).scheme != "wss":
                        # `mmrelay check` rejects this pairing, but startup does
                        # not run the configuration check. Connecting over
                        # plaintext ws:// while a CA is configured would drop
                        # the TLS the operator believes is in place, and
                        # retrying cannot repair the configuration.
                        facade.logger.error(
                            "'websocket_ca' is only used with 'wss://' websocket_url "
                            "values, but websocket_url is %r. Use wss:// or remove "
                            "websocket_ca from the configuration.",
                            websocket_url,
                        )
                        return None
                    ca_path = str(websocket_ca)
                    # `mmrelay check` verifies the CA file, but startup does not
                    # run the configuration check. A missing or unreadable file
                    # would raise inside ssl.create_default_context() and enter
                    # the retry loop; backoff cannot repair the filesystem.
                    if not os.path.isfile(ca_path) or not os.access(ca_path, os.R_OK):
                        facade.logger.error(
                            "websocket_ca %r is not a readable file. websocket_ca "
                            "must point to a readable PEM certificate file path.",
                            websocket_ca,
                        )
                        return None
                    # A caller-supplied CA replaces the system trust store
                    try:
                        tls_context = ssl.create_default_context(cafile=ca_path)
                    except OSError as exc:
                        # Covers paths that change state between the
                        # readability check and the certificate load, and PEM
                        # content the ssl module rejects.
                        facade.logger.error(
                            "Failed to load websocket_ca %r: %s", websocket_ca, exc
                        )
                        return None

                facade.logger.info(f"Connecting to WebSocket endpoint {websocket_url}")

                client = _construct_websocket_interface(
                    str(websocket_url),
                    tls_context=tls_context,
                    timeout=configured_timeout_arg,
                )
            else:
                facade.logger.error(f"Unknown connection type: {connection_type}")
                return None

            if client is None:
                facade.logger.error(
                    "Meshtastic %s connection path completed without a client.",
                    connection_type,
                )
                _raise_no_client(connection_type)

            successful = True

            # Acquire lock only for the final setup and subscription
            with facade.meshtastic_lock:
                # Legacy dual-library guard: modern mtjk performs explicit-address
                # mismatch validation internally and should normally raise
                # BLEAddressMismatchError before this point.
                if connection_type == CONNECTION_TYPE_BLE:
                    expected_ble_address = facade.config["meshtastic"].get(
                        CONFIG_KEY_BLE_ADDRESS
                    )
                    if (
                        expected_ble_address
                        and not facade._validate_ble_connection_address(
                            client, expected_ble_address
                        )
                    ):
                        # Validation failed - wrong device connected
                        # Disconnect immediately to prevent communication with wrong device
                        facade.logger.error(
                            "BLE connection validation failed - connected to wrong device. "
                            "Disconnecting and raising error to force retry."
                        )
                        was_shared_interface = client is facade.meshtastic_iface
                        try:
                            if was_shared_interface:
                                facade._disconnect_ble_interface(
                                    facade.meshtastic_iface,
                                    reason="address validation failed",
                                )
                            else:
                                client.close()
                        except Exception as e:
                            facade.logger.warning(
                                f"Error closing invalid BLE connection: {e}"
                            )
                        finally:
                            if was_shared_interface:
                                facade.meshtastic_iface = None
                        raise ConnectionRefusedError(
                            f"Connected to wrong BLE device. Expected: {expected_ble_address}"
                        )

                # Clear health probe deadlines BEFORE resetting clock skew to prevent
                # race condition where a late ACK from the previous interface could
                # seed the new connection with stale skew values.
                #
                # Initialize connection timing state exactly once before metadata
                # probes, node-info fetches, and subscription setup so reconnects
                # cannot handle inbound packets with stale session timing.
                with facade._health_probe_request_lock:
                    facade._health_probe_request_deadlines.clear()
                    with facade._relay_rx_time_clock_skew_lock:
                        facade.RELAY_START_TIME = facade.time.time()
                        facade._relay_connection_started_monotonic_secs = (
                            facade.time.monotonic()
                        )
                        facade._relay_rx_time_clock_skew_secs = None
                        if not facade._startup_packet_drain_applied:
                            facade._relay_startup_drain_deadline_monotonic_secs = None
                            facade._relay_reconnect_prestart_bootstrap_deadline_monotonic_secs = (
                                None
                            )
                            startup_drain_pending_for_this_connect = True
                            timing_mode = "startup_pending"
                        else:
                            existing_deadline = (
                                facade._relay_startup_drain_deadline_monotonic_secs
                            )
                            active_startup_drain = (
                                existing_deadline is not None
                                and existing_deadline > facade.time.monotonic()
                            )
                            if active_startup_drain:
                                facade._relay_reconnect_prestart_bootstrap_deadline_monotonic_secs = (
                                    facade._relay_connection_started_monotonic_secs
                                    + facade.RECONNECT_PRESTART_BOOTSTRAP_WINDOW_SECS
                                )
                                reconnect_bootstrap_armed_for_this_connect = True
                                timing_mode = "startup_pending_reconnect"
                            else:
                                facade._relay_startup_drain_deadline_monotonic_secs = (
                                    None
                                )
                                facade._relay_reconnect_prestart_bootstrap_deadline_monotonic_secs = (
                                    facade._relay_connection_started_monotonic_secs
                                    + facade.RECONNECT_PRESTART_BOOTSTRAP_WINDOW_SECS
                                )
                                # Completion and deadline mutation must share
                                # the lock that protects new drain arming.
                                startup_drain_complete_event = (
                                    facade.get_startup_drain_complete_event()
                                )
                                if startup_drain_complete_event is not None:
                                    startup_drain_complete_event.set()
                                reconnect_bootstrap_armed_for_this_connect = True
                                timing_mode = "reconnect"
                        facade.logger.debug(
                            "Initialized connection timing state mode=%s start=%.3f monotonic_start=%.3f startup_drain_deadline=%s reconnect_bootstrap_deadline=%s",
                            timing_mode,
                            facade.RELAY_START_TIME,
                            facade._relay_connection_started_monotonic_secs,
                            facade._relay_startup_drain_deadline_monotonic_secs,
                            facade._relay_reconnect_prestart_bootstrap_deadline_monotonic_secs,
                        )
                # Publish the active client only after per-connection timing state
                # has been reset, so callbacks cannot observe stale skew windows.
                if facade.shutting_down:
                    facade.logger.debug(
                        "Shutdown started during connect setup; closing new client before publish"
                    )
                    try:
                        if client is facade.meshtastic_iface:
                            facade._disconnect_ble_interface(
                                facade.meshtastic_iface,
                                reason="connect setup cancelled by shutdown",
                            )
                            facade.meshtastic_iface = None
                        else:
                            client.close()
                    except Exception as cleanup_error:  # noqa: BLE001 - best effort
                        facade.logger.warning(
                            "Error closing Meshtastic client during shutdown race: %s",
                            cleanup_error,
                        )
                    with facade._relay_rx_time_clock_skew_lock:
                        if reconnect_bootstrap_armed_for_this_connect:
                            facade._relay_reconnect_prestart_bootstrap_deadline_monotonic_secs = (
                                None
                            )
                    successful = False
                    return None

                facade.meshtastic_client = client
                facade._relay_active_client_id = id(client)
                client_assigned_for_this_connect = True

                node_info = client.getMyNodeInfo()

                if facade.shutting_down:
                    facade.logger.debug(
                        "Shutdown started during connect setup (after getMyNodeInfo); rolling back client"
                    )
                    client_assigned_for_this_connect = facade._rollback_connect_attempt_state(
                        client=client,
                        client_assigned_for_this_connect=client_assigned_for_this_connect,
                        startup_drain_armed_for_this_connect=startup_drain_armed_for_this_connect,
                        startup_drain_applied_for_this_connect=startup_drain_applied_for_this_connect,
                        reconnect_bootstrap_armed_for_this_connect=reconnect_bootstrap_armed_for_this_connect,
                        lock_held=True,
                    )
                    successful = False
                    return None

                # Safely access node info fields
                user_info = node_info.get("user", {}) if node_info else {}
                short_name = user_info.get("shortName", "unknown")
                hw_model = user_info.get("hwModel", "unknown")

                # Get firmware version from device metadata
                metadata = facade._get_device_metadata(client)
                firmware_version = metadata["firmware_version"]

                if facade.shutting_down:
                    facade.logger.debug(
                        "Shutdown started during connect setup (after metadata); rolling back client"
                    )
                    client_assigned_for_this_connect = facade._rollback_connect_attempt_state(
                        client=client,
                        client_assigned_for_this_connect=client_assigned_for_this_connect,
                        startup_drain_armed_for_this_connect=startup_drain_armed_for_this_connect,
                        startup_drain_applied_for_this_connect=startup_drain_applied_for_this_connect,
                        reconnect_bootstrap_armed_for_this_connect=reconnect_bootstrap_armed_for_this_connect,
                        lock_held=True,
                    )
                    successful = False
                    return None

                if metadata.get("success"):
                    facade.logger.info(
                        f"Connected to {short_name} / {hw_model} / Meshtastic Firmware version {firmware_version}"
                    )
                else:
                    facade.logger.info(f"Connected to {short_name} / {hw_model}")
                    facade.logger.debug(
                        "Device firmware version unavailable from getMetadata()"
                    )

                # Arm startup drain only once setup completes, so the full drain
                # interval is available when receive handling becomes active.
                startup_drain_deadline: float | None = None
                if startup_drain_pending_for_this_connect:
                    with facade._relay_rx_time_clock_skew_lock:
                        if not facade._startup_packet_drain_applied:
                            startup_drain_deadline = (
                                facade.time.monotonic()
                                + facade.STARTUP_PACKET_DRAIN_SECS
                            )
                            facade._relay_startup_drain_deadline_monotonic_secs = (
                                startup_drain_deadline
                            )
                            facade._startup_packet_drain_applied = True
                            startup_drain_applied_for_this_connect = True
                            startup_drain_armed_for_this_connect = True
                            # Clear readiness atomically with deadline arming.
                            # A previous callback cannot complete this drain.
                            startup_drain_complete_event = (
                                facade.get_startup_drain_complete_event()
                            )
                            if startup_drain_complete_event is not None:
                                startup_drain_complete_event.clear()
                    if (
                        startup_drain_armed_for_this_connect
                        and startup_drain_deadline is not None
                    ):
                        facade._schedule_startup_drain_deadline_cleanup(
                            startup_drain_deadline
                        )
                        facade.logger.debug(
                            "Armed startup drain window deadline=%s after setup completion",
                            startup_drain_deadline,
                        )

                if facade.shutting_down:
                    facade.logger.debug(
                        "Shutdown started before callback subscription; rolling back client"
                    )
                    client_assigned_for_this_connect = facade._rollback_connect_attempt_state(
                        client=client,
                        client_assigned_for_this_connect=client_assigned_for_this_connect,
                        startup_drain_armed_for_this_connect=startup_drain_armed_for_this_connect,
                        startup_drain_applied_for_this_connect=startup_drain_applied_for_this_connect,
                        reconnect_bootstrap_armed_for_this_connect=reconnect_bootstrap_armed_for_this_connect,
                        lock_held=True,
                    )
                    successful = False
                    return None

                # Subscribe to message and connection-lost events.
                facade.ensure_meshtastic_callbacks_subscribed()

                facade._schedule_connect_time_calibration_probe(
                    client,
                    connection_type=connection_type,
                    active_config=facade.config,
                )

            # BLE's SDK connection event can precede the configuration download.
            # Publish readiness after setup, outside the connection lock, so
            # configuration plugins see populated settings and channel caches.
            if client is facade.meshtastic_client and not facade.shutting_down:
                try:
                    facade.pub.sendMessage(MESHTASTIC_READY_TOPIC, interface=client)
                except Exception:
                    facade.logger.exception("Meshtastic ready callback failed")

        except MissingTransportDependencyError as e:
            # A missing dependency is unreachable by retrying: no amount of
            # backoff installs a package, so stop connecting and surface the
            # remediation instead of looping as though the radio were offline.
            successful = False
            client_assigned_for_this_connect = facade._rollback_connect_attempt_state(
                client=client,
                client_assigned_for_this_connect=client_assigned_for_this_connect,
                startup_drain_armed_for_this_connect=startup_drain_armed_for_this_connect,
                startup_drain_applied_for_this_connect=startup_drain_applied_for_this_connect,
                reconnect_bootstrap_armed_for_this_connect=reconnect_bootstrap_armed_for_this_connect,
            )
            facade.logger.error("%s", e)
            return None
        except ConnectionRefusedError:
            facade._rollback_connect_attempt_state(
                client=client,
                client_assigned_for_this_connect=client_assigned_for_this_connect,
                startup_drain_armed_for_this_connect=startup_drain_armed_for_this_connect,
                startup_drain_applied_for_this_connect=startup_drain_applied_for_this_connect,
                reconnect_bootstrap_armed_for_this_connect=reconnect_bootstrap_armed_for_this_connect,
            )
            client_assigned_for_this_connect = False
            successful = False
            return None
        except (MemoryError, facade.BleExecutorDegradedError):
            facade._rollback_connect_attempt_state(
                client=client,
                client_assigned_for_this_connect=client_assigned_for_this_connect,
                startup_drain_armed_for_this_connect=startup_drain_armed_for_this_connect,
                startup_drain_applied_for_this_connect=startup_drain_applied_for_this_connect,
                reconnect_bootstrap_armed_for_this_connect=reconnect_bootstrap_armed_for_this_connect,
            )
            client_assigned_for_this_connect = False
            successful = False
            facade.logger.exception("Critical connection error")
            return None
        except facade.FutureWaitShutdownError:
            successful = False
            client_assigned_for_this_connect = facade._rollback_connect_attempt_state(
                client=client,
                client_assigned_for_this_connect=client_assigned_for_this_connect,
                startup_drain_armed_for_this_connect=startup_drain_armed_for_this_connect,
                startup_drain_applied_for_this_connect=startup_drain_applied_for_this_connect,
                reconnect_bootstrap_armed_for_this_connect=reconnect_bootstrap_armed_for_this_connect,
            )
            facade.logger.debug("Shutdown in progress. Aborting connection attempts.")
            break
        except BLEDiscoveryTransientError as e:
            successful = False
            client_assigned_for_this_connect = facade._rollback_connect_attempt_state(
                client=client,
                client_assigned_for_this_connect=client_assigned_for_this_connect,
                startup_drain_armed_for_this_connect=startup_drain_armed_for_this_connect,
                startup_drain_applied_for_this_connect=startup_drain_applied_for_this_connect,
                reconnect_bootstrap_armed_for_this_connect=reconnect_bootstrap_armed_for_this_connect,
            )
            if facade.shutting_down:
                break
            attempts += 1
            if retry_limit == facade.INFINITE_RETRIES or attempts <= retry_limit:
                wait_time = facade._get_connection_retry_wait_time(attempts)
                facade.logger.warning(
                    "Connection attempt %s hit transient BLE discovery/setup failure (%s). Retrying in %s seconds...",
                    attempts,
                    e,
                    wait_time,
                )
                facade.time.sleep(wait_time)
            else:
                facade.logger.exception("Connection failed after %s attempts", attempts)
                return None
        except (facade.FuturesTimeoutError, TimeoutError) as e:
            successful = False
            client_assigned_for_this_connect = facade._rollback_connect_attempt_state(
                client=client,
                client_assigned_for_this_connect=client_assigned_for_this_connect,
                startup_drain_armed_for_this_connect=startup_drain_armed_for_this_connect,
                startup_drain_applied_for_this_connect=startup_drain_applied_for_this_connect,
                reconnect_bootstrap_armed_for_this_connect=reconnect_bootstrap_armed_for_this_connect,
            )
            typed_timeout = _get_typed_ble_timeout_error(e)
            if typed_timeout is not None:
                typed_action, attempts, timeout_attempts = (
                    _handle_typed_ble_exception_after_rollback(
                        typed_timeout,
                        attempts=attempts,
                        timeout_attempts=timeout_attempts,
                        retry_limit=retry_limit,
                        connection_type=connection_type,
                        ble_address=ble_address,
                    )
                )
                if typed_action == "return":
                    return None
                if typed_action == "break":
                    break
                if typed_action == "continue":
                    continue
            if facade.shutting_down:
                break
            if (
                connection_type == CONNECTION_TYPE_BLE
                and ble_address
                and not ble_connect_timeout_logged_for_attempt
                and str(e).startswith("BLE connect() timed out for ")
            ):
                facade.logger.exception(
                    "BLE connect() call timed out after %s seconds for %s.",
                    facade.BLE_CONNECT_TIMEOUT_SECS,
                    ble_address,
                )
                facade.logger.warning("This may indicate a BlueZ or adapter issue.")
                facade.logger.warning(
                    f"BlueZ may be in a bad state. {facade.BLE_TROUBLESHOOTING_GUIDANCE.format(ble_address=ble_address)}"
                )
            attempts += 1
            if retry_limit == facade.INFINITE_RETRIES:
                timeout_attempts += 1
                if timeout_attempts > facade.MAX_TIMEOUT_RETRIES_INFINITE:
                    facade.logger.exception(
                        "Connection timed out after %s attempts (unlimited retries); aborting",
                        attempts,
                    )
                    return None
            elif attempts > retry_limit:
                facade.logger.exception("Connection failed after %s attempts", attempts)
                return None

            wait_time = facade._get_connection_retry_wait_time(attempts)
            facade.logger.warning(
                "Connection attempt %s timed out (%s). Retrying in %s seconds...",
                attempts,
                e,
                wait_time,
            )
            facade.time.sleep(wait_time)
        except Exception as e:
            successful = False
            client_assigned_for_this_connect = facade._rollback_connect_attempt_state(
                client=client,
                client_assigned_for_this_connect=client_assigned_for_this_connect,
                startup_drain_armed_for_this_connect=startup_drain_armed_for_this_connect,
                startup_drain_applied_for_this_connect=startup_drain_applied_for_this_connect,
                reconnect_bootstrap_armed_for_this_connect=reconnect_bootstrap_armed_for_this_connect,
            )
            typed_action, attempts, timeout_attempts = (
                _handle_typed_ble_exception_after_rollback(
                    e,
                    attempts=attempts,
                    timeout_attempts=timeout_attempts,
                    retry_limit=retry_limit,
                    connection_type=connection_type,
                    ble_address=ble_address,
                )
            )
            if typed_action == "return":
                return None
            if typed_action == "break":
                break
            if typed_action == "continue":
                continue
            if facade.shutting_down:
                facade.logger.debug(
                    "Shutdown in progress. Aborting connection attempts."
                )
                break
            if (
                connection_type == CONNECTION_TYPE_BLE
                and ble_address
                and facade._is_ble_duplicate_connect_suppressed_error(e)
            ):
                facade.logger.warning(
                    "Detected duplicate BLE connect suppression for %s",
                    ble_address,
                )
                if not facade._reset_ble_connection_gate_state(
                    ble_address,
                    reason="duplicate connect suppression",
                ):
                    facade.logger.debug(
                        "BLE gate reset hook unavailable for %s; retrying without local reset",
                        ble_address,
                    )
            attempts += 1
            if retry_limit == 0 or attempts <= retry_limit:
                wait_time = facade._get_connection_retry_wait_time(attempts)
                facade.logger.warning(
                    "An unexpected error occurred on attempt %s: %s. Retrying in %s seconds...",
                    attempts,
                    e,
                    wait_time,
                )
                facade.time.sleep(wait_time)
            else:
                facade.logger.exception("Connection failed after %s attempts", attempts)
                return None

    return facade.meshtastic_client
