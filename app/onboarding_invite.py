"""Issue setup invitations from a trusted operator session."""

import argparse
import os
import sys
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import psycopg

from app import onboarding_auth as auth
from app import onboarding_store as store


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agency", help="Agency name for a new draft")
    parser.add_argument("--email", help="Coordinator email for a new draft")
    parser.add_argument("--reissue", type=UUID, metavar="DRAFT_ID", help="Replace an unaccepted link")
    parser.add_argument("--expires-in-hours", type=int, default=72)
    parser.add_argument("--private-link-file", required=True, type=Path)
    args = parser.parse_args(argv)
    agency = (args.agency or "").strip()
    email = store.normalize_email(args.email)
    if args.reissue is None and (not 1 <= len(agency) <= 200 or email is None):
        parser.error("A new draft requires --agency and --email")
    if args.reissue is not None and (args.agency is not None or args.email is not None):
        parser.error("Reissue uses the email and agency already attached to the draft")
    if not 1 <= args.expires_in_hours <= 168:
        parser.error("Invitation lifetime must be between 1 and 168 hours")

    database_url = os.getenv("ONBOARDING_OPERATOR_DATABASE_URL", "").strip()
    if not database_url:
        parser.error("Set ONBOARDING_OPERATOR_DATABASE_URL")
    try:
        portal_origin = auth.origin(os.getenv("ONBOARDING_ORIGIN", ""), allow_loopback=True)
    except auth.SetupConfigurationError:
        parser.error("Set ONBOARDING_ORIGIN to the portal origin")

    token = store.create_token()
    ttl = timedelta(hours=args.expires_in_hours)
    destination = args.private_link_file
    try:
        output = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        print("Could not create the private invitation file. Choose a new path.", file=sys.stderr)
        return 1

    draft = None
    try:
        with os.fdopen(output, "w", encoding="utf-8") as link, store.connection(database_url) as conn:
            draft = store.issue_invitation(conn, store.hash_token(token), ttl, agency_name=agency,
                                           email=email, draft_id=args.reissue)
            link.write(f"{portal_origin}{auth.PORTAL_PATH}/invite#{token}\n")
            link.flush()
    except (psycopg.Error, store.InvitationUnavailable, OSError) as exc:
        destination.unlink(missing_ok=True)
        print(f"Invitation could not be issued ({type(exc).__name__}).", file=sys.stderr)
        if draft is not None:
            print(f"Check draft {draft} before retrying.", file=sys.stderr)
        return 1

    print(f"Invitation ready for onboarding draft {draft}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
