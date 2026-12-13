"""team-tracking-seed — direct-to-DB directory provisioning.

For operators with DB credentials to bootstrap directory members and register
website CMS roles.

USAGE:
  team-tracking-seed seed-person --name "<name>" --email <email> [--level member|admin|superuser]
  team-tracking-seed provision-cms-roles <manifest.toml> [--apply]
"""

import argparse
import sys
import tomllib
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError

from contracts.cms import CmsRoleId
from contracts.types import PersonCreate, PersonUpdate
from src.config import get_settings
from src.storage.cms_provisioning import provision_cms_roles
from src.storage.postgres import PostgresStorageAdapter


def _adapter() -> PostgresStorageAdapter:
    engine = create_engine(get_settings().database_url, future=True)
    return PostgresStorageAdapter(engine)


def cmd_seed_person(args: argparse.Namespace, adapter=None) -> int:
    adapter = adapter or _adapter()
    email = args.email.strip().lower()
    existing = adapter.get_person_by_email(email)
    if existing is None:
        level = args.level or "member"
        p = adapter.create_person(
            PersonCreate(display_name=args.name, primary_email=email, access_level=level),
            actor=args.actor,
        )
        verb = "created"
    else:
        update_kwargs = {"display_name": args.name}
        if args.level is not None:
            update_kwargs["access_level"] = args.level
        p = adapter.update_person(existing.id, PersonUpdate(**update_kwargs), actor=args.actor)
        verb = "updated"
    print(
        f"{verb}: {p.display_name} <{p.primary_email}> level={p.access_level} id={p.id}",
        file=sys.stderr,
    )
    return 0


class CmsRoleManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    roles: dict[CmsRoleId, Annotated[str, StringConstraints(pattern=r"^[a-z0-9_.]+$")]] = Field(
        min_length=1
    )


def cmd_provision_cms_roles(args: argparse.Namespace) -> int:
    try:
        with args.manifest.open("rb") as manifest_file:
            manifest = CmsRoleManifest.model_validate(tomllib.load(manifest_file))
        engine = create_engine(get_settings().database_url, future=True)
        print(f"Directory database: {engine.url.host or 'local socket'} / {engine.url.database}")
        changes = provision_cms_roles(engine, manifest.roles, apply=args.apply, actor=args.actor)
    except (OSError, ValueError) as exc:
        print(f"CMS role provisioning failed: {exc}", file=sys.stderr)
        return 1
    except SQLAlchemyError:
        print(
            "CMS role provisioning could not access the configured directory database.",
            file=sys.stderr,
        )
        return 1

    change_label = "created" if args.apply else "would create"
    for role, team in sorted(manifest.roles.items()):
        status = change_label if role in changes else "already registered"
        print(f"{status}: {role} -> {team}")
    if not args.apply:
        print("Dry run. Rerun with --apply to create missing roles.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="team-tracking-seed",
        description="Provision people and CMS roles in the directory database.",
    )
    p.add_argument("--actor", default="seed-cli", help="Actor stamped on created_by/updated_by")
    subs = p.add_subparsers(dest="cmd", required=True)

    sp = subs.add_parser("seed-person", help="Create or update a person by email")
    sp.add_argument("--name", required=True, help="Display name")
    sp.add_argument("--email", required=True, help="Primary email (case-insensitive)")
    sp.add_argument(
        "--level",
        choices=["member", "admin", "superuser"],
        default=None,
        help="Access level to grant (default: member on create; unchanged on update)",
    )
    sp.set_defaults(func=cmd_seed_person)

    cms = subs.add_parser("provision-cms-roles", help="Register CMS roles from a TOML manifest")
    cms.add_argument("manifest", type=Path, help="TOML file mapping role IDs to team slugs")
    cms.add_argument("--apply", action="store_true", help="Create roles after validating the plan")
    cms.set_defaults(func=cmd_provision_cms_roles)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
