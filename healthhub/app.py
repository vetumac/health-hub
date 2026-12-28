"""Сборка приложения: MCP, страницы входа и фоновое расписание в одном процессе."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.routing import Route

from . import tools
from .archive import Archives
from .auth import SCOPE, Auth
from .config import Config
from .db import Database
from .garmin import Garmin
from .google import Google
from .oauth import watch
from .sync import Sync
from .web import Web


def create_app(config: Config, http: httpx.AsyncClient | None = None, *, background: bool = True) -> Starlette:
    config.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(config.data_dir / "health.db", config.encryption_key)
    http = http or httpx.AsyncClient(timeout=60)
    google = Google(http, config.google_client_id, config.google_client_secret, f"{config.public_url}/google/callback")
    garmin = Garmin(http, db, config.garmin_base_url, config.garmin_interval)
    sync = Sync(db, garmin, google, config.data_dir)
    auth = Auth(db, config)
    archives = Archives(db, config.data_dir)

    mcp = MCPServer(
        name="health-hub",
        title="Health Hub",
        instructions=tools.INSTRUCTIONS,
        auth_server_provider=auth,
        auth=AuthSettings(
            issuer_url=config.public_url,
            resource_server_url=config.mcp_url,
            required_scopes=[SCOPE],
            validate_token_resource=True,
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE, "offline_access"], default_scopes=[SCOPE]
            ),
            revocation_options=RevocationOptions(enabled=True),
        ),
    )
    tools.register(mcp, config, db, auth, sync, archives)
    app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[config.host],
            # Подключаться можно с любого сайта: без токена /mcp не отвечает, а cookie он не читает.
            validate_origin=False,
        ),
    )
    for route in app.router.routes:
        if isinstance(route, Route) and route.path == "/mcp":
            route.app = CORSMiddleware(route.app, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
                                       expose_headers=["WWW-Authenticate", "Mcp-Session-Id"])  # fmt: skip
    auth.journal = watch(app)
    app.router.routes.extend(Web(config, db, auth, google, garmin, sync, archives).routes())
    app.state.db, app.state.auth, app.state.sync, app.state.archives = db, auth, sync, archives

    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with inner(app):
            task = asyncio.create_task(sync.forever(auth.allowed)) if background else None
            try:
                yield
            finally:
                if task:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                await http.aclose()
                db.close()

    app.router.lifespan_context = lifespan
    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # Журнал запросов выключен: в адресах страниц входа есть одноразовые коды.
    uvicorn.run(create_app(Config.from_env()), host="0.0.0.0", port=8000, access_log=False)


if __name__ == "__main__":
    main()
