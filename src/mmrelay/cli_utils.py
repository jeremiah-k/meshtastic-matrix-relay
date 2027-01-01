"""
CLI utilities and command registry.

This module provides a centralized registry of all CLI commands to ensure
consistency across error messages, help text, and documentation. It's separate
from cli.py to avoid circular dependencies when other modules need to reference
CLI commands.

It also contains CLI-specific functions that need to interact with users
via print statements (as opposed to library functions that should only log).

Usage:
    from mmrelay.cli_utils import get_command, suggest_command, logout_matrix_bot

    # Get a command string
    cmd = get_command('generate_config')  # Returns "mmrelay config generate"

    # Generate suggestion messages
    msg = suggest_command('generate_config', 'to create a sample configuration')

    # CLI functions (can use print statements)
    result = await logout_matrix_bot(password="user_password")
"""

from __future__ import annotations

import asyncio
import logging
import os
import ssl
from types import ModuleType
from typing import TYPE_CHECKING, Any, cast

# ruff: noqa: E402


if TYPE_CHECKING:
    from mmrelay.matrix.oauth_store import OAuthStore

try:
    import certifi
except ImportError:
    certifi: ModuleType | None = None  # type: ignore[no-redef]


# Import Matrix-related modules for logout functionality
class _FallbackLoginError(Exception):
    pass


class _FallbackLogoutError(Exception):
    pass


class _FallbackLogoutResponse:
    """Stand-in for ``nio.responses.LogoutResponse`` when matrix-nio is absent."""

    pass


class _FallbackLocalTransportError(Exception):
    pass


class _FallbackRemoteTransportError(Exception):
    pass


class _FallbackLocalProtocolError(Exception):
    pass


class _FallbackRemoteProtocolError(Exception):
    pass


AsyncClient: Any = None
LoginError: type[Any] = _FallbackLoginError
LogoutError: type[Any] = _FallbackLogoutError
LogoutResponse: type[Any] = _FallbackLogoutResponse
LocalTransportError: type[Any] = _FallbackLocalTransportError
RemoteTransportError: type[Any] = _FallbackRemoteTransportError
LocalProtocolError: type[Any] = _FallbackLocalProtocolError
RemoteProtocolError: type[Any] = _FallbackRemoteProtocolError
NioLoginError = LoginError
NioLogoutError = LogoutError
NioLocalTransportError = LocalTransportError
NioRemoteTransportError = RemoteTransportError
NioLocalProtocolError = LocalProtocolError
NioRemoteProtocolError = RemoteProtocolError

try:
    from nio import AsyncClient as _AsyncClient
    from nio.exceptions import LocalProtocolError as _LocalProtocolError
    from nio.exceptions import LocalTransportError as _LocalTransportError
    from nio.exceptions import RemoteProtocolError as _RemoteProtocolError
    from nio.exceptions import RemoteTransportError as _RemoteTransportError
    from nio.responses import LoginError as _LoginError
    from nio.responses import LogoutError as _LogoutError
    from nio.responses import LogoutResponse as _LogoutResponse
except ImportError:
    pass
else:
    AsyncClient = _AsyncClient
    LoginError = _LoginError
    LogoutError = _LogoutError
    LogoutResponse = _LogoutResponse
    LocalTransportError = _LocalTransportError
    RemoteTransportError = _RemoteTransportError
    LocalProtocolError = _LocalProtocolError
    RemoteProtocolError = _RemoteProtocolError
    NioLoginError = LoginError
    NioLogoutError = LogoutError
    NioLocalTransportError = LocalTransportError
    NioRemoteTransportError = RemoteTransportError
    NioLocalProtocolError = LocalProtocolError
    NioRemoteProtocolError = RemoteProtocolError

# Import mmrelay modules - avoid circular imports by importing inside functions

