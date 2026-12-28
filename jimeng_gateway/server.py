"""Dual Starlette apps: execution listener (:8000) and management listener (:8001)."""
from __future__ import annotations

import hmac
import json
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .dashboard import DashboardAssets
from .gateway import GatewayError, JimengGateway


def _bearer_ok(request: Request, expected: str) -> bool:
    auth = request.headers.get("authorization") or ""
    if not auth.startswith("Bearer "):
        return False
    token = auth[7:].strip()
    return bool(expected) and hmac.compare_digest(token, expected)


def _err(code: str, status: int) -> JSONResponse:
    return JSONResponse({"schema_version": 1, "code": code.upper()}, status_code=status)


def _budget_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate budget field")
    return fields


def _submission_error(exc: GatewayError) -> JSONResponse:
    if exc.code == "unsupported_parameter" and exc.field:
        return JSONResponse({
            "schema_version": 1, "code": exc.code.upper(), "error": exc.code,
            "field": exc.field, "accepted": False, "message": "Update the client before submitting.",
        }, status_code=exc.status)
    return _err(exc.code, exc.status)


def create_execution_app(gateway: JimengGateway, execution_token: str) -> Starlette:
    def check_auth(request: Request) -> JSONResponse | None:
        if not _bearer_ok(request, execution_token):
            return _err("unauthorized", 401)
        return None

    async def health(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "schema_version": 1,
                "status": "ok" if gateway.accepting else "draining",
                "channel_id": "jimeng",
                "authorized": gateway.get_account()["authorized"],
            }
        )

    async def capabilities(request: Request) -> JSONResponse:
        denied = check_auth(request)
        if denied:
            return denied
        return JSONResponse(gateway.capabilities_document())

    async def budget(request: Request) -> JSONResponse:
        if len(request.headers.getlist("authorization")) != 1:
            return JSONResponse({"error": {"code": "forbidden"}}, status_code=401)
        denied = check_auth(request)
        if denied:
            return JSONResponse({"error": {"code": "forbidden"}}, status_code=denied.status_code)
        organizations = request.headers.getlist("x-vf-organization-id")
        if len(organizations) != 1 or organizations[0] != gateway.organization_id:
            return JSONResponse({"error": {"code": "forbidden"}}, status_code=403)
        try:
            if request.url.query:
                raise ValueError("unexpected budget query")
            body = json.loads(await request.body(), object_pairs_hook=_budget_object)
            return JSONResponse(gateway.budget(organizations[0], body))
        except GatewayError as exc:
            detail = {"code": exc.code}
            if exc.field:
                detail["field"] = exc.field
            return JSONResponse({"error": detail}, status_code=exc.status)
        except (ValueError, RecursionError):
            return JSONResponse({"error": {"code": "invalid_argument", "field": "request"}}, status_code=422)

    async def create_call(request: Request) -> JSONResponse:
        denied = check_auth(request)
        if denied:
            return denied
        try:
            body = await request.json()
            if not isinstance(body, dict):
                return _err("invalid_request", 422)
            call = gateway.create_call(body)
            return JSONResponse({"schema_version": 1, **call})
        except GatewayError as exc:
            return _submission_error(exc)

    async def get_call(request: Request) -> JSONResponse:
        denied = check_auth(request)
        if denied:
            return denied
        org_id = request.headers.get("x-vf-organization-id") or gateway.organization_id
        poll = request.query_params.get("poll", "true").lower() != "false"
        try:
            call = gateway.get_call(request.path_params["call_id"], organization_id=org_id, poll=poll)
            return JSONResponse({"schema_version": 1, **call})
        except GatewayError as exc:
            return _err(exc.code, exc.status)

    async def get_by_idem(request: Request) -> JSONResponse:
        denied = check_auth(request)
        if denied:
            return denied
        org_id = request.headers.get("x-vf-organization-id") or gateway.organization_id
        call = gateway.store.get_call_by_idempotency(org_id, request.path_params["key"])
        if call is None:
            return _err("call_not_found", 404)
        return JSONResponse({"schema_version": 1, **call})

    async def get_result(request: Request) -> Response:
        denied = check_auth(request)
        if denied:
            return denied
        org_id = request.headers.get("x-vf-organization-id") or gateway.organization_id
        try:
            data, mime, call = gateway.get_call_result_bytes(request.path_params["call_id"], organization_id=org_id)
            return Response(
                content=data,
                media_type=mime,
                headers={"X-Jimeng-Resource-Id": str(call.get("resource_id") or "")},
            )
        except GatewayError as exc:
            return _err(exc.code, exc.status)

    return Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/v1/capabilities", capabilities, methods=["GET"]),
            Route("/v1/budget", budget, methods=["POST"]),
        Route("/v1/calls", create_call, methods=["POST"]),
            Route("/v1/calls/{call_id}", get_call, methods=["GET"]),
            Route("/v1/calls/by-idempotency/{key}", get_by_idem, methods=["GET"]),
            Route("/v1/calls/{call_id}/result", get_result, methods=["GET"]),
        ]
    )


