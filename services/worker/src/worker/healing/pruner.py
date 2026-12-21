"""DOM pruning to reduce tokens sent to the LLM, without losing what matters for building selectors.

`prune_dom` is a pure function: removes noise (script, style, svg, comments, useless attributes, hidden elements),
collapses whitespace, truncates long texts, drops subtrees without text, limits depth/size and collapses repeated
lists. Keeps attributes useful for selectors (id, class, name, data-testid, aria-*, role, itemprop, short href).

Guarantee: a node whose text or attributes contain any of the ``field_hints`` is *protected*: it is never removed,
truncated, flattened or dropped by the size limits (see the property tests).

``label_hints`` (the ``expect.near_text`` label) additionally protect the label's NEIGHBOURHOOD, because the value
sits next to the label rather than inside it: the content inside the label's element and the adjacent siblings in the
smallest enclosing element that has other text (dl, table row, flat spans, card with a separate currency span, label
after the value). That extra protection is capped (``max_chars // 4`` overall, 500 characters per label match), so a
label repeated many times or a huge container cannot defeat the size limit. Without ``label_hints`` nothing changes.

``mask=True`` (snapshot jobs) masks personal data in the rendered DOM (see ``worker.healing.masking``). Matching and
the fingerprint always use the original content, so masking changes neither what is protected nor the fingerprint.

Fingerprint: sha256 of the tag structure + normalized classes (no text, no hash-like classes, runs of identical
siblings collapsed). Stable across pages of the same layout with different content; changes when the layout changes.
"""

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from bs4 import BeautifulSoup
from bs4.element import (
    CData,
    Comment,
    Declaration,
    Doctype,
    NavigableString,
    PageElement,
    ProcessingInstruction,
    Tag,
)

from worker.healing.heuristics import estimate_tokens, is_hash_like
from worker.healing.masking import mask_attribute, mask_text
from worker.scraper.converters import CURRENCY

REMOVED_TAGS: Final = frozenset(
    {"script", "style", "noscript", "svg", "iframe", "link", "meta", "template", "object", "embed", "canvas", "head"}
)
_VOID: Final = frozenset({"br", "hr", "img", "input", "wbr", "source", "track", "col", "area", "base", "param"})
_KEEP_SHORT: Final = frozenset({"id", "name", "role", "itemprop", "type", "for"})
_KEEP_VALUE: Final = frozenset({"content", "value", "datetime"})
_TRACKING_DATA: Final = re.compile(
    r"^data-(?:v-|reactid|react|emotion|styled|radix|headlessui|ga|gtm|track|analytics|pixel|event|amplitude|seg|hj|"
    r"tealium|optimizely|testing-library)",
    re.IGNORECASE,
)
_HIDDEN_STYLE: Final = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.IGNORECASE)
_WS: Final = re.compile(r"\s+")
_NON_CONTENT: Final = (Comment, Doctype, CData, ProcessingInstruction, Declaration)
_HARD_DEPTH: Final = 150  # protection against recursion in malicious HTML, even for protected nodes
_NEIGHBOUR_BUDGET_DIVISOR: Final = 4  # all label neighbourhoods together may use at most max_chars // 4 characters
_NEIGHBOUR_PER_MATCH: Final = 500  # characters protected around ONE label match
_NEIGHBOUR_SIBLINGS: Final = 3  # adjacent siblings protected on each side of the label, until one carries information
_NEIGHBOUR_DESCENT: Final = 3  # how deep to look inside a sibling that does not fit entirely


@dataclass(frozen=True)
class PrunedDom:
    html: str
    fingerprint: str
    bytes_before: int
    bytes_after: int
    tokens_before: int
    tokens_after: int
    protected_nodes: int
    trimmed: bool  # True if the size limit forced dropping unprotected content

    @property
    def reduction_ratio(self) -> float:
        """1 - tokens_after/tokens_before (0.0 when the input is empty)."""
        return round(1 - self.tokens_after / self.tokens_before, 4) if self.tokens_before else 0.0


