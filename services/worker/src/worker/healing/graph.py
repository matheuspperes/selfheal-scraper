"""LangGraph healing graph for ONE field:

    load_context → prune_dom → propose_selector → validate_selector ─┬─ valid ───────────────► promote_selector → END
                                      ▲                              ├─ invalid and attempts < max  ┐
                                      └──────── validator feedback ◄────────────────────────────┘
                                                                     └─ exhausted ─► fail_terminal → END

The nodes are thin functions over independently testable components (pruner, prompts, provider, validator, promoter).
LLM infrastructure errors (rate limit, timeout, credential) propagate as exceptions: they do not count as an attempt.
"""

import secrets
from dataclasses import dataclass
from typing import Any, Literal, Protocol, TypedDict

from langgraph.graph import END, START, StateGraph
from selfheal_contracts import EventType, FieldSpec, SelectorRecord

from worker.healing.models import AttemptFeedback, HealContext, HealResult, SelectorProposal
from worker.healing.prompts import PROMPT_VERSION, build_system_prompt, build_user_prompt
from worker.healing.pruner import PrunedDom, prune_dom
from worker.healing.validator import ValidationResult, validate_selector
from worker.llm.base import LLMOutputError, LLMProvider


class Promoter(Protocol):
    def promote(self, ctx: HealContext, proposal: SelectorProposal, fingerprint: str) -> SelectorRecord: ...


class HealState(TypedDict, total=False):
    ctx: HealContext
    pruned: PrunedDom
    attempt: int
    feedback: list[AttemptFeedback]
    proposal: SelectorProposal | None
    validation: ValidationResult | None
    tokens_in: int
    tokens_out: int
    record: SelectorRecord | None


@dataclass(frozen=True)
class HealDeps:
    provider: LLMProvider
    promoter: Promoter
    max_dom_chars: int = 12_000


def _near_text(field: FieldSpec) -> str | None:
    return field.expect.near_text if field.expect is not None else None


def _field_hints(field: FieldSpec) -> list[str]:
    """Texts the pruner must never drop: the field name and, when set, the label expected next to the value."""
    near_text = _near_text(field)
    return [field.name] if near_text is None else [field.name, near_text]


def _label_hints(field: FieldSpec) -> list[str]:
    """The label whose neighbourhood (where the value sits) the pruner must keep as well."""
    near_text = _near_text(field)
    return [] if near_text is None else [near_text]


def route_after_validation(state: HealState) -> Literal["promote_selector", "propose_selector", "fail_terminal"]:
    validation = state["validation"]
    if validation is not None and validation.ok:
        return "promote_selector"
    if state["attempt"] < state["ctx"].max_attempts:
        return "propose_selector"
    return "fail_terminal"


