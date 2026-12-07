from uuid import UUID

from psycopg import Connection

from app.web_auth import AuthError


def _module_grants(connection: Connection, user_id: UUID, module: str | None = None):
    return connection.execute(
        """
        SELECT m.code, CASE WHEN p.user_id IS NULL THEN m.default_enabled ELSE
            (p.mode IN ('PERSONAL','EXTEND') AND g.module_code IS NOT NULL)
            OR (p.mode IN ('ROLE','EXTEND') AND EXISTS (
                SELECT 1 FROM kb_permission_role_member r
                JOIN kb_permission_template_module t ON t.template_id=r.template_id
                WHERE r.user_id=p.user_id AND t.module_code=m.code))
        END FROM kb_permission_module m
        LEFT JOIN kb_user_module_policy p ON p.user_id=%s
        LEFT JOIN kb_user_module g ON g.user_id=p.user_id AND g.module_code=m.code
        WHERE (%s::text IS NULL OR m.code=%s)
        ORDER BY m.display_order
        """, (user_id, module, module),
    )


def effective_modules(connection: Connection, user_id: UUID) -> list[str]:
    return [code for code, granted in _module_grants(connection, user_id) if granted]


def require_module(connection: Connection, user_id: UUID, module: str, trace: str) -> None:
    row = _module_grants(connection, user_id, module).fetchone()
    if row is None:
        raise RuntimeError(f"Unregistered permission module: {module}")
    if not row[1]:
        raise AuthError(403, "MODULE_FORBIDDEN", f"MODULE_{module.upper()}_FORBIDDEN", trace,
                        public_message="当前账号未开通此功能模块。")


def require_any_module(connection: Connection, user_id: UUID, modules: tuple[str, ...], trace: str) -> None:
    if not set(modules).intersection(effective_modules(connection, user_id)):
        raise AuthError(403, "MODULE_FORBIDDEN", "MODULE_ACCESS_FORBIDDEN", trace,
                        public_message="当前账号未开通此功能模块。")
