"""Bootstrap an organization + admin user (production has self-registration off).

    docker compose exec api python scripts/create_admin.py \
        --org-name "Acme Talent" --org-slug acme --email admin@acme.com --name "Admin"

The password is read interactively (or from HIREVOICE_ADMIN_PASSWORD) so it
never lands in shell history.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic import ValidationError  # noqa: E402

from app.core.errors import ConflictError  # noqa: E402
from app.database.session import dispose_engine, get_session_factory  # noqa: E402
from app.schemas.auth import RegisterRequest  # noqa: E402
from app.services.auth_service import register_organization  # noqa: E402


async def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--org-name", required=True)
    p.add_argument("--org-slug", required=True)
    p.add_argument("--email", required=True)
    p.add_argument("--name", required=True)
    a = p.parse_args()
    password = os.environ.get("HIREVOICE_ADMIN_PASSWORD") or getpass.getpass("Admin password (10+ chars): ")
    try:
        req = RegisterRequest(organization_name=a.org_name, organization_slug=a.org_slug, full_name=a.name,
                              email=a.email, password=password)
    except ValidationError as exc:
        print(exc, file=sys.stderr)
        return 2
    try:
        async with get_session_factory()() as s:
            org, user = await register_organization(s, req)
        print(f"Created organization {org.id} and admin {user.email}")
        return 0
    except ConflictError as exc:
        print(f"Error: {exc.message}", file=sys.stderr)
        return 1
    finally:
        await dispose_engine()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
