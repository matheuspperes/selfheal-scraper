"""Composição das dependências reais (boto3). boto3 respeita AWS_ENDPOINT_URL (LocalStack)."""

import os
from collections.abc import Mapping

import boto3

from app.auth import ApiKeyProvider, SsmApiKeyProvider, static_key
from app.config import Settings
from app.publisher import SqsJobPublisher
from app.repo import JobRepository
from app.routes import Dependencies, IngestService


def build_service(env: Mapping[str, str] | None = None) -> IngestService:
    settings = Settings.from_env(os.environ if env is None else env)
    api_key: ApiKeyProvider
    if settings.api_key_ssm_parameter:
        api_key = SsmApiKeyProvider(boto3.client("ssm"), settings.api_key_ssm_parameter)
    else:
        api_key = static_key(settings.api_key or "")
    repo = JobRepository(
        boto3.resource("dynamodb"),
        settings.jobs_table,
        event_ttl_days=settings.event_ttl_days,
        idempotency_ttl_seconds=settings.idempotency_ttl_seconds,
    )
    publisher = SqsJobPublisher(boto3.client("sqs"), settings.queue_url)
    return IngestService(Dependencies(settings=settings, repo=repo, publisher=publisher, api_key=api_key))
