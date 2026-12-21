"""Deterministic validation (no AI, no network) of a proposed selector, run on the FULL DOM.

A selector is only promoted if ALL conditions hold:
  1. it is valid CSS and not fragile (hash-like classes, deep nth-*, long path, text-based, list);
  2. it matches EXACTLY 1 element;
  3. the element is visible, is not html/body and does not carry too much text;
  4. the text matches ``expect.pattern`` (if set), converts to the spec's type and passes Pydantic validation
     (same logic as the extractor, which is called here);
  5. ``expect.near_text`` (if set) is the label next to the element (see ``near_text_reason``);
  6. cross-check: the element's text appears in the page's visible text.
The parser is the extractor's (html.parser): what validates here extracts the same in production.
"""

import re
from dataclasses import dataclass

from bs4 import BeautifulSoup
from bs4.element import NavigableString, PageElement, Tag
from selfheal_contracts import ExtractionSpec, FieldSpec, matches_pattern

from worker.errors import SelectorBrokenError
from worker.healing.heuristics import is_hash_like
from worker.healing.masking import mask_text
from worker.healing.pruner import REMOVED_TAGS, is_hidden
from worker.scraper.converters import CURRENCY, normalize_text
from worker.scraper.extractor import extract

MAX_ELEMENT_TEXT = 500
MAX_COMPOUNDS = 5
MAX_SELECTOR_LENGTH = 300
MAX_AMBIGUITY_CANDIDATES = 20
_QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'")
_CLASS = re.compile(r"\.(-?[_a-zA-Z][\w-]*)")
_ID = re.compile(r"#(-?[_a-zA-Z][\w-]*)")
_NTH = re.compile(r":nth-(?:last-)?(?:child|of-type)\(", re.IGNORECASE)
_TEXT_PSEUDO = re.compile(r":(?:-soup-contains(?:-own)?|contains)\(", re.IGNORECASE)
_BAD_TAGS = frozenset({"html", "body", "head"})


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    value: str | int | bool | None = None
    reasons: tuple[str, ...] = ()
    match_count: int = 0

    @staticmethod
    def invalid(*reasons: str, match_count: int = 0) -> "ValidationResult":
        return ValidationResult(ok=False, reasons=tuple(reasons), match_count=match_count)


def snippet(text: str, limit: int = 40, *, mask: bool = False) -> str:
    """Page text excerpt safe to quote in feedback messages (UNTRUSTED content); ``mask`` hides personal data."""
    cleaned = "".join(ch if ch.isprintable() else " " for ch in normalize_text(text))
    if mask:
        cleaned = mask_text(cleaned)
    cleaned = cleaned.replace('"', "'").replace("`", "'")
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


def split_compounds(selector: str) -> list[str]:
    """Splits into compounds by combinators (space, >, +, ~) ignoring brackets, parentheses and quotes."""
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    quote = ""
    for ch in selector:
        if quote:
            current.append(ch)
            quote = "" if ch == quote else quote
            continue
        if ch in "\"'":
            quote = ch
        elif ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
        if depth == 0 and (ch.isspace() or ch in ">+~"):
            if current:
                parts.append("".join(current))
                current = []
            continue
        current.append(ch)
    if current:
        parts.append("".join(current))
    return parts


def check_fragility(selector: str) -> list[str]:
    """Reasons why the selector is likely to break again (empty = stable)."""
    reasons: list[str] = []
    bare = _QUOTED.sub('""', selector)
    if "," in bare:
        reasons.append("do not use selector lists (commas): propose a single selector")
    hashed = [t for t in _CLASS.findall(bare) + _ID.findall(bare) if is_hash_like(t)]
    if hashed:
        reasons.append(
            f"uses a build-generated class/id ({', '.join(sorted(set(hashed)))}), which changes on every deploy; "
            "prefer id, data-testid, itemprop, aria-*, role or semantic classes"
        )
    compounds = split_compounds(bare)
    nth = len(_NTH.findall(bare))
    if nth and (len(compounds) > 3 or nth > 1):
        reasons.append("uses :nth-child/:nth-of-type in a deep selector; positions change with any layout tweak")
    if len(compounds) > MAX_COMPOUNDS:
        reasons.append(f"path too long ({len(compounds)} levels, maximum {MAX_COMPOUNDS}); use a stable attribute")
    if _TEXT_PSEUDO.search(bare):
        reasons.append("do not use :contains()/text in the selector: it depends on the very value being extracted")
    return reasons