from mmrelay.constants.auth import (
    MATRIX_ERRCODE_FORBIDDEN,
    TEMP_DEVICE_NAME_LOGOUT,
)
from mmrelay.constants.cli import (
    CLI_COMMANDS,
    DEPRECATED_COMMANDS,
)
from mmrelay.constants.config import (
    CONFIG_KEY_ACCESS_TOKEN,
    CONFIG_KEY_DEVICE_ID,
    CONFIG_KEY_HOMESERVER,
    CONFIG_KEY_USER_ID,
    DEFAULT_CONFIG_FILENAME,
)
from mmrelay.constants.network import (
    HTTP_SERVER_ERROR_CODES,
    HTTP_STATUS_FORBIDDEN,
    HTTP_STATUS_UNAUTHORIZED,
)
from mmrelay.log_utils import get_logger
from mmrelay.matrix.client_lifecycle import close_matrix_client
from mmrelay.matrix.response import http_status, http_status_conflict, matrix_errcode

logger: logging.Logger | None = None


def _get_logger() -> logging.Logger:
    """
    Lazily initializes and returns the module-level logger for this module.

    Returns:
        logging.Logger: The module-scoped logger instance.

    Raises:
        RuntimeError: If the logger cannot be initialized.
    """
    global logger
    if logger is None:
        logger = get_logger(__name__)
    if logger is None:
        raise RuntimeError("Logger must be initialized")
    return logger


def get_command(command_key: str) -> str:
    """
    Lookup the current CLI syntax for the given command key.

    Parameters:
        command_key (str): Registered command key (for example, "generate_config").

    Returns:
        str: The full CLI command syntax (for example, "mmrelay config generate").

    Raises:
        KeyError: If `command_key` is not present in the command registry.
    """
    if command_key not in CLI_COMMANDS:
        raise KeyError(f"Unknown CLI command key: {command_key}")
    return CLI_COMMANDS[command_key]


def get_deprecation_warning(old_flag: str) -> str:
    """
    Produce a deprecation warning message for a deprecated CLI flag.

    If a replacement command is known, the message suggests the full new command; otherwise it directs the user to `mmrelay --help`.

    Parameters:
        old_flag (str): Deprecated flag (for example, '--generate-config').

    Returns:
        str: Formatted deprecation warning message.
    """
    new_command_key = DEPRECATED_COMMANDS.get(old_flag)
    if new_command_key:
        new_command = get_command(new_command_key)
        return f"Warning: {old_flag} is deprecated. Use '{new_command}' instead."
    return f"Warning: {old_flag} is deprecated. Run 'mmrelay --help' to see the current commands."


def suggest_command(command_key: str, purpose: str) -> str:
    """
    Suggests the full CLI command to run for a given purpose.

    Parameters:
        command_key (str): Key used to look up the full CLI command in the registry.
        purpose (str): Short phrase describing why to run the command (e.g. "to validate your configuration").

    Returns:
        str: A string formatted as "Run '<full command>' {purpose}."
    """
    command = get_command(command_key)
    return f"Run '{command}' {purpose}."


def require_command(command_key: str, purpose: str) -> str:
    """
    Compose a user-facing instruction to run a registered CLI command.

    Parameters:
        command_key (str): Key used to look up the command in the CLI registry.
        purpose (str): Short purpose phrase (typically begins with "to"), e.g. "to generate a sample configuration file".

    Returns:
        str: Instruction string like "Please run '<full command>' {purpose}."

    Raises:
        KeyError: If `command_key` is not found in the command registry.
    """
    command = get_command(command_key)
    return f"Please run '{command}' {purpose}."


def retry_command(command_key: str, context: str = "") -> str:
    """
    Produce a retry instruction telling the user to run a given CLI command again.

    Parameters:
        command_key (str): Key from CLI_COMMANDS identifying the command to show.
        context (str): Optional trailing context to append to the message (e.g., "after fixing X").

    Returns:
        str: A formatted message like "Try running '<full command>' again." or "Try running '<full command>' again {context}."
    """
    command = get_command(command_key)
    if context:
        return f"Try running '{command}' again {context}."
    else:
        return f"Try running '{command}' again."


def validate_command(command_key: str, purpose: str) -> str:
    """
    Produce a user-facing instruction that recommends running a registered CLI command for a given purpose.

    Parameters:
        command_key (str): Key from the module's command registry identifying which CLI command to reference (e.g., "check_config").
        purpose (str): Short phrase describing the validation action to append (e.g., "to validate your configuration").

    Returns:
        str: Instruction string formatted as "Use '<full-command>' {purpose}."
    """
    command = get_command(command_key)
    return f"Use '{command}' {purpose}."


