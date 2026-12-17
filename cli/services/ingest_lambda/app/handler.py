"""Entrypoint da Lambda (Function URL, payload format 2.0). Handler: app.handler.lambda_handler"""

from typing import Any

from app.container import build_service
from app.errors import ApiError
from app.http import ApiResponse, request_from_event, response_to_event
from app.routes import IngestService

_service: IngestService | None = None


def _get_service() -> IngestService:
    global _service
    if _service is None:
        _service = build_service()
    return _service


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    try:
        request = request_from_event(event)
    except ApiError as exc:
        body = {"error": {"code": exc.code, "message": exc.message, "trace_id": None}}
        return response_to_event(ApiResponse(exc.status, body))
    return response_to_event(_get_service().handle(request))
