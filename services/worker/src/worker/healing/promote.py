"""Selector promotion: writes V(n+1) ACTIVE (source=llm, dom_fingerprint) and retires the previous one, atomically."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from selfheal_contracts import (
    SelectorRecord,
    SelectorSource,
    SelectorStatus,
    SelectorStrategy,
    selector_pk,
    selector_sk,
)
from selfheal_contracts.dynamo import to_dynamo

from worker.aws import DynamoProvider
from worker.cache.selector_cache import USABLE, SelectorCache
from worker.errors import PromotionConflictError, TransientError
from worker.healing.models import HealContext, SelectorProposal

_CANCELLED = {"TransactionCanceledException", "ConditionalCheckFailedException"}


class SelectorPromoter:
    def __init__(
        self,
        dynamodb: DynamoProvider,
        table_name: str,
        cache: SelectorCache,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._dynamodb = dynamodb
        self._table_name = table_name
        self._cache = cache
        self._clock = clock

    def promote(self, ctx: HealContext, proposal: SelectorProposal, fingerprint: str) -> SelectorRecord:
        field = ctx.field.name
        latest = self._cache.latest(ctx.domain, ctx.page_type, field)
        peer_promoted = (
            latest is not None
            and latest.status in USABLE
            and (ctx.broken is None or latest.version != ctx.broken.version)
        )
        if peer_promoted:
            raise PromotionConflictError(
                f"{field}: outro worker já promoveu a versão {latest.version if latest else 0}"
            )

        record = SelectorRecord(
            domain=ctx.domain,
            page_type=ctx.page_type,
            field=field,
            version=(latest.version if latest else 0) + 1,
            strategy=SelectorStrategy.CSS,
            selector=proposal.selector.strip(),
            status=SelectorStatus.ACTIVE,
            dom_fingerprint=fingerprint,
            source=SelectorSource.LLM,
            confidence=proposal.confidence,
            created_at=self._clock(),
        )
        key = {"PK": selector_pk(record.domain, record.page_type), "SK": selector_sk(field, record.version)}
        item = {**key, **to_dynamo(record.model_dump(mode="json"))}
        transaction: list[dict[str, Any]] = [
            {
                "Put": {
                    "TableName": self._table_name,
                    "Item": item,
                    "ConditionExpression": "attribute_not_exists(PK)",
                }
            }
        ]
        if latest is not None and latest.status is not SelectorStatus.RETIRED:
            old_key = {"PK": key["PK"], "SK": selector_sk(field, latest.version)}
            transaction.append(
                {
                    "Update": {
                        "TableName": self._table_name,
                        "Key": old_key,
                        "UpdateExpression": "SET #s = :retired",
                        "ConditionExpression": "#s = :observed",
                        "ExpressionAttributeNames": {"#s": "status"},
                        "ExpressionAttributeValues": {
                            ":retired": SelectorStatus.RETIRED.value,
                            ":observed": latest.status.value,
                        },
                    }
                }
            )
        try:
            # The *resource*'s `meta.client` already converts Python <-> DynamoDB types: do NOT serialize manually.
            self._dynamodb().meta.client.transact_write_items(TransactItems=transaction)
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code"))
            if code in _CANCELLED:
                raise PromotionConflictError(f"{field}: a promoção perdeu a corrida ({code})") from exc
            raise TransientError(f"falha ao promover seletor: {exc}", code="DYNAMODB_ERROR") from exc
        except BotoCoreError as exc:
            raise TransientError(f"falha ao promover seletor: {exc}", code="DYNAMODB_ERROR") from exc
        finally:
            self._cache.invalidate(ctx.domain, ctx.page_type, field)
        return record
