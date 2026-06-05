"""Starlette HTTP app for the local agent-memory dashboard."""

from __future__ import annotations

import asyncio
import json
import logging
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import boto3
from botocore.config import Config as BotoConfig
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from agent_memory.backend.agentcore import MAX_LIST_RESULTS, AgentCoreClient, json_safe
from agent_memory.backend.strategies import StrategyMap, discover_strategies
from agent_memory.config import Config, load_config
from agent_memory.dashboard.service import ApiError, DashboardService
from agent_memory.identity import resolve_actor_id
from agent_memory.tenancy import resolve_project_id


log = logging.getLogger(__name__)

_STATIC_DIR = Path(__file__).parent / "static"
DEFAULT_PORT = 7420

# Fail fast on slow/unreachable AWS — avoids freezing the UI event loop.
_BOTO_CONFIG = BotoConfig(
    connect_timeout=5,
    read_timeout=30,
    retries={"max_attempts": 2, "mode": "standard"},
)


@dataclass(frozen=True)
class DashboardContext:
    """Startup-cached state — strategy discovery and default scope run once."""

    config: Config
    project_root: Path
    strategies: StrategyMap
    default_actor: str
    default_project: str
    client: AgentCoreClient

    @classmethod
    def load(cls, config: Config, *, project_root: Path) -> DashboardContext:
        client = AgentCoreClient(
            config,
            boto_client=boto3.client(
                "bedrock-agentcore",
                region_name=config.aws_region,
                config=_BOTO_CONFIG,
            ),
        )
        strategies = discover_strategies(config)
        actor = resolve_actor_id(config)
        project = resolve_project_id(config)
        return cls(
            config=config,
            project_root=project_root,
            strategies=strategies,
            default_actor=actor,
            default_project=project,
            client=client,
        )

    def service(self, request: Request) -> DashboardService:
        actor = request.query_params.get("actor")
        project = request.query_params.get("project")
        return DashboardService(
            config=self.config,
            client=self.client,
            strategies=self.strategies,
            actor_id=actor or self.default_actor,
            project_id=project or self.default_project,
            project_root=self.project_root,
        )