@dataclass(frozen=True)
class _Profile:
    max_text: int
    max_repeat: int
    max_depth: int


_PROFILES: Final = (_Profile(160, 3, 12), _Profile(80, 2, 9), _Profile(40, 1, 6))


class _Node:
    __slots__ = ("attrs", "children", "direct", "has_text", "pinned", "protected", "tag")

    def __init__(self, tag: str, attrs: dict[str, str]) -> None:
        self.tag = tag
        self.attrs = attrs
        self.children: list[_Node | str] = []
        self.direct = False  # the node itself (text/attributes) matches a hint
        self.protected = False  # the node or some descendant matches
        self.has_text = False
        self.pinned = False  # the node's own strings are never cut nor trimmed (label neighbourhood)


def _norm(text: str) -> str:
    return _WS.sub(" ", text.replace("\xa0", " ")).strip()


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def is_hidden(tag: Tag) -> bool:
    attrs = tag.attrs
    if "hidden" in attrs or str(attrs.get("aria-hidden", "")).lower() == "true":
        return True
    style = attrs.get("style")
    if isinstance(style, str) and _HIDDEN_STYLE.search(style):
        return True
    return tag.name == "input" and str(attrs.get("type", "")).lower() == "hidden"


def _clean_attrs(tag: Tag, *, mask: bool = False) -> dict[str, str]:
    """Attributes worth keeping. ``mask=True`` masks each value BEFORE any cut or length filter: a truncated
    e-mail address would no longer be recognized, and its local part would reach the LLM."""
    out: dict[str, str] = {}
    for raw_name, raw_value in tag.attrs.items():
        name = raw_name.lower()
        value = _norm(" ".join(raw_value) if isinstance(raw_value, list) else str(raw_value))
        if mask and value:
            value = mask_attribute(name, value)
        if name == "itemscope":
            out[name] = ""
        elif not value:
            continue
        elif name == "class":
            out[name] = _cut(value, 160)
        elif name in _KEEP_SHORT or name.startswith("aria-"):
            out[name] = _cut(value, 80)
        elif name in _KEEP_VALUE:
            if len(value) <= 60:
                out[name] = value
        elif name == "href":
            if len(value) <= 60 and not value.lower().startswith(("javascript:", "data:")):
                out[name] = value
        elif name.startswith("data-") and not _TRACKING_DATA.match(name) and len(value) <= 60:
            out[name] = value
    return out


def _signature(tag: str, classes: str) -> str:
    kept = sorted({c.lower() for c in classes.split() if not is_hash_like(c)})
    return tag + "".join("." + c for c in kept)


def _visible_text(tag: Tag) -> str:
    parts: list[str] = []
    for string in tag.find_all(string=True):
        if isinstance(string, _NON_CONTENT) or string.find_parent(list(REMOVED_TAGS)) is not None:
            continue
        parts.append(str(string))
    return _norm(" ".join(parts))


def _live(node: PageElement) -> bool:
    """A tag that survives pruning (not removed, not hidden) or a text node that is content."""
    if isinstance(node, Tag):
        return node.name not in REMOVED_TAGS and not is_hidden(node)
    return isinstance(node, NavigableString) and not isinstance(node, _NON_CONTENT)


def _live_children(tag: Tag) -> list[PageElement]:
    return [c for c in tag.children if _live(c)]


def _text_size(node: PageElement, cap: int) -> int:
    """Characters of normalized text in the live subtree, counting stops once ``cap`` is exceeded."""
    total = 0
    stack: list[PageElement] = [node]
    while stack and total <= cap:
        current = stack.pop()
        if isinstance(current, Tag):
            stack.extend(reversed(_live_children(current)))
        elif _live(current):
            total += len(_norm(str(current)))
    return total


def _carries_information(node: PageElement) -> bool:
    """False for punctuation/currency-only blocks (``:``, ``R$``): the value is not (only) there."""
    text = node.get_text(" ") if isinstance(node, Tag) else str(node)
    return any(ch.isalnum() for ch in CURRENCY.sub(" ", text))