def _invisible(node: Tag) -> bool:
    return node.name in REMOVED_TAGS or node.name in {"title"} or is_hidden(node)


def _is_visible(element: Tag) -> bool:
    return not any(isinstance(n, Tag) and n.name != "[document]" and _invisible(n) for n in (element, *element.parents))


def _is_visible_text_node(node: PageElement) -> bool:
    return type(node) is NavigableString and node.parent is not None and _is_visible(node.parent)


def _outside_texts(ancestor: Tag, element: Tag) -> tuple[list[str], list[str]]:
    """Normalized visible text blocks of ``ancestor`` outside ``element``: (before it, after it) in document order."""
    before: list[str] = []
    after: list[str] = []
    target = before
    for node in ancestor.descendants:
        if node is element:
            target = after
            continue
        if not _is_visible_text_node(node) or any(parent is element for parent in node.parents):
            continue
        if (text := normalize_text(str(node))) and _carries_label_information(text):
            target.append(text.casefold())
    return before, after


def _carries_label_information(text: str) -> bool:
    """False for blocks that are only punctuation/symbols or a currency marker (``:``, ``|``, ``R$``)."""
    return any(ch.isalnum() for ch in CURRENCY.sub(" ", text))


def near_text_reason(element: Tag, label: str, *, mask: bool = False) -> str | None:
    """Why ``label`` is not the label of ``element`` (None when it is). Visible text only, case-insensitive.

    Rule: climb from the element to the nearest ancestor that has visible text OUTSIDE the element (text inside
    the element itself never counts: the element must hold only the value). In that ancestor's outside text the
    label must be in the nearest text block that PRECEDES the element in document order; when nothing precedes
    it, in the nearest block that FOLLOWS it (label after the value). Hence in a ``<dl>``/table row/flat spans
    holding several label/value pairs, the label of another pair never matches.
    Blocks without label information (only punctuation/symbols such as ``:`` or ``|``, or a currency marker such as
    ``R$``) are ignored; an ancestor whose outside text is only such blocks is skipped. Blocks with digits count:
    another value between the label and the element makes the match fail. The match is "contains", so the label
    ``Saldo`` also accepts ``Saldo bloqueado``. Unsupported: a label split across tags (``Sal<b>do</b>``).
    """
    wanted = normalize_text(label).casefold()
    for ancestor in element.parents:
        if not isinstance(ancestor, Tag):
            break
        before, after = _outside_texts(ancestor, element)
        if before or after:
            nearest = before[-1] if before else after[0]
            if wanted in nearest:
                return None
            return (
                f'the label "{snippet(label)}" is not next to the element; '
                f'the nearest text is "{snippet(nearest, mask=mask)}"'
            )
    return f'the label "{snippet(label)}" was not found in the visible text around the element'


_POSITIONAL_ADVICE = (
    "if the repeated elements share the same tags and classes, have no distinguishing attribute and the description "
    "identifies the item, use one short :nth-child/:nth-of-type on the repeated container (at most 3 levels); "
    "a selector cannot test the label's text"
)


def _standalone_ok(element: Tag, field: FieldSpec) -> bool:
    """Would ``element`` pass the visibility, pattern and label checks on its own? (Hint only, never a decision.)"""
    text = normalize_text(element.get_text(" "))
    expect = field.expect
    if not text or expect is None or expect.near_text is None or not _is_visible(element):
        return False
    if expect.pattern is not None and not matches_pattern(expect.pattern, text):
        return False
    return near_text_reason(element, expect.near_text) is None


