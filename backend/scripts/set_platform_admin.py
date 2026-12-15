"""Grant or revoke users.is_platform_admin via CLI (the only supported write path)."""

from __future__ import annotations

import argparse
import sys

from app.db.session import SessionLocal
from app.modules.identity.models import User


def set_platform_admin(username: str, *, grant: bool) -> int:
    with SessionLocal() as db:
        user = db.query(User).filter(User.username == username).one_or_none()
        if user is None:
            print(f"user not found: {username}", file=sys.stderr)
            return 1
        user.is_platform_admin = grant
        db.commit()
        print(f"username={user.username} is_platform_admin={user.is_platform_admin}")
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage platform admin flag.")
    parser.add_argument("--username", required=True, help="Target user's username")
    parser.add_argument(
        "--revoke", action="store_true", help="Revoke platform admin access"
    )
    args = parser.parse_args(argv)
    return set_platform_admin(args.username, grant=not args.revoke)


if __name__ == "__main__":
    raise SystemExit(main())
