"""Explicit CLI entrypoint for initial administrator bootstrap and user status checks."""

import argparse
import asyncio
import getpass
import sys

from app.core.config import Settings
from app.core.logging import configure_logging
from app.db.errors import DatabaseConflictError, DatabaseError
from app.db.pool import DatabaseManager
from app.repositories.auth import AuthRepository, SecurityAuditRepository
from app.schemas.connections import ConnectionApiError
from app.services.auth_service import AuthService


def _read_password_interactively() -> str:
    pw1 = getpass.getpass("Password: ")
    pw2 = getpass.getpass("Confirm password: ")
    if pw1 != pw2:
        raise ValueError("Passwords do not match.")
    return pw1


def _read_password_from_stdin() -> str:
    raw = sys.stdin.read()
    if raw.endswith("\r\n"):
        raw = raw[:-2]
    elif raw.endswith("\n"):
        raw = raw[:-1]
    return raw


async def _run_create_admin(
    *,
    email: str | None,
    display_name: str | None,
    password_stdin: bool,
) -> int:
    settings = Settings()
    configure_logging(settings.log_level)

    if not settings.database_enabled:
        print(
            "Error: DATABASE_URL is not configured. Set DATABASE_URL to bootstrap an admin.",
            file=sys.stderr,
        )
        return 1

    resolved_email = (email if email is not None else input("Admin email: ")).strip()
    resolved_name = (display_name if display_name is not None else input("Display name: ")).strip()

    try:
        password = _read_password_from_stdin() if password_stdin else _read_password_interactively()
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    db_manager = DatabaseManager(settings)
    try:
        await db_manager.startup()
        auth_repo = AuthRepository(db_manager)
        audit_repo = SecurityAuditRepository(db_manager)
        auth_service = AuthService(auth_repo=auth_repo, audit_repo=audit_repo, settings=settings)
        created = await auth_service.bootstrap_admin(
            email=resolved_email,
            display_name=resolved_name,
            password=password,
        )
        print(
            f"Created administrator account: id={created.id} email={created.email} "
            f"role={created.role}"
        )
        return 0
    except ConnectionApiError as exc:
        print(f"Validation error ({exc.error_code}): {exc.message}", file=sys.stderr)
        return 1
    except DatabaseConflictError as exc:
        print(f"Conflict ({exc.error_code}): {exc.message}", file=sys.stderr)
        return 1
    except DatabaseError as exc:
        print(f"Database error: {exc}", file=sys.stderr)
        return 1
    finally:
        await db_manager.shutdown()


async def _run_status() -> int:
    settings = Settings()
    configure_logging(settings.log_level)
    if not settings.database_enabled:
        print("Error: DATABASE_URL is not configured.", file=sys.stderr)
        return 1
    db_manager = DatabaseManager(settings)
    try:
        await db_manager.startup()
        auth_repo = AuthRepository(db_manager)
        audit_repo = SecurityAuditRepository(db_manager)
        auth_service = AuthService(auth_repo=auth_repo, audit_repo=audit_repo, settings=settings)
        initialized = await auth_service.is_initialized()
        print(f"Initialized (active admin exists): {'yes' if initialized else 'no'}")
        return 0
    except DatabaseError as exc:
        print(f"Database error: {exc}", file=sys.stderr)
        return 1
    finally:
        await db_manager.shutdown()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli.users",
        description="DataBridge administrator bootstrap and user initialization CLI",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_admin_parser = subparsers.add_parser(
        "create-admin",
        help="Create an initial or recovery administrator account securely.",
    )
    create_admin_parser.add_argument(
        "--email",
        default=None,
        help="Administrator email address (prompted interactively if omitted).",
    )
    create_admin_parser.add_argument(
        "--display-name",
        default=None,
        help="Administrator display name (prompted interactively if omitted).",
    )
    create_admin_parser.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read password from standard input instead of interactive hidden prompt.",
    )

    subparsers.add_parser(
        "status",
        help="Check whether at least one active administrator account exists.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "create-admin":
        return asyncio.run(
            _run_create_admin(
                email=args.email,
                display_name=args.display_name,
                password_stdin=bool(args.password_stdin),
            )
        )
    if args.command == "status":
        return asyncio.run(_run_status())
    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