class _Neighbours:
    """Finds, with the real (bs4) tree, the elements to protect around each ``label_hints`` match."""

    def __init__(self, labels: Sequence[str], budget: int) -> None:
        self._labels = labels
        self._budget = budget
        self.forced: set[int] = set()  # id() of tags that must survive (kept like a matched node)
        self.pinned: set[int] = set()  # id() of tags whose own text strings must survive uncut

    def collect(self, root: Tag) -> None:
        stack: list[tuple[Tag, int]] = [(root, 0)]
        while stack and self._budget > 0:
            tag, depth = stack.pop()
            if self._matches(tag):
                self._protect_around(tag)
            if depth < _HARD_DEPTH:
                stack.extend((c, depth + 1) for c in reversed(_live_children(tag)) if isinstance(c, Tag))

    def _matches(self, tag: Tag) -> bool:
        own = " ".join(_norm(str(c)) for c in tag.children if _live(c) and isinstance(c, NavigableString))
        haystack = f"{own} {' '.join(_clean_attrs(tag).values())}".lower()
        return any(label in haystack for label in self._labels)

    def _protect_around(self, label: Tag) -> None:
        remaining = [min(_NEIGHBOUR_PER_MATCH, self._budget)]
        spent_from = remaining[0]
        for child in _live_children(label):  # a value written inside the label's own element
            self._keep(child, label, remaining, 0)
        branch: Tag = label
        parent = label.parent
        steps = 0
        while isinstance(parent, Tag) and steps < _HARD_DEPTH:
            siblings = [c for c in _live_children(parent) if c is branch or _text_size(c, 0) > 0]
            if any(c is not branch for c in siblings):
                self._keep_adjacent(parent, siblings, branch, remaining)
                break
            branch, parent, steps = parent, parent.parent, steps + 1
        self._budget -= spent_from - remaining[0]

    def _keep_adjacent(self, parent: Tag, siblings: list[PageElement], branch: Tag, remaining: list[int]) -> None:
        index = next(i for i, c in enumerate(siblings) if c is branch)
        for step in (-1, 1):
            position, kept = index + step, 0
            while 0 <= position < len(siblings) and kept < _NEIGHBOUR_SIBLINGS and remaining[0] > 0:
                neighbour = siblings[position]
                self._keep(neighbour, parent, remaining, 0)
                kept += 1
                if _carries_information(neighbour):
                    break
                position += step

    def _keep(self, node: PageElement, parent: Tag, remaining: list[int], depth: int) -> None:
        if not isinstance(node, Tag):
            size = len(_norm(str(node)))
            if 0 < size <= remaining[0]:
                self.pinned.add(id(parent))
                remaining[0] -= size
            return
        size = _text_size(node, remaining[0])
        if size <= remaining[0]:
            stack: list[Tag] = [node]
            while stack:  # the whole subtree fits: keep it entirely
                current = stack.pop()
                self.forced.add(id(current))
                self.pinned.add(id(current))
                stack.extend(c for c in _live_children(current) if isinstance(c, Tag))
            remaining[0] -= size
        elif depth < _NEIGHBOUR_DESCENT:  # too big: keep, greedily, what fits of its children
            before = remaining[0]
            for child in _live_children(node):
                self._keep(child, node, remaining, depth + 1)
            if remaining[0] < before:  # never keep an empty shell
                self.forced.add(id(node))