# Common message templates for frequently used commands
def msg_suggest_generate_config() -> str:
    """
    Suggest running the configured generate_config CLI command to create a sample configuration file.

    Returns:
        str: Instruction string, e.g. "Run 'mmrelay config generate' to generate a sample configuration file."
    """
    return suggest_command("generate_config", "to generate a sample configuration file")


def msg_suggest_check_config() -> str:
    """
    Suggest the CLI command the user should run to validate their configuration.

    Returns:
        str: A sentence suggesting running the configured config validation command (e.g. "Run 'mmrelay config check' to validate your configuration.").
    """
    return validate_command("check_config", "to validate your configuration")


def msg_require_auth_login() -> str:
    """
    Return an instruction telling the user to run the configured authentication command.

    Returns:
        Instruction string directing the user to run the `auth_login` command to set up `credentials.json` or add a Matrix section to `config.yaml`.
    """
    return require_command(
        "auth_login",
        f"to set up credentials.json, or add matrix section to {DEFAULT_CONFIG_FILENAME}",
    )


def msg_retry_auth_login() -> str:
    """
    Suggest retrying the authentication login command.

    Returns:
        str: Suggestion message instructing the user to try running the auth_login command again.
    """
    return retry_command("auth_login")


def msg_run_auth_login() -> str:
    """
    Instruct the user to run the authentication/login command to regenerate credentials.

    Returns:
        str: Instruction string telling the user to run the auth login command to regenerate credentials (including a device_id).
    """
    return msg_regenerate_credentials()


def msg_for_e2ee_support() -> str:
    """
    Instructs the user to run the configured authentication command for end-to-end encryption (E2EE) support.

    Returns:
        str: Instructional message telling the user to run the configured `auth_login` CLI command for E2EE support.
    """
    return f"For E2EE support: run '{get_command('auth_login')}'"


def msg_setup_auth() -> str:
    """
    Provide a setup instruction that references the current `auth_login` CLI command.

    Returns:
        setup_instruction (str): The string "Setup: <full command>" where `<full command>` is the resolved `auth_login` command from the CLI registry.
    """
    return f"Setup: {get_command('auth_login')}"


def msg_or_run_auth_login() -> str:
    """
    Suggest running the configured `auth_login` command to set up credentials.json.

    Returns:
        A message in the form "or run '<full command>' to set up credentials.json".
    """
    return f"or run '{get_command('auth_login')}' to set up credentials.json"


def msg_setup_authentication() -> str:
    """
    Prompt the user to run the authentication setup command.

    Returns:
        Instruction text in the form "Setup authentication: <full command>".
    """
    return f"Setup authentication: {get_command('auth_login')}"


def msg_regenerate_credentials() -> str:
    """
    Prompt the user to rerun the authentication command to regenerate credentials that include a device_id.

    Returns:
        str: Instruction message telling the user to run the `auth_login` command to produce new credentials containing a `device_id`.
    """
    return f"Please run '{get_command('auth_login')}' again to generate new credentials that include a device_id."


# Helper functions moved from matrix_utils to break circular dependency


def _create_ssl_context() -> ssl.SSLContext | None:
    """
    Create a Matrix TLS context honoring explicit OpenSSL trust settings.

    Returns:
        An `ssl.SSLContext` that uses certifi's CA bundle when available or the system default; `None` if context creation fails.
    """
    # OAuth's HTTP transport follows OpenSSL's explicit trust settings. The SDK
    # must use the same authority: certifi must not override an operator's CA.
    # Keep this outside fallback handling so invalid explicit trust fails closed.
    ca_file = os.environ.get("SSL_CERT_FILE") or None
    ca_directory = os.environ.get("SSL_CERT_DIR") or None
    if ca_file or ca_directory:
        return ssl.create_default_context(cafile=ca_file, capath=ca_directory)
    try:
        if certifi:
            return ssl.create_default_context(cafile=certifi.where())
        else:
            return ssl.create_default_context()
    except (ssl.SSLError, OSError, ValueError):
        _get_logger().warning(
            "Failed to create certifi-backed SSL context, falling back to system default",
            exc_info=True,
        )
        try:
            return ssl.create_default_context()
        except (ssl.SSLError, OSError, ValueError):
            _get_logger().error(
                "Failed to create system default SSL context", exc_info=True
            )
            return None


