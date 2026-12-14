"""Public re-exports for the `api` package."""

from .auth import (
    AuthChallengeRequiredError,
    AuthExpiredError,
    AuthInvalidError,
    AuthUnavailableError,
    installation_id,
)
from .client import API, PublicAPI, api_for_entry
from .exceptions import (
    APIAuthError,
    APIConnectionError,
    APIDeviceNotFoundError,
    APIDomainAccessError,
    APIKeyLimitError,
    APIKeyNotReadyError,
    APIRateLimitError,
    APIServerError,
    APIUnknownDeviceTypeError,
    BearerTokenNotFoundError,
    DomainNotFoundError,
)
from .models import (
    KNOWN_CONNECTION_STATUSES,
    ConnectionState,
    RadoffDevice,
    Reading,
    classify_connection_status,
)

__all__ = [
    "API",
    "KNOWN_CONNECTION_STATUSES",
    "APIAuthError",
    "APIConnectionError",
    "APIDeviceNotFoundError",
    "APIDomainAccessError",
    "APIKeyLimitError",
    "APIKeyNotReadyError",
    "APIRateLimitError",
    "APIServerError",
    "APIUnknownDeviceTypeError",
    "AuthChallengeRequiredError",
    "AuthExpiredError",
    "AuthInvalidError",
    "AuthUnavailableError",
    "BearerTokenNotFoundError",
    "ConnectionState",
    "DomainNotFoundError",
    "PublicAPI",
    "RadoffDevice",
    "Reading",
    "api_for_entry",
    "classify_connection_status",
    "installation_id",
]