class _Builder:
    def __init__(
        self,
        hints: Sequence[str],
        profile: _Profile,
        *,
        mask: bool = False,
        forced: frozenset[int] = frozenset(),
        pinned: frozenset[int] = frozenset(),
    ) -> None:
        self._hints = tuple(h for h in (_norm(x).lower() for x in hints) if h)
        self._p = profile
        self._mask = mask
        self._forced = forced
        self._pinned = pinned
        self.protected_nodes = 0

    def _text(self, text: str) -> str:
        return mask_text(text) if self._mask else text

    def _cut_text(self, text: str, limit: int) -> str:
        """Mask first, truncate afterwards (see ``_clean_attrs``)."""
        return _cut(self._text(text), limit)

    def _output_attrs(self, tag: Tag, attrs: dict[str, str]) -> dict[str, str]:
        return _clean_attrs(tag, mask=True) if self._mask else attrs

    def _matches(self, text: str) -> bool:
        lowered = text.lower()
        return any(h in lowered for h in self._hints)

    def build(self, tag: Tag, depth: int) -> _Node | None:
        if tag.name in REMOVED_TAGS or is_hidden(tag):
            return None
        node = _Node(tag.name, _clean_attrs(tag))
        if depth >= _HARD_DEPTH:
            node.attrs = self._output_attrs(tag, node.attrs)
            node.children = [self._cut_text(_visible_text(tag), self._p.max_text)]
            node.has_text = bool(node.children[0])
            return node if node.has_text else None

        own_text: list[str] = []
        raw_children: list[_Node | str] = []
        for child in tag.children:
            if isinstance(child, Tag):
                built = self.build(child, depth + 1)
                if built is not None:
                    raw_children.append(built)
            elif isinstance(child, NavigableString) and not isinstance(child, _NON_CONTENT):
                text = _norm(str(child))
                if text:
                    own_text.append(text)
                    raw_children.append(text)

        node.direct = bool(self._hints) and (
            self._matches(" ".join(own_text)) or self._matches(" ".join(node.attrs.values()))
        )
        node.attrs = self._output_attrs(tag, node.attrs)  # after matching: hints are looked for in the ORIGINAL content
        node.pinned = id(tag) in self._pinned
        keep_whole = node.direct or node.pinned
        children: list[_Node | str] = [
            c if isinstance(c, _Node) else (self._text(c) if keep_whole else self._cut_text(c, self._p.max_text))
            for c in raw_children
        ]
        node.protected = (
            node.direct or id(tag) in self._forced or any(isinstance(c, _Node) and c.protected for c in children)
        )
        node.has_text = any(isinstance(c, str) or c.has_text for c in children)
        if node.direct:
            self.protected_nodes += 1
        if not node.has_text and not node.direct:
            return None

        if depth >= self._p.max_depth and not node.protected:
            node.children = [self._cut_text(_visible_text(tag), self._p.max_text)]
            return node
        node.children = self._cap_repeats(children)
        if tag.name in {"div", "span"} and not node.attrs and not node.protected and len(node.children) == 1:
            only = node.children[0]
            if isinstance(only, _Node):
                return only  # remove anonymous wrapper
        return node

    def _cap_repeats(self, children: list[_Node | str]) -> list[_Node | str]:
        out: list[_Node | str] = []
        i = 0
        while i < len(children):
            current = children[i]
            if not isinstance(current, _Node):
                out.append(current)
                i += 1
                continue
            sig = _signature(current.tag, current.attrs.get("class", ""))
            run: list[_Node] = []
            while i < len(children):
                nxt = children[i]
                if not isinstance(nxt, _Node) or _signature(nxt.tag, nxt.attrs.get("class", "")) != sig:
                    break
                run.append(nxt)
                i += 1
            kept = [n for k, n in enumerate(run) if k < self._p.max_repeat or n.protected]
            out.extend(kept)
            if len(run) > len(kept):
                out.append(f"[+{len(run) - len(kept)} similares]")
        return out


