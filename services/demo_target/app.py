"""demo-target: fictional store with two layout versions (v1/v2) to trigger predictable breakages.

It has NO authentication on the /admin endpoints: it is a lab target, expose it only on localhost
or on the private docker-compose network.
"""

import os
import threading
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Final, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import BaseModel, ConfigDict, Field

TEMPLATES_DIR: Final = Path(__file__).parent / "templates"
Layout = Literal["v1", "v2"]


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


class DemoState:
    """Global target state (lock-protected; the server handles requests on several threads)."""

    def __init__(self, layout: Layout = "v1") -> None:
        self._lock = threading.Lock()
        self.layout: Layout = layout
        self.chaos_enabled = False
        self.chaos_every_n = 2
        self._counter = 0

    def reset(self) -> None:
        with self._lock:
            self.layout, self.chaos_enabled, self.chaos_every_n, self._counter = "v1", False, 2, 0

    def set_layout(self, layout: Layout) -> None:
        with self._lock:
            self.layout = layout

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
            return {"version": self.layout, "chaos": {"enabled": self.chaos_enabled, "every_n": self.chaos_every_n}}


def create_app(initial_layout: Layout | None = None) -> FastAPI:
    env_layout = os.environ.get("DEMO_LAYOUT", "v1")
    layout: Layout = initial_layout or ("v2" if env_layout == "v2" else "v1")
    state = DemoState(layout)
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
        current = state.layout
        html = jinja.get_template(f"{current}/product.html").render(
            p=item,
            price=format_brl(item.price),
            others=[o for o in PRODUCTS.values() if o.id != item.id],
            format_brl=format_brl,
        )
        return HTMLResponse(html, headers={"x-layout-version": current, "cache-control": "no-store"})

    @app.get("/admin/layout")
    def get_layout() -> dict[str, str]:
        return {"version": state.layout}

    @app.post("/admin/layout")
    def set_layout(body: LayoutBody) -> dict[str, str]:
        state.set_layout(body.version)
        return {"version": state.layout}

    @app.get("/admin/chaos")
    def get_chaos() -> dict[str, object]:
        return state.chaos_snapshot()

    @app.post("/admin/chaos")
    def set_chaos(body: ChaosBody) -> dict[str, object]:
        state.set_chaos(body.enabled, body.every_n)
        return state.chaos_snapshot()

    @app.post("/admin/reset")
    def reset() -> dict[str, object]:
        state.reset()
        return state.snapshot()

    @app.exception_handler(404)
    async def not_found(_: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"detail": getattr(exc, "detail", "not found")}, status_code=404)

    return app


app = create_app()
