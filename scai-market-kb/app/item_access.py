from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from psycopg import Connection

from app.audit import require_transaction
from app.config import ORG_SNAPSHOT_MAX_SECONDS
from app.space_access import list_accessible_spaces, matching_space_units, personal_space
from app.module_access import require_module
from app.web_auth import AuthError

ReadAction = Literal["VIEW", "PREVIEW", "DOWNLOAD", "AGENT_READ"]
REQUIRED_ACTIONS = {
    "VIEW": frozenset({"VIEW"}),
    "PREVIEW": frozenset({"VIEW", "PREVIEW"}),
    "DOWNLOAD": frozenset({"VIEW", "DOWNLOAD"}),
    "AGENT_READ": frozenset({"VIEW", "PREVIEW", "AGENT_READ"}),
}
ALL_ACTIONS = REQUIRED_ACTIONS["AGENT_READ"] | REQUIRED_ACTIONS["DOWNLOAD"]
UNAVAILABLE = {
    "SOURCE_ACL_STALE", "SOURCE_SCOPE_AUTHORIZATION_EXPIRED", "SOURCE_CONNECTION_PAUSED",
    "SOURCE_SCOPE_PAUSED", "SOURCE_OBJECT_MISSING", "ITEM_PARENT_INVALID", "VERSION_LINEAGE_INVALID",
}


@dataclass(frozen=True)
class Item:
    id: UUID
    space_id: UUID
    parent_id: UUID | None
    kind: str
    state: str
    mode: str
    evidence_ref: str | None
    checked_at: datetime | None
    valid_until: datetime | None
    agent_allowed: bool
    allow_manual_write: bool
    source_object_id: UUID | None
    message_source_object_id: UUID | None
    meeting_id: UUID | None
    revision: int
    created_at: datetime
    updated_at: datetime

    @property
    def source_ids(self) -> tuple[UUID, ...]:
        return tuple(dict.fromkeys(key for key in (self.source_object_id, self.message_source_object_id) if key is not None))

    @property
    def has_source(self) -> bool:
        return bool(self.source_ids) or self.meeting_id is not None


@dataclass(frozen=True)
class Version:
    id: UUID
    item_id: UUID
    released_at: datetime | None
    derived_from: UUID | None


@dataclass(frozen=True)
class Source:
    connection_id: UUID
    space_id: UUID
    object_state: str
    connection_state: str
    scope_state: str
    expires_at: datetime | None
    acl_max_age: int | None
    personal_owner: UUID | None = None


@dataclass(frozen=True)
class ItemRead:
    item_id: UUID
    space_id: UUID
    version_id: UUID | None
    actions: tuple[str, ...]


def read_decision(item: Item, version: Version | None, grants: frozenset[str]) -> ItemRead:
    actions = tuple(action for action, required in REQUIRED_ACTIONS.items() if required <= grants)
    return ItemRead(item.id, item.space_id, version.id if version is not None else None, actions)


