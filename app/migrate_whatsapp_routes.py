"""Validate or import the current environment mapping before routing cutover."""

import argparse
import sys

import psycopg

from app import routing
from app.config import load_settings


def migrate_routes(conn, raw, *, apply=False, verify=False):
    mapping = routing.parse_sender_agencies(raw)
    with conn.transaction():
        for phone, agency in mapping.items():
            conn.execute("SELECT pg_catalog.set_config('app.agency_id', %s, true)", (str(agency),))
            if routing.verify_agency(conn, phone) is routing.AgencyCheck.MISMATCH:
                raise routing.RoutingConfigError("An environment entry does not match its agency record")
        if apply:
            for phone, agency in mapping.items():
                conn.execute("SELECT pg_catalog.set_config('app.agency_id', %s, true)", (str(agency),))
                routing.register_sender(conn, agency, phone, "legacy")
        if apply or verify:
            directory = routing.verified_routes(conn)
            if any(directory.get(phone) != agency for phone, agency in mapping.items()):
                raise routing.RoutingConfigError("The directory does not contain every current environment entry")
    return len(mapping)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--apply", action="store_true", help="Write verified directory records")
    actions.add_argument("--verify", action="store_true", help="Require all environment routes in the directory")
    args = parser.parse_args(argv)
    settings = load_settings()
    if not settings.database_url:
        sys.exit("DATABASE_URL must refer to the Manzil runtime connection")
    try:
        with psycopg.connect(settings.database_url, autocommit=True, connect_timeout=5) as conn:
            count = migrate_routes(conn, settings.webhook_sender_agencies, apply=args.apply, verify=args.verify)
    except routing.RoutingConfigError as exc:
        sys.exit(str(exc))
    except psycopg.Error as exc:
        sys.exit(f"Sender directory migration failed ({type(exc).__name__})")
    print(f"Validated {count} existing sender route(s).")


if __name__ == "__main__":
    main()
