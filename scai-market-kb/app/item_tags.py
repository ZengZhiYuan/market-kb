"""Shared item tag queries: active tags per version, tag counts and tag filters."""

import logging
from collections import defaultdict
from uuid import UUID

from app.web_auth import AuthError

LOGGER = logging.getLogger(__name__)


def active_tag_details(connection, version_ids) -> dict[UUID, list[dict]]:
    """Batch-load active tags for the given versions, ordered by category then tag name."""
    ids = list(dict.fromkeys(version_ids))
    if not ids:
        return {}
    rows = connection.execute(
        """
        SELECT vt.version_id, t.id, t.name, t.color, t.category_id
        FROM kb_version_tag vt
        JOIN kb_tag t ON t.id = vt.tag_id
        JOIN kb_version v ON v.id = vt.version_id
        JOIN kb_item i ON i.id = v.item_id AND i.space_id = t.space_id
        LEFT JOIN kb_tag_category c ON c.id = t.category_id AND c.space_id = t.space_id
        WHERE vt.version_id = ANY(%s::uuid[]) AND t.active
        ORDER BY c.name_key NULLS LAST, t.name_key, t.id
        """,
        (ids,),
    ).fetchall()
    details: dict[UUID, list[dict]] = defaultdict(list)
    for version_id, tag_id, name, color, category_id in rows:
        details[version_id].append({
            "id": str(tag_id),
            "name": name,
            "color": color,
            "categoryId": str(category_id) if category_id else None,
        })
    return dict(details)


def readable_default_versions(access, space_id: UUID, item_ids) -> dict[UUID, UUID]:
    """Resolve the current default readable version for each permitted active item."""
    versions: dict[UUID, UUID] = {}
    unavailable: dict[str, int] = {}
    for item_id in item_ids:
        try:
            decision = access.read(item_id)
        except AuthError as error:
            if error.status not in {403, 404, 503}:
                raise
            if error.status == 503:
                unavailable[error.reason] = unavailable.get(error.reason, 0) + 1
            continue
        if decision.version_id is not None:
            versions[item_id] = decision.version_id
    if unavailable:
        LOGGER.warning(
            "item_tags_unavailable trace_id=%s space_id=%s reasons=%s",
            access.trace_id, space_id, unavailable,
        )
    return versions


def tagged_item_ids(connection, space_id: UUID) -> list[UUID]:
    """Active non-folder items in the space that have at least one tagged version."""
    return [row[0] for row in connection.execute(
        """
        SELECT DISTINCT i.id
        FROM kb_item i
        JOIN kb_version v ON v.item_id = i.id
        JOIN kb_version_tag vt ON vt.version_id = v.id
        JOIN kb_tag t ON t.id = vt.tag_id
        WHERE i.space_id = %s AND i.state = 'ACTIVE' AND i.kind <> 'FOLDER' AND t.space_id = %s AND t.active
        """,
        (space_id, space_id),
    ).fetchall()]


def tag_item_counts(access, space_id: UUID) -> dict[UUID, int]:
    """Count distinct effective items per tag, using each item's default readable version."""
    candidates = tagged_item_ids(access.connection, space_id)
    versions = readable_default_versions(access, space_id, candidates)
    if not versions:
        return {}
    rows = access.connection.execute(
        """
        SELECT vt.tag_id, count(DISTINCT v.item_id)
        FROM kb_version_tag vt
        JOIN kb_version v ON v.id = vt.version_id
        JOIN kb_tag t ON t.id = vt.tag_id
        WHERE vt.version_id = ANY(%s::uuid[]) AND t.space_id = %s AND t.active
        GROUP BY vt.tag_id
        """,
        (list(versions.values()), space_id),
    ).fetchall()
    return {tag_id: count for tag_id, count in rows}


def tag_matching_versions(connection, space_ids, tag_ids, match: str) -> set[UUID]:
    """Return versions in the given spaces that match the active tag filter."""
    selected = list(dict.fromkeys(tag_ids))
    spaces = list(dict.fromkeys(space_ids))
    if not selected or not spaces:
        return set()
    if match == "ALL":
        rows = connection.execute(
            """
            SELECT vt.version_id
            FROM kb_version_tag vt
            JOIN kb_tag t ON t.id = vt.tag_id
            WHERE t.space_id = ANY(%s::uuid[]) AND t.active AND vt.tag_id = ANY(%s::uuid[])
            GROUP BY vt.version_id
            HAVING count(DISTINCT vt.tag_id) = %s
            """,
            (spaces, selected, len(selected)),
        ).fetchall()
    else:
        rows = connection.execute(
            """
            SELECT DISTINCT vt.version_id
            FROM kb_version_tag vt
            JOIN kb_tag t ON t.id = vt.tag_id
            WHERE t.space_id = ANY(%s::uuid[]) AND t.active AND vt.tag_id = ANY(%s::uuid[])
            """,
            (spaces, selected),
        ).fetchall()
    return {row[0] for row in rows}