def _cleanup_local_session_data() -> bool:
    """Remove local credentials while retaining encryption and signing keys."""
    from mmrelay.paths import resolve_all_paths

    try:
        credentials_path = resolve_all_paths().get("credentials_path", "")
    except (OSError, RuntimeError) as exc:
        _get_logger().debug(
            "Could not resolve paths for logout cleanup: %s", type(exc).__name__
        )
        return False
    if not credentials_path:
        _get_logger().error("Could not resolve credentials path for logout cleanup.")
        return False
    try:
        os.remove(credentials_path)
    except FileNotFoundError:
        _get_logger().info("No credentials file found to remove")
    except OSError:
        _get_logger().error("Failed to remove credentials file.")
        return False
    else:
        _get_logger().info("Removed credentials file: %s", credentials_path)
    _get_logger().info("Encryption and cross-signing keys retained.")
    return True


# CLI-specific functions (can use print statements for user interaction)


def _handle_matrix_error(
    error: Any,
    context: str,
    log_level: str = "error",
) -> bool:
    """
    Classify a Matrix-related error, log and print an appropriate user-facing message, and mark it handled.

    Parameters:
        error (Exception | LoginError | LogoutError): The Matrix error or response object to classify and report.
        context (str): Short description of the operation (e.g., "Password verification"); used to tailor message phrasing and detect verification flows.
        log_level (str): Logging level to use; either "error" or "warning".

    Returns:
        bool: `True` indicating the error was handled and reported.
    """
    logger = _get_logger()
    log_func = logger.error if log_level == "error" else logger.warning
    emoji = "❌" if log_level == "error" else "⚠️ "
    is_verification = "verification" in context.lower()

    # Determine error category and details
    error_category = None
    error_detail = None

    # Handle specific Matrix-nio exceptions
    if isinstance(error, (LoginError, LogoutError)):
        status_code = getattr(error, "status_code", None)
        raw_message_obj = getattr(error, "message", None)
        raw_message = (
            str(raw_message_obj).strip() if raw_message_obj is not None else ""
        )
        legacy_status: int | None = None
        if status_code is not None:
            try:
                legacy_status = int(status_code)
            except (TypeError, ValueError):
                legacy_status = None
        status_conflict = http_status_conflict(error)
        hard_status = http_status(error)
        effective_status = (
            None
            if status_conflict
            else (hard_status if hard_status is not None else legacy_status)
        )
        errcode = None if status_conflict else matrix_errcode(error)

        # The hard HTTP status class wins: a 5xx is a server error even when
        # the errcode or message text says forbidden.
        if effective_status is not None and effective_status in HTTP_SERVER_ERROR_CODES:
            error_category = "server"
        elif errcode == MATRIX_ERRCODE_FORBIDDEN or effective_status in (
            HTTP_STATUS_UNAUTHORIZED,
            HTTP_STATUS_FORBIDDEN,
        ):
            error_category = "credentials"
        else:
            error_category = "other"
            error_detail = raw_message or str(
                status_code if status_code is not None else type(error).__name__
            )
    # Handle network/transport exceptions
    elif isinstance(
        error,
        (
            NioLocalTransportError,
            NioRemoteTransportError,
            NioLocalProtocolError,
            NioRemoteProtocolError,
        ),
    ):
        error_category = "network"
    else:
        # Fallback to string matching for unknown exceptions
        error_msg = str(error).lower()
        if "forbidden" in error_msg or "401" in error_msg or "403" in error_msg:
            error_category = "credentials"
        elif (
            "network" in error_msg
            or "connection" in error_msg
            or "timeout" in error_msg
        ):
            error_category = "network"
        elif "server" in error_msg or any(
            str(code) in error_msg for code in HTTP_SERVER_ERROR_CODES
        ):
            error_category = "server"
        else:
            error_category = "other"
            error_detail = type(error).__name__

    # Generate appropriate messages based on category and context
    if error_category == "credentials":
        if is_verification:
            log_func(f"{context} failed: Invalid credentials.")
            log_func("Please check your username and password.")
            print(f"{emoji} {context} failed: Invalid credentials.")
            print("Please check your username and password.")
        else:
            log_func(
                f"{context} failed due to invalid token (already logged out?), proceeding with local cleanup."
            )
            print(
                f"{emoji} {context} failed due to invalid token (already logged out?), proceeding with local cleanup."
            )
    elif error_category == "network":
        if is_verification:
            log_func(f"{context} failed: Network connection error.")
            log_func(
                "Please check your internet connection and Matrix server availability."
            )
            print(f"{emoji} {context} failed: Network connection error.")
            print(
                "Please check your internet connection and Matrix server availability."
            )
        else:
            log_func(
                f"{context} failed due to network issues, proceeding with local cleanup."
            )
            print(
                f"{emoji} {context} failed due to network issues, proceeding with local cleanup."
            )
    elif error_category == "server":
        if is_verification:
            log_func(f"{context} failed: Matrix server error.")
            log_func(
                "Please try again later or contact your Matrix server administrator."
            )
            print(f"{emoji} {context} failed: Matrix server error.")
            print("Please try again later or contact your Matrix server administrator.")
        else:
            log_func(
                f"{context} failed due to server error, proceeding with local cleanup."
            )
            print(
                f"{emoji} {context} failed due to server error, proceeding with local cleanup."
            )
    else:  # error_category == "other"
        if is_verification:
            log_func(f"{context} failed: {error_detail or 'Unknown error'}")
            logger.debug(f"Full error details: {error}")
            print(f"{emoji} {context} failed: {error_detail or 'Unknown error'}")
        else:
            log_func(
                f"{context} failed ({error_detail or 'Unknown error'}), proceeding with local cleanup."
            )
            print(
                f"{emoji} {context} failed ({error_detail or 'Unknown error'}), proceeding with local cleanup."
            )

    return True


