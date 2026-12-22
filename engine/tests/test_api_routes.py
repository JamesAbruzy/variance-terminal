"""Every HTTP route declares a pydantic response model (or is a body-less 204).

Why: money is a plain-notation STRING in JSON (DECISIONS D-006), but that is enforced only
inside the pydantic models. A route without a model response goes through FastAPI's default
``jsonable_encoder``, which turns a bare ``Decimal("0.00000001")`` into the float ``1e-08``
(and ``123456789.123456789123456789`` into ``123456789.12345679``), and datetimes lose their
"...123Z" format. Phase 2 adds market-data routes (books, candles), where a quick
``return [c.model_dump() for c in candles]`` would do exactly that.
"""

from __future__ import annotations

import importlib
import pkgutil
import typing
from decimal import Decimal
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI, Response
from fastapi.encoders import jsonable_encoder
from fastapi.routing import APIRoute, APIWebSocketRoute
from pydantic import BaseModel
from starlette.routing import BaseRoute, Route
from starlette.testclient import TestClient

import app.api
from app.core.config import Settings
from app.main import create_app


def _is_model_class(value: object) -> bool:
    return isinstance(value, type) and issubclass(value, BaseModel)


def route_problem(route: APIRoute) -> str | None:
    """Why ``route`` could send money as a JSON float, or None when it is safe."""
    # A plain Response with 204 has no body at all (login, logout).
    if route.response_class is Response and route.status_code == 204:
        return None
    model = route.response_model
    if _is_model_class(model):
        return None
    args = typing.get_args(model)
    if typing.get_origin(model) is list and len(args) == 1 and _is_model_class(args[0]):
        return None
    methods = ",".join(sorted(route.methods or ()))
    return (
        f"{methods} {route.path} has response_model={model!r}: declare a pydantic model "
        "(or list[Model]) as response_model, or response_class=Response with status 204"
    )


def _api_routers() -> list[tuple[str, APIRouter]]:
    """Every module-level router of every module in app.api (``router``, and any other, such
    as ``app.api.engine.kill_router``), found by walking the package, so a new module or router
    is checked without anyone remembering to add it here."""
    routers: list[tuple[str, APIRouter]] = []
    for info in pkgutil.iter_modules(app.api.__path__, prefix="app.api."):
        module = importlib.import_module(info.name)
        for value in vars(module).values():
            if isinstance(value, APIRouter):
                routers.append((info.name, value))
    return routers


def test_every_api_module_route_declares_a_model() -> None:
    routers = _api_routers()
    names = {name for name, _router in routers}
    assert {
        "app.api.auth",
        "app.api.health",
        "app.api.system",
        "app.api.venues",
        "app.api.market",
        "app.api.grids",
    } <= names
    checked = 0
    problems: list[str] = []
    for name, router in routers:
        for route in router.routes:
            if isinstance(route, APIRoute):
                checked += 1
                problem = route_problem(route)
                if problem is not None:
                    problems.append(f"{name}: {problem}")
    # login, logout, me, health, status, venues, the 5 market routes and the 6 grid routes
    assert checked >= 17
    assert problems == []


def _app_api_routes(routes: list[BaseRoute]) -> list[APIRoute]:
    """Every APIRoute of a built app, including those inside included routers.

    FastAPI 0.142 keeps an included router as one wrapper route (``_IncludedRouter``, with
    the real router in ``original_router``) instead of copying its routes into
    ``app.routes``. Any route type this does not recognise FAILS the test, so a FastAPI
    upgrade that changes this cannot make the check pass silently.
    """
    found: list[APIRoute] = []
    for route in routes:
        if isinstance(route, APIRoute):
            found.append(route)
        elif isinstance(route, APIWebSocketRoute):
            continue  # WebSocket messages are built from models in app.api.ws
        elif hasattr(route, "original_router"):
            found.extend(_app_api_routes(route.original_router.routes))
        elif isinstance(route, Route) and route.path == "/api/openapi.json":
            continue  # FastAPI's own schema route (dev only); it carries no money
        else:
            pytest.fail(f"unrecognised route type {type(route).__name__}: update this test")
    return found


