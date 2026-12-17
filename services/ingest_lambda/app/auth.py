import hmac
from collections.abc import Callable, Mapping
from typing import Any

from app.errors import Unauthorized

ApiKeyProvider = Callable[[], str]


def static_key(value: str) -> ApiKeyProvider:
    return lambda: value


class SsmApiKeyProvider:
    """Reads the key from SSM Parameter Store (SecureString) once per cold start."""

    def __init__(self, ssm_client: Any, parameter_name: str) -> None:
        self._client = ssm_client
        self._name = parameter_name
        self._cached: str | None = None

    def __call__(self) -> str:
        if self._cached is None:
            response = self._client.get_parameter(Name=self._name, WithDecryption=True)
            self._cached = str(response["Parameter"]["Value"])
        return self._cached


def require_api_key(headers: Mapping[str, str], expected: str) -> None:
    """Constant-time comparison; expected header in lowercase (Function URL normalizes it)."""
    provided = headers.get("x-api-key", "")
    if not expected or not hmac.compare_digest(provided.encode(), expected.encode()):
        raise Unauthorized()
