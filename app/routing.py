"""Trusted sender-to-agency routing (Task 2.4).

The tenant comes only from the receiving business phone_number_id of an
authenticated webhook, never from message content. The verified directory
resolves senders after cutover. Environment mode serves the migration rollback.
"""

import enum
import os
from typing import Protocol
from uuid import UUID

import psycopg
from psycopg.rows import tuple_row


class RoutingConfigError(Exception):
    """Routing is misconfigured; the event must not be acknowledged."""


class SenderResolver(Protocol):
    def resolve(self, phone_number_id: str) -> UUID | None:
        """Return the agency for a connected sender, or None if it is unknown."""


def parse_sender_agencies(raw):
    """Parse 'phone_number_id=agency_uuid[,phone_number_id=agency_uuid]'."""
    if not raw:
        raise RoutingConfigError("WEBHOOK_SENDER_AGENCIES is not set")
    mapping = {}
    for item in raw.split(","):
        phone_number_id, sep, agency = (part.strip() for part in item.partition("="))
        if not sep or not phone_number_id or not agency:
            raise RoutingConfigError("WEBHOOK_SENDER_AGENCIES has a malformed entry")
        if phone_number_id in mapping:
            raise RoutingConfigError("WEBHOOK_SENDER_AGENCIES repeats a phone_number_id")
        try:
            mapping[phone_number_id] = UUID(agency)
        except ValueError:
            raise RoutingConfigError(
                "WEBHOOK_SENDER_AGENCIES has an invalid agency id"
            ) from None
    return mapping


class SenderMap:
    def __init__(self, mapping):
        self._mapping = dict(mapping)

    def resolve(self, phone_number_id):
        return self._mapping.get(phone_number_id)


class EnvSenderResolver(SenderMap):
    @classmethod
    def from_config(cls, raw):
        return cls(parse_sender_agencies(raw))


def sender_source(settings):
    source = getattr(settings, "whatsapp_sender_source", "environment")
    if source not in {"environment", "database"}:
        raise RoutingConfigError("WHATSAPP_SENDER_SOURCE must be environment or database")
    return source


def verified_routes(conn):
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT phone_number_id, agency_id FROM whatsapp_sender_route ORDER BY phone_number_id")
        return dict(cur.fetchall())


def configured_routes(settings, conn=None):
    if sender_source(settings) == "environment":
        return parse_sender_agencies(settings.webhook_sender_agencies)
    if conn is not None:
        return verified_routes(conn)
    with psycopg.connect(settings.database_url, autocommit=True, connect_timeout=5) as connection:
        return verified_routes(connection)


def register_sender(conn, agency_id, phone_number_id, source):
    """In the already authorized agency transaction, record the verified sender."""
    conn.execute(
        """
        INSERT INTO whatsapp_sender_route (agency_id, phone_number_id, source)
        VALUES (%s, %s, %s) ON CONFLICT DO NOTHING
        """, (agency_id, phone_number_id, source),
    )
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT 1 FROM whatsapp_sender_route WHERE phone_number_id = %s AND agency_id = %s",
                    (phone_number_id, agency_id))
        if cur.fetchone() is None:
            raise RoutingConfigError("A different agency owns this sender registration")


class AgencyCheck(enum.Enum):
    OK = "ok"
    INACTIVE = "inactive"
    MISMATCH = "mismatch"


def verify_agency(conn, phone_number_id):
    """Inside tenant_transaction: confirm the resolved agency owns this sender.

    RLS limits the query to the agency in context, so a missing row or a
    different meta_phone_number_id means the routing configuration is wrong.
    """
    row = conn.execute(
        "SELECT is_active, meta_phone_number_id FROM agency WHERE id = current_agency_id() FOR SHARE"
    ).fetchone()
    if row is None or row[1] != phone_number_id:
        return AgencyCheck.MISMATCH
    return AgencyCheck.OK if row[0] else AgencyCheck.INACTIVE


def test_participants(conn):
    if os.environ.get("ONBOARDING_ACTIVATION_ENABLED") != "true":
        return ()
    return conn.execute(
        """
        SELECT customer_number, broker_number FROM onboarding_test_window
        WHERE agency_id = current_agency_id()
          AND started_at <= statement_timestamp() AND expires_at > statement_timestamp()
        """
    ).fetchone() or ()


def _active_agency(conn):
    row = conn.execute("SELECT is_active FROM agency WHERE id = current_agency_id() FOR SHARE").fetchone()
    return row is not None and row[0]


def processing_allowed(conn):
    """Inside a tenant transaction, claim work for live agencies and open tests."""
    return _active_agency(conn) or bool(test_participants(conn))


def dispatch_allowed(conn, recipient):
    """Inside a tenant transaction, admit live traffic or an isolated activation test."""
    return _active_agency(conn) or recipient in test_participants(conn)
