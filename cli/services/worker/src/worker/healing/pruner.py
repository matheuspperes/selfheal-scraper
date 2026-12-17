"""Poda de DOM para reduzir tokens enviados ao LLM, sem perder o que importa para criar seletores.

`prune_dom` é uma função pura: remove ruído (script, style, svg, comentários, atributos inúteis, elementos ocultos),
colapsa espaços, trunca textos longos, descarta subárvores sem texto, limita profundidade/tamanho e colapsa listas
repetidas. Preserva atributos úteis para seletores (id, class, name, data-testid, aria-*, role, itemprop, href curto).

Garantia: um nó cujo texto ou atributos contenham algum dos ``field_hints`` é *protegido*: nunca é removido, nem
truncado, nem achatado, nem descartado pelos limites de tamanho (veja os testes de propriedade).

Fingerprint: sha256 da estrutura de tags + classes normalizadas (sem texto, sem classes hash-like, runs de irmãos
idênticos colapsados). É estável entre páginas do mesmo layout com conteúdo diferente e muda quando o layout muda.
"""

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from bs4 import BeautifulSoup
from bs4.element import CData, Comment, Declaration, Doctype, NavigableString, ProcessingInstruction, Tag

from worker.healing.heuristics import estimate_tokens, is_hash_like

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
_HARD_DEPTH: Final = 150  # proteção contra recursão em HTML malicioso, mesmo para nós protegidos


@dataclass(frozen=True)
class PrunedDom:
    html: str
    fingerprint: str
    bytes_before: int
    bytes_after: int
    tokens_before: int
    tokens_after: int
    protected_nodes: int
    trimmed: bool  # True se o limite de tamanho forçou descarte de conteúdo não protegido

    @property
    def reduction_ratio(self) -> float:
        """1 - tokens_depois/tokens_antes (0.0 quando a entrada é vazia)."""
        return round(1 - self.tokens_after / self.tokens_before, 4) if self.tokens_before else 0.0


@dataclass(frozen=True)
class _Profile:
    max_text: int
    max_repeat: int
    max_depth: int


_PROFILES: Final = (_Profile(160, 3, 12), _Profile(80, 2, 9), _Profile(40, 1, 6))


class _Node:
    __slots__ = ("attrs", "children", "direct", "has_text", "protected", "tag")

    def __init__(self, tag: str, attrs: dict[str, str]) -> None:
        self.tag = tag
        self.attrs = attrs
        self.children: list[_Node | str] = []
        self.direct = False  # o próprio nó (texto/atributos) casa com um hint
        self.protected = False  # o nó ou algum descendente casa
        self.has_text = False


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


def _clean_attrs(tag: Tag) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw_name, raw_value in tag.attrs.items():
        name = raw_name.lower()
        value = _norm(" ".join(raw_value) if isinstance(raw_value, list) else str(raw_value))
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


class _Builder:
    def __init__(self, hints: Sequence[str], profile: _Profile) -> None:
        self._hints = tuple(h for h in (_norm(x).lower() for x in hints) if h)
        self._p = profile
        self.protected_nodes = 0

    def _matches(self, text: str) -> bool:
        lowered = text.lower()
        return any(h in lowered for h in self._hints)

    def build(self, tag: Tag, depth: int) -> _Node | None:
        if tag.name in REMOVED_TAGS or is_hidden(tag):
            return None
        node = _Node(tag.name, _clean_attrs(tag))
        if depth >= _HARD_DEPTH:
            node.children = [_cut(_visible_text(tag), self._p.max_text)]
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
        children: list[_Node | str] = [
            c if isinstance(c, _Node) or node.direct else _cut(c, self._p.max_text) for c in raw_children
        ]
        node.protected = node.direct or any(isinstance(c, _Node) and c.protected for c in children)
        node.has_text = any(isinstance(c, str) or c.has_text for c in children)
        if node.direct:
            self.protected_nodes += 1
        if not node.has_text and not node.direct:
            return None

        if depth >= self._p.max_depth and not node.protected:
            node.children = [_cut(_visible_text(tag), self._p.max_text)]
            return node
        node.children = self._cap_repeats(children)
        if tag.name in {"div", "span"} and not node.attrs and not node.protected and len(node.children) == 1:
            only = node.children[0]
            if isinstance(only, _Node):
                return only  # remove wrapper anônimo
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
    """Descarta, do fim para o começo, conteúdo NÃO protegido até caber em `limit` caracteres."""
    for index in range(len(node.children) - 1, -1, -1):
        if total[0] <= limit:
            return
        child = node.children[index]
        if isinstance(child, _Node) and child.protected:
            _trim(child, total, limit)
        elif not node.direct or isinstance(child, _Node):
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
                if not parts or parts[-1] != part:  # run de irmãos idênticos vira um só
                    parts.append(part)
        return f"{head}[{','.join(parts)}]" if parts else head

    return hashlib.sha256(sig(root, 0).encode()).hexdigest()


def compute_fingerprint(html: str) -> str:
    """Só o fingerprint estrutural do layout (mesmo valor que `prune_dom(html).fingerprint`)."""
    soup = BeautifulSoup(html, "lxml")
    root = soup.body or soup
    return _fingerprint(root if isinstance(root, Tag) else soup)


def prune_dom(html: str, *, field_hints: Sequence[str] = (), max_chars: int = 12_000) -> PrunedDom:
    """Poda `html` preservando os nós que contêm algum de `field_hints` (valores/nomes esperados)."""
    bytes_before = len(html.encode())
    tokens_before = estimate_tokens(html)
    soup = BeautifulSoup(html, "lxml")
    root = soup.body or soup
    fingerprint = _fingerprint(root if isinstance(root, Tag) else soup)

    chosen: _Node | None = None
    builder = _Builder(field_hints, _PROFILES[0])
    for profile in _PROFILES:
        builder = _Builder(field_hints, profile)
        built = builder.build(root, 0) if isinstance(root, Tag) else None
        chosen = built
        if built is None or len(_rendered(built)) <= max_chars:
            break

    title = soup.title
    if chosen is None:
        chosen = _Node("body", {})
    if title is not None and (text := _norm(title.get_text())):
        title_node = _Node("title", {})
        title_node.children = [_cut(text, 160)]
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
