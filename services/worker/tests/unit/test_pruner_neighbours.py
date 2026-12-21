"""``label_hints``: the value next to a ``near_text`` label survives the size limit (all modes)."""

import pytest
from worker.healing.pruner import prune_dom

MAX = 2000
LABEL = ["Saldo"]


def _noise(count: int = 120) -> str:
    """Distinct blocks (so repeats are not collapsed) that push the page far over MAX."""
    return "".join(
        f'<div class="blk{i}"><p>Unrelated paragraph number {i} with some filler text.</p></div>' for i in range(count)
    )


def _page(block: str, *, before: int = 60, after: int = 60) -> str:
    return f"<body>{_noise(before)}{block}{_noise(after)}</body>"


LAYOUTS = {
    "dl": "<dl><dt>Saldo</dt><dd>R$ 1.234,56</dd><dt>Limite</dt><dd>R$ 5.000,00</dd></dl>",
    "table_row": (
        "<table><tr><th>Saldo</th><td>R$ 1.234,56</td></tr><tr><th>Limite</th><td>R$ 5.000,00</td></tr></table>"
    ),
    "flat_spans": '<div class="box"><span>Saldo</span><span>R$ 1.234,56</span><span>Limite</span><span>R$ 5.000,00</span></div>',
    "card_with_currency_span": (
        '<div class="card"><span class="lbl">Saldo</span><span class="cur">R$</span><span class="val">1.234,56</span></div>'
    ),
    "label_after_value": '<div class="pair"><span class="val">R$ 1.234,56</span><span class="lbl">Saldo</span></div>',
    "value_inside_label_element": "<p>Saldo: <b>R$ 1.234,56</b></p><p>Limite: <b>R$ 5.000,00</b></p>",
    "nested_value": '<div class="row"><label>Saldo</label><div class="amount"><em>R$</em> <strong>1.234,56</strong></div></div>',
}


@pytest.mark.parametrize("name", sorted(LAYOUTS))
def test_value_next_to_the_label_survives_when_the_page_is_over_the_limit(name: str) -> None:
    page = _page(LAYOUTS[name])
    pruned = prune_dom(page, field_hints=["balance", *LABEL], label_hints=LABEL, max_chars=MAX)
    assert pruned.trimmed
    assert "Saldo" in pruned.html and "1.234,56" in pruned.html, pruned.html


@pytest.mark.parametrize("name", ["dl", "table_row", "flat_spans", "card_with_currency_span"])
def test_without_label_hints_the_value_can_still_be_dropped(name: str) -> None:
    """Documents the bug that label_hints fixes (and guards that the no-near_text path keeps its behaviour)."""
    pruned = prune_dom(_page(LAYOUTS[name]), field_hints=["balance", *LABEL], max_chars=MAX)
    assert "Saldo" in pruned.html and "1.234,56" not in pruned.html


@pytest.mark.parametrize("name", ["dl", "table_row", "flat_spans", "card_with_currency_span"])
def test_only_the_nearest_pair_is_protected_not_the_whole_container(name: str) -> None:
    pruned = prune_dom(_page(LAYOUTS[name]), field_hints=["balance", *LABEL], label_hints=LABEL, max_chars=MAX)
    assert "1.234,56" in pruned.html and "5.000,00" not in pruned.html


def test_without_near_text_the_output_is_exactly_the_same() -> None:
    page = _page(LAYOUTS["dl"])
    base = prune_dom(page, field_hints=["balance"], max_chars=MAX)
    assert prune_dom(page, field_hints=["balance"], label_hints=(), max_chars=MAX) == base
    assert prune_dom(page, field_hints=["balance"], label_hints=["  "], max_chars=MAX) == base
    small = "<body><dl><dt>Saldo</dt><dd>R$ 1.234,56</dd></dl></body>"  # under the limit: nothing is dropped anyway
    assert prune_dom(small, field_hints=LABEL, label_hints=LABEL).html == prune_dom(small, field_hints=LABEL).html


def test_a_label_repeated_many_times_cannot_defeat_the_size_limit() -> None:
    rows = "".join(f"<dl><dt>Saldo</dt><dd>R$ {i},00 {'x' * 150}</dd></dl>" for i in range(300))
    page = f"<body>{rows}</body>"
    plain = prune_dom(page, field_hints=LABEL, max_chars=MAX)
    with_neighbours = prune_dom(page, field_hints=LABEL, label_hints=LABEL, max_chars=MAX)
    assert len(with_neighbours.html) - len(plain.html) <= MAX // 4 + 200
    assert "R$ 0,00" in with_neighbours.html  # the first match got its neighbourhood


def test_a_huge_neighbour_is_only_partially_protected() -> None:
    huge = "".join(f"<p class='h{i}'>{'filler ' * 20}</p>" for i in range(200))
    page = _page(f'<div class="wrap"><span>Saldo</span><div class="huge">{huge}</div></div>')
    plain = prune_dom(page, field_hints=LABEL, max_chars=MAX)
    pruned = prune_dom(page, field_hints=LABEL, label_hints=LABEL, max_chars=MAX)
    assert len(pruned.html) - len(plain.html) <= MAX // 4 + 200


def test_protection_works_in_every_profile_when_the_page_is_deep_and_repetitive() -> None:
    """The collapse of repeated siblings (profile 3 keeps one) must not eat the value span."""
    spans = "".join(f'<span class="s">item {i}</span>' for i in range(30))
    block = f'<div class="g"><span class="s">Saldo</span><span class="s">R$ 1.234,56</span>{spans}</div>'
    pruned = prune_dom(_page(block, before=80, after=80), field_hints=LABEL, label_hints=LABEL, max_chars=MAX)
    assert "R$ 1.234,56" in pruned.html


def test_label_in_an_attribute_protects_its_neighbour() -> None:
    block = '<div class="p"><span aria-label="Saldo atual"></span><span class="v">R$ 1.234,56</span></div>'
    pruned = prune_dom(_page(block), field_hints=LABEL, label_hints=LABEL, max_chars=MAX)
    assert "R$ 1.234,56" in pruned.html


def test_hidden_neighbours_are_ignored() -> None:
    block = '<div class="p"><span>Saldo</span><span hidden>R$ 9,99 stale</span><span class="v">R$ 1.234,56</span></div>'
    pruned = prune_dom(_page(block), field_hints=LABEL, label_hints=LABEL, max_chars=MAX)
    assert "R$ 1.234,56" in pruned.html and "stale" not in pruned.html
