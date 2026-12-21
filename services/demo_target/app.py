"""demo-target: fictional store with two layout versions (v1/v2) to trigger predictable breakages.

It has NO authentication on the /admin endpoints: it is a lab target, expose it only on localhost
or on the private docker-compose network.

The /login -> /account -> /account/statement flow simulates a site behind a login (fixed, fictitious credentials shown
on the login page itself; a session cookie). Only the statement page has layouts v1/v2.
"""

import math
import os
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Final, Literal
from urllib.parse import parse_qs

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import BaseModel, ConfigDict, Field, field_validator

TEMPLATES_DIR: Final = Path(__file__).parent / "templates"
Layout = Literal["v1", "v2"]
MAX_ROTATE_EVERY_S: Final = 86400
MIN_ROTATE_EVERY_S: Final = 10
SESSION_COOKIE: Final = "demo_session"
DEMO_USER: Final = "demo"  # fictitious, published on the login page on purpose
DEMO_PASSWORD: Final = "demo1234"  # noqa: S105 - fictitious lab credential
MAX_LOGIN_BODY: Final = 4096


class ConfigError(ValueError):
    """Invalid startup configuration (fail fast)."""


def validate_rotation_interval(every_s: int) -> int:
    """Accept 0 (off) or MIN_ROTATE_EVERY_S..MAX_ROTATE_EVERY_S seconds."""
    if every_s != 0 and not MIN_ROTATE_EVERY_S <= every_s <= MAX_ROTATE_EVERY_S:
        raise ValueError(f"every_s deve ser 0 ou entre {MIN_ROTATE_EVERY_S} e {MAX_ROTATE_EVERY_S}")
    return every_s


@dataclass(frozen=True)
class Product:
    id: int
    name: str
    description: str
    price: Decimal
    in_stock: bool
    category: str


PRODUCTS: Final[dict[int, Product]] = {
    1: Product(
        1,
        "Notebook Aurora 14",
        "Ultrafino de 14 polegadas, 16 GB de RAM e SSD de 512 GB.",
        Decimal("3499.90"),
        True,
        "Computadores",
    ),
    2: Product(
        2,
        "Mouse Vento Sem Fio",
        "Mouse ergonômico, 6 botões, bateria de 12 meses.",
        Decimal("129.90"),
        True,
        "Periféricos",
    ),
    3: Product(3, "Monitor Prisma 27", "Monitor IPS 27 polegadas QHD, 144 Hz.", Decimal("1899.00"), False, "Monitores"),
}


@dataclass(frozen=True)
class Installment:
    label: str
    due: str
    amount: Decimal


@dataclass(frozen=True)
class Statement:
    """Fictitious account statement shown behind the login."""

    limit: Decimal
    balance: Decimal
    investments: Decimal
    stale_balance: Decimal  # shown only by v2, hidden by a stylesheet rule (a decoy for healing)
    installments: tuple[Installment, ...]


STATEMENT: Final = Statement(
    limit=Decimal("5000.00"),
    balance=Decimal("1234.56"),
    investments=Decimal("8500.00"),
    stale_balance=Decimal("987.65"),
    installments=(
        Installment("Parcela 1/3", "10/01/2027", Decimal("100.00")),
        Installment("Parcela 2/3", "10/02/2027", Decimal("245.50")),
        Installment("Parcela 3/3", "10/03/2027", Decimal("310.75")),
    ),
)


def format_brl(value: Decimal) -> str:
    """3499.90 -> '3.499,90'."""
    integer, _, cents = f"{value:.2f}".partition(".")
    groups: list[str] = []
    while len(integer) > 3:
        groups.insert(0, integer[-3:])
        integer = integer[:-3]
    groups.insert(0, integer)
    return f"{'.'.join(groups)},{cents}"


class LayoutBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Layout


class ChaosBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    every_n: int = Field(default=2, ge=1, le=100, description="1 a cada N requisições a /product responde 503")


class RotationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    every_s: int = Field(ge=0, le=MAX_ROTATE_EVERY_S, description="0 desliga; senão alterna v1/v2 a cada N segundos")

    @field_validator("every_s")
    @classmethod
    def _zero_or_min(cls, value: int) -> int:
        return validate_rotation_interval(value)


