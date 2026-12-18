"""Analytics 请求级上下文(X-App-Id / X-End-User-Id)。"""

from __future__ import annotations

from contextvars import ContextVar

app_id_var: ContextVar[str] = ContextVar("analytics_app_id", default="platform_web")
end_user_id_var: ContextVar[str] = ContextVar("analytics_end_user_id", default="")


def get_app_id() -> str:
    return app_id_var.get() or "platform_web"


def get_end_user_id() -> str:
    return end_user_id_var.get() or ""


def set_analytics_context(app_id: str | None, end_user_id: str | None) -> tuple[object, object]:
    clean_app = (app_id or "").strip()[:64] or "platform_web"
    clean_eu = (end_user_id or "").strip()[:128]
    return app_id_var.set(clean_app), end_user_id_var.set(clean_eu)


def reset_analytics_context(tokens: tuple[object, object]) -> None:
    t_app, t_eu = tokens
    app_id_var.reset(t_app)  # type: ignore[arg-type]
    end_user_id_var.reset(t_eu)  # type: ignore[arg-type]
