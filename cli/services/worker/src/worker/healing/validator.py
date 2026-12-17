"""Validação determinística (sem IA, sem rede) de um seletor proposto, executada no DOM COMPLETO.

Um seletor só é promovido se TODAS as condições valem:
  1. é CSS válido e não é frágil (classes hash-like, nth-* profundo, caminho longo, baseado em texto, lista);
  2. casa EXATAMENTE 1 elemento;
  3. o elemento é visível, não é html/body e não carrega texto demais;
  4. o texto converte para o tipo do spec e passa na validação Pydantic (mesma lógica do extractor);
  5. cross-check: o texto do elemento aparece no texto visível da página.
O parser é o mesmo do extractor (html.parser): o que valida aqui extrai igual em produção.
"""

import re
from dataclasses import dataclass

from bs4 import BeautifulSoup
from bs4.element import Tag
from selfheal_contracts import ExtractionSpec, FieldSpec

from worker.errors import SelectorBrokenError
from worker.healing.heuristics import is_hash_like
from worker.healing.pruner import REMOVED_TAGS, is_hidden
from worker.scraper.converters import normalize_text
from worker.scraper.extractor import extract

MAX_ELEMENT_TEXT = 500
MAX_COMPOUNDS = 5
MAX_SELECTOR_LENGTH = 300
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


def snippet(text: str, limit: int = 40) -> str:
    """Trecho de texto da página seguro para citar em mensagens de feedback (conteúdo NÃO confiável)."""
    cleaned = "".join(ch if ch.isprintable() else " " for ch in normalize_text(text))
    cleaned = cleaned.replace('"', "'").replace("`", "'")
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


def split_compounds(selector: str) -> list[str]:
    """Divide em compostos por combinadores (espaço, >, +, ~) ignorando colchetes, parênteses e aspas."""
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
    """Motivos pelos quais o seletor tende a quebrar de novo (vazio = estável)."""
    reasons: list[str] = []
    bare = _QUOTED.sub('""', selector)
    if "," in bare:
        reasons.append("não use listas de seletores (vírgula): proponha um único seletor")
    hashed = [t for t in _CLASS.findall(bare) + _ID.findall(bare) if is_hash_like(t)]
    if hashed:
        reasons.append(
            f"usa classe/id gerado por build ({', '.join(sorted(set(hashed)))}), que muda a cada deploy; "
            "prefira id, data-testid, itemprop, aria-*, role ou classes semânticas"
        )
    compounds = split_compounds(bare)
    nth = len(_NTH.findall(bare))
    if nth and (len(compounds) > 3 or nth > 1):
        reasons.append("usa :nth-child/:nth-of-type em seletor profundo; posições mudam com qualquer ajuste de layout")
    if len(compounds) > MAX_COMPOUNDS:
        reasons.append(
            f"caminho longo demais ({len(compounds)} níveis, máximo {MAX_COMPOUNDS}); use um atributo estável"
        )
    if _TEXT_PSEUDO.search(bare):
        reasons.append("não use :contains()/texto no seletor: ele depende do próprio valor que se quer extrair")
    return reasons


def _invisible(node: Tag) -> bool:
    return node.name in REMOVED_TAGS or node.name in {"title"} or is_hidden(node)


def _is_visible(element: Tag) -> bool:
    return not any(isinstance(n, Tag) and n.name != "[document]" and _invisible(n) for n in (element, *element.parents))


def _visible_page_text(soup: BeautifulSoup) -> str:
    parts: list[str] = []
    for string in soup.find_all(string=True):
        parent = string.parent
        if type(string).__name__ != "NavigableString" or parent is None or not _is_visible(parent):
            continue
        parts.append(str(string))
    return normalize_text(" ".join(parts))


def validate_selector(html: str, field: FieldSpec, selector: str, *, strategy: str = "css") -> ValidationResult:
    if strategy != "css":
        return ValidationResult.invalid("somente seletores CSS são suportados (strategy='css')")
    selector = selector.strip()
    if not selector or len(selector) > MAX_SELECTOR_LENGTH:
        return ValidationResult.invalid(f"seletor vazio ou maior que {MAX_SELECTOR_LENGTH} caracteres")

    soup = BeautifulSoup(html, "html.parser")
    try:
        matches = soup.select(selector)
    except Exception as exc:  # soupsieve.SelectorSyntaxError e afins
        return ValidationResult.invalid(f"seletor CSS inválido: {str(exc).splitlines()[0]}")

    reasons = check_fragility(selector)
    count = len(matches)
    if count == 0:
        reasons.append("casou 0 elementos no DOM completo: verifique tags, atributos e classes realmente presentes")
    elif count > 1:
        reasons.append(
            f"casou {count} elementos; precisa casar EXATAMENTE 1. Torne-o mais específico "
            "(id, data-testid, itemprop, aria-label, role)"
        )
    if count != 1:
        return ValidationResult.invalid(*reasons, match_count=count)

    element = matches[0]
    text = normalize_text(element.get_text(" "))
    if element.name in _BAD_TAGS:
        reasons.append(f"selecionou <{element.name}>, que contém a página inteira")
    elif not _is_visible(element):
        reasons.append("o elemento é oculto (hidden, display:none, aria-hidden, script/style) e não é o valor exibido")
    elif not text:
        reasons.append("o elemento casado não tem texto")
    elif len(text) > MAX_ELEMENT_TEXT:
        reasons.append(
            f"o elemento tem {len(text)} caracteres (máximo {MAX_ELEMENT_TEXT}): selecione o elemento mais interno "
            "que contém SOMENTE o valor"
        )
    if reasons:
        return ValidationResult.invalid(*reasons, match_count=count)

    try:
        outcome = extract(
            html, ExtractionSpec(fields=[field.model_copy(update={"required": True})]), {field.name: selector}
        )
    except SelectorBrokenError as exc:
        detail = exc.failures[0].detail if exc.failures else "valor inválido"
        return ValidationResult.invalid(
            f'o texto do elemento ("{snippet(text)}") não é um valor válido do tipo {field.type.value}: {detail}',
            match_count=count,
        )
    if text not in _visible_page_text(soup):
        return ValidationResult.invalid(
            "cross-check falhou: o texto do elemento não aparece no texto visível", match_count=1
        )
    return ValidationResult(ok=True, value=outcome.data.get(field.name), match_count=1)