def create_management_app(
    gateway: JimengGateway,
    *,
    management_token: str,
    assets: DashboardAssets | None = None,
) -> Starlette:
    def check_mgmt(request: Request) -> JSONResponse | None:
        if not _bearer_ok(request, management_token):
            return _err("unauthorized", 401)
        org_hdr = request.headers.get("x-vf-organization-id")
        if org_hdr and org_hdr != gateway.organization_id:
            return _err("forbidden", 403)
        return None

    async def activity(request: Request) -> JSONResponse:
        if not _bearer_ok(request, management_token):
            return _err("unauthorized", 401)
        return JSONResponse(gateway.activity_summary())

    async def accounts_search(request: Request) -> JSONResponse:
        denied = check_mgmt(request)
        if denied:
            return denied
        return JSONResponse({"schema_version": 1, "items": [gateway.get_account()]})

    async def account_detail(request: Request) -> JSONResponse:
        denied = check_mgmt(request)
        if denied:
            return denied
        acct = gateway.store.get_account(request.path_params["account_id"])
        if acct is None:
            return _err("account_not_found", 404)
        return JSONResponse({"schema_version": 1, "account": acct})

    async def account_patch(request: Request) -> JSONResponse:
        denied = check_mgmt(request)
        if denied:
            return denied
        try:
            body = await request.json()
            acct = gateway.patch_account(request.path_params["account_id"], body if isinstance(body, dict) else {})
            return JSONResponse({"schema_version": 1, "account": acct})
        except GatewayError as exc:
            return _err(exc.code, exc.status)

    async def account_refresh(request: Request) -> JSONResponse:
        denied = check_mgmt(request)
        if denied:
            return denied
        try:
            acct = gateway.refresh_account(request.path_params["account_id"])
            return JSONResponse({"schema_version": 1, "account": acct})
        except GatewayError as exc:
            return _err(exc.code, exc.status)

    async def auth_login(request: Request) -> JSONResponse:
        denied = check_mgmt(request)
        if denied:
            return denied
        try:
            res = gateway.start_oauth_login(wait_async=True)
            return JSONResponse({"schema_version": 1, **res})
        except GatewayError as exc:
            return _err(exc.code, exc.status)

    async def auth_status(request: Request) -> JSONResponse:
        denied = check_mgmt(request)
        if denied:
            return denied
        return JSONResponse({"schema_version": 1, **gateway.oauth_status()})

    async def auth_refresh(request: Request) -> JSONResponse:
        denied = check_mgmt(request)
        if denied:
            return denied
        try:
            acct = gateway.refresh_oauth_token("jimeng-main")
            return JSONResponse({"schema_version": 1, "account": acct})
        except GatewayError as exc:
            return _err(exc.code, exc.status)

    async def calls_search(request: Request) -> JSONResponse:
        denied = check_mgmt(request)
        if denied:
            return denied
        body: dict[str, Any] = {}
        try:
            parsed = await request.json()
            if isinstance(parsed, dict):
                body = parsed
        except Exception:
            pass
        limit = int(body.get("limit") or 50)
        offset = int(body.get("offset") or 0)
        items = gateway.store.list_calls(gateway.organization_id, limit=limit, offset=offset)
        return JSONResponse({"schema_version": 1, "items": items})

    async def mgmt_capabilities(request: Request) -> JSONResponse:
        denied = check_mgmt(request)
        if denied:
            return denied
        return JSONResponse(gateway.capabilities_document())

    async def studio_create_call(request: Request) -> JSONResponse:
        denied = check_mgmt(request)
        if denied:
            return denied
        try:
            body = await request.json()
            if not isinstance(body, dict):
                return _err("invalid_request", 422)
            payload = dict(body)
            payload.setdefault("organization_id", gateway.organization_id)
            payload.setdefault("project_id", request.headers.get("x-vf-project-id") or "studio-console")
            payload.setdefault("user_id", request.headers.get("x-vf-user-id") or "studio-admin")
            call = gateway.create_call(payload)
            return JSONResponse({"schema_version": 1, **call})
        except GatewayError as exc:
            return _submission_error(exc)

    async def studio_get_call(request: Request) -> JSONResponse:
        denied = check_mgmt(request)
        if denied:
            return denied
        poll = request.query_params.get("poll", "true").lower() != "false"
        try:
            call = gateway.get_call(request.path_params["call_id"], organization_id=gateway.organization_id, poll=poll)
            return JSONResponse({"schema_version": 1, **call})
        except GatewayError as exc:
            return _err(exc.code, exc.status)

    async def dash_declaration(request: Request) -> Response:
        if not _bearer_ok(request, management_token) or assets is None:
            return _err("unauthorized", 401)
        return Response(content=assets.declaration, media_type="application/json")

    async def dash_index(request: Request) -> Response:
        if not _bearer_ok(request, management_token) or assets is None:
            return _err("unauthorized", 401)
        return Response(content=assets.index, media_type="application/json")

    async def dash_asset(request: Request) -> Response:
        if not _bearer_ok(request, management_token) or assets is None:
            return _err("unauthorized", 401)
        try:
            data, mime = assets.asset(request.path_params["asset"])
            return Response(content=data, media_type=mime)
        except (KeyError, ValueError):
            return _err("not_found", 404)

    return Starlette(
        routes=[
            Route("/v1/activity", activity, methods=["GET"]),
            Route("/v1/accounts/search", accounts_search, methods=["POST"]),
            Route("/v1/accounts/{account_id}", account_detail, methods=["GET"]),
            Route("/v1/accounts/{account_id}", account_patch, methods=["PATCH"]),
            Route("/v1/accounts/{account_id}/refresh", account_refresh, methods=["POST"]),
            Route("/v1/auth/login", auth_login, methods=["POST"]),
            Route("/v1/auth/status", auth_status, methods=["GET"]),
            Route("/v1/auth/refresh", auth_refresh, methods=["POST"]),
            Route("/v1/calls/search", calls_search, methods=["POST"]),
            Route("/v1/capabilities", mgmt_capabilities, methods=["GET"]),
            Route("/v1/studio/calls", studio_create_call, methods=["POST"]),
            Route("/v1/studio/calls/{call_id}", studio_get_call, methods=["GET"]),
            Route("/internal/dashboard-declaration", dash_declaration, methods=["GET"]),
            Route("/internal/dashboard-index", dash_index, methods=["GET"]),
            Route("/internal/dashboard/{asset:path}", dash_asset, methods=["GET"]),
        ]
    )
