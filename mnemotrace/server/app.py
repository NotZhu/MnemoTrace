"""装配 MnemoTrace 的 FastAPI 应用和 PostgreSQL 连接池。"""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial

from fastapi import FastAPI

from ..adapters.inference import open_inference
from ..adapters.postgres.migrate import check_migration_readiness, migration_checksums
from ..adapters.postgres.operations import PostgresOperations, SubmissionSettings
from ..adapters.postgres.pool import runtime_pool
from ..adapters.postgres.profile_refresh import PostgresProfileRefresh
from ..adapters.runtime import SystemClock
from ..ports.runtime import Clock
from .dependencies import OperationAccess, ReadProfile, SubmitProfileRefresh
from .errors import install_error_handlers, problem_responses
from .health import router as health_router
from .mcp.transport import McpEndpoint
from .middleware import RequestBoundary
from .recall_usage import RecallUsageQueue
from .settings import READINESS_TIMEOUT_SECONDS, Settings
from .v1 import (
    console_session,
    identity,
    memories,
    operations,
    profiles,
    sessions,
    spaces,
)


def create_app(settings: Settings, *, clock: Clock | None = None) -> FastAPI:
    """创建带版本化路由和进程共享连接池的 ASGI 应用。"""
    pool = runtime_pool(settings.runtime, max_size=8, max_waiting=32)
    runtime_clock = SystemClock() if clock is None else clock
    profile_store = PostgresProfileRefresh(pool)
    read_profile: ReadProfile = profile_store.read
    submit_profile_refresh: SubmitProfileRefresh = profile_store.submit
    mcp = (
        McpEndpoint(settings.mcp, settings.max_body_bytes)
        if settings.mcp.mode != "disabled"
        else None
    )

    embed_configured = any(
        key.startswith("MNEMOTRACE_EMBED_") for key in settings.runtime.inference_env
    )
    rerank_configured = any(
        key.startswith("MNEMOTRACE_RERANK_") for key in settings.runtime.inference_env
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with (
            open_inference(
                settings.runtime.inference_env,
                llm="optional",
                decision="optional",
                embed=embed_configured,
                rerank=rerank_configured,
            ) as inference,
            pool,
            RecallUsageQueue(runtime_clock).run() as recall_usage,
            AsyncExitStack() as resources,
        ):
            if inference.embedder is not None:
                from ..adapters.dates import Text2DateParser

                parser = Text2DateParser()
                resources.push_async_callback(parser.aclose)
                await parser.warmup()
                app.state.date_parser = parser
            if mcp is not None:
                await resources.enter_async_context(mcp.server.session_manager.run())
            app.state.embedder = inference.embedder
            app.state.reranker = inference.reranker
            app.state.llm = inference.llm
            app.state.recall_usage = recall_usage
            app.state.profile_configured = (
                inference.llm is not None and inference.embedder is not None
            )
            app.state.write_configured = (
                app.state.profile_configured and inference.decision is not None
            )
            operation_store: OperationAccess = PostgresOperations(
                pool,
                SubmissionSettings(
                    settings.queue_limit,
                    app.state.write_configured,
                ),
            )
            app.state.operations = operation_store
            try:
                yield
            finally:
                app.state.date_parser = None
                app.state.recall_usage = None

    app = FastAPI(
        title="MnemoTrace",
        version="1.0.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        responses=problem_responses(400, 413, 500),
    )
    app.state.pool = pool
    app.state.maintenance_timeout = settings.runtime.database_timeouts.maintenance
    app.state.date_parser = None
    app.state.embedder = None
    app.state.reranker = None
    app.state.llm = None
    app.state.recall_usage = None
    app.state.default_space_timezone = settings.runtime.default_space_timezone
    app.state.clock = runtime_clock
    app.state.read_profile = read_profile
    app.state.submit_profile_refresh = submit_profile_refresh
    app.state.write_configured = False
    app.state.profile_configured = False
    app.state.console_origin = settings.console_origin
    app.state.check_readiness = partial(
        check_migration_readiness,
        pool,
        migration_checksums(),
        timeout_seconds=READINESS_TIMEOUT_SECONDS,
    )
    install_error_handlers(app)
    app.add_middleware(RequestBoundary, max_body_bytes=settings.max_body_bytes)
    app.include_router(health_router)
    app.include_router(console_session.router, prefix="/v1")
    for module in (identity, spaces, sessions, memories, operations, profiles):
        app.include_router(
            module.router, prefix="/v1", responses=problem_responses(403, 409)
        )
    if mcp is not None:
        app.mount("/mcp/{space_id}", mcp)
    return app