class ItemAccess:
    """Evaluate a trusted employee inside one database transaction, before loading title, body or blob data."""

    def __init__(self, connection: Connection, corp_id: str | None, user_id: UUID, trace_id: str) -> None:
        require_transaction(connection, "ItemAccess")
        self.connection = connection
        self.corp_id = corp_id
        self.user_id = user_id
        self.trace_id = trace_id
        self.local_source_identity = corp_id is None
        if corp_id is None:
            account = connection.execute(
                "SELECT statement_timestamp(),status,true FROM kb_user WHERE id=%s", (user_id,),
            ).fetchone()
        else:
            account = connection.execute(
                """
                SELECT statement_timestamp(), u.status,
                       o.status <> 'INITIALIZING' AND o.last_success_at > statement_timestamp() - make_interval(secs => %s)
                FROM org_user u JOIN org_sync_state o ON o.corp_id = u.corp_id
                WHERE u.id = %s AND u.corp_id = %s
                """, (ORG_SNAPSHOT_MAX_SECONDS, user_id, corp_id),
            ).fetchone()
        if account is None or account[1] != "ACTIVE":
            raise AuthError(401, "SESSION_EXPIRED", "ITEM_ACTOR_NOT_ACTIVE", trace_id)
        self.now, _, fresh = account
        if not fresh:
            raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "ORG_SNAPSHOT_STALE", trace_id)
        self._items: dict[UUID, Item] = {}
        self._spaces: dict[UUID, dict[str, str] | None] = {}
        self._units: dict[UUID, set[tuple[UUID, bool]]] = {}
        self._sources: dict[UUID, Source] = {}
        self._version_rows: dict[UUID, Version] = {}
        self._revoked: dict[UUID, bool] = {}
        self._grants: dict[UUID, dict[UUID | None, set[str]]] = {}
        self._active_spaces: dict[UUID, bool] = {}

    def denied(self, reason: str) -> AuthError:
        if reason in UNAVAILABLE:
            return AuthError(503, "AUTHORIZATION_UNAVAILABLE", reason, self.trace_id)
        return AuthError(404, "RESOURCE_NOT_FOUND", reason, self.trace_id)

    def item(self, item_id: UUID) -> Item:
        if item_id not in self._items:
            row = self.connection.execute(
                """
                SELECT id, space_id, parent_id, kind, state, access_mode, policy_evidence_ref,
                       policy_checked_at, policy_valid_until, agent_allowed, allow_manual_write,
                       source_object_id, message_source_object_id, meeting_id, revision, created_at, updated_at
                FROM kb_item WHERE id = %s
                """, (item_id,),
            ).fetchone()
            if row is None:
                raise self.denied("ITEM_NOT_FOUND")
            self._items[item_id] = Item(*row)
        return self._items[item_id]

    def _path(self, target: Item) -> tuple[Item, ...]:
        path = [target]
        seen = {target.id}
        while path[-1].parent_id is not None:
            parent = self.item(path[-1].parent_id)
            if parent.id in seen or parent.kind != "FOLDER" or parent.space_id != target.space_id:
                raise self.denied("ITEM_PARENT_INVALID")
            path.append(parent)
            seen.add(parent.id)
        return tuple(path)

    def space_entry(self, space_id: UUID) -> dict[str, str]:
        if space_id not in self._spaces:
            spaces = list_accessible_spaces(self.connection, self.corp_id, self.user_id, space_id=space_id)
            space = spaces[0] if spaces else None
            if space is None and self.local_source_identity:
                owned = personal_space(self.connection, self.user_id)
                if owned is not None and owned["id"] == str(space_id):
                    require_module(self.connection, self.user_id, "personal", self.trace_id)
                    space = owned
            self._spaces[space_id] = space
        space = self._spaces[space_id]
        if space is None:
            raise self.denied("ITEM_SPACE_FORBIDDEN")
        return space

    def space_role(self, space_id: UUID) -> str:
        return self.space_entry(space_id)["role"]

    def can_write_space(self, space_id: UUID) -> bool:
        space = self.space_entry(space_id)
        return space["kind"] == "PERSONAL" or space["role"] == "SPACE_ADMIN"

    def item_for_management(self, item_id: UUID) -> Item:
        item = self.item(item_id)
        if self.space_role(item.space_id) != "SPACE_ADMIN":
            self.read(item_id)
            raise AuthError(403, "ACTION_FORBIDDEN", "ITEM_SPACE_ADMIN_REQUIRED", self.trace_id)
        return item

    def management_metadata(self, item_id: UUID, *, personal_trash: bool = False) -> dict[str, object]:
        item = self.item(item_id)
        if not (personal_trash and item.state == "TRASHED" and self.space_entry(item.space_id)["kind"] == "PERSONAL"):
            item = self.item_for_management(item_id)
        return {
            "id": str(item.id), "spaceId": str(item.space_id), "kind": item.kind, "state": item.state,
            "revision": item.revision, "createdAt": item.created_at.isoformat(), "updatedAt": item.updated_at.isoformat(),
        }

    def can_view_trashed_title(self, item: Item) -> bool:
        # Only evaluate the title. Content access continues to require an active item.
        path = (replace(item, state="ACTIVE"), *self._path(item)[1:])
        if item.kind == "FOLDER":
            return self._visibility(path, None)[0] is None
        return any(self._visibility(path, version)[0] is None for version in self.released_versions(item.id))

    def released_versions(self, item_id: UUID) -> tuple[Version, ...]:
        if self.item(item_id).kind == "FOLDER":
            return ()
        rows = self.connection.execute(
            """
            SELECT id, item_id, released_at, derived_from_version_id FROM kb_version
            WHERE item_id = %s AND released_at <= %s ORDER BY version_no DESC
            """,
            (item_id, self.now),
        ).fetchall()
        versions = tuple(Version(*row) for row in rows)
        self._version_rows.update((version.id, version) for version in versions)
        return versions

    def has_derived_versions(self, item_id: UUID) -> bool:
        return self.connection.execute(
            "SELECT EXISTS (SELECT FROM kb_version WHERE item_id = %s AND derived_from_version_id IS NOT NULL)",
            (item_id,),
        ).fetchone()[0]

    def _version(self, version_id: UUID) -> Version:
        if version_id not in self._version_rows:
            row = self.connection.execute(
                "SELECT id, item_id, released_at, derived_from_version_id FROM kb_version WHERE id = %s",
                (version_id,),
            ).fetchone()
            if row is None:
                raise self.denied("ITEM_VERSION_NOT_FOUND")
            self._version_rows[version_id] = Version(*row)
        return self._version_rows[version_id]

    def _source(self, source_id: UUID) -> Source:
        if source_id not in self._sources:
            owner_sql = ("CASE WHEN c.employee_owner_id=p.personal_owner_id AND c.employee_space_id=s.space_id "
                         "THEN p.personal_owner_id END") if self.local_source_identity else "NULL::uuid"
            row = self.connection.execute(
                f"""
                SELECT o.connection_id, s.space_id, o.source_state, c.state, s.state,
                       s.authorization_expires_at, s.acl_max_age_seconds, {owner_sql}
                FROM source_object o JOIN source_connection c ON c.id = o.connection_id
                JOIN source_scope s ON s.id = o.scope_id AND s.connection_id = o.connection_id
                JOIN kb_space p ON p.id=s.space_id WHERE o.id = %s
                """,
                (source_id,),
            ).fetchone()
            if row is None:
                raise self.denied("SOURCE_OBJECT_MISSING")
            self._sources[source_id] = Source(*row)
        return self._sources[source_id]

    def _source_issue(self, item: Item, *, is_publication: bool) -> str | None:
        if item.mode == "INHERIT" and item.has_source:
            return "ITEM_SOURCE_POLICY_REQUIRED"
        if item.mode == "PUBLISHED" and not (item.evidence_ref or "").strip():
            return "ITEM_PUBLICATION_PROOF_MISSING"
        if item.mode == "SOURCE" and item.source_object_id is None:
            return "ITEM_SOURCE_POLICY_REQUIRED"

        for source_id in item.source_ids:
            source = self._source(source_id)
            # 员工私有副本按已核实的空间所有者授权，其他来源沿用快照时效。
            private_copy = (item.evidence_ref == "dws:personal-owner" and source.personal_owner == self.user_id
                            and item.valid_until is None and item.checked_at is not None)
            if item.mode == "SOURCE" and (
                source.space_id != item.space_id
                or source.connection_id != self._source(item.source_object_id).connection_id
            ):
                return "ITEM_SOURCE_SCOPE_MISMATCH"
            if source.object_state != "ACTIVE" or source.scope_state == "REVOKED":
                return "ITEM_SOURCE_REVOKED"
            if source.connection_state != "ACTIVE":
                return "SOURCE_CONNECTION_PAUSED"
            if source.scope_state != "ACTIVE":
                return "SOURCE_SCOPE_PAUSED"
            if source.expires_at is not None and source.expires_at <= self.now:
                return "SOURCE_SCOPE_AUTHORIZATION_EXPIRED"
            if item.mode == "SOURCE" and not private_copy and (
                item.checked_at is None or item.valid_until is None or not item.checked_at <= self.now < item.valid_until
                or (source.acl_max_age is not None and item.checked_at <= self.now - timedelta(seconds=source.acl_max_age))
            ):
                return "SOURCE_ACL_STALE"
            if is_publication and self._source_identity_revoked(source.connection_id):
                return "ITEM_SOURCE_IDENTITY_REVOKED"
        return None

    def _source_identity_revoked(self, connection_id: UUID) -> bool:
        if connection_id not in self._revoked:
            revoked, = self.connection.execute(
                """
                SELECT EXISTS (SELECT FROM source_user_link WHERE connection_id = %s
                               AND user_id = %s AND state = 'REVOKED')
                """,
                (connection_id, self.user_id),
            ).fetchone()
            if self.local_source_identity and not revoked:
                revoked, = self.connection.execute(
                    "SELECT EXISTS (SELECT FROM source_user_revocation WHERE connection_id=%s AND user_id=%s)",
                    (connection_id, self.user_id),
                ).fetchone()
            self._revoked[connection_id] = revoked
        return self._revoked[connection_id]

    def _matched_grants(self, item: Item) -> dict[UUID | None, set[str]]:
        if item.mode == "SOURCE":
            if item.source_object_id is None:
                return {}
            source = self._source(item.source_object_id)
            matches = self.connection.execute(
                """
                SELECT g.version_id, g.action
                FROM kb_item_grant g JOIN source_user_link l ON l.id = g.source_user_link_id
                WHERE g.item_id = %s AND l.user_id = %s AND l.connection_id = %s AND l.state = 'VERIFIED'
                """,
                (item.id, self.user_id, source.connection_id),
            ).fetchall()
        elif self.corp_id is None:
            matches = self.connection.execute(
                "SELECT version_id,action FROM kb_item_grant WHERE item_id=%s AND user_id=%s",
                (item.id, self.user_id),
            ).fetchall()
        else:
            if item.space_id not in self._units:
                self._units[item.space_id] = matching_space_units(self.connection, self.corp_id, self.user_id, item.space_id)
            units = self._units[item.space_id]
            grants = self.connection.execute(
                """
                SELECT version_id, action, user_id, unit_id, include_descendants FROM kb_item_grant
                WHERE item_id = %s AND source_user_link_id IS NULL
                """,
                (item.id,),
            ).fetchall()
            matches = [(version, action) for version, action, user, unit, descendants in grants
                       if user == self.user_id or (unit, descendants) in units]
        by_version = defaultdict(set)
        for version, action in matches:
            by_version[version].add(action)
        return dict(by_version)

    def _actions(self, item: Item, version_id: UUID | None) -> frozenset[str]:
        if item.mode == "INHERIT":
            return ALL_ACTIONS
        if item.id not in self._grants:
            self._grants[item.id] = self._matched_grants(item)
        grants = self._grants[item.id]
        return frozenset(grants.get(None, ())) | frozenset(grants.get(version_id, ()))

    def _space_is_active(self, space_id: UUID) -> bool:
        if space_id not in self._active_spaces:
            self._active_spaces[space_id] = self.connection.execute(
                "SELECT EXISTS (SELECT FROM kb_space WHERE id = %s AND active)", (space_id,),
            ).fetchone()[0]
        return self._active_spaces[space_id]

    def _version_lineage(self, version: Version) -> tuple[Version, ...]:
        lineage = [version]
        seen = {version.id}
        while lineage[-1].derived_from is not None:
            parent = self._version(lineage[-1].derived_from)
            if parent.id in seen:
                raise self.denied("VERSION_LINEAGE_INVALID")
            lineage.append(parent)
            seen.add(parent.id)
        return tuple(lineage)

    @staticmethod
    def _lineage_matches_policy(item: Item, version: Version) -> bool:
        if version.derived_from is not None:
            return item.mode == "PUBLISHED"
        return item.mode != "PUBLISHED" or not item.has_source

    def _visibility(self, path: tuple[Item, ...], version: Version | None) -> tuple[str | None, frozenset[str]]:
        item = path[0]
        published = item.mode == "PUBLISHED"
        actions = ALL_ACTIONS
        if self.space_entry(item.space_id)["kind"] == "PERSONAL":
            actions -= {"AGENT_READ"}
        for level in path:
            if level.state != "ACTIVE":
                return "ITEM_STATE_NOT_READABLE", frozenset()
            actions &= self._actions(level, version.id if level == item and version is not None else None)
            if "VIEW" not in actions:
                return "ITEM_VIEW_FORBIDDEN", frozenset()
            if not level.agent_allowed and (level == item or level.mode != "INHERIT"):
                actions -= {"AGENT_READ"}
        for level in path:
            issue = self._source_issue(level, is_publication=published)
            if issue is not None:
                return issue, frozenset()
        if version is None:
            return None, actions
        if not self._lineage_matches_policy(item, version):
            return "ITEM_PUBLICATION_LINEAGE_REQUIRED", frozenset()
        lineage = self._version_lineage(version)
        original_sources = set()
        original_meetings = set()
        for upstream in reversed(lineage[1:]):
            if upstream.released_at is None or upstream.released_at > self.now:
                return "ITEM_VERSION_NOT_RELEASED", frozenset()
            origin = self.item(upstream.item_id)
            if not self._lineage_matches_policy(origin, upstream):
                return "ITEM_PUBLICATION_LINEAGE_REQUIRED", frozenset()
            if origin.mode == "PUBLISHED" and (
                not set(origin.source_ids) <= original_sources
                or (origin.meeting_id is not None and origin.meeting_id not in original_meetings)
            ):
                return "ITEM_PUBLICATION_LINEAGE_REQUIRED", frozenset()
            if not self._space_is_active(origin.space_id):
                return "ITEM_PUBLICATION_ORIGIN_NOT_ACTIVE", frozenset()
            original_sources.update(origin.source_ids)
            original_meetings.add(origin.meeting_id)
            for level in self._path(origin):
                if level.state != "ACTIVE":
                    return "ITEM_PUBLICATION_ORIGIN_NOT_ACTIVE", frozenset()
                issue = self._source_issue(level, is_publication=True)
                if issue is not None:
                    return issue, frozenset()
                if not level.agent_allowed and (level == origin or level.mode != "INHERIT"):
                    actions -= {"AGENT_READ"}
        if published and (
            not set(item.source_ids) <= original_sources
            or (item.meeting_id is not None and item.meeting_id not in original_meetings)
        ):
            return "ITEM_PUBLICATION_LINEAGE_REQUIRED", frozenset()
        return None, actions

    def _visible_releases(
        self, path: tuple[Item, ...], *, limit: int | None = None,
    ) -> tuple[tuple[Version, frozenset[str]], ...]:
        visible = []
        first_failure = "ITEM_VERSION_NOT_FOUND"
        for version in self.released_versions(path[0].id):
            issue, actions = self._visibility(path, version)
            if issue is None:
                visible.append((version, actions))
                if limit is not None and len(visible) == limit:
                    break
            elif issue in UNAVAILABLE or first_failure == "ITEM_VERSION_NOT_FOUND":
                first_failure = issue
        if not visible:
            raise self.denied(first_failure)
        return tuple(visible)

    def visible_versions(self, item_id: UUID) -> tuple[UUID, ...]:
        return tuple(decision.version_id for decision in self.readable_versions(item_id))

    def readable_versions(self, item_id: UUID) -> tuple[ItemRead, ...]:
        item = self.item(item_id)
        if item.kind == "FOLDER":
            self.read(item_id)
            return ()
        self.space_role(item.space_id)
        return tuple(read_decision(item, version, grants) for version, grants in self._visible_releases(self._path(item)))

    def read(self, item_id: UUID, action: ReadAction = "VIEW", version_id: UUID | None = None) -> ItemRead:
        item = self.item(item_id)
        self.space_role(item.space_id)
        path = self._path(item)
        if item.kind == "FOLDER":
            if version_id is not None:
                raise self.denied("ITEM_VERSION_NOT_FOUND")
            version = None
            issue, actions = self._visibility(path, None)
        elif version_id is None:
            version, actions = self._visible_releases(path, limit=1)[0]
            issue = None
        else:
            version = self._version(version_id)
            if version.item_id != item.id or version.released_at is None or version.released_at > self.now:
                raise self.denied("ITEM_VERSION_NOT_RELEASED")
            issue, actions = self._visibility(path, version)
        if issue is not None:
            raise self.denied(issue)
        if not REQUIRED_ACTIONS[action] <= actions:
            raise AuthError(403, "ACTION_FORBIDDEN", "ITEM_ACTION_FORBIDDEN", self.trace_id)
        return read_decision(item, version, actions)

    def require_manual_write(self, item_id: UUID) -> ItemRead:
        decision = self.read(item_id)
        item = self.item(item_id)
        if (
            not self.can_write_space(item.space_id)
            or item.kind not in {"FOLDER", "DOCUMENT"}
            or item.mode == "SOURCE" or item.has_source or self.has_derived_versions(item.id)
            or any(not level.allow_manual_write for level in self._path(item))
        ):
            raise AuthError(403, "ACTION_FORBIDDEN", "ITEM_MANUAL_WRITE_FORBIDDEN", self.trace_id)
        return decision

    def matches_append_base(self, item_id: UUID, version_id: UUID | None) -> bool:
        current, tail = self.connection.execute(
            """
            SELECT current_version_id, (SELECT id FROM kb_version
                WHERE item_id = i.id ORDER BY version_no DESC LIMIT 1)
            FROM kb_item i WHERE i.id = %s
            """, (item_id,),
        ).fetchone()
        return version_id is not None and current == tail == version_id
