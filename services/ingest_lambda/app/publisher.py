from typing import Any, Protocol

from botocore.exceptions import BotoCoreError, ClientError
from selfheal_contracts import JobMessage

from app.errors import PublishError


class JobPublisher(Protocol):
    def publish(self, message: JobMessage) -> None: ...


class SqsJobPublisher:
    def __init__(self, sqs_client: Any, queue_url: str) -> None:
        self._client = sqs_client
        self._queue_url = queue_url

    def publish(self, message: JobMessage) -> None:
        try:
            self._client.send_message(
                QueueUrl=self._queue_url,
                MessageBody=message.model_dump_json(),
                MessageAttributes={"trace_id": {"DataType": "String", "StringValue": message.trace_id}},
            )
        except (ClientError, BotoCoreError) as exc:
            raise PublishError(str(exc)) from exc