class DemoState:
    """Global target state (lock-protected; the server handles requests on several threads)."""

    def __init__(self, layout: Layout = "v1", clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self.layout: Layout = layout  # base layout; the effective one comes from current_layout()
        self.rotate_every_s = 0
        self._rotation_start = 0.0
        self.chaos_enabled = False
        self.chaos_every_n = 2
        self._counter = 0
        self._sessions: set[str] = set()
        self._logins = 0

    def reset(self) -> None:
        with self._lock:
            self.layout, self.chaos_enabled, self.chaos_every_n, self._counter = "v1", False, 2, 0
            self.rotate_every_s = 0
            self._sessions.clear()
            self._logins = 0

    def open_session(self) -> str:
        """Counts a successful login and returns the new session token."""
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._sessions.add(token)
            self._logins += 1
        return token

    def has_session(self, token: str | None) -> bool:
        with self._lock:
            return token is not None and token in self._sessions

    def login_snapshot(self) -> dict[str, int]:
        with self._lock:
            return {"logins": self._logins, "sessions": len(self._sessions)}

    def _elapsed_cycles(self) -> int:
        return math.floor((self._clock() - self._rotation_start) / self.rotate_every_s)

    def _effective_layout(self) -> Layout:
        """Caller must hold the lock."""
        if self.rotate_every_s == 0 or self._elapsed_cycles() % 2 == 0:
            return self.layout
        return "v2" if self.layout == "v1" else "v1"

    def current_layout(self) -> Layout:
        with self._lock:
            return self._effective_layout()

    def set_layout(self, layout: Layout) -> None:
        """Sets the base layout; with rotation on, it also restarts the rotation clock."""
        with self._lock:
            self.layout = layout
            self._rotation_start = self._clock()

    def set_rotation(self, every_s: int) -> None:
        """0 disables; otherwise rotation starts now from the layout currently being served."""
        with self._lock:
            self.layout = self._effective_layout()
            self.rotate_every_s = every_s
            self._rotation_start = self._clock()

    def rotation_snapshot(self) -> dict[str, object]:
        with self._lock:
            enabled = self.rotate_every_s > 0
            next_in: float | None = None
            if enabled:
                elapsed = self._clock() - self._rotation_start
                next_in = (self._elapsed_cycles() + 1) * self.rotate_every_s - elapsed
            return {
                "every_s": self.rotate_every_s,
                "enabled": enabled,
                "current": self._effective_layout(),
                "next_switch_in_s": next_in,
            }

    def set_chaos(self, enabled: bool, every_n: int) -> None:
        with self._lock:
            self.chaos_enabled, self.chaos_every_n, self._counter = enabled, every_n, 0

    def should_fail(self) -> bool:
        with self._lock:
            if not self.chaos_enabled:
                return False
            self._counter += 1
            return self._counter % self.chaos_every_n == 0

    def chaos_snapshot(self) -> dict[str, object]:
        with self._lock:
            return {"enabled": self.chaos_enabled, "every_n": self.chaos_every_n}

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            chaos = {"enabled": self.chaos_enabled, "every_n": self.chaos_every_n}
            return {"version": self._effective_layout(), "chaos": chaos}


def rotation_from_env() -> int:
    """Reads DEMO_ROTATE_EVERY_S; garbage fails fast instead of being ignored."""
    raw = os.environ.get("DEMO_ROTATE_EVERY_S", "0").strip()
    try:
        return validate_rotation_interval(int(raw))
    except ValueError as exc:
        raise ConfigError(
            f"DEMO_ROTATE_EVERY_S invalid ({raw!r}): expected 0 or an integer "
            f"{MIN_ROTATE_EVERY_S}..{MAX_ROTATE_EVERY_S}"
        ) from exc


def create_app(initial_layout: Layout | None = None, clock: Callable[[], float] = time.monotonic) -> FastAPI:
    env_layout = os.environ.get("DEMO_LAYOUT", "v1")
    layout: Layout = initial_layout or ("v2" if env_layout == "v2" else "v1")
    state = DemoState(layout, clock)
    state.set_rotation(rotation_from_env())
    jinja = Environment(
        loader=FileSystemLoader(TEMPLATES_DIR),
        autoescape=select_autoescape(["html"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    app = FastAPI(title="selfheal demo-target", version="1.0.0")
    app.state.demo = state

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/product/{product_id}", response_class=HTMLResponse)
    def product(product_id: int) -> HTMLResponse:
        if state.should_fail():
            return HTMLResponse("<h1>503 Service Unavailable</h1>", status_code=503, headers={"Retry-After": "1"})
        item = PRODUCTS.get(product_id)
        if item is None:
            raise HTTPException(status_code=404, detail="produto não encontrado")
        current = state.current_layout()
        html = jinja.get_template(f"{current}/product.html").render(
            p=item,
            price=format_brl(item.price),
            others=[o for o in PRODUCTS.values() if o.id != item.id],
            format_brl=format_brl,
        )
        return HTMLResponse(html, headers={"x-layout-version": current, "cache-control": "no-store"})

    def render_page(template: str, **context: object) -> str:
        return jinja.get_template(template).render(**context)

    def login_page(error: str | None = None, status_code: int = 200) -> HTMLResponse:
        html = render_page("login.html", error=error, user=DEMO_USER, password=DEMO_PASSWORD)
        return HTMLResponse(html, status_code=status_code, headers={"cache-control": "no-store"})

    def login_redirect() -> RedirectResponse:
        return RedirectResponse("/login", status_code=303)

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request) -> Response:
        if state.has_session(request.cookies.get(SESSION_COOKIE)):
            return RedirectResponse("/account", status_code=303)
        return login_page()

    @app.post("/login")
    async def login(request: Request) -> Response:
        raw = await request.body()
        if len(raw) > MAX_LOGIN_BODY:
            return login_page("Requisição muito grande.", 413)
        form = parse_qs(raw.decode("utf-8", errors="replace"))
        user = form.get("username", [""])[0]
        password = form.get("password", [""])[0]
        valid = secrets.compare_digest(user.encode(), DEMO_USER.encode()) & secrets.compare_digest(
            password.encode(), DEMO_PASSWORD.encode()
        )
        if not valid:
            return login_page("Usuário ou senha inválidos.", 401)
        response = RedirectResponse("/account", status_code=303)
        response.set_cookie(SESSION_COOKIE, state.open_session(), httponly=True, samesite="lax")
        return response

    @app.get("/account", response_class=HTMLResponse)
    def account(request: Request) -> Response:
        if not state.has_session(request.cookies.get(SESSION_COOKIE)):
            return login_redirect()
        return HTMLResponse(render_page("account.html"), headers={"cache-control": "no-store"})

    @app.get("/account/statement", response_class=HTMLResponse)
    def statement(request: Request) -> Response:
        if not state.has_session(request.cookies.get(SESSION_COOKIE)):
            return login_redirect()
        current = state.current_layout()
        html = render_page(
            f"{current}/statement.html",
            s=STATEMENT,
            limit=format_brl(STATEMENT.limit),
            balance=format_brl(STATEMENT.balance),
            investments=format_brl(STATEMENT.investments),
            stale_balance=format_brl(STATEMENT.stale_balance),
            format_brl=format_brl,
        )
        return HTMLResponse(html, headers={"x-layout-version": current, "cache-control": "no-store"})

    @app.get("/admin/logins")
    def get_logins() -> dict[str, int]:
        return state.login_snapshot()

    @app.get("/admin/layout")
    def get_layout() -> dict[str, str]:
        return {"version": state.current_layout()}

    @app.post("/admin/layout")
    def set_layout(body: LayoutBody) -> dict[str, str]:
        state.set_layout(body.version)
        return {"version": state.current_layout()}

    @app.get("/admin/chaos")
    def get_chaos() -> dict[str, object]:
        return state.chaos_snapshot()

    @app.post("/admin/chaos")
    def set_chaos(body: ChaosBody) -> dict[str, object]:
        state.set_chaos(body.enabled, body.every_n)
        return state.chaos_snapshot()

    @app.get("/admin/rotation")
    def get_rotation() -> dict[str, object]:
        return state.rotation_snapshot()

    @app.post("/admin/rotation")
    def set_rotation(body: RotationBody) -> dict[str, object]:
        state.set_rotation(body.every_s)
        return state.rotation_snapshot()

    @app.post("/admin/reset")
    def reset() -> dict[str, object]:
        state.reset()
        return state.snapshot()

    @app.exception_handler(404)
    async def not_found(_: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"detail": getattr(exc, "detail", "not found")}, status_code=404)

    return app


app = create_app()
