"""Assign a scoped administrator before activating their GM token.

From backend/: uv run python scripts/set_prilavok_market_admin.py ADMIN_ID [MARKET_ID ...]
Passing no market IDs removes all market assignments and preserves the scoped role.
"""

import argparse

from app.application.prilavok_access import MAX_ID, PrilavokAccessError, replace_market_admin_markets
from app.infrastructure.database import SessionLocal


def parse_id(value: str) -> int:
    identifier = int(value)
    if not 1 <= identifier <= MAX_ID:
        raise argparse.ArgumentTypeError(f"ID must be in 1..{MAX_ID}")
    return identifier


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("admin_id", type=parse_id, help="Administrator.id")
    parser.add_argument("market_ids", type=parse_id, nargs="*", help="full list of Market.id assignments")
    args = parser.parse_args()
    with SessionLocal.begin() as session:
        try:
            replace_market_admin_markets(session, args.admin_id, args.market_ids)
        except PrilavokAccessError:
            parser.error("Administrator.id or Market.id does not exist")
    print(f"admin_id={args.admin_id} role=market_admin markets={sorted(set(args.market_ids))}")


if __name__ == "__main__":
    main()