def create_app(config: Config, *, project_root: Path | None = None) -> Starlette:
    root = project_root or Path.cwd()
    ctx = DashboardContext.load(config, project_root=root)

    async def index(_request: Request) -> Response:
        return FileResponse(_STATIC_DIR / "index.html")

    async def api_overview(request: Request) -> Response:
        return _json(await asyncio.to_thread(ctx.service(request).overview))

    async def api_config(request: Request) -> Response:
        return _json(await asyncio.to_thread(ctx.service(request).configuration))

    async def api_memories(request: Request) -> Response:
        kind = request.query_params.get("kind", "profile")
        query = request.query_params.get("query")
        top_k = min(max(1, int(request.query_params.get("top_k", "20"))), MAX_LIST_RESULTS)
        try:
            data = await asyncio.to_thread(
                ctx.service(request).list_memories,
                kind=kind,
                query=query,
                top_k=top_k,
            )
            return _json(data)
        except ApiError as exc:
            return _json({"error": _error_body(exc)}, status=exc.status)
        except Exception as exc:
            return _json(_upstream_error(exc), status=502)

    async def api_pin_memory(request: Request) -> Response:
        body = await _read_json(request)
        try:
            result = await asyncio.to_thread(
                ctx.service(request).pin_memory,
                content=str(body.get("content") or ""),
                tags=body.get("tags"),
                scope=str(body.get("scope") or "actor"),
            )
            return _json(result, status=201)
        except ApiError as exc:
            return _json({"error": _error_body(exc)}, status=exc.status)
        except ValueError as exc:
            return _json({"error": {"code": "validation", "message": str(exc)}}, status=400)
        except Exception as exc:
            return _json(_upstream_error(exc), status=502)

    async def api_update_memory(request: Request) -> Response:
        memory_id = request.path_params["memory_id"]
        body = await _read_json(request)
        try:
            result = await asyncio.to_thread(
                ctx.service(request).update_memory,
                memory_id=memory_id,
                content=body.get("content"),
                tags=body.get("tags"),
            )
            return _json(result)
        except ApiError as exc:
            return _json({"error": _error_body(exc)}, status=exc.status)
        except ValueError as exc:
            return _json({"error": {"code": "validation", "message": str(exc)}}, status=400)
        except Exception as exc:
            return _json(_upstream_error(exc), status=502)

    async def api_delete_memory(request: Request) -> Response:
        memory_id = request.path_params["memory_id"]
        try:
            result = await asyncio.to_thread(
                ctx.service(request).delete_memory,
                memory_id=memory_id,
            )
            return _json(result)
        except ApiError as exc:
            return _json({"error": _error_body(exc)}, status=exc.status)
        except ValueError as exc:
            return _json({"error": {"code": "validation", "message": str(exc)}}, status=400)
        except Exception as exc:
            return _json(_upstream_error(exc), status=502)

    async def api_injection_preview(request: Request) -> Response:
        return _json(
            await asyncio.to_thread(ctx.service(request).injection_preview)
        )

    async def api_audit_sessions(request: Request) -> Response:
        since = request.query_params.get("since")
        limit = min(max(1, int(request.query_params.get("limit", str(MAX_LIST_RESULTS)))), MAX_LIST_RESULTS)
        hide_noise = request.query_params.get("hide_noise", "true").lower() in (
            "1",
            "true",
            "yes",
        )
        min_events = max(1, int(request.query_params.get("min_events", "1")))
        try:
            return _json(
                await asyncio.to_thread(
                    ctx.service(request).audit_sessions,
                    since=since,
                    limit=limit,
                    hide_noise=hide_noise,
                    min_events=min_events,
                )
            )
        except ApiError as exc:
            return _json({"error": _error_body(exc)}, status=exc.status)

    async def api_audit_session(request: Request) -> Response:
        session_id = request.path_params["session_id"]
        limit = min(max(1, int(request.query_params.get("limit", str(MAX_LIST_RESULTS)))), MAX_LIST_RESULTS)
        try:
            return _json(
                await asyncio.to_thread(
                    ctx.service(request).audit_session,
                    session_id,
                    limit=limit,
                )
            )
        except ApiError as exc:
            return _json({"error": _error_body(exc)}, status=exc.status)

    async def api_export_session(request: Request) -> Response:
        session_id = request.path_params["session_id"]
        limit = min(max(1, int(request.query_params.get("limit", str(MAX_LIST_RESULTS)))), MAX_LIST_RESULTS)
        try:
            events = await asyncio.to_thread(
                ctx.service(request).export_session,
                session_id,
                limit=limit,
            )
            return _json({"session_id": session_id, "events": events})
        except ApiError as exc:
            return _json({"error": _error_body(exc)}, status=exc.status)

    async def api_dead_letter(request: Request) -> Response:
        limit = int(request.query_params.get("limit", "100"))
        return _json(
            await asyncio.to_thread(
                ctx.service(request).dead_letter_entries,
                limit=limit,
            )
        )

    async def static_assets(request: Request) -> Response:
        path = _STATIC_DIR / request.path_params["path"]
        if not path.exists() or not path.is_file():
            return Response("Not found", status_code=404)
        return FileResponse(path)

    return Starlette(
        routes=[
            Route("/", index),
            Route("/api/overview", api_overview),
            Route("/api/config", api_config),
            Route("/api/memories", api_memories),
            Route("/api/memories/pin", api_pin_memory, methods=["POST"]),
            Route("/api/memories/{memory_id}", api_update_memory, methods=["PATCH"]),
            Route("/api/memories/{memory_id}", api_delete_memory, methods=["DELETE"]),
            Route("/api/injection/preview", api_injection_preview),
            Route("/api/audit/sessions", api_audit_sessions),
            Route("/api/audit/sessions/{session_id}", api_audit_session),
            Route("/api/audit/sessions/{session_id}/export", api_export_session),
            Route("/api/spool/dead-letter", api_dead_letter),
            Route("/static/{path:path}", static_assets),
        ],
    )


def run_dashboard(
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    open_browser: bool = False,
    config_path: Path | None = None,
    project_root: Path | None = None,
) -> int:
    """Start the local dashboard server. Blocks until interrupted."""
    import uvicorn

    config = load_config(config_path)
    app = create_app(config, project_root=project_root)
    url = f"http://{host}:{port}/"
    print(f"agent-memory dashboard: {url} (Ctrl+C to stop)", flush=True)
    log.info("agent-memory dashboard listening on %s", url)
    if open_browser:
        webbrowser.open(url)
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


async def _read_json(request: Request) -> dict[str, Any]:
    if not request.headers.get("content-type", "").startswith("application/json"):
        return {}
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return {}
    return body if isinstance(body, dict) else {}


def _json(data: Any, *, status: int = 200) -> JSONResponse:
    return JSONResponse(json_safe(data), status_code=status)


def _error_body(exc: ApiError) -> dict[str, str]:
    return {"code": exc.code, "message": exc.message}


def _upstream_error(exc: Exception) -> dict[str, Any]:
    return {"error": {"code": "upstream_error", "message": str(exc) or type(exc).__name__}}
