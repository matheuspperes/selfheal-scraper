"""Adaptação entre o evento da Function URL (payload format 2.0) e tipos internos."""

import base64
import binascii
import json
from dataclasses import dataclass, field
from typing import Any

from app.errors import BadRequest


@dataclass(frozen=True)
class ApiRequest:
    method: str
    path: str
    headers: dict[str, str]
    query: dict[str, str] = field(default_factory=dict)
    body: bytes = b""


@dataclass(frozen=True)
class ApiResponse:
    status: int
    body: dict[str, Any]
    headers: dict[str, str] = field(default_factory=dict)


def request_from_event(event: dict[str, Any]) -> ApiRequest:
    http = event.get("requestContext", {}).get("http", {})
    raw_body = event.get("body") or ""
    try:
        body = base64.b64decode(raw_body, validate=True) if event.get("isBase64Encoded") else raw_body.encode()
    except (binascii.Error, ValueError) as exc:
        raise BadRequest("INVALID_BODY_ENCODING", "corpo base64 inválido") from exc
    return ApiRequest(
        method=str(http.get("method", "")).upper(),
        path=str(event.get("rawPath") or http.get("path") or "/"),
        headers={str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()},
        query={str(k): str(v) for k, v in (event.get("queryStringParameters") or {}).items()},
        body=body,
    )


def response_to_event(response: ApiResponse) -> dict[str, Any]:
    return {
        "statusCode": response.status,
        "headers": {"content-type": "application/json", "cache-control": "no-store", **response.headers},
        "body": json.dumps(response.body, ensure_ascii=False),
        "isBase64Encoded": False,
    }
