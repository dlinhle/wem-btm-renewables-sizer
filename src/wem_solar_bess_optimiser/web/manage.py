"""Management CLI: seed the first admin, reset passwords. Console script: wem-web-admin."""

from __future__ import annotations

import argparse
import getpass
import sys

from .auth import hash_password
from .config import Settings
from .db import connect, init_schema


def _get_password(args: argparse.Namespace) -> str:
    if args.password:
        return args.password
    pw = getpass.getpass("Password: ")
    confirm = getpass.getpass("Confirm: ")
    if pw != confirm:
        print("Passwords do not match", file=sys.stderr)
        raise SystemExit(1)
    if not pw:
        print("Password must not be empty", file=sys.stderr)
        raise SystemExit(1)
    return pw


def cmd_create_admin(args: argparse.Namespace) -> None:
    settings = Settings()
    settings.ensure_dirs()
    init_schema(settings.db_path)
    password = _get_password(args)
    with connect(settings.db_path) as conn:
        existing = conn.execute(
            "SELECT id FROM users WHERE username = ?", (args.username,)
        ).fetchone()
        if existing:
            print(f"User {args.username!r} already exists", file=sys.stderr)
            raise SystemExit(1)
        conn.execute(
            "INSERT INTO users (username, password_hash, role) VALUES (?, ?, 'admin')",
            (args.username, hash_password(password)),
        )
    print(f"Admin user {args.username!r} created (db: {settings.db_path})")


def cmd_reset_password(args: argparse.Namespace) -> None:
    settings = Settings()
    password = _get_password(args)
    with connect(settings.db_path) as conn:
        row = conn.execute(
            "SELECT id FROM users WHERE username = ?", (args.username,)
        ).fetchone()
        if not row:
            print(f"No such user {args.username!r}", file=sys.stderr)
            raise SystemExit(1)
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (hash_password(password), row["id"]),
        )
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (row["id"],))
    print(f"Password reset for {args.username!r}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="wem-web-admin")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("create-admin", help="Create an admin user")
    p.add_argument("--username", required=True)
    p.add_argument("--password", help="Omit to be prompted")
    p.set_defaults(func=cmd_create_admin)

    p = sub.add_parser("reset-password", help="Reset a user's password")
    p.add_argument("--username", required=True)
    p.add_argument("--password", help="Omit to be prompted")
    p.set_defaults(func=cmd_reset_password)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
