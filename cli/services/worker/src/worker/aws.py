"""Acesso AWS seguro para threads: o *resource* do DynamoDB não é thread-safe, então há um por thread."""

import threading
from collections.abc import Callable
from typing import Any

import boto3

DynamoProvider = Callable[[], Any]


class AwsClients:
    def __init__(self) -> None:
        self._local = threading.local()
        # clients de baixo nível são thread-safe e podem ser compartilhados
        self.sqs: Any = boto3.client("sqs")

    def dynamodb(self) -> Any:
        resource = getattr(self._local, "dynamodb", None)
        if resource is None:
            resource = boto3.session.Session().resource("dynamodb")
            self._local.dynamodb = resource
        return resource