def _is_confirmed_server_logout(response: object) -> bool:
    """
    Decide whether a server logout response proves the session ended.

    Confirmation requires typed evidence without conflicting statuses: a
    ``LogoutResponse`` whose HTTP status is an integer 2xx, or a
    ``LogoutError`` reporting HTTP 401 with ``M_UNKNOWN_TOKEN``, no
    ``soft_logout`` recovery flag, and agreeing explicit and transport
    statuses. Missing, non-integer, or conflicting status evidence never
    confirms, and untyped objects never confirm regardless of their
    attributes.
    """
    if http_status_conflict(response):
        return False
    status = http_status(response)
    if isinstance(response, LogoutResponse):
        return status is not None and 200 <= status < 300
    if isinstance(response, LogoutError):
        return (
            status == HTTP_STATUS_UNAUTHORIZED
            and matrix_errcode(response) == "M_UNKNOWN_TOKEN"
            and not getattr(response, "soft_logout", False)
        )
    return False


async def logout_matrix_bot(
    password: str | None = None, *, credentials_path: str | None = None
) -> bool:
    """Revoke the saved session, optionally verify a password, and retain keys."""
    if credentials_path is not None:
        from mmrelay.matrix.oauth_store import OAuthStore

        store = OAuthStore(credentials_path)
        async with store.locked():
            return await _logout_matrix_bot(password, store=store)
    return await _logout_matrix_bot(password)


