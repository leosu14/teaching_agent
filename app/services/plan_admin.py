"""The operator's command for plans. No API route changes a plan, and no payment is involved.

    python -m app.services.plan_admin show USER_ID
    python -m app.services.plan_admin assign USER_ID free|pro [--new]
    python -m app.services.plan_admin report [YYYY-MM]

USER_ID is the signed-in person's id, as the gateway sends it (`user_id` of GET /me). `report` totals a month by plan
and names no account."""

from __future__ import annotations

import argparse
import json

from app.schemas.plans import PlanNotAssignable, period_of
from app.schemas.common import utcnow
from app.services.plans import PlanService


def run(plans: PlanService, argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.services.plan_admin", description="Plans and monthly usage.")
    commands = parser.add_subparsers(dest="command", required=True)
    show = commands.add_parser("show", help="an account's plan and this month's usage")
    show.add_argument("user_id")
    assign = commands.add_parser("assign", help="give an account a plan")
    assign.add_argument("user_id")
    assign.add_argument("plan")
    assign.add_argument("--new", action="store_true", help="also for a person who has not used the application yet")
    report = commands.add_parser("report", help="a month's usage and known provider cost, by plan")
    report.add_argument("month", nargs="?", default=period_of(utcnow()), help="YYYY-MM (UTC); default: this month")
    args = parser.parse_args(argv)
    if args.command == "show":
        print(plans.my_plan(args.user_id).model_dump_json(indent=2))
    elif args.command == "assign":
        if not args.new and not plans.known(args.user_id):
            print("no such account: check the id, or add --new for a person who has not used the application yet")
            return 1
        try:
            changed = plans.set_plan(args.user_id, args.plan, source="admin")
        except PlanNotAssignable as exc:
            print(f"not assigned: {exc}")
            return 1
        print("assigned" if changed else "the account has this plan already")
    else:
        try:
            print(json.dumps(plans.report(args.month), indent=2))
        except ValueError:
            print(f"not a month (YYYY-MM): {args.month}")
            return 1
    return 0


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - process entry point
    from app.config.secrets import load_secret_files
    from app.services.container import build_container

    load_secret_files()
    container = build_container()
    try:
        if container.plans is None:
            print("plans are off (TA_PLANS_ENABLED)")
            return 1
        return run(container.plans, argv)
    finally:
        container.close()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
