"""Erros de domínio da API. Cada um mapeia 1:1 para uma resposta HTTP padronizada."""

from typing import Any


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


class Unauthorized(ApiError):
    def __init__(self) -> None:
        super().__init__(401, "UNAUTHORIZED", "x-api-key ausente ou inválida")


class NotFound(ApiError):
    def __init__(self, message: str = "recurso não encontrado") -> None:
        super().__init__(404, "NOT_FOUND", message)


class MethodNotAllowed(ApiError):
    def __init__(self) -> None:
        super().__init__(405, "METHOD_NOT_ALLOWED", "método não permitido para este recurso")


class BadRequest(ApiError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(400, code, message)


class PayloadTooLarge(ApiError):
    def __init__(self, limit: int) -> None:
        super().__init__(413, "PAYLOAD_TOO_LARGE", f"corpo excede {limit} bytes")


class ValidationFailed(ApiError):
    def __init__(self, details: list[dict[str, Any]]) -> None:
        super().__init__(422, "VALIDATION_ERROR", "payload inválido", details)


class IdempotencyConflict(ApiError):
    def __init__(self) -> None:
        super().__init__(409, "IDEMPOTENCY_CONFLICT", "idempotency_key já usada com um payload diferente")


class EnqueueFailed(ApiError):
    def __init__(self) -> None:
        super().__init__(500, "ENQUEUE_FAILED", "não foi possível enfileirar o job; tente novamente")


class RepositoryError(Exception):
    """Falha inesperada de persistência (não é erro do cliente)."""


class PublishError(Exception):
    """Falha ao publicar na fila."""
