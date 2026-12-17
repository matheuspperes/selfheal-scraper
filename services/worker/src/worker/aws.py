"""Thread-safe AWS access: the DynamoDB *resource* is not thread-safe, so there is one per thread."""

import threading
from collections.abc import Callable
from typing import Any

import boto3

DynamoProvider = Callable[[], Any]


class AwsClients:
    def __init__(self) -> None:
        self._local = threading.local()
        # low-level clients are thread-safe and can be shared
        self.sqs: Any = boto3.client("sqs")

    def dynamodb(self) -> Any:
        resource = getattr(self._local, "dynamodb", None)
        if resource is None:
            resource = boto3.session.Session().resource("dynamodb")
            self._local.dynamodb = resource
        return resource
