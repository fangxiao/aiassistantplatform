"""agentplatform 后端入口。

错误统一为 {error: {code, message}}(005 §1):HTTPException 与参数校验错误
经异常处理器包装后返回。业务路由由各里程碑挂载(见 001 §2.1、005)。
"""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from agentplatform.api import api_router
from agentplatform.config import settings

logger = logging.getLogger(__name__)

REAPER_INTERVAL = 60  # TTL 清理任务检查间隔(秒)


async def _ttl_reaper() -> None:
    """后台清理过期调试会话(设计 007 §3.6)。"""
    from agentplatform.core.plugin.dev_session import dev_manager

    while True:
        try:
            cleaned = await dev_manager.reap_expired()
            if cleaned:
                logger.info("已清理 %d 个过期调试会话", cleaned)
        except Exception as exc:  # noqa: BLE001  后台任务异常不能中断循环
            logger.warning("调试会话清理任务异常: %s", exc)
        await asyncio.sleep(REAPER_INTERVAL)


@asynccontextmanager
async def lifespan(app: FastAPI):
    reaper = asyncio.create_task(_ttl_reaper())
    # 启动自动迁移(hub 20261021-1131 事故根治):M42 合入带新列但部署未执行
    # alembic upgrade,代码与表结构脱节 → UndefinedColumnError 全站瘫痪。
    # 放在一切 DB 操作之前;失败中止启动(lifespan 未完成则 uvicorn 不接请求,
    # 天然零错配窗口)。可用 DB_MIGRATE_ON_STARTUP=false 关闭。
    from pathlib import Path as _Path

    from agentplatform.config import settings as _mig_cfg

    if _mig_cfg.db_migrate_on_startup:
        from alembic import command as _alembic_command
        from alembic.config import Config as _AlembicConfig

        _root = _Path(__file__).resolve().parent.parent
        _cfg = _AlembicConfig(str(_root / "alembic.ini"))
        _cfg.set_main_option("script_location", str(_root / "migrations"))
        # env.py 内部 asyncio.run(async 迁移)与 lifespan 的运行中事件循环冲突
        # (hub 20261021-1304:RuntimeError 容器启动崩溃)——丢独立线程执行,
        # 线程内无运行 loop,asyncio.run 合法
        await asyncio.to_thread(_alembic_command.upgrade, _cfg, "head")
        logger.info("数据库迁移已就绪(alembic head)")
    # M12:内置资源幂等补种(含 tool:kb_search,web 链路注册表可用)+ 知识库 worker
    from agentplatform.core.db.engine import SessionLocal as _DbSession
    from agentplatform.core.kb import pipeline as kb_pipeline
    from agentplatform.core.registry.service import seed_builtin

    try:
        async with _DbSession() as db:
            await seed_builtin(db)
    except Exception as exc:  # noqa: BLE001  DB 未就绪不阻塞启动(迁移后重启即恢复)
        logger.warning("内置资源补种跳过: %s", exc)
    # M38(RFC-01):内置拦截器按配置启用
    from agentplatform.core.agent.interceptors import (
        DataMaskingInterceptor,
        clear_interceptors,
        register_interceptor,
    )

    clear_interceptors()
    from agentplatform.config import settings as _cfg

    if _cfg.interceptor_data_masking:
        register_interceptor(DataMaskingInterceptor())
        logger.info('已启用数据脱敏拦截器')

    # M35:官方插件自动部署(plugins/ 目录,author 含 AgentPlatform/Official/官方)
    from agentplatform.core.plugin.official import deploy_official_plugins

    try:
        async with _DbSession() as db:
            n = await deploy_official_plugins(db)
            await db.commit()
            if n:
                logger.info("官方插件部署完成: %d 个", n)
    except Exception as exc:  # noqa: BLE001
        logger.warning("官方插件部署跳过: %s", exc)
    # T20.2 用户体系 bootstrap:首个 admin 幂等引导(未配置 INITIAL_ADMIN_EMAIL 跳过)
    from agentplatform.core.auth.service import ensure_initial_admin

    try:
        async with _DbSession() as db:
            await ensure_initial_admin(db)
            await db.commit()
    except Exception as exc:  # noqa: BLE001  DB 未就绪不阻塞启动(迁移后重启即恢复)
        logger.warning("管理员 bootstrap 跳过: %s", exc)
    await kb_pipeline.start_worker()
    # 20261019:两个调度器(任务/KB 连接器)统一受 SCHEDULER_ENABLED 控制——
    # 本地开发机关闭,避免与云端生产调度器双执行(凌晨实证)
    from agentplatform.config import settings as _settings
    import logging as _log

    if not _settings.scheduler_enabled:
        _log.getLogger(__name__).info(
            "调度器已按配置关闭(SCHEDULER_ENABLED=false):任务与 KB 连接器均不启动"
        )
    else:
        # M13:连接器轮询调度器(启动即扫一轮,重启恢复;设计 009 §6)
        from agentplatform.core.kb.connectors import scheduler as connector_scheduler

        connector_scheduler.start()
        # M15:定时任务(agent run)调度器(设计 011 §3)
        from agentplatform.core.scheduler import scheduler as task_scheduler

        task_scheduler.start()
    # M22:飞书通道(配置凭证才启动,WebSocket 长连接)
    from agentplatform.core.channel import feishu as feishu_channel

    feishu_channel.start()
    yield
    await feishu_channel.stop()
    # 20261020 夜间日志实证:关闭路径未跟随 SCHEDULER_ENABLED 守卫——调度器未启动
    # (本地=false)时 stop() 引用未定义变量,UnboundLocalError 打崩 Application shutdown
    if _settings.scheduler_enabled:
        await task_scheduler.stop()
        await connector_scheduler.stop()
    await kb_pipeline.stop_worker()
    reaper.cancel()


