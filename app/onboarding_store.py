"""Persistence for invited coordinators. The live agency tables are separate."""

import hashlib
import re
import secrets
from contextlib import contextmanager
from datetime import timedelta

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
SESSION_SECONDS = 3600


class InvitationUnavailable(Exception):
    pass


class InvitationEmailMismatch(Exception):
    pass


class CoordinatorAlreadyAssigned(Exception):
    pass


class MembershipRequired(Exception):
    pass


def create_token():
    return secrets.token_urlsafe(32)


def hash_token(value):
    if isinstance(value, str) and TOKEN.fullmatch(value):
        return hashlib.sha256(value.encode("ascii")).hexdigest()
    return None


def normalize_email(value):
    if isinstance(value, str):
        value = value.strip().lower()
        if value.isascii() and re.fullmatch(r"[^@\s]{1,64}@[^@\s]{1,189}", value):
            return value
    return None


@contextmanager
def connection(database_url):
    with psycopg.connect(database_url, connect_timeout=5, row_factory=dict_row) as conn:
        yield conn


def scope(conn, **values):
    for name, value in values.items():
        conn.execute("SELECT set_config(%s, %s, true)", (f"app.onboarding_{name}", value))


def issue_invitation(conn, token_hash, ttl, *, agency_name=None, email=None, draft_id=None):
    if draft_id is not None:
        row = conn.execute(
            """
            UPDATE onboarding_invitation SET token_hash = %s, expires_at = now() + %s
            WHERE draft_id = %s AND accepted_at IS NULL RETURNING draft_id
            """,
            (token_hash, ttl, draft_id),
        ).fetchone()
        if row is None:
            raise InvitationUnavailable
        return row["draft_id"]

    row = conn.execute(
        "INSERT INTO onboarding_draft (agency_name) VALUES (%s) RETURNING id", (agency_name,),
    ).fetchone()
    draft_id = row["id"]
    conn.execute(
        """
        INSERT INTO onboarding_invitation (draft_id, email, token_hash, expires_at)
        VALUES (%s, %s, %s, now() + %s)
        """,
        (draft_id, email, token_hash, ttl),
    )
    return draft_id


def invitation_pending(conn, token_hash):
    if token_hash is None:
        return False
    scope(conn, invite=token_hash)
    return conn.execute(
        """
        SELECT 1 FROM onboarding_invitation
        WHERE accepted_at IS NULL AND expires_at > statement_timestamp()
        """,
    ).fetchone() is not None


def accept_invitation(conn, token_hash, principal, email):
    scope(conn, invite=token_hash, email=email, principal=principal)
    invitation = conn.execute(
        """
        SELECT draft_id, email FROM onboarding_invitation
        WHERE accepted_at IS NULL AND expires_at > statement_timestamp() FOR UPDATE
        """,
    ).fetchone()
    if invitation is None:
        raise InvitationUnavailable
    if invitation["email"] != email:
        raise InvitationEmailMismatch

    member = conn.execute(
        """
        INSERT INTO onboarding_membership (draft_id, principal)
        SELECT draft_id, %s FROM onboarding_invitation
        WHERE accepted_at IS NULL AND expires_at > statement_timestamp()
        ON CONFLICT DO NOTHING RETURNING draft_id
        """,
        (principal,),
    ).fetchone()
    if member is None:
        if not invitation_pending(conn, token_hash):
            raise InvitationUnavailable
        raise CoordinatorAlreadyAssigned

    conn.execute(
        "UPDATE onboarding_invitation SET accepted_at = statement_timestamp() WHERE draft_id = %s",
        (invitation["draft_id"],),
    )


def start_session(conn, principal, session_token, *, invite_hash=None, email=None):
    scope(conn, principal=principal)
    if invite_hash is not None:
        accept_invitation(conn, invite_hash, principal, email)
    if conn.execute("SELECT 1 FROM onboarding_membership").fetchone() is None:
        raise MembershipRequired
    token_hash = hash_token(session_token)
    scope(conn, session=token_hash)
    conn.execute(
        """
        INSERT INTO onboarding_session (token_hash, principal, expires_at)
        VALUES (%s, %s, now() + %s)
        """,
        (token_hash, principal, timedelta(seconds=SESSION_SECONDS)),
    )


def authorize_session(conn, session_token, pool_id):
    token_hash = hash_token(session_token)
    if token_hash is None:
        return False
    scope(conn, session=token_hash)
    session = conn.execute(
        "SELECT principal FROM onboarding_session WHERE expires_at > statement_timestamp()",
    ).fetchone()
    if session is None or not session["principal"].startswith(f"{pool_id}:"):
        return False
    scope(conn, principal=session["principal"])
    return True


def end_session(conn, session_token):
    if (token_hash := hash_token(session_token)) is not None:
        scope(conn, session=token_hash)
        conn.execute("DELETE FROM onboarding_session WHERE token_hash = %s", (token_hash,))


def get_draft(conn, draft_id=None):
    query = "SELECT id, agency_name, current_step, revision, updated_at FROM onboarding_draft"
    if draft_id is None:
        return conn.execute(query).fetchone()
    return conn.execute(query + " WHERE id = %s", (draft_id,)).fetchone()


def save_progress(conn, draft_id, step, expected_revision):
    return conn.execute(
        """
        UPDATE onboarding_draft
        SET current_step = %s, revision = revision + 1, updated_at = statement_timestamp()
        WHERE id = %s AND revision = %s
        RETURNING id, agency_name, current_step, revision, updated_at
        """,
        (step, draft_id, expected_revision),
    ).fetchone()


def get_questionnaire(conn):
    return conn.execute(
        """
        SELECT d.id, d.agency_name, d.current_step, d.revision, d.updated_at,
               d.questionnaire, d.review_status, d.reopened_section, d.reviewer_email, i.email AS verified_email
        FROM onboarding_draft d JOIN onboarding_invitation i ON i.draft_id = d.id
        WHERE i.accepted_at IS NOT NULL
        FOR SHARE OF d
        """,
    ).fetchone()


def save_questionnaire(conn, draft_id, step, answers, expected_revision, current_step):
    return conn.execute(
        """
        UPDATE onboarding_draft
        SET questionnaire = jsonb_set(questionnaire, ARRAY[%s::text], %s),
            current_step = %s, revision = revision + 1, updated_at = statement_timestamp()
        WHERE id = %s AND revision = %s
        RETURNING revision
        """,
        (str(step), Jsonb(answers), current_step, draft_id, expected_revision),
    ).fetchone()
