import argparse
import logging
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

import psycopg
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from app.database import connect_database
from app.audit import append_audit
from app.config import ORG_SNAPSHOT_MAX_SECONDS, require_database_url
from app.dingtalk.settings import setting
from app.migrate import MigrationError, load_migrations, verify_schema


LOGGER = logging.getLogger(__name__)
Identifier = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=160)]


class SpaceSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    name: Identifier
    kind: Literal["PARK", "GROUP"]


class SpaceManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    change_ref: Identifier
    spaces: list[SpaceSpec] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def valid_manifest(self):
        if (not all(value.isprintable() for value in [self.change_ref, *(space.name for space in self.spaces)])
                or len({space.code for space in self.spaces}) != len(self.spaces)):
            raise ValueError("Space codes must be unique and labels printable")
        return self


class PilotSpec(SpaceManifest):
    corp_id: Identifier
    system_admin_ding_user_id: Identifier

    @model_validator(mode="after")
    def valid_identity(self):
        if not (self.corp_id.isprintable() and self.system_admin_ding_user_id.isprintable()):
            raise ValueError("Identity fields must be printable")
        return self


class BootstrapError(RuntimeError):
    pass


def pending_spaces(connection, spec: SpaceManifest):
    existing = {code: (name, kind, active) for code, name, kind, active in connection.execute(
        "SELECT code,name,kind,active FROM kb_space WHERE code=ANY(%s)", ([space.code for space in spec.spaces],),
    )}
    if any(space.code in existing and existing[space.code] != (space.name, space.kind, True) for space in spec.spaces):
        raise BootstrapError("PILOT_SPACE_CONFIGURATION_CONFLICT")
    return [space for space in spec.spaces if space.code not in existing]


def create_spaces(connection, spaces, change_ref: str, trace: str):
    for space in spaces:
        identity, = connection.execute("INSERT INTO kb_space (code,name,kind) VALUES (%s,%s,%s) RETURNING id",
                                       (space.code, space.name, space.kind)).fetchone()
        append_audit(connection, actor_kind="SYSTEM", space_id=identity, resource_id=identity, action="PILOT_BOOTSTRAP_SPACE", result="SUCCESS",
                     trace_id=trace, details={"changeRef": change_ref})


def bootstrap_local_spaces(connection, spec: SpaceManifest, trace: str, *, apply: bool) -> int:
    with connection.transaction():
        if apply:
            connection.execute("LOCK TABLE kb_space IN SHARE ROW EXCLUSIVE MODE")
        spaces = pending_spaces(connection, spec)
        if apply:
            create_spaces(connection, spaces, spec.change_ref, trace)
        return len(spaces)


def bootstrap(connection, spec: PilotSpec, trace: str, *, apply: bool):
    with connection.transaction():
        if apply:
            connection.execute("LOCK TABLE kb_system_admin, kb_space IN SHARE ROW EXCLUSIVE MODE")
        row = connection.execute(
            """SELECT u.id FROM org_user u JOIN org_sync_state o ON o.corp_id=u.corp_id
               WHERE u.corp_id=%s AND u.ding_user_id=%s AND u.status='ACTIVE'
                 AND o.last_success_at>clock_timestamp()-make_interval(secs => %s) FOR SHARE OF u,o""",
            (spec.corp_id, spec.system_admin_ding_user_id, ORG_SNAPSHOT_MAX_SECONDS),
        ).fetchone()
        if row is None:
            raise BootstrapError("PILOT_ACTIVE_ADMIN_NOT_VERIFIED")
        user, = row
        registered = connection.execute("SELECT user_id FROM kb_system_admin").fetchall()
        if registered and (user,) not in registered:
            raise BootstrapError("PILOT_INITIAL_ADMIN_ALREADY_ASSIGNED")
        new_spaces = pending_spaces(connection, spec)
        if not apply:
            return len(new_spaces), not registered
        if not registered:
            connection.execute("INSERT INTO kb_system_admin (user_id) VALUES (%s)", (user,))
            append_audit(connection, actor_kind="SYSTEM", resource_id=user, action="PILOT_BOOTSTRAP_ADMIN", result="SUCCESS", trace_id=trace,
                         details={"changeRef": spec.change_ref})
        create_spaces(connection, new_spaces, spec.change_ref, trace)
        return len(new_spaces), not registered


def main():
    parser = argparse.ArgumentParser(description="Validate or apply an approved pilot space and initial-admin manifest.")
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--local-spaces", action="store_true", help="Initialize spaces for self-managed accounts.")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    trace = uuid4().hex
    try:
        with args.manifest.open("rb") as file:
            raw = file.read(65537)
        if len(raw) > 65536:
            raise BootstrapError("PILOT_MANIFEST_TOO_LARGE")
        spec = SpaceManifest.model_validate_json(raw) if args.local_spaces else PilotSpec.model_validate_json(raw)
        if isinstance(spec, PilotSpec) and setting("DINGTALK_CORP_ID").strip() != spec.corp_id:
            raise BootstrapError("PILOT_MANIFEST_TENANT_MISMATCH")
        with connect_database(require_database_url(), autocommit=True, connect_timeout=5) as connection:
            verify_schema(connection, load_migrations())
            if isinstance(spec, PilotSpec):
                spaces, admin = bootstrap(connection, spec, trace, apply=args.apply)
            else:
                spaces, admin = bootstrap_local_spaces(connection, spec, trace, apply=args.apply), False
    except (OSError, ValidationError):
        LOGGER.error("pilot_bootstrap_failed trace_id=%s code=PILOT_MANIFEST_INVALID", trace)
        raise SystemExit(1) from None
    except (BootstrapError, MigrationError, psycopg.Error, RuntimeError) as error:
        code = str(error) if isinstance(error, BootstrapError) else type(error).__name__
        LOGGER.error("pilot_bootstrap_failed trace_id=%s code=%s sqlstate=%s", trace, code, getattr(error, "sqlstate", None))
        raise SystemExit(1) from None
    LOGGER.info("pilot_bootstrap trace_id=%s apply=%s new_spaces=%d initial_admin=%s", trace, args.apply, spaces, admin)


if __name__ == "__main__":
    main()
