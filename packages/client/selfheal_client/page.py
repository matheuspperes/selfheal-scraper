"""The page side of the client: what is needed from a Playwright ``Page`` (a structural protocol), serialization of
the page into the HTML that gets submitted, and the checks of a selector on the LIVE page.

Playwright is never imported at module level for typing: any object with these members works (the real synchronous
``playwright.sync_api.Page`` does).
"""

import time
from collections.abc import Callable
from typing import Any, Final, Protocol
from urllib.parse import urlsplit

from selfheal_contracts import matches_pattern

from selfheal_client.errors import ConfigurationError, SnapshotCaptureError

try:  # Playwright is the caller's dependency: its errors are only recognised when it is installed
    from playwright.sync_api import Error as _PlaywrightError

    PAGE_ERRORS: tuple[type[BaseException], ...] = (_PlaywrightError,)
except ImportError:  # pragma: no cover - exercised only where Playwright is absent
    PAGE_ERRORS = ()

MAX_URL_LENGTH: Final = 2048


class LocatorLike(Protocol):
    def count(self) -> int: ...

    def inner_text(self) -> str: ...

    def is_visible(self) -> bool: ...


class PageLike(Protocol):
    """The subset of the synchronous Playwright ``Page`` the client uses."""

    @property
    def url(self) -> str: ...

    def evaluate(self, expression: str) -> Any: ...

    def locator(self, selector: str) -> LocatorLike: ...


# Runs inside the page. It never touches the live DOM: it serializes a detached clone.
#  - script/style/svg/noscript/template keep their element (removing it would shift :nth-child) but lose their content;
#  - data: URIs are blanked in attributes (and url(data:...) in inline styles); password values are blanked;
#  - comments are dropped (they do not take part in :nth-child either);
#  - an element hidden by CSS (computed display:none / visibility:hidden), which the worker could not tell from inline
#    markup, gets aria-hidden="true" in the clone, so the worker's validator and pruner treat it as hidden. The first
#    hidden element of a subtree is marked; its descendants inherit the hiding and are not styled-checked again.
SERIALIZE_JS: Final = r"""() => {
  const EMPTY = new Set(['script', 'style', 'svg', 'noscript', 'template']);
  const NO_STYLE_CHECK = new Set(['script', 'style', 'template', 'noscript', 'title', 'meta', 'link', 'base']);
  const DATA_URI = /^\s*data:/i;
  const SRCSET_DATA = /(^|,)\s*data:/i;
  const STYLE_DATA = /url\(\s*(['"]?)\s*data:[^)]*\)/gi;
  const root = document.documentElement;
  const clone = root.cloneNode(true);
  const stack = [[root, clone, false]];
  while (stack.length > 0) {
    const [live, copy, underHidden] = stack.pop();
    const name = live.localName;
    for (const attr of Array.from(copy.attributes)) {
      if (attr.name === 'style') {
        const cleaned = attr.value.replace(STYLE_DATA, 'url()');
        if (cleaned !== attr.value) copy.setAttribute('style', cleaned);
      } else if (DATA_URI.test(attr.value) || (attr.name === 'srcset' && SRCSET_DATA.test(attr.value))) {
        copy.setAttribute(attr.name, '');
      }
    }
    if (name === 'input' && live.type === 'password' && copy.hasAttribute('value')) copy.setAttribute('value', '');
    for (const node of Array.from(copy.childNodes)) {
      if (node.nodeType === 8) copy.removeChild(node);
    }
    if (EMPTY.has(name)) {
      if (name === 'template') copy.content.replaceChildren();
      copy.replaceChildren();
      continue;
    }
    let hidden = underHidden || name === 'head';
    if (!hidden && !NO_STYLE_CHECK.has(name)) {
      const style = getComputedStyle(live);
      if (style.display === 'none' || style.visibility === 'hidden') {
        copy.setAttribute('aria-hidden', 'true');
        hidden = true;
      }
    }
    for (let i = live.children.length - 1; i >= 0; i--) stack.push([live.children[i], copy.children[i], hidden]);
  }
  const doctype = document.doctype ? new XMLSerializer().serializeToString(document.doctype) : '';
  return doctype + clone.outerHTML;
}"""


def capture_html(page: PageLike) -> str:
    """The page as the HTML to submit. The live page is not modified."""
    try:
        html = page.evaluate(SERIALIZE_JS)
    except PAGE_ERRORS as exc:
        raise SnapshotCaptureError(f"could not serialize the page ({type(exc).__name__})") from None
    if not isinstance(html, str) or not html.strip():
        raise SnapshotCaptureError("the page produced no HTML")
    return html


def submitted_url(page_url: str) -> tuple[str, str]:
    """``(url, domain)`` to submit: query, fragment and userinfo are removed, only http(s) is accepted."""
    parts = urlsplit(page_url)
    host = parts.hostname
    if parts.scheme not in ("http", "https") or not host:
        raise ConfigurationError("the page URL is not an http(s) URL (is the page loaded?)")
    try:
        port = parts.port
    except ValueError:
        raise ConfigurationError("the page URL has an invalid port") from None
    shown = f"[{host}]" if ":" in host else host
    netloc = f"{shown}:{port}" if port else shown
    url = f"{parts.scheme}://{netloc}{parts.path}"
    if len(url) > MAX_URL_LENGTH:
        raise ConfigurationError(f"the page URL is longer than {MAX_URL_LENGTH} characters")
    return url, host.lower()


def normalize_text(text: str) -> str:
    return " ".join(text.split())


class LiveReader:
    """Reads the page on the caller's own session: waits briefly for a selector to resolve to exactly one element."""

    def __init__(
        self,
        page: PageLike,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._page = page
        self._sleep = sleep
        self._clock = clock

    def count(self, selector: str) -> int | None:
        """Number of matches, or None when the page rejects the selector (invalid CSS, navigation in progress)."""
        try:
            return self._page.locator(selector).count()
        except PAGE_ERRORS:
            return None

    def read(self, selector: str, pattern: str | None, wait_s: float, poll_s: float = 0.1) -> str | None:
        """Text of the single element ``selector`` matches, or None if it does not resolve within ``wait_s``.

        Resolving means: exactly one match, non-empty text and, when ``pattern`` is given, a text that matches it.
        """
        deadline = self._clock() + wait_s
        while True:
            text = self._read_once(selector, pattern)
            if text is not None:
                return text
            if self._clock() >= deadline:
                return None
            self._sleep(poll_s)

    def _read_once(self, selector: str, pattern: str | None) -> str | None:
        if self.count(selector) != 1:
            return None
        locator = self._page.locator(selector)
        try:
            if not locator.is_visible():  # hidden by CSS: not a value anyone sees
                return None
            text = normalize_text(locator.inner_text())
        except PAGE_ERRORS:
            return None
        if not text or (pattern is not None and not matches_pattern(pattern, text)):
            return None
        return text