async def _logout_matrix_bot(
    password: str | None, *, store: OAuthStore | None = None
) -> bool:
    # Import inside function to avoid circular imports
    from mmrelay.config import async_load_credentials
    from mmrelay.constants.network import MATRIX_LOGIN_TIMEOUT

    # Check if matrix-nio is available
    if AsyncClient is None:
        _get_logger().error("Matrix-nio library not available. Cannot perform logout.")
        print("❌ Matrix-nio library not available. Cannot perform logout.")
        return False

    # Load current credentials
    credentials = (
        await store.load() if store is not None else await async_load_credentials()
    )
    if not credentials:
        _get_logger().info("No active session found. Already logged out.")
        print("ℹ️  No active session found. Already logged out.")
        return True

    if credentials.get("auth_type") == "oauth":
        print(
            "OAuth credentials require native session revocation; logout was not attempted."
        )
        return False

    async def remove_credentials() -> bool:
        if store is not None:
            await store.remove()
            return True
        return await asyncio.to_thread(_cleanup_local_session_data)

    homeserver = credentials.get(CONFIG_KEY_HOMESERVER)
    user_id = credentials.get(CONFIG_KEY_USER_ID)
    access_token = credentials.get(CONFIG_KEY_ACCESS_TOKEN)
    device_id = credentials.get(CONFIG_KEY_DEVICE_ID)

    # If user_id is missing, try to fetch it using the access token
    if not user_id and access_token and homeserver:
        _get_logger().info(
            "user_id missing from credentials, attempting to fetch it..."
        )
        print("🔍 user_id missing from credentials, attempting to fetch it...")

        temp_client = None
        try:
            # Create SSL context for the temporary client
            ssl_context = _create_ssl_context()

            # Create a temporary client to fetch user_id
            ssl_param = cast(Any, ssl_context)
            temp_client = AsyncClient(homeserver, ssl=ssl_param)
            temp_client.access_token = access_token

            # Fetch user_id using whoami
            whoami_response = await asyncio.wait_for(
                temp_client.whoami(),
                timeout=MATRIX_LOGIN_TIMEOUT,
            )

            user_id = getattr(whoami_response, "user_id", None)
            if user_id:
                _get_logger().info(f"Successfully fetched user_id: {user_id}")
                print(f"✅ Successfully fetched user_id: {user_id}")

                # Update credentials with the fetched user_id
                credentials[CONFIG_KEY_USER_ID] = user_id
                from mmrelay.config import save_credentials

                if store is None:
                    await asyncio.to_thread(save_credentials, credentials)
                    _get_logger().info("Updated credentials.json with fetched user_id")
                    print("✅ Updated credentials.json with fetched user_id")
            else:
                _get_logger().error("Failed to fetch user_id from whoami response")
                print("❌ Failed to fetch user_id from whoami response")

        except asyncio.TimeoutError:
            _get_logger().error("Timeout while fetching user_id")
            print("❌ Timeout while fetching user_id")
        except Exception as e:
            _get_logger().exception("Error fetching user_id")
            # Handle both network exceptions (when matrix-nio is installed) and
            # unexpected errors. When matrix-nio is not installed, the Nio types
            # are aliased to Exception, so guard with AsyncClient presence.
            if AsyncClient is not None and isinstance(
                e,
                (
                    NioLocalTransportError,
                    NioRemoteTransportError,
                    NioLocalProtocolError,
                    NioRemoteProtocolError,
                ),
            ):
                _get_logger().warning(f"Network error fetching user_id: {e}")
                print(f"❌ Network error fetching user_id: {e}")
            else:
                _get_logger().error("Unexpected error fetching user_id")
                print(f"❌ Unexpected error fetching user_id: {e}")
        finally:
            if temp_client is not None:
                try:
                    await close_matrix_client(temp_client, _get_logger())
                except Exception:
                    # Ignore close failures but keep a trace for diagnostics.
                    _get_logger().debug(
                        "Ignoring error while closing temporary Matrix client during logout",
                        exc_info=True,
                    )

    if not all([homeserver, user_id, access_token, device_id]):
        _get_logger().error("Invalid credentials found. Cannot verify logout.")
        _get_logger().info("Proceeding with local cleanup only...")
        print("⚠️  Invalid credentials found. Cannot verify logout.")
        print("Proceeding with local cleanup only...")

        # Still try to clean up local files
        success = await remove_credentials()
        if success:
            print("✅ Local cleanup completed successfully!")
        else:
            print("❌ Local cleanup completed with some errors.")
        return success
    homeserver_str = cast(str, homeserver)
    user_id_str = cast(str, user_id)
    access_token_str = cast(str, access_token)
    device_id_str = cast(str, device_id)

    temp_client = None
    try:
        ssl_context = _create_ssl_context()
        if ssl_context is None:
            _get_logger().warning(
                "Failed to create SSL context for logout; falling back to default system SSL"
            )
        ssl_param = cast(Any, ssl_context)
        if password is not None:
            _get_logger().info("Verifying password for %s...", user_id)
            print(f"🔐 Verifying password for {user_id}...")
            # Create a temporary client to verify the password
            # We'll try to login with the password to verify it's correct
            if AsyncClient is None:
                _get_logger().error("Matrix AsyncClient not available")
                return False
            temp_client = AsyncClient(homeserver_str, user_id_str, ssl=ssl_param)

            try:
                # Attempt login with the provided password
                response = await asyncio.wait_for(
                    temp_client.login(password, device_name=TEMP_DEVICE_NAME_LOGOUT),
                    timeout=MATRIX_LOGIN_TIMEOUT,
                )

                if isinstance(response, (LoginError, NioLoginError)):
                    _handle_matrix_error(response, "Password verification", "error")
                    return False
                if hasattr(response, "access_token"):
                    _get_logger().info("Password verified successfully.")
                    print("✅ Password verified successfully.")

                    # Immediately logout the temporary session
                    try:
                        await asyncio.wait_for(
                            temp_client.logout(),
                            timeout=MATRIX_LOGIN_TIMEOUT,
                        )
                    except asyncio.TimeoutError:
                        _get_logger().warning(
                            "Timeout during temporary session logout, continuing..."
                        )
                else:
                    _get_logger().error("Password verification failed.")
                    print("❌ Password verification failed.")
                    return False

            except asyncio.TimeoutError:
                _get_logger().error(
                    "Password verification timed out. Please check your network connection."
                )
                print(
                    "❌ Password verification timed out. Please check your network connection."
                )
                return False
            except Exception as e:
                _handle_matrix_error(e, "Password verification", "error")
                return False
            finally:
                if temp_client is not None:
                    try:
                        await close_matrix_client(temp_client, _get_logger())
                    except (OSError, asyncio.TimeoutError):
                        # Avoid masking the original error; log for diagnostics only.
                        _get_logger().debug(
                            "Ignoring error while closing temporary Matrix client after password verification",
                            exc_info=True,
                        )

        # Now logout the main session
        _get_logger().info("Logging out from Matrix server...")
        print("🚪 Logging out from Matrix server...")
        main_client = None
        try:
            if AsyncClient is None:
                _get_logger().error("Matrix AsyncClient not available")
                return False
            main_client = AsyncClient(homeserver_str, user_id_str, ssl=ssl_param)
            main_client.restore_login(
                user_id=user_id_str,
                device_id=device_id_str,
                access_token=access_token_str,
            )

            # Logout from the server (invalidates the access token)
            try:
                logout_response = await asyncio.wait_for(
                    main_client.logout(),
                    timeout=MATRIX_LOGIN_TIMEOUT,
                )
            except asyncio.TimeoutError:
                _get_logger().warning(
                    "Timeout during Matrix server logout; credentials and encryption keys retained."
                )
                print(
                    "⚠️  Server logout timed out; credentials and encryption keys retained."
                )
                return False
            else:
                if _is_confirmed_server_logout(logout_response):
                    if isinstance(logout_response, (LogoutError, NioLogoutError)):
                        # A corroborated 401 M_UNKNOWN_TOKEN without the
                        # soft-logout recovery flag means the session is
                        # already invalid on the server.
                        print(
                            "The saved Matrix session is invalid; removing local credentials."
                        )
                    else:
                        _get_logger().info(
                            "Successfully logged out from Matrix server."
                        )
                        print("✅ Successfully logged out from Matrix server.")
                elif isinstance(logout_response, (LogoutError, NioLogoutError)):
                    print(
                        "Server logout failed; credentials and encryption keys retained."
                    )
                    return False
                else:
                    _get_logger().warning(
                        "Logout response unclear; credentials retained."
                    )
                    print(
                        "⚠️  Logout response unclear; credentials and encryption keys retained."
                    )
                    return False
        except Exception as e:
            _get_logger().warning("Server logout failed: %s", type(e).__name__)
            print("Server logout failed; credentials and encryption keys retained.")
            return False
        finally:
            if main_client is not None:
                try:
                    await close_matrix_client(main_client, _get_logger())
                except (OSError, asyncio.TimeoutError):
                    _get_logger().debug(
                        "Ignoring error while closing main Matrix client",
                        exc_info=True,
                    )

        # Remove credentials without resetting the encryption identity.
        success = await remove_credentials()
        if success:
            print()
            print("✅ Logout completed successfully!")
            print("Credentials removed. Encryption and cross-signing keys retained.")
            print("Run 'mmrelay auth login' to authenticate again.")
        else:
            print()
            print("⚠️  Logout completed with some errors.")
            print("Some files may not have been removed due to permission issues.")
        return success

    except Exception:
        _get_logger().exception("Error during logout process")
        print("❌ Logout failed; check connectivity and credentials-file ownership.")
        return False
