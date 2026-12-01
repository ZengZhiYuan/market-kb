from uuid import UUID

from psycopg import Connection

from app.web_auth import AuthError


def effective_modules(connection: Connection, user_id: UUID) -> list[str]:
    return [code for (code,) in connection.execute(
        """
        SELECT m.code FROM public.kb_permission_module m
        LEFT JOIN public.kb_user_module_policy p ON p.user_id=%s
        LEFT JOIN public.kb_user_module g ON g.user_id=p.user_id AND g.module_code=m.code
        WHERE CASE WHEN p.user_id IS NULL THEN m.default_enabled ELSE g.module_code IS NOT NULL END
        ORDER BY m.display_order
        """, (user_id,),
    )]


def require_module(connection: Connection, user_id: UUID, module: str, trace: str) -> None:
    row = connection.execute(
        """
        SELECT CASE WHEN p.user_id IS NULL THEN m.default_enabled ELSE g.module_code IS NOT NULL END
        FROM public.kb_permission_module m
        LEFT JOIN public.kb_user_module_policy p ON p.user_id=%s
        LEFT JOIN public.kb_user_module g ON g.user_id=p.user_id AND g.module_code=m.code
        WHERE m.code=%s
        """, (user_id, module),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"Unregistered permission module: {module}")
    if not row[0]:
        raise AuthError(403, "MODULE_FORBIDDEN", f"MODULE_{module.upper()}_FORBIDDEN", trace,
                        public_message="当前账号未开通此功能模块。")


def require_any_module(connection: Connection, user_id: UUID, modules: tuple[str, ...], trace: str) -> None:
    if not set(modules).intersection(effective_modules(connection, user_id)):
        raise AuthError(403, "MODULE_FORBIDDEN", "MODULE_ACCESS_FORBIDDEN", trace,
                        public_message="当前账号未开通此功能模块。")