def ambiguity_advice(matches: list[Tag], field: FieldSpec) -> str:
    """Deterministic hint for a selector that matched several elements; it never picks one.

    Only the client-supplied label and integers are quoted: no page text, so it is safe with masking on.
    """
    near_text = field.expect.near_text if field.expect is not None else None
    if near_text is not None and len(matches) <= MAX_AMBIGUITY_CANDIDATES:
        passing = [index for index, element in enumerate(matches, start=1) if _standalone_ok(element, field)]
        if len(passing) == 1:
            return (
                f"match {passing[0]} of {len(matches)} (document order) is the one next to the label "
                f'"{snippet(near_text)}"; target it with a distinguishing attribute or, {_POSITIONAL_ADVICE}'
            )
    return _POSITIONAL_ADVICE


def _visible_page_text(soup: BeautifulSoup) -> str:
    parts: list[str] = []
    for string in soup.find_all(string=True):
        parent = string.parent
        if type(string).__name__ != "NavigableString" or parent is None or not _is_visible(parent):
            continue
        parts.append(str(string))
    return normalize_text(" ".join(parts))


def validate_selector(
    html: str, field: FieldSpec, selector: str, *, strategy: str = "css", mask: bool = False
) -> ValidationResult:
    """Validates on the full DOM. ``mask=True`` (snapshot jobs): reasons quote masked page excerpts only."""
    if strategy != "css":
        return ValidationResult.invalid("only CSS selectors are supported (strategy='css')")
    selector = selector.strip()
    if not selector or len(selector) > MAX_SELECTOR_LENGTH:
        return ValidationResult.invalid(f"empty selector or longer than {MAX_SELECTOR_LENGTH} characters")

    soup = BeautifulSoup(html, "html.parser")
    try:
        matches = soup.select(selector)
    except Exception as exc:  # soupsieve.SelectorSyntaxError and the like
        return ValidationResult.invalid(f"invalid CSS selector: {str(exc).splitlines()[0]}")

    reasons = check_fragility(selector)
    count = len(matches)
    if count == 0:
        reasons.append("matched 0 elements in the full DOM: check the tags, attributes and classes actually present")
    elif count > 1:
        reasons.append(
            f"matched {count} elements; it must match EXACTLY 1. Make it more specific "
            f"(id, data-testid, itemprop, aria-label, role); {ambiguity_advice(matches, field)}"
        )
    if count != 1:
        return ValidationResult.invalid(*reasons, match_count=count)

    element = matches[0]
    text = normalize_text(element.get_text(" "))
    if element.name in _BAD_TAGS:
        reasons.append(f"selected <{element.name}>, which contains the whole page")
    elif not _is_visible(element):
        reasons.append(
            "the element is hidden (hidden, display:none, aria-hidden, script/style) and is not the displayed value"
        )
    elif not text:
        reasons.append("the matched element has no text")
    elif len(text) > MAX_ELEMENT_TEXT:
        reasons.append(
            f"the element has {len(text)} characters (maximum {MAX_ELEMENT_TEXT}): select the innermost element "
            "that contains ONLY the value"
        )
    if reasons:
        return ValidationResult.invalid(*reasons, match_count=count)

    try:
        outcome = extract(
            html,
            ExtractionSpec(fields=[field.model_copy(update={"required": True})]),
            {field.name: selector},
            mask=mask,
        )
    except SelectorBrokenError as exc:
        detail = exc.failures[0].detail if exc.failures else "invalid value"
        return ValidationResult.invalid(
            f'the element text ("{snippet(text, mask=mask)}") is not accepted as a {field.type.value} value: {detail}',
            match_count=count,
        )
    near_text = field.expect.near_text if field.expect is not None else None
    if near_text is not None and (reason := near_text_reason(element, near_text, mask=mask)) is not None:
        return ValidationResult.invalid(reason, match_count=1)
    if text not in _visible_page_text(soup):
        return ValidationResult.invalid(
            "cross-check failed: the element text does not appear in the visible page text", match_count=1
        )
    return ValidationResult(ok=True, value=outcome.data.get(field.name), match_count=1)
