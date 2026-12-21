"""Typed error classes for Whisper Studio.

Provides structured errors with error codes, user-friendly messages,
and retry classification for the error handling pipeline.
"""


class WhisperError(Exception):
    """Base error class for all Whisper errors."""

    def __init__(self, message: str, *, error_code: str = "UNKNOWN", user_message: str = ""):
        super().__init__(message)
        self.error_code = error_code
        self.user_message = user_message or message


class WhisperAPIError(WhisperError):
    """Error from Bedrock/API calls. Carries retry classification."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "API_ERROR",
        user_message: str = "",
        is_retryable: bool = False,
        status_code: int = 0,
        original_error: Exception | None = None,
    ):
        super().__init__(message, error_code=error_code, user_message=user_message)
        self.is_retryable = is_retryable
        self.status_code = status_code
        self.original_error = original_error


class PromptTooLongError(WhisperAPIError):
    """Bedrock rejected the request because the prompt exceeds the context window."""

    def __init__(self, message: str):
        super().__init__(
            message,
            error_code="PROMPT_TOO_LONG",
            user_message="The conversation is too long. Compacting context...",
            is_retryable=True,
        )


class ThrottlingError(WhisperAPIError):
    """Bedrock rate limit / throttling (429 equivalent)."""

    def __init__(self, message: str):
        super().__init__(
            message,
            error_code="THROTTLING",
            user_message="Model is busy, retrying...",
            is_retryable=True,
        )


class ServiceUnavailableError(WhisperAPIError):
    """Bedrock service unavailable (503 equivalent)."""

    def __init__(self, message: str):
        super().__init__(
            message,
            error_code="SERVICE_UNAVAILABLE",
            user_message="Service temporarily unavailable, retrying...",
            is_retryable=True,
        )


class ModelNotAvailableError(WhisperAPIError):
    """Bedrock denied access (AccessDeniedException): no model access in the
    region, or a missing IAM permission. The user message carries Bedrock's
    own reason."""

    def __init__(self, message: str):
        reason = message.split("operation:", 1)[1].strip() if "operation:" in message else message
        super().__init__(
            message,
            error_code="MODEL_NOT_AVAILABLE",
            user_message=(
                f"Access denied by Amazon Bedrock: {reason[:300]} "
                "Check model access and IAM permissions for this region."
            ),
            is_retryable=False,
        )


class NoCredentialsFoundError(WhisperAPIError):
    """boto3 found no usable AWS credentials (none at all, or a partial set), so
    the cloud model was never called. Retrying cannot help until the user sets
    credentials up; the message says how, and names Local mode for chatting
    without AWS."""

    def __init__(self, message: str):
        super().__init__(
            message,
            error_code="NO_AWS_CREDENTIALS",
            user_message=(
                "No AWS credentials were found, so the cloud model was not called. Set "
                "them up with `aws configure` (or `aws sso login` for an SSO profile) and "
                "send again, or switch Settings > Model mode to Local to chat on an "
                "on-device model."
            ),
            is_retryable=False,
        )


class DataRetentionRequiredError(WhisperAPIError):
    """Model requires the account's Bedrock data-retention mode to be
    ``provider_data_share`` (Mythos-class models like Claude Fable 5). Bedrock
    rejects these with "data retention mode 'default' is not available for this
    model" until the account opts in."""

    def __init__(self, message: str):
        super().__init__(
            message,
            error_code="DATA_RETENTION_REQUIRED",
            user_message=(
                "This model requires enabling Bedrock data retention for your AWS "
                "account (models such as Fable 5.2 and Opus 5.6). Re-select the model in "
                "the UI to enable it, or set the account data-retention mode to "
                "'provider_data_share' (bedrock:PutAccountDataRetention)."
            ),
            is_retryable=False,
        )


# ── Error classification ─────────────────────────────────────────────


def classify_bedrock_error(error: Exception) -> WhisperAPIError:
    """Classify a raw Bedrock/botocore exception into a typed WhisperAPIError."""
    from botocore.exceptions import (
        NoCredentialsError,
        PartialCredentialsError,
        ResponseStreamingError,
    )
    from urllib3.exceptions import ProtocolError, ReadTimeoutError

    error_str = str(error)
    # Matched by type: botocore raises these before any request is sent, and
    # their text ("Unable to locate credentials") gives the user no next step.
    if isinstance(error, (NoCredentialsError, PartialCredentialsError)):
        return NoCredentialsFoundError(error_str)
    # Matched by type: the connection failed while the response streamed (no
    # bytes for read_timeout, or the socket broke mid-body). botocore retries
    # only the request, so these reach the stream reader raw, and their text
    # ("...: Read timed out.") has no error code to match. Request-time faults
    # arrive as botocore's own types after botocore retried them, and miss here.
    if isinstance(error, (ReadTimeoutError, ProtocolError, ResponseStreamingError)):
        return WhisperAPIError(
            error_str,
            error_code="CONNECTION_LOST",
            user_message=f"The connection to the model was lost: {error_str[:200]}",
            is_retryable=True,
            original_error=error,
        )
    # botocore's HTTPClientError family sets response=None, not a dict.
    error_code = (getattr(error, "response", None) or {}).get("Error", {}).get("Code", "")

    if error_code == "ThrottlingException" or "ThrottlingException" in error_str:
        return ThrottlingError(error_str)

    if error_code == "ServiceUnavailableException" or "ServiceUnavailable" in error_str:
        return ServiceUnavailableError(error_str)

    # Bedrock's transient stream faults (AWS documents both as retryable):
    # a 500 on the invoke, or the stream dying mid-read after a 200.
    if any(
        code == error_code or code in error_str
        for code in ("InternalServerException", "ModelStreamErrorException")
    ):
        return WhisperAPIError(
            error_str,
            error_code="MODEL_STREAM_ERROR",
            user_message=f"The model stream failed: {error_str[:200]}",
            is_retryable=True,
            original_error=error,
        )

    if "too long" in error_str.lower() or "prompt is too long" in error_str.lower():
        return PromptTooLongError(error_str)

    if "AccessDeniedException" in error_str or error_code == "AccessDeniedException":
        return ModelNotAvailableError(error_str)

    # Mythos-class models reject the default retention mode. Check before the
    # generic ValidationException branch so the user gets an actionable message.
    if "data retention" in error_str.lower():
        return DataRetentionRequiredError(error_str)

    if "ValidationException" in error_str:
        # Surface the actual Bedrock reason (e.g. "tool_choice may not be used
        # with thinking") instead of a generic label. These are almost always
        # actionable request-shape problems, and hiding the detail forces a
        # server-log dig for every mismatch. Botocore formats the message as
        # "... operation: <reason>", so keep the reason when present.
        detail = (
            error_str.split("operation:", 1)[1].strip() if "operation:" in error_str else error_str
        )
        return WhisperAPIError(
            error_str,
            error_code="VALIDATION_ERROR",
            user_message=f"Invalid request sent to model: {detail[:300]}",
            is_retryable=False,
            original_error=error,
        )

    # Default: non-retryable API error
    return WhisperAPIError(
        error_str,
        error_code="API_ERROR",
        user_message=f"API error: {error_str[:200]}",
        is_retryable=False,
        original_error=error,
    )