def build_heal_graph(deps: HealDeps) -> Any:
    """Compiles the graph (once per worker; each run's state lives in `HealState`)."""

    def load_context(state: HealState) -> dict[str, Any]:
        if state["ctx"].max_attempts < 1:
            raise ValueError("max_attempts deve ser >= 1")
        return {
            "attempt": 0, "feedback": [], "proposal": None, "validation": None,
            "tokens_in": 0, "tokens_out": 0, "record": None,
        }  # fmt: skip

    def prune_node(state: HealState) -> dict[str, Any]:
        ctx = state["ctx"]
        pruned = prune_dom(
            ctx.html,
            field_hints=_field_hints(ctx.field),
            label_hints=_label_hints(ctx.field),
            max_chars=deps.max_dom_chars,
            mask=ctx.mask,
        )
        ctx.events.emit(
            EventType.DOM_PRUNED,
            field=ctx.field.name,
            dom_bytes_raw=pruned.bytes_before,
            dom_bytes_pruned=pruned.bytes_after,
            dom_tokens_raw=pruned.tokens_before,
            dom_tokens_pruned=pruned.tokens_after,
            reduction_ratio=pruned.reduction_ratio,
            fingerprint=pruned.fingerprint,
            protected_nodes=pruned.protected_nodes,
        )
        return {"pruned": pruned}

    def propose_node(state: HealState) -> dict[str, Any]:
        ctx, attempt = state["ctx"], state["attempt"] + 1
        nonce = secrets.token_hex(8)
        user = build_user_prompt(
            field=ctx.field,
            domain=ctx.domain,
            page_type=ctx.page_type,
            dom=state["pruned"].html,
            nonce=nonce,
            broken_selector=ctx.failure.selector if ctx.failure else (ctx.broken.selector if ctx.broken else None),
            failure_reason=ctx.failure.reason if ctx.failure else None,
            feedback=state["feedback"],
            masked=ctx.mask,
        )
        payload: dict[str, Any] = {"field": ctx.field.name, "attempt": attempt, "prompt_version": PROMPT_VERSION}
        try:
            proposal, usage = deps.provider.generate_structured(
                user, SelectorProposal, system=build_system_prompt(nonce)
            )
        except LLMOutputError as exc:  # the response arrived but is invalid: counts as an attempt and goes to feedback
            spent = exc.usage
            reason = f"the previous response was not valid JSON for the schema ({exc})"
            ctx.events.emit(
                EventType.HEAL_ATTEMPT,
                **payload,
                model=spent.model if spent else deps.provider.model,
                tokens_in=spent.tokens_in if spent else 0,
                tokens_out=spent.tokens_out if spent else 0,
                latency_ms=spent.latency_ms if spent else 0,
                outcome="invalid_output",
            )
            ctx.heartbeat()
            return {
                "attempt": attempt,
                "proposal": None,
                "validation": ValidationResult.invalid(reason),
                "feedback": [*state["feedback"], AttemptFeedback("(invalid response)", (reason,))],
                "tokens_in": state["tokens_in"] + (spent.tokens_in if spent else 0),
                "tokens_out": state["tokens_out"] + (spent.tokens_out if spent else 0),
            }
        ctx.events.emit(
            EventType.HEAL_ATTEMPT,
            **payload,
            model=usage.model,
            tokens_in=usage.tokens_in,
            tokens_out=usage.tokens_out,
            latency_ms=usage.latency_ms,
            selector=proposal.selector,
            confidence=proposal.confidence,
            outcome="proposed",
        )
        ctx.heartbeat()
        return {
            "attempt": attempt,
            "proposal": proposal,
            "tokens_in": state["tokens_in"] + usage.tokens_in,
            "tokens_out": state["tokens_out"] + usage.tokens_out,
        }

    def validate_node(state: HealState) -> dict[str, Any]:
        proposal = state["proposal"]
        if proposal is None:  # invalid response already recorded in propose_node
            return {}
        ctx = state["ctx"]
        earlier = next((item for item in state["feedback"] if item.selector == proposal.selector), None)
        result = (
            # repeating a rejected selector adds no new evidence: refuse, but keep the original cause
            ValidationResult.invalid(
                "this selector was already tried and rejected; propose a different one", *earlier.reasons
            )
            if earlier is not None
            else validate_selector(ctx.html, ctx.field, proposal.selector, strategy=proposal.strategy, mask=ctx.mask)
        )
        ctx.events.emit(
            EventType.HEAL_VALIDATED,
            field=ctx.field.name,
            attempt=state["attempt"],
            valid=result.ok,
            selector=proposal.selector,
            match_count=result.match_count,
            reasons=" | ".join(result.reasons),
        )
        update: dict[str, Any] = {"validation": result}
        if not result.ok:
            update["feedback"] = [*state["feedback"], AttemptFeedback(proposal.selector, result.reasons)]
        return update

    def promote_node(state: HealState) -> dict[str, Any]:
        ctx, proposal, pruned = state["ctx"], state["proposal"], state["pruned"]
        if proposal is None:  # pragma: no cover - the route only gets here with a valid proposal
            raise RuntimeError("promote_selector sem proposta")
        record = deps.promoter.promote(ctx, proposal, pruned.fingerprint)
        ctx.events.emit(
            EventType.SELECTOR_PROMOTED,
            field=ctx.field.name,
            version=record.version,
            previous_version=ctx.broken.version if ctx.broken else 0,
            selector=record.selector,
            confidence=record.confidence,
            fingerprint=pruned.fingerprint,
            source=record.source.value,
            attempts=state["attempt"],
            tokens_in=state["tokens_in"],
            tokens_out=state["tokens_out"],
        )
        return {"record": record}

    def fail_node(state: HealState) -> dict[str, Any]:
        return {}  # terminal state: `record` stays None; the caller decides (HEAL_EXHAUSTED)

    graph = StateGraph(HealState)
    graph.add_node("load_context", load_context)
    graph.add_node("prune_dom", prune_node)
    graph.add_node("propose_selector", propose_node)
    graph.add_node("validate_selector", validate_node)
    graph.add_node("promote_selector", promote_node)
    graph.add_node("fail_terminal", fail_node)
    graph.add_edge(START, "load_context")
    graph.add_edge("load_context", "prune_dom")
    graph.add_edge("prune_dom", "propose_selector")
    graph.add_edge("propose_selector", "validate_selector")
    graph.add_conditional_edges(
        "validate_selector",
        route_after_validation,
        {
            "promote_selector": "promote_selector",
            "propose_selector": "propose_selector",
            "fail_terminal": "fail_terminal",
        },
    )
    graph.add_edge("promote_selector", END)
    graph.add_edge("fail_terminal", END)
    return graph.compile()


def run_heal_graph(graph: Any, ctx: HealContext) -> HealResult:
    final: HealState = graph.invoke({"ctx": ctx}, config={"recursion_limit": 60})
    validation = final.get("validation")
    return HealResult(
        record=final.get("record"),
        attempts=final.get("attempt", 0),
        tokens_in=final.get("tokens_in", 0),
        tokens_out=final.get("tokens_out", 0),
        last_reasons=validation.reasons if validation is not None else (),
    )
