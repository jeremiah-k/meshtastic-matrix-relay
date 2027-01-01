"""
Test cases for enhanced Matrix utilities error handling.

This module tests the improved error handling and troubleshooting guidance
added to matrix_utils.py for better user experience.
"""

import os
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# Add src to path for imports
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from mmrelay.matrix_utils import _get_detailed_matrix_error_message


def _make_sdk_login_error(**overrides):
    """Build a response shaped like the SDK's LoginError with typed evidence.

    Mirrors the real ``ErrorResponse`` field layout (``message``, ``status_code``
    errcode string, ``retry_after_ms``, ``soft_logout``, ``http_status``,
    ``transport_response``) as verified in the installed mindroom-nio package;
    real parsed shapes are proven in ``tests/test_mindroom_nio_runtime_contract.py``
    because this suite replaces ``sys.modules["nio"]`` with a mock in-process.
    """
    fields = {
        "message": "Invalid password",
        "status_code": "M_FORBIDDEN",
        "retry_after_ms": None,
        "soft_logout": False,
        "http_status": 503,
        "transport_response": None,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def test_http_status_separates_errcode_and_rejects_conflicts():
    """Integer HTTP status and Matrix errcode stay separate; conflicts yield None."""
    from mmrelay.matrix.response import http_status, matrix_errcode

    login_error = _make_sdk_login_error()
    assert http_status(login_error) == 503
    assert matrix_errcode(login_error) == "M_FORBIDDEN"

    conflicting = _make_sdk_login_error()
    conflicting.transport_response = SimpleNamespace(status=403)
    assert http_status(conflicting) is None


def test_http_status_reads_transport_status_when_explicit_absent():
    """The transport status is hard evidence when http_status is absent."""
    from mmrelay.matrix.response import http_status

    response = SimpleNamespace(
        status_code="M_LIMIT_EXCEEDED",
        transport_response=SimpleNamespace(status=429),
    )

    assert http_status(response) == 429


def test_http_status_rejects_bool_and_malformed_evidence():
    """Booleans and malformed values are never accepted as a status."""
    from mmrelay.matrix.response import http_status

    assert http_status(SimpleNamespace(http_status=True)) is None
    assert http_status(SimpleNamespace(http_status="503")) is None
    assert (
        http_status(SimpleNamespace(transport_response=SimpleNamespace(status="403")))
        is None
    )
    assert http_status(SimpleNamespace()) is None


def test_http_status_conflict_reports_differing_hard_statuses():
    """Explicit and transport statuses that differ are reported as conflicting."""
    from mmrelay.matrix.response import http_status_conflict

    conflicting = SimpleNamespace(
        http_status=503,
        transport_response=SimpleNamespace(status=403),
    )
    assert http_status_conflict(conflicting) is True
    assert http_status_conflict(SimpleNamespace(http_status=503)) is False
    assert http_status_conflict(SimpleNamespace()) is False


def test_matrix_errcode_reads_errcode_attribute_and_ignores_numeric():
    """M_* errcodes are read from either attribute; numeric values are not errcodes."""
    from mmrelay.matrix.response import matrix_errcode

    assert matrix_errcode(SimpleNamespace(errcode="M_UNKNOWN", status_code=429)) == (
        "M_UNKNOWN"
    )
    assert matrix_errcode(SimpleNamespace(status_code=429)) is None
    assert matrix_errcode(SimpleNamespace(status_code="not_an_errcode")) is None


def test_matrix_errcode_rejects_malformed_values():
    """A hostile or malformed errcode value is evidence-free, like an absent one.

    The homeserver controls the errcode field; only a value that
    full-matches ``M_`` plus uppercase letters, digits, and underscores
    is returned, so diagnostics can never log a forged multi-line label.
    """
    from mmrelay.matrix.response import matrix_errcode

    assert (
        matrix_errcode(SimpleNamespace(status_code="M_FORBIDDEN\nforged line")) is None
    )
    assert matrix_errcode(SimpleNamespace(status_code="M_X Y")) is None
    assert matrix_errcode(SimpleNamespace(status_code="m_forbidden")) is None


def test_forged_errcode_never_reaches_sync_poll_failed_output():
    """A multi-line forged errcode is dropped from SyncPollFailed evidence."""
    import asyncio

    from mmrelay.matrix.sync_failure import SyncPollFailed, on_sync_error

    response = SimpleNamespace(
        message="hostile body",
        status_code="M_FORBIDDEN\nforged line",
        retry_after_ms=45000,
    )

    with pytest.raises(SyncPollFailed) as excinfo:
        asyncio.run(on_sync_error(response))

    assert excinfo.value.errcode is None
    assert excinfo.value.retry_after == 45.0
    assert "forged" not in str(excinfo.value)
    assert "\n" not in str(excinfo.value)


class FakeNioErrorResponse:
    """Fake nio.ErrorResponse for testing."""

    def __init__(self, message=None, status_code=None):
        """
        Initialize the error-like object.

        Parameters:
            message (str|None): Human-readable error message, if available.
            status_code (int|None): HTTP status code associated with the error, if known.
        """
        self.message = message
        self.status_code = status_code


class FakeNioErrorResponseWithException:
    """Fake nio.ErrorResponse that raises exception when accessing message."""

    def __init__(self, status_code=None):
        """
        Initialize the fake nio.ErrorResponse used in tests.

        Parameters:
            status_code (int | None): Optional HTTP status code to simulate (for example, 401, 404). Stored as the instance's `status_code` attribute.
        """
        self.status_code = status_code

    @property
    def message(self):
        """
        Simulate a failing `.message` attribute by raising AttributeError when accessed.

        Used in tests as a test double that mimics an object whose `message` attribute access raises
        AttributeError("Test exception"), allowing verification of error-handling paths that must
        gracefully handle attribute access errors.
        """
        raise AttributeError("Test exception")


class TestDetailedSyncErrorMessage(unittest.TestCase):
    """Test cases for _get_detailed_matrix_error_message function."""

    def setUp(self):
        """
        Set up a fake `nio` module in sys.modules for tests that rely on isinstance checks.

        Creates a temporary module named "nio" with an `ErrorResponse` dummy class, saves any existing
        `sys.modules["nio"]` value to `self.original_nio` for restoration, and installs the fake module
        at `sys.modules["nio"]`. This allows tests to run without the real `nio` package while enabling
        `isinstance(..., nio.ErrorResponse)` checks.
        """
        # Create fake nio module to avoid isinstance patching
        self.fake_nio = types.ModuleType("nio")

        class FakeErrorResponse:
            """Fake nio.ErrorResponse for isinstance checks."""

            pass

        self.fake_nio.ErrorResponse = FakeErrorResponse

        # Store original module if it exists
        self.original_nio = sys.modules.get("nio")

        # Install fake module
        sys.modules["nio"] = self.fake_nio

    def tearDown(self):
        """Restore original nio module."""
        if self.original_nio is not None:
            sys.modules["nio"] = self.original_nio
        else:
            sys.modules.pop("nio", None)

    def test_nio_error_response_with_message(self):
        """Test handling of nio ErrorResponse with message."""
        # Create a fake nio ErrorResponse
        mock_response = FakeNioErrorResponse(
            message="Authentication failed", status_code=401
        )

        result = _get_detailed_matrix_error_message(mock_response)
        self.assertEqual(result, "Authentication failed")

    def test_nio_error_response_with_status_code_only(self):
        """Test handling of nio ErrorResponse with status code but no message."""
        # Create a fake nio ErrorResponse with no message
        mock_response = FakeNioErrorResponse(message=None, status_code=404)

        result = _get_detailed_matrix_error_message(mock_response)
        # Since our fake class doesn't pass isinstance check, it falls through to generic handling
        # which provides more specific error messages for known status codes
        self.assertEqual(result, "Server not found - check homeserver URL")

    def test_nio_import_error_fallback(self):
        """Test fallback when nio is not available."""
        mock_response = MagicMock()
        mock_response.message = "Server error"

        # Mock nio import to fail
        with patch(
            "builtins.__import__", side_effect=ImportError("No module named 'nio'")
        ):
            result = _get_detailed_matrix_error_message(mock_response)

        self.assertEqual(result, "Server error")

    def test_response_with_message_attribute(self):
        """Test handling of response with message attribute."""
        mock_response = MagicMock()
        mock_response.message = "Connection timeout"

        # Use fake nio module instead of patching isinstance
        result = _get_detailed_matrix_error_message(mock_response)

        self.assertEqual(result, "Connection timeout")

    def test_response_with_status_code_401(self):
        """Test handling of 401 status code."""
        mock_response = MagicMock()
        mock_response.message = None
        mock_response.status_code = 401

        # Use fake nio module instead of patching isinstance
        result = _get_detailed_matrix_error_message(mock_response)

        self.assertEqual(
            result, "Authentication failed - invalid or expired credentials"
        )

    def test_response_with_status_code_403(self):
        """Test handling of 403 status code."""
        mock_response = MagicMock()
        mock_response.message = None
        mock_response.status_code = 403

        # Use fake nio module instead of patching isinstance
        result = _get_detailed_matrix_error_message(mock_response)

        self.assertEqual(result, "Access forbidden - check user permissions")

    def test_response_with_status_code_404(self):
        """Test handling of 404 status code."""
        mock_response = MagicMock()
        mock_response.message = None
        mock_response.status_code = 404

        # Use fake nio module instead of patching isinstance
        result = _get_detailed_matrix_error_message(mock_response)

        self.assertEqual(result, "Server not found - check homeserver URL")

    def test_response_with_status_code_429(self):
        """Test handling of 429 status code."""
        mock_response = MagicMock()
        mock_response.message = None
        mock_response.status_code = 429

        # Use fake nio module instead of patching isinstance
        result = _get_detailed_matrix_error_message(mock_response)

        self.assertEqual(result, "Rate limited - too many requests")

    def test_response_with_server_error_status_code(self):
        """Test handling of server error status codes (5xx)."""
        mock_response = MagicMock()
        mock_response.message = None
        mock_response.status_code = 502

        # Use fake nio module instead of patching isinstance
        result = _get_detailed_matrix_error_message(mock_response)

        self.assertEqual(
            result, "Server error (HTTP 502) - the Matrix server is experiencing issues"
        )

    def test_response_with_other_status_code(self):
        """Test handling of other status codes."""
        mock_response = MagicMock()
        mock_response.message = None
        mock_response.status_code = 418

        # Use fake nio module instead of patching isinstance
        result = _get_detailed_matrix_error_message(mock_response)

        self.assertEqual(result, "HTTP error 418")

    def test_response_with_transport_error(self):
        """Test handling of transport errors."""
        mock_response = MagicMock()
        mock_response.message = None
        mock_response.status_code = None
        mock_response.transport_response = MagicMock()
        mock_response.transport_response.status_code = 0

        # Use fake nio module instead of patching isinstance
        result = _get_detailed_matrix_error_message(mock_response)

        self.assertEqual(result, "Transport error: HTTP 0")

    def test_response_with_no_attributes(self):
        """Test handling of response with no useful attributes."""
        mock_response = MagicMock()
        # Remove all attributes including transport_response
        del mock_response.message
        del mock_response.status_code
        del mock_response.transport_response
        # Make str() return None to trigger the fallback
        mock_response.__str__ = MagicMock(return_value="None")

        # Use fake nio module instead of patching isinstance
        result = _get_detailed_matrix_error_message(mock_response)

        self.assertEqual(
            result,
            "Network connectivity issue or server unreachable",
        )

    def test_str_fallback_unhelpful_string(self):
        """Objects whose __str__ returns HTML-like content should fall back to connectivity message."""

        class HtmlError:
            def __str__(self):
                """
                Provide an HTML-like error representation of the object.

                Returns:
                    str: A string containing an HTML-like error message (e.g., "<html>Error</html>").
                """
                return "<html>Error</html>"

        result = _get_detailed_matrix_error_message(HtmlError())

        self.assertEqual(
            result,
            "Network connectivity issue or server unreachable",
        )

    def test_str_fallback_useful_string(self):
        """Objects whose __str__ returns a plain string should preserve the message."""

        class UsefulError:
            def __str__(self):
                """
                Return a concise, human-readable representation of the object.

                Returns:
                    A short, user-facing string describing the object.
                """
                return "useful message"

        result = _get_detailed_matrix_error_message(UsefulError())

        self.assertEqual(result, "useful message")

    def test_exception_during_processing(self):
        """Test handling of exceptions during error message extraction."""
        # Use the fake class that raises an exception when accessing message
        mock_response = FakeNioErrorResponseWithException(status_code=None)

        with patch("mmrelay.matrix_utils.logger"):
            result = _get_detailed_matrix_error_message(mock_response)

        self.assertEqual(
            result,
            "Network connectivity issue or server unreachable",
        )

    def test_message_bytes_decode_error(self):
        """Test handling of message attribute that is bytes but fails UTF-8 decode (lines 431-432)."""
        # Create object with message that is bytes but not valid UTF-8
        mock_response = MagicMock()
        mock_response.message = b"\xff\xfe\xfd"  # Invalid UTF-8 bytes
        mock_response.status_code = None

        result = _get_detailed_matrix_error_message(mock_response)

        self.assertEqual(
            result,
            "Network connectivity issue or server unreachable",
        )

    def test_status_code_conversion_error(self):
        """Test handling of status_code that cannot be converted to int (lines 439-440)."""
        # Create object with status_code that raises exception when converted to int
        mock_response = MagicMock()
        mock_response.message = None
        mock_response.status_code = "not_a_number"

        result = _get_detailed_matrix_error_message(mock_response)

        self.assertEqual(
            result,
            "Network connectivity issue or server unreachable",
        )

    def test_bytes_input_direct_utf8(self):
        """Test _get_detailed_matrix_error_message with valid UTF-8 bytes input (lines 229-231)."""
        # Test with valid UTF-8 bytes passed directly to function
        result = _get_detailed_matrix_error_message(b"Error message")
        self.assertEqual(result, "Error message")

    def test_bytes_input_invalid_utf8(self):
        """Test _get_detailed_matrix_error_message with invalid UTF-8 bytes input (lines 232-233)."""
        # Test with invalid UTF-8 bytes passed directly to function
        result = _get_detailed_matrix_error_message(b"\xff\xfe\xfd")
        self.assertEqual(
            result, "Network connectivity issue or server unreachable (binary data)"
        )

    def test_transport_response_status_non_int(self):
        """Test transport_response with non-int status_code (lines 280-283)."""
        # Create mock with transport_response that has non-integer status_code
        mock_response = MagicMock()
        mock_response.message = None
        mock_response.status_code = None
        mock_response.transport_response = SimpleNamespace(status_code="bad")

        result = _get_detailed_matrix_error_message(mock_response)

        self.assertEqual(result, "Network connectivity issue or server unreachable")

    def test_generic_exception_during_processing(self):
        """Test fallback for unexpected exceptions like ValueError (lines 305-310)."""

        # Create class that raises ValueError on any attribute access
        class ExplodingResponse:
            def __getattr__(self, _name):
                raise ValueError("boom")

        result = _get_detailed_matrix_error_message(ExplodingResponse())
        self.assertEqual(
            result,
            "Unable to determine specific error - likely a network connectivity issue",
        )

    def test_typed_http_status_5xx_beats_forbidden_errcode(self):
        """A hostile 5xx carrying M_FORBIDDEN must be reported as a server error."""
        response = SimpleNamespace(
            message=None,
            status_code="M_FORBIDDEN",
            http_status=503,
            transport_response=SimpleNamespace(status=503),
        )

        result = _get_detailed_matrix_error_message(response)

        self.assertEqual(
            result,
            "Server error (HTTP 503) - the Matrix server is experiencing issues",
        )

    def test_typed_http_statuses_use_existing_wording(self):
        """Typed hard statuses keep the existing 401/403/404/429 wording."""
        cases = [
            (
                SimpleNamespace(
                    message=None, status_code="M_UNKNOWN_TOKEN", http_status=401
                ),
                "Authentication failed - invalid or expired credentials",
            ),
            (
                SimpleNamespace(
                    message=None, status_code="M_FORBIDDEN", http_status=403
                ),
                "Access forbidden - check user permissions",
            ),
            (
                SimpleNamespace(
                    message=None, status_code="M_NOT_FOUND", http_status=404
                ),
                "Server not found - check homeserver URL",
            ),
            (
                SimpleNamespace(
                    message=None, status_code="M_LIMIT_EXCEEDED", http_status=429
                ),
                "Rate limited - too many requests",
            ),
        ]
        for response, expected in cases:
            with self.subTest(http_status=response.http_status):
                result = _get_detailed_matrix_error_message(response)
                self.assertEqual(result, expected)

    def test_errcode_without_http_status_maps_without_http_label(self):
        """An errcode-only response maps to errcode wording, never an HTTP label."""
        response = SimpleNamespace(message=None, status_code="M_FORBIDDEN")

        result = _get_detailed_matrix_error_message(response)

        self.assertEqual(result, "Access forbidden - check user permissions")
        self.assertNotIn("HTTP", result)

    def test_errcode_only_diagnostics_map_without_http_label(self):
        """Errcode-only M_UNKNOWN_TOKEN and M_LIMIT_EXCEEDED keep mapped wording."""
        cases = [
            (
                SimpleNamespace(message=None, status_code="M_UNKNOWN_TOKEN"),
                "Authentication failed - invalid or expired credentials",
            ),
            (
                SimpleNamespace(message=None, status_code="M_LIMIT_EXCEEDED"),
                "Rate limited - too many requests",
            ),
        ]
        for response, expected in cases:
            with self.subTest(errcode=response.status_code):
                result = _get_detailed_matrix_error_message(response)
                self.assertEqual(result, expected)
                self.assertNotIn("HTTP", result)

    def test_malformed_errcode_cannot_forge_diagnostic_output(self):
        """A malformed errcode is dropped: no forged text or line break leaks."""
        cases = ["M_FORBIDDEN\nforged line", "M_X Y", "m_forbidden"]
        for errcode in cases:
            with self.subTest(errcode=errcode):
                response = SimpleNamespace(message=None, status_code=errcode)
                result = _get_detailed_matrix_error_message(response)
                self.assertNotIn("forged", result)
                self.assertNotIn("\n", result)
                self.assertNotIn("HTTP", result)

    def test_conflicting_hard_statuses_avoid_credentials_wording(self):
        """Conflicting hard statuses must not classify as forbidden credentials."""
        response = SimpleNamespace(
            message=None,
            status_code="M_FORBIDDEN",
            http_status=503,
            transport_response=SimpleNamespace(status=403),
        )

        result = _get_detailed_matrix_error_message(response)

        self.assertNotIn("forbidden", result.lower())
        self.assertNotIn("HTTP", result)
        self.assertEqual(result, "Network connectivity issue or server unreachable")

    def test_malformed_http_status_is_ignored(self):
        """A non-integer http_status is not classified as a hard status."""
        response = MagicMock()
        response.message = None
        response.status_code = None
        response.http_status = "503"
        del response.transport_response

        result = _get_detailed_matrix_error_message(response)

        self.assertEqual(
            result,
            "Network connectivity issue or server unreachable",
        )

    def test_secret_bearing_html_body_gets_generic_safe_text(self):
        """HTML bodies carrying secret-looking text collapse to generic safe text."""

        class SecretHtmlError:
            def __str__(self):
                return "<html>502 Bad Gateway access_token=EXAMPLE_SECRET_TOKEN</html>"

        result = _get_detailed_matrix_error_message(SecretHtmlError())

        self.assertEqual(
            result,
            "Network connectivity issue or server unreachable",
        )
        self.assertNotIn("EXAMPLE_SECRET_TOKEN", result)


class TestMatrixLoginErrorHandling(unittest.TestCase):
    """Test cases for enhanced Matrix login error handling."""

    def setUp(self):
        """
        Prepare test fixtures by patching mmrelay.matrix_utils.matrix_homeserver to "https://matrix.org" and starting the patcher.

        Stores the started patcher on self.patcher_homeserver and the mock value on self.mock_homeserver for use in tests and cleanup.
        """
        # Mock the global variables
        self.patcher_homeserver = patch(
            "mmrelay.matrix_utils.matrix_homeserver", "https://matrix.org"
        )
        self.mock_homeserver = self.patcher_homeserver.start()

    def tearDown(self):
        """
        Stop and remove the homeserver patch created in setUp.

        Called after each test to stop self.patcher_homeserver and restore the original matrix_homeserver value.
        """
        self.patcher_homeserver.stop()

    @patch("mmrelay.matrix_utils.logger")
    def test_login_error_401_troubleshooting(self, mock_logger):
        """Test that 401 errors provide specific troubleshooting guidance."""
        from unittest.mock import AsyncMock

        from mmrelay.matrix_utils import login_matrix_bot

        # Mock response with 401 error - ensure it doesn't have access_token or device_id
        mock_response = MagicMock()
        mock_response.message = "M_FORBIDDEN"
        mock_response.status_code = 401
        # Remove access_token and device_id to ensure it's treated as an error
        del mock_response.access_token
        del mock_response.device_id

        # Mock client and login response - use AsyncMock for async methods
        mock_client = AsyncMock()
        mock_client.login.return_value = mock_response
        mock_client.close = AsyncMock()

        with (
            patch("mmrelay.matrix_utils.AsyncClient", return_value=mock_client),
            patch("mmrelay.cli_utils._create_ssl_context", return_value=None),
            patch("mmrelay.matrix_utils.save_credentials"),
            patch(
                "mmrelay.matrix_utils.async_load_credentials",
                new=AsyncMock(return_value=None),
            ),
        ):
            import asyncio

            result = asyncio.run(
                login_matrix_bot("https://matrix.org", "@user:matrix.org", "pass")
            )

        # Should return False
        self.assertFalse(result)

        # Should log specific troubleshooting guidance
        mock_logger.error.assert_any_call(
            "Authentication failed - invalid username or password."
        )
        mock_logger.error.assert_any_call("Troubleshooting steps:")
        mock_logger.error.assert_any_call(
            "1. Verify your username and password are correct"
        )

    @patch("mmrelay.matrix_utils.logger")
    def test_login_error_404_troubleshooting(self, mock_logger):
        """Test that 404 errors provide homeserver URL guidance."""
        from unittest.mock import AsyncMock

        from mmrelay.matrix_utils import login_matrix_bot

        # Mock response with 404 error - ensure it doesn't have access_token
        mock_response = MagicMock()
        mock_response.message = "Not found"
        mock_response.status_code = 404
        # Remove access_token and device_id to ensure it's treated as an error
        del mock_response.access_token
        del mock_response.device_id

        # Mock client and login response - use AsyncMock for async methods
        mock_client = AsyncMock()
        mock_client.login.return_value = mock_response
        mock_client.close = AsyncMock()

        with (
            patch("mmrelay.matrix_utils.AsyncClient", return_value=mock_client),
            patch("mmrelay.cli_utils._create_ssl_context", return_value=None),
            patch("mmrelay.matrix_utils.save_credentials"),
            patch(
                "mmrelay.matrix_utils.async_load_credentials",
                new=AsyncMock(return_value=None),
            ),
        ):
            import asyncio

            result = asyncio.run(
                login_matrix_bot("https://matrix.org", "@user:matrix.org", "pass")
            )

        # Should return False
        self.assertFalse(result)

        # Should log homeserver URL guidance
        mock_logger.error.assert_any_call("User not found or homeserver not found.")
        mock_logger.error.assert_any_call(
            "Check that the homeserver URL is correct: https://matrix.org"
        )

    @patch("mmrelay.matrix_utils.logger")
    def test_login_error_429_troubleshooting(self, mock_logger):
        """Test that 429 errors provide rate limiting guidance."""
        from unittest.mock import AsyncMock

        from mmrelay.matrix_utils import login_matrix_bot

        # Mock response with 429 error - ensure it doesn't have access_token
        mock_response = MagicMock()
        mock_response.message = "Too many requests"
        mock_response.status_code = 429
        # Remove access_token and device_id to ensure it's treated as an error
        del mock_response.access_token
        del mock_response.device_id

        # Mock client and login response - use AsyncMock for async methods
        mock_client = AsyncMock()
        mock_client.login.return_value = mock_response
        mock_client.close = AsyncMock()

        with (
            patch("mmrelay.matrix_utils.AsyncClient", return_value=mock_client),
            patch("mmrelay.cli_utils._create_ssl_context", return_value=None),
            patch("mmrelay.matrix_utils.save_credentials"),
            patch(
                "mmrelay.matrix_utils.async_load_credentials",
                new=AsyncMock(return_value=None),
            ),
        ):
            import asyncio

            result = asyncio.run(
                login_matrix_bot("https://matrix.org", "@user:matrix.org", "pass")
            )

        # Should return False
        self.assertFalse(result)

        # Should log rate limiting guidance
        mock_logger.error.assert_any_call("Rate limited - too many login attempts.")
        mock_logger.error.assert_any_call("Wait a few minutes before trying again.")

    @patch("mmrelay.matrix_utils.logger")
    def test_login_error_server_error_troubleshooting(self, mock_logger):
        """Test that server errors provide appropriate guidance."""
        from unittest.mock import AsyncMock

        from mmrelay.matrix_utils import login_matrix_bot

        # Mock response with server error - ensure it doesn't have access_token
        mock_response = MagicMock()
        mock_response.message = "Internal server error"
        mock_response.status_code = 500
        # Remove access_token and device_id to ensure it's treated as an error
        del mock_response.access_token
        del mock_response.device_id

        # Mock client and login response - use AsyncMock for async methods
        mock_client = AsyncMock()
        mock_client.login.return_value = mock_response
        mock_client.close = AsyncMock()

        with (
            patch("mmrelay.matrix_utils.AsyncClient", return_value=mock_client),
            patch("mmrelay.cli_utils._create_ssl_context", return_value=None),
            patch("mmrelay.matrix_utils.save_credentials"),
            patch(
                "mmrelay.matrix_utils.async_load_credentials",
                new=AsyncMock(return_value=None),
            ),
        ):
            import asyncio

            result = asyncio.run(
                login_matrix_bot("https://matrix.org", "@user:matrix.org", "pass")
            )

        # Should return False
        self.assertFalse(result)

        # Should log server error guidance
        mock_logger.error.assert_any_call(
            "Matrix server error - the server is experiencing issues."
        )
        mock_logger.error.assert_any_call(
            "Try again later or contact your server administrator."
        )


if __name__ == "__main__":
    unittest.main()