def _render(node: _Node | str, out: list[str]) -> None:
    if isinstance(node, str):
        out.append(node.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
        return
    attrs = "".join(
        f' {k}="{v.replace("&", "&amp;").replace(chr(34), "&quot;")}"' if v else f" {k}" for k, v in node.attrs.items()
    )
    if node.tag in _VOID:
        out.append(f"<{node.tag}{attrs}>")
        return
    out.append(f"<{node.tag}{attrs}>")
    for child in node.children:
        _render(child, out)
    out.append(f"</{node.tag}>")


def _rendered(node: _Node | str) -> str:
    parts: list[str] = []
    _render(node, parts)
    return "".join(parts)


def _trim(node: _Node, total: list[int], limit: int) -> None:
    """Drops unprotected content, from the end to the start, until it fits in `limit` characters."""
    for index in range(len(node.children) - 1, -1, -1):
        if total[0] <= limit:
            return
        child = node.children[index]
        if isinstance(child, _Node) and child.protected:
            _trim(child, total, limit)
        elif not (node.direct or node.pinned) or isinstance(child, _Node):
            total[0] -= len(_rendered(child))
            del node.children[index]


def _fingerprint(root: Tag) -> str:
    def sig(tag: Tag, depth: int) -> str:
        classes = tag.attrs.get("class", "")
        text = " ".join(classes) if isinstance(classes, list) else str(classes)
        head = _signature(tag.name, text)
        if depth >= 60:
            return head
        parts: list[str] = []
        for child in tag.children:
            if isinstance(child, Tag) and child.name not in REMOVED_TAGS and not is_hidden(child):
                part = sig(child, depth + 1)
                if not parts or parts[-1] != part:  # a run of identical siblings becomes one
                    parts.append(part)
        return f"{head}[{','.join(parts)}]" if parts else head

    return hashlib.sha256(sig(root, 0).encode()).hexdigest()


def compute_fingerprint(html: str) -> str:
    """Only the layout's structural fingerprint (same value as `prune_dom(html).fingerprint`)."""
    soup = BeautifulSoup(html, "lxml")
    root = soup.body or soup
    return _fingerprint(root if isinstance(root, Tag) else soup)


def prune_dom(
    html: str,
    *,
    field_hints: Sequence[str] = (),
    label_hints: Sequence[str] = (),
    max_chars: int = 12_000,
    mask: bool = False,
) -> PrunedDom:
    """Prunes `html` keeping the nodes that contain any of `field_hints` (expected values/names).

    ``label_hints``: labels whose neighbourhood (where the value sits) is protected too; ``mask``: mask personal data.
    """
    bytes_before = len(html.encode())
    tokens_before = estimate_tokens(html)
    soup = BeautifulSoup(html, "lxml")
    root = soup.body or soup
    fingerprint = _fingerprint(root if isinstance(root, Tag) else soup)

    labels = tuple(h for h in (_norm(x).lower() for x in label_hints) if h)
    neighbours = _Neighbours(labels, max_chars // _NEIGHBOUR_BUDGET_DIVISOR)
    if labels and isinstance(root, Tag):
        neighbours.collect(root)
    forced, pinned = frozenset(neighbours.forced), frozenset(neighbours.pinned)

    chosen: _Node | None = None
    builder = _Builder(field_hints, _PROFILES[0], mask=mask, forced=forced, pinned=pinned)
    for profile in _PROFILES:
        builder = _Builder(field_hints, profile, mask=mask, forced=forced, pinned=pinned)
        built = builder.build(root, 0) if isinstance(root, Tag) else None
        chosen = built
        if built is None or len(_rendered(built)) <= max_chars:
            break

    title = soup.title
    if chosen is None:
        chosen = _Node("body", {})
    if title is not None and (text := _norm(title.get_text())):
        title_node = _Node("title", {})
        title_node.children = [_cut(mask_text(text) if mask else text, 160)]
        chosen.children.insert(0, title_node)

    trimmed = False
    rendered = _rendered(chosen)
    if len(rendered) > max_chars:
        total = [len(rendered)]
        _trim(chosen, total, max_chars)
        rendered = _rendered(chosen)
        trimmed = True
    return PrunedDom(
        html=rendered,
        fingerprint=fingerprint,
        bytes_before=bytes_before,
        bytes_after=len(rendered.encode()),
        tokens_before=tokens_before,
        tokens_after=estimate_tokens(rendered),
        protected_nodes=builder.protected_nodes,
        trimmed=trimmed,
    )
