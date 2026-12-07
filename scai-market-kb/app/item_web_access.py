from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import Request
from psycopg import Connection

from app.dingtalk import DingTalkClient
from app.item_access import ItemAccess
from app.local_auth import LocalSession, lock_local_web_actor, read_local_session
from app.module_access import require_module
from app.web_auth import SESSION_COOKIE, WebSession, auth_connection, lock_web_actor, read_web_session


def read_item_web_actor(
    connection: Connection, oauth: DingTalkClient | None, token: str | None, trace: str, *, module: str | None = None,
) -> LocalSession | WebSession:
    if oauth is None:
        actor = read_local_session(connection, token, trace)
        if module is not None:
            require_module(connection, actor.user_id, module, trace)
        return actor
    return read_web_session(connection, oauth.config, token, trace)


def lock_item_web_actor(
    connection: Connection, oauth: DingTalkClient | None, request: Request, trace: str, *, module: str | None,
) -> LocalSession | WebSession:
    if oauth is None:
        actor = lock_local_web_actor(connection, request, trace)
        if module is not None:
            require_module(connection, actor.user_id, module, trace)
        return actor
    return lock_web_actor(connection, oauth.config, request, trace)


@contextmanager
def item_web_access(
    request: Request, database_url: str, oauth: DingTalkClient | None, trace: str, *,
    failure_reason: str, module: str, read_only: bool = True,
) -> Iterator[tuple[ItemAccess, str]]:
    token = request.cookies.get(SESSION_COOKIE)
    with auth_connection(database_url, trace, failure_reason=failure_reason) as connection, connection.transaction():
        if read_only:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        actor = read_item_web_actor(connection, oauth, token, trace, module=module)
        corp_id, cursor_key = (None, token) if oauth is None else (oauth.config.corp_id, oauth.config.client_secret)
        yield ItemAccess(connection, corp_id, actor.user_id, trace), cursor_key