def test_every_route_on_the_built_app_declares_a_model() -> None:
    # Also catches a route added directly on the app instead of in an app.api module.
    application: FastAPI = create_app(Settings(_env_file=None, app_env="dev"))
    routes = _app_api_routes(application.routes)
    module_routes = [
        route
        for _name, router in _api_routers()
        for route in router.routes
        if isinstance(route, APIRoute)
    ]
    assert len(routes) == len(module_routes) >= 6
    assert [route_problem(route) for route in routes if route_problem(route)] == []
    # And a route added straight on the app is found too.
    application.add_api_route("/api/extra", _returns_dict, methods=["GET"])
    problems = [route_problem(r) for r in _app_api_routes(application.routes)]
    assert [p for p in problems if p] == [
        "GET /api/extra has response_model=dict[str, typing.Any]: declare a pydantic model "
        "(or list[Model]) as response_model, or response_class=Response with status 204"
    ]


def test_decimal_backstop_sends_plain_strings() -> None:
    # The backstop behind the rule above: if a dict holding Decimals slips through, FastAPI's
    # encoder (replaced in create_app) still writes plain-notation strings, not floats.
    application = create_app(Settings(_env_file=None))

    async def probe():  # type: ignore[no-untyped-def]  # unannotated: jsonable_encoder path
        return {
            "price": Decimal("110.30"),
            "tiny": Decimal("1E-8"),
            "long": Decimal("123456789.123456789123456789"),
            "nested": [Decimal("-0.0")],
        }

    application.add_api_route("/api/probe-decimals", probe, methods=["GET"])
    # Not entered as a context manager: the lifespan (database) is not needed for this route.
    response = TestClient(application).get("/api/probe-decimals")
    assert response.status_code == 200
    assert response.json() == {
        "price": "110.30",
        "tiny": "0.00000001",
        "long": "123456789.123456789123456789",
        "nested": ["0.0"],
    }
    assert jsonable_encoder(Decimal("6.123E-7")) == "0.0000006123"


# --------------------------------------------------------------------------- the checker itself


class _Thing(BaseModel):
    price: str


def _one_route(**kwargs: Any) -> APIRoute:
    """A router with one route built from ``kwargs``; returns that route."""
    endpoint = kwargs.pop("endpoint")
    router = APIRouter()
    router.add_api_route("/x", endpoint, methods=["GET"], **kwargs)
    route = router.routes[0]
    assert isinstance(route, APIRoute)
    return route


async def _returns_dict() -> dict[str, Any]:
    return {}


async def _returns_any() -> Any:
    return {}


async def _no_annotation():  # type: ignore[no-untyped-def]  # no return annotation on purpose
    return {}


async def _returns_model() -> _Thing:
    return _Thing(price="1")


async def _returns_models() -> list[_Thing]:
    return []


async def _returns_response() -> Response:
    return Response(status_code=204)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"endpoint": _returns_dict},
        {"endpoint": _returns_any},
        {"endpoint": _no_annotation},
        {"endpoint": _returns_dict, "response_model": dict},
        {"endpoint": _returns_dict, "response_model": list[dict[str, Any]]},
        {"endpoint": _returns_dict, "response_model": None},
        # A 200 with a plain Response class would still be free-form.
        {"endpoint": _returns_response, "response_class": Response},
    ],
    ids=["dict", "any", "unannotated", "dict-model", "list-of-dicts", "none", "response-200"],
)
def test_checker_flags_free_form_routes(kwargs: dict[str, Any]) -> None:
    assert route_problem(_one_route(**kwargs)) is not None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"endpoint": _returns_model},
        {"endpoint": _returns_models},
        {"endpoint": _returns_dict, "response_model": _Thing},
        {"endpoint": _returns_dict, "response_model": list[_Thing]},
        {"endpoint": _returns_response, "response_class": Response, "status_code": 204},
    ],
    ids=["model", "list-of-models", "declared-model", "declared-list", "204"],
)
def test_checker_accepts_model_and_204_routes(kwargs: dict[str, Any]) -> None:
    assert route_problem(_one_route(**kwargs)) is None
