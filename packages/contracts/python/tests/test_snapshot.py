import base64
import copy
import gzip
import random
import string
import zlib
from typing import Any

import pytest
from pydantic import ValidationError
from selfheal_contracts import (
    MAX_COMPRESSED_BYTES,
    MAX_DECOMPRESSED_BYTES,
    JobRequest,
    JobSubmission,
    RenderMode,
    SnapshotFormatError,
    SnapshotTooLargeError,
    compress_html,
    decode_snapshot,
    decompress_html,
    encode_snapshot,
    snapshot_key,
)

from tests.conftest import VALID_DIR, load

HTML = "<html><body><p>Olá, saldo R$ 1.234,56</p></body></html>"


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


# ------------------------------------------------------------------ codec
def test_round_trip_keeps_unicode() -> None:
    assert decode_snapshot(encode_snapshot(HTML)) == HTML


def test_compression_is_deterministic() -> None:
    assert compress_html(HTML) == compress_html(HTML)


def test_other_gzip_bytes_of_the_same_html_decode_equally() -> None:
    other = gzip.compress(HTML.encode(), compresslevel=1, mtime=12345)
    assert other != compress_html(HTML)
    assert decode_snapshot(_b64(other)) == HTML


@pytest.mark.parametrize("encoded", ["not base64!!", "QUJD\nREVG", "QUJDRA", "é", "QU JD"])
def test_invalid_base64_is_a_format_error(encoded: str) -> None:
    with pytest.raises(SnapshotFormatError):
        decode_snapshot(encoded)


def test_empty_payload_is_a_format_error() -> None:
    with pytest.raises(SnapshotFormatError):
        decode_snapshot("")
    with pytest.raises(SnapshotFormatError):
        decode_snapshot(_b64(compress_html("   ")))


def test_not_gzip_is_a_format_error() -> None:
    with pytest.raises(SnapshotFormatError):
        decode_snapshot(_b64(b"plain text, not gzip"))
    with pytest.raises(SnapshotFormatError):  # a zlib stream is not a gzip stream
        decode_snapshot(_b64(zlib.compress(HTML.encode())))


def test_truncated_gzip_is_a_format_error() -> None:
    with pytest.raises(SnapshotFormatError, match="truncated"):
        decode_snapshot(_b64(compress_html(HTML)[:-6]))


def test_multiple_gzip_members_and_trailing_bytes_are_rejected() -> None:
    first = compress_html(HTML)
    with pytest.raises(SnapshotFormatError, match="single gzip member"):
        decode_snapshot(_b64(first + compress_html("<p>again</p>")))
    with pytest.raises(SnapshotFormatError, match="single gzip member"):
        decode_snapshot(_b64(first + b"\x00\x00"))


def test_invalid_utf8_is_a_format_error() -> None:
    with pytest.raises(SnapshotFormatError, match="UTF-8"):
        decode_snapshot(_b64(gzip.compress(b"<p>\xff\xfe</p>")))


def test_decompression_bomb_is_stopped_at_the_limit() -> None:
    bomb = gzip.compress(b"A" * (MAX_DECOMPRESSED_BYTES * 20), compresslevel=9)
    assert len(bomb) < MAX_COMPRESSED_BYTES  # tiny on the wire, huge when inflated
    with pytest.raises(SnapshotTooLargeError, match="decompressed"):
        decode_snapshot(_b64(bomb))


def test_exactly_the_decompressed_limit_is_accepted() -> None:
    html = "a" * MAX_DECOMPRESSED_BYTES
    assert decompress_html(gzip.compress(html.encode())) == html
    with pytest.raises(SnapshotTooLargeError):
        decompress_html(gzip.compress((html + "a").encode()))


def test_compressed_limit() -> None:
    random_like = bytes((i * 7919 + (i >> 3) * 104729) % 251 for i in range(MAX_COMPRESSED_BYTES * 2))
    with pytest.raises(SnapshotTooLargeError, match="compressed"):
        decode_snapshot(_b64(random_like))  # over the limit before even looking at it
    with pytest.raises(SnapshotTooLargeError, match="compressed"):
        decode_snapshot("A" * (MAX_COMPRESSED_BYTES * 2))
    with pytest.raises(SnapshotTooLargeError, match="compressed"):
        decompress_html(random_like)


def test_encode_refuses_what_the_server_would_refuse() -> None:
    with pytest.raises(SnapshotTooLargeError, match="decompressed"):
        encode_snapshot("a" * (MAX_DECOMPRESSED_BYTES + 1))
    incompressible = "".join(random.Random(7).choices(string.ascii_letters + string.digits, k=MAX_COMPRESSED_BYTES * 2))
    with pytest.raises(SnapshotTooLargeError, match="compressed"):
        encode_snapshot(incompressible)


def test_errors_never_echo_the_payload() -> None:
    secret = "SECRET-BALANCE-777"
    for bad in (
        _b64(gzip.compress(secret.encode() + b"\xff")),
        _b64(gzip.compress(secret.encode())[:-5]),
        _b64(gzip.compress(secret.encode()) + secret.encode()),
    ):
        with pytest.raises(SnapshotFormatError) as info:
            decode_snapshot(bad)
        assert secret not in str(info.value) and bad not in str(info.value)


def test_snapshot_key() -> None:
    assert snapshot_key("01ABC") == {"PK": "JOB#01ABC", "SK": "SNAPSHOT"}


# ------------------------------------------------------------------ JobSubmission
def _submission(**target: Any) -> dict[str, Any]:
    data: dict[str, Any] = copy.deepcopy(load(VALID_DIR / "job_submission.json"))
    data["target"].update(target)
    return data


def test_submission_example_is_valid_and_to_request_drops_the_html() -> None:
    submission = JobSubmission.model_validate(load(VALID_DIR / "job_submission.json"))
    assert submission.target.render_mode is RenderMode.SNAPSHOT
    request = submission.to_request()
    assert type(request) is JobRequest
    assert "snapshot" not in request.model_dump(mode="json")
    assert request.target == submission.target and request.extraction_spec == submission.extraction_spec


def test_snapshot_is_required_in_snapshot_mode() -> None:
    data = _submission()
    del data["snapshot"]
    with pytest.raises(ValidationError, match="required when render_mode"):
        JobSubmission.model_validate(data)


@pytest.mark.parametrize("mode", ["http", "browser"])
def test_snapshot_is_forbidden_in_other_modes(mode: str) -> None:
    with pytest.raises(ValidationError, match="only allowed when render_mode"):
        JobSubmission.model_validate(_submission(render_mode=mode))


def test_other_modes_work_without_snapshot(job_request: dict[str, Any]) -> None:
    assert JobSubmission.model_validate(job_request).snapshot is None


def test_oversized_or_empty_snapshot_text_is_rejected_structurally() -> None:
    for value in ("", "A" * (MAX_COMPRESSED_BYTES * 2)):
        data = _submission()
        data["snapshot"] = value
        with pytest.raises(ValidationError):
            JobSubmission.model_validate(data)


def test_plain_request_accepts_snapshot_mode_but_not_a_snapshot_field() -> None:
    data = _submission()
    with pytest.raises(ValidationError):  # extra="forbid": the HTML never rides inside JobRequest
        JobRequest.model_validate(data)
    del data["snapshot"]
    assert JobRequest.model_validate(data).target.render_mode is RenderMode.SNAPSHOT