from agentplatform.api import api_router, openai_compat as _openai_compat_api

app = FastAPI(title="agentplatform", version="0.1.0", lifespan=lifespan)
app.include_router(api_router, prefix="/api")
# OpenAI 兼容根路径(/v1/models, /v1/chat/completions;与 /api/v1/* 双路径共存)
app.include_router(_openai_compat_api.router)

# 前端跨域(dev:localhost:3000;来源按 CORS_ORIGINS 环境变量覆盖)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-Id", "X-TTS-Cache"],
)


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    """全链路 X-Request-Id 与 X-App-Id / X-End-User-Id 透传及访问日志。"""
    import time as _time
    import uuid as _uuid

    from agentplatform.core.analytics.context import (
        get_app_id,
        reset_analytics_context,
        set_analytics_context,
    )
    from agentplatform.core.llm.metrics import reset_request_id, set_request_id

    rid = (request.headers.get("x-request-id") or "").strip()[:64] or _uuid.uuid4().hex[:16]
    token = set_request_id(rid)
    analytics_tokens = set_analytics_context(
        request.headers.get("x-app-id"),
        request.headers.get("x-end-user-id"),
    )
    app_id = get_app_id()
    t0 = _time.monotonic()
    access_logger = logging.getLogger("uvicorn.error")
    try:
        response = await call_next(request)
        response.headers["X-Request-Id"] = rid
        latency_ms = int((_time.monotonic() - t0) * 1000)
        if request.url.path != "/api/health":
            access_logger.info(
                "http req_id=%s app_id=%s method=%s path=%s status=%d latency_ms=%d",
                rid,
                app_id,
                request.method,
                request.url.path,
                response.status_code,
                latency_ms,
            )
        return response
    except Exception:
        latency_ms = int((_time.monotonic() - t0) * 1000)
        access_logger.exception(
            "http_error req_id=%s app_id=%s method=%s path=%s latency_ms=%d",
            rid,
            app_id,
            request.method,
            request.url.path,
            latency_ms,
        )
        raise
    finally:
        reset_analytics_context(analytics_tokens)
        reset_request_id(token)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """HTTPException -> {error: {code, message}}。"""
    from agentplatform.core.llm.metrics import get_request_id

    if isinstance(exc.detail, dict):
        code = exc.detail.get("code", "http_error")
        message = exc.detail.get("message", str(exc.detail))
    else:
        code, message = "http_error", str(exc.detail)
    headers = {}
    rid = get_request_id()
    if rid:
        headers["X-Request-Id"] = rid
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": code, "message": message}},
        headers=headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """参数校验失败 -> 422 {error: {code, message}}。"""
    from agentplatform.core.llm.metrics import get_request_id

    headers = {}
    rid = get_request_id()
    if rid:
        headers["X-Request-Id"] = rid
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "validation_error",
                "message": "请求参数不合法",
                "details": exc.errors(),
            }
        },
        headers=headers,
    )
