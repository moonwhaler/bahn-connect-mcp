"""CLI: serve | create-admin | reset-admin | create-user | revoke-all | probe."""

from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bahn_connect", description="Bahn Connect MCP server")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="Run the MCP server (and the admin console if ADMIN_URL is set)")
    ca = sub.add_parser("create-admin", help="Create an admin and print a one-time setup link")
    ca.add_argument("username")
    ra = sub.add_parser("reset-admin", help="Print a new setup link for an admin (resets password + authenticator)")
    ra.add_argument("username")
    cu = sub.add_parser("create-user", help="Create a user and print an invite link")
    cu.add_argument("username")
    cu.add_argument("--name", default="", help="Display name")
    cu.add_argument("--tools", default="", help="Comma-separated tool names (default: all)")
    cu.add_argument("--quota", type=int, default=None, help="Daily search quota")
    sub.add_parser("revoke-all", help="Sign out every Claude connection")
    pr = sub.add_parser("probe", help="Search one connection to check that Transitous answers this host")
    pr.add_argument("--origin", default="Köln Hbf")
    pr.add_argument("--destination", default="Berlin Hbf")
    args = parser.parse_args(argv)

    if args.command == "probe":
        return _probe(args.origin, args.destination)

    from .config import Settings

    settings = Settings.from_env()
    if args.command == "serve":
        from .server import serve

        serve(settings)
        return 0

    from .admin.store import AdminStore
    from .auth.store import Store
    from .db import Database
    from .users import UserError, UserStore

    db = Database(settings.db_path)
    try:
        if args.command in ("create-admin", "reset-admin"):
            if not settings.admin_url:
                print("ADMIN_URL is not set; the admin console is disabled.", file=sys.stderr)
                return 1
            admins = AdminStore(db)
            try:
                token = admins.create_admin(args.username) if args.command == "create-admin" else admins.new_setup_link(args.username)
            except UserError as exc:
                print(exc, file=sys.stderr)
                return 1
            print(f"Open this link within 15 minutes to set the password and authenticator for {args.username.lower()}:")
            print(f"  {settings.admin_url}/setup/{token}")
            return 0
        if args.command == "create-user":
            users = UserStore(db, timezone=settings.timezone, default_quota=settings.default_daily_quota)
            tools = [t.strip() for t in args.tools.split(",") if t.strip()] or None
            try:
                user = users.create(args.username, display_name=args.name, tools=tools, daily_quota=args.quota)
            except UserError as exc:
                print(exc, file=sys.stderr)
                return 1
            token = users.create_invite(user.id)
            users.log(actor="cli", kind="admin_action", status="ok", user=user, summary="created user via CLI")
            print(f"Invite link for {user.username} (valid 72 h, single use):")
            print(f"  {settings.public_url}/invite/{token}")
            return 0
        if args.command == "revoke-all":
            removed = Store(db).revoke_all()
            print(f"Signed out {removed} connections/pending logins.")
            return 0
    finally:
        db.close()
    return 1


def _probe(origin: str, destination: str) -> int:
    """Connection check that needs no PUBLIC_URL or accounts."""
    import os
    from datetime import datetime

    import anyio

    from .config import DEFAULT_CONTACT_URL, DEFAULT_TRANSITOUS_URL
    from .db import Database
    from .journeys import BERLIN, trip_view
    from .motis import Motis, RoutingBudget, UpstreamError
    from .places import PlaceError, PlaceResolver
    from .planner import Planner
    from .travel import Preferences, TravelStore

    async def search() -> list[dict]:
        db = Database(":memory:")
        motis = Motis(
            base_url=os.environ.get("TRANSITOUS_URL") or DEFAULT_TRANSITOUS_URL,
            contact_url=os.environ.get("CONTACT_URL") or DEFAULT_CONTACT_URL,
            budget=RoutingBudget(db, 1, "Europe/Berlin"),
        )
        try:
            places = PlaceResolver(motis)
            start, end = await places.resolve(origin, "de"), await places.resolve(destination, "de")
            print(f"Searching {start.name} -> {end.name} ...")
            found = await Planner(motis, places, TravelStore(db)).search(
                start.query, end.query, datetime.now(BERLIN), options=Preferences(), limit=4, language="de"
            )
            return [trip_view(itinerary) for itinerary in found]
        finally:
            await motis.aclose()
            db.close()

    try:
        trips = anyio.run(search)
    except (UpstreamError, PlaceError) as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 2
    if not trips:
        print("FAILED: no connections found", file=sys.stderr)
        return 3
    for trip in trips:
        trains = ", ".join(leg["train"] for leg in trip["legs"])
        print(f"  {trip['departure']['planned']}  {trip['duration_min']:>4} min  changes={trip['changes']}  {trains}")
    print(f"OK: {len(trips)} connections")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
