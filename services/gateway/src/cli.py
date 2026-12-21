"""gateway-keys — direct-to-DB management of the gateway's EXTERNAL API keys.

  gateway-keys issue --name <name> --scopes resolve:discord
  gateway-keys list [--active-only]
  gateway-keys revoke <api_key_id>
  gateway-keys revoke-sessions <person_id>

`issue` PRINTS THE PLAINTEXT KEY ONCE to stdout; the argon2 hash is all that's stored.
`revoke-sessions` ends every MCP sign-in of one person: their agents get 401
on the next call and must sign in again.
"""

import argparse
from datetime import datetime, timezone
import json
import sys
from uuid import UUID

from sqlalchemy import create_engine

from src import login_policy as policy
from src.api.hashing import generate_key
from src.config import get_settings
from src.storage.postgres import PostgresStorageAdapter


def _adapter() -> PostgresStorageAdapter:
    return PostgresStorageAdapter(
        create_engine(get_settings().database_url.get_secret_value(), future=True)
    )


def cmd_issue(args: argparse.Namespace) -> int:
    if args.name.strip().lower() == policy.MCP_APP_NAME:
        # Login challenges and quotas are keyed by app name; this one is the
        # MCP login page's, and a key sharing it could act on its sign-ins.
        print(f"error: the key name {args.name!r} is reserved for MCP sign-in", file=sys.stderr)
        return 1
    plaintext, prefix, key_hash = generate_key()
    try:
        key = _adapter().create_api_key(
            name=args.name,
            prefix=prefix,
            key_hash=key_hash,
            scopes=list(args.scopes or []),
            actor=args.actor,
        )
    except ValueError as e:
        # Almost always a duplicate --name. Matching cmd_revoke, an operator
        # error gets a sentence and an exit code, not a traceback.
        print(f"error: {e}", file=sys.stderr)
        return 1
    print("=" * 70, file=sys.stderr)
    print("EXTERNAL API KEY ISSUED (shown once)", file=sys.stderr)
    print(f"  Name:   {key.name}", file=sys.stderr)
    print(f"  Scopes: {', '.join(key.scopes) if key.scopes else '(none)'}", file=sys.stderr)
    print(f"  Key id: {key.id}", file=sys.stderr)
    print(plaintext)
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    keys = _adapter().list_api_keys(active_only=args.active_only)
    if not keys:
        print("(no keys)", file=sys.stderr)
        return 0
    for k in keys:
        active = "yes" if (k.active and k.revoked_at is None) else "no"
        print(f"{k.id}  {k.name:<25} {k.prefix:<10} {active:<7} {', '.join(k.scopes) or '(none)'}")
        print(f"  created_at={k.created_at.isoformat()} created_by={k.created_by}")
        print(f"  updated_at={k.updated_at.isoformat()} updated_by={k.updated_by}")
    return 0


def cmd_revoke(args: argparse.Namespace) -> int:
    try:
        key_id = UUID(args.api_key_id)
    except ValueError:
        print(f"error: not a valid UUID: {args.api_key_id}", file=sys.stderr)
        return 2
    revoked = _adapter().revoke_api_key(key_id, actor=args.actor)
    if revoked is None:
        print(f"error: no such api key: {key_id}", file=sys.stderr)
        return 1
    print(f"revoked {revoked.name} ({revoked.prefix})", file=sys.stderr)
    return 0


def cmd_revoke_sessions(args: argparse.Namespace) -> int:
    try:
        person_id = UUID(args.person_id)
    except ValueError:
        print(f"error: not a valid UUID: {args.person_id}", file=sys.stderr)
        return 2
    count = _adapter().revoke_mcp_person_sessions(person_id)
    _audit(
        mcp_event="admin_revoke",
        actor=args.actor,
        person_id=str(person_id),
        sessions=count,
    )
    print(f"revoked {count} MCP session(s) for {person_id}", file=sys.stderr)
    return 0


def _audit(**fields) -> None:
    # One JSON line like the HTTP audit log, on stderr: stdout is reserved for
    # issued keys. Never a token.
    ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    print(json.dumps({"ts": ts, "source": "cli", **fields}, separators=(",", ":")), file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gateway-keys", description="Manage gateway external API keys."
    )
    p.add_argument("--actor", default="cli")
    subs = p.add_subparsers(dest="cmd", required=True)
    pi = subs.add_parser("issue")
    pi.add_argument("--name", required=True)
    pi.add_argument(
        "--scopes",
        nargs="+",
        required=True,
        choices=[
            "resolve:discord",
            "auth:email",
            "auth:status",
            "cms:read",
            "recruitment:read",
            "compute:read",
        ],
    )
    pi.set_defaults(func=cmd_issue)
    pl = subs.add_parser("list")
    pl.add_argument("--active-only", action="store_true")
    pl.set_defaults(func=cmd_list)
    pr = subs.add_parser("revoke")
    pr.add_argument("api_key_id")
    pr.set_defaults(func=cmd_revoke)
    ps = subs.add_parser("revoke-sessions", help="End all of one person's MCP sessions.")
    ps.add_argument("person_id")
    ps.set_defaults(func=cmd_revoke_sessions)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
