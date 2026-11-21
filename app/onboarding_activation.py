"""Assisted import and launch for an approved onboarding submission."""

import os
import re
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError
from psycopg import errors
from psycopg.types.json import Jsonb

from app import media, routing
from app import onboarding_inventory as inventory
from app import onboarding_uploads as uploads
from app.config import load_settings

TEST_MINUTES = 60


class ActivationError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def enabled():
    return os.environ.get("ONBOARDING_ACTIVATION_ENABLED") == "true"


def get(conn, draft_id):
    return conn.execute("SELECT * FROM onboarding_activation WHERE draft_id = %s", (draft_id,)).fetchone()


def view(conn, draft_id, submission):
    current = get(conn, draft_id)
    source = submission["source_revision"]
    active = current if current and current["submission_revision"] == source else {}
    history = conn.execute(
        """
        SELECT action, reviewer_email, note, occurred_at FROM onboarding_activation_event
        WHERE draft_id = %s ORDER BY revision DESC
        """, (draft_id,),
    ).fetchall()
    window = conn.execute(
        "SELECT expires_at FROM onboarding_test_window WHERE agency_id = %s", (active.get("agency_id"),),
    ).fetchone()
    preview = active.get("preview")
    if preview:
        preview = preview | {"rows": [
            {key: value for key, value in item.items() if key not in {"location_id", "private_fields"}}
            for item in preview["rows"]
        ]}
    return {
        "revision": current["revision"] if current else 0,
        "sender_source": load_settings().whatsapp_sender_source,
        "inventory_files": [{key: file[key] for key in ("id", "filename")}
                            for file in submission["snapshot"]["files"] if file["kind"] == "inventory"],
        "preview": preview,
        **{key: active.get(key) for key in (
            "approval", "agency_id", "phone_number_id", "customer_number", "broker_number",
            "imported_at", "verified_at", "customer_passed_at", "broker_passed_at", "live_at", "paused_at",
        )},
        "test_expires_at": window["expires_at"] if window else None,
        "history": history,
    }


def _write(conn, query, parameters):
    if conn.execute(query, parameters).rowcount != 1:
        raise ActivationError("Activation could not be saved. Sign in again and reload the current state.")


def _record(conn, draft_id, event, reviewer, note=None, details=None):
    _write(conn,
        """
        INSERT INTO onboarding_activation_event (draft_id, revision, action, reviewer_email, note, details)
        SELECT draft_id, revision, %s, %s, %s, %s FROM onboarding_activation WHERE draft_id = %s
        """,
        (event, reviewer, note, Jsonb(details) if details is not None else None, draft_id),
    )


def staged_file(file):
    settings = uploads.config()
    if settings is None:
        raise ActivationError("The private inventory store is unavailable. Try again after it is configured.", 503)
    try:
        return uploads.StagingStorage(settings).read_submitted(file)
    except (uploads.StorageUnavailable, uploads.FileMissing, uploads.InvalidFile):
        raise ActivationError("The submitted file version could not be retrieved. Check staging storage and retry.",
                              503) from None


def select_file(snapshot, file_id, kind):
    matched = next((file for file in snapshot["files"] if file["id"] == str(file_id) and file["kind"] == kind), None)
    if matched is None:
        raise ActivationError("Choose a file from this submission.", 422)
    return matched


def save_preview(conn, draft_id, submission, prepared, reviewer):
    prepared = prepared | {"id": str(uuid4())}
    _write(conn,
        """
        INSERT INTO onboarding_activation (draft_id, submission_revision, revision, preview)
        VALUES (%s, %s, 1, %s)
        ON CONFLICT (draft_id) DO UPDATE SET submission_revision = EXCLUDED.submission_revision,
            revision = onboarding_activation.revision + 1, preview = EXCLUDED.preview, approval = NULL
        """,
        (draft_id, submission["source_revision"], Jsonb(prepared)),
    )
    _record(conn, draft_id, "inventory_previewed", reviewer, details={"file_id": prepared["file_id"]})


def approve_inventory(conn, row, snapshot, decision, reviewer):
    preview = row["preview"]
    if row["agency_id"] or str(decision.preview_id) != preview["id"]:
        raise ActivationError("Reload the current inventory preview before approving rows.")
    rows = set(decision.row_numbers)
    photos = {str(photo_id) for photo_id in decision.photo_ids}
    eligible_rows = {item["row"] for item in preview["rows"] if not item["errors"]}
    if not rows or not rows <= eligible_rows:
        raise ActivationError("Select at least one valid row from the current preview.", 422)
    eligible_photos = {item["id"]: item["row"] for item in preview["photos"]
                       if not item["private_reason"] and item["row"] in rows}
    if len(photos) > inventory.MAX_PHOTOS or not photos <= eligible_photos.keys():
        raise ActivationError("Select only matched, shareable photos for approved rows.", 422)
    hashes = {(eligible_photos[photo], select_file(snapshot, photo, "photo")["sha256"]) for photo in photos}
    if len(hashes) != len(photos):
        raise ActivationError("Select only one copy of each photo for a property.", 422)
    approval = {"row_numbers": sorted(rows), "photo_ids": sorted(photos), "preview_id": preview["id"]}
    _write(conn, "UPDATE onboarding_activation SET approval = %s, revision = revision + 1 WHERE draft_id = %s",
           (Jsonb(approval), row["draft_id"]))
    _record(conn, row["draft_id"], "inventory_approved", reviewer, decision.note, approval)


def _agency_scope(conn, agency_id):
    # The agency id comes from a locked activation record or from this request's
    # newly generated UUID, never from reviewer input.
    conn.execute("SELECT pg_catalog.set_config('app.agency_id', %s, true)", (str(agency_id),))


def _digits(value):
    return re.sub(r"[ ()-]", "", value or "").removeprefix("+")


def prepare_agency(conn, row, snapshot, decision, reviewer):
    if not row["approval"] or row["agency_id"]:
        raise ActivationError("Approve the inventory before preparing a new agency.")
    digits = (decision.phone_number_id, _digits(decision.customer_number), _digits(decision.broker_number))
    if not all(re.fullmatch(r"[1-9][0-9]{6,14}", number or "") for number in digits[1:]) or digits[1] == digits[2]:
        raise ActivationError("Enter two different WhatsApp test numbers in international format.", 422)
    if not re.fullmatch(r"[0-9]{5,32}", digits[0] or "") or (
            decision.waba_id and not re.fullmatch(r"[0-9]{5,32}", decision.waba_id)):
        raise ActivationError("Enter valid Meta phone number and business account IDs.", 422)
    if not decision.broker_name:
        raise ActivationError("Enter the name of the broker authorized for launch.", 422)
    agency_id = uuid4()
    _agency_scope(conn, agency_id)
    try:
        conn.execute(
            """
            INSERT INTO agency (id, name, slug, meta_waba_id, meta_phone_number_id, is_active, marla_sqft)
            VALUES (%s, %s, %s, %s, %s, false, %s)
            """, (agency_id, snapshot["agency_name"], f"onboarding-{row['draft_id'].hex}", decision.waba_id,
                  digits[0], Decimal(decision.marla_sqft)),
        )
    except errors.UniqueViolation:
        raise ActivationError("This Meta sender is already linked to an agency.") from None
    conn.execute(
        "INSERT INTO staff (agency_id, name, whatsapp_number, role) VALUES (%s, %s, %s, 'broker')",
        (agency_id, decision.broker_name, "+" + digits[2]),
    )
    _write(conn,
        """
        UPDATE onboarding_activation SET revision = revision + 1, agency_id = %s, phone_number_id = %s,
            customer_number = %s, broker_number = %s WHERE draft_id = %s
        """, (agency_id, *digits, row["draft_id"]),
    )
    _record(conn, row["draft_id"], "agency_prepared", reviewer)


def _agency(conn, row, *, require_route=False):
    if not row["agency_id"]:
        raise ActivationError("Prepare an inactive agency first.")
    _agency_scope(conn, row["agency_id"])
    agency = conn.execute(
        "SELECT is_active, meta_phone_number_id, marla_sqft FROM agency WHERE id = %s FOR UPDATE",
        (row["agency_id"],),
    ).fetchone()
    if agency is None or agency["meta_phone_number_id"] != row["phone_number_id"]:
        raise ActivationError("The prepared agency no longer owns this Meta sender.")
    if require_route:
        try:
            mapping = routing.configured_routes(load_settings(), conn)
        except routing.RoutingConfigError:
            raise ActivationError("Configure the WhatsApp sender routing before continuing.") from None
        if mapping.get(row["phone_number_id"]) != row["agency_id"]:
            raise ActivationError("Configure the WhatsApp sender to route to this prepared agency before continuing.")
    if agency["is_active"]:
        raise ActivationError("This agency already has active WhatsApp routing.")
    return agency


def _insert_listing(conn, row, item, marla):
    listing_id = conn.execute(
        """
        INSERT INTO property (
            agency_id, listing_code, status, purpose, property_type, category, location_id, price_pkr,
            area_value, area_unit, area_marla_sqft, bedrooms, bathrooms, last_confirmed_at, internal_notes, address_detail
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
        """,
        (row["agency_id"], f"IMP-{item['row']}", item["status"], item["purpose"], item["property_type"],
         item["category"], item["location_id"], int(item["price_pkr"]), Decimal(item["area_value"]), item["area_unit"],
         marla if item["area_unit"] in {"marla", "kanal"} else None, item["bedrooms"], item["bathrooms"],
         datetime.fromisoformat(item["last_confirmed_at"]).replace(tzinfo=UTC) if item["last_confirmed_at"] else None,
         "\n".join([f"Source reference: {item['reference']}",
                    *(f"{key}: {value}" for key, value in item["private_fields"].items())]),
         item["private_fields"].get("location_details")),
    ).fetchone()["id"]
    conn.execute(
        """
        INSERT INTO property_event (agency_id, property_id, event_type, to_version, changes)
        VALUES (%s, %s, 'created', 1, %s)
        """, (row["agency_id"], listing_id, Jsonb({"source": "onboarding", "reference": item["reference"]})),
    )
    return listing_id


def _attach_photos(conn, row, snapshot, listings):
    chosen = set(row["approval"]["photo_ids"])
    if not chosen:
        return
    config = load_settings()
    if not config.s3_bucket or config.s3_bucket == os.getenv("ONBOARDING_UPLOAD_BUCKET", "").strip():
        raise ActivationError("Configure the private customer media bucket before importing photos.", 503)
    positions = dict.fromkeys(listings, 0)
    try:
        storage = media.S3Storage(config.s3_bucket, config.s3_region, config.s3_endpoint_url)
        for image in row["preview"]["photos"]:
            if image["id"] not in chosen:
                continue
            number = image["row"]
            file = select_file(snapshot, image["id"], "photo")
            transformed = media.process_image(staged_file(file), file["content_type"])
            key = f"tenant/{row['agency_id']}/activation/{image['id']}.jpg"
            storage.put(key, transformed.wa, "image/jpeg", cache_control="private, no-store")
            media_id = conn.execute(
                """
                INSERT INTO property_media (agency_id, property_id, original_key, wa_image_key, content_sha256,
                    mime_type, sort_order, exif_stripped)
                VALUES (%s, %s, %s, %s, %s, 'image/jpeg', %s, true) RETURNING id
                """, (row["agency_id"], listings[number], key, key, file["sha256"], positions[number]),
            ).fetchone()["id"]
            if positions[number] == 0:
                conn.execute("UPDATE property SET cover_media_id = %s WHERE id = %s", (media_id, listings[number]))
            positions[number] += 1
    except (ClientError, BotoCoreError, media.MediaRejected):
        raise ActivationError("An approved photo could not be prepared. Check media storage and retry.", 503) from None


def import_inventory(conn, row, snapshot, reviewer):
    agency = _agency(conn, row)
    approved = set(row["approval"]["row_numbers"])
    listings = {item["row"]: _insert_listing(conn, row, item, agency["marla_sqft"])
                for item in row["preview"]["rows"] if item["row"] in approved}
    _attach_photos(conn, row, snapshot, listings)
    _write(conn,
        """
        UPDATE onboarding_activation SET imported_at = statement_timestamp(), revision = revision + 1 WHERE draft_id = %s
        """, (row["draft_id"],),
    )
    _record(conn, row["draft_id"], "inventory_imported", reviewer,
            details={"rows": len(listings), "photos": len(row["approval"]["photo_ids"])})


def verify_call(conn, row, reviewer, note):
    if not row["imported_at"]:
        raise ActivationError("Import the approved inventory before the WhatsApp call.")
    try:
        source = routing.sender_source(load_settings())
        _agency(conn, row, require_route=source == "environment")
        routing.register_sender(conn, row["agency_id"], row["phone_number_id"], "assisted")
    except routing.RoutingConfigError:
        raise ActivationError("The WhatsApp sender could not be registered for this agency.") from None
    conn.execute(
        """
        INSERT INTO onboarding_test_window (agency_id, customer_number, broker_number, started_at, expires_at)
        VALUES (%s, %s, %s, statement_timestamp(), statement_timestamp() + make_interval(mins => %s))
        ON CONFLICT (agency_id) DO UPDATE SET started_at = EXCLUDED.started_at, expires_at = EXCLUDED.expires_at
        """, (row["agency_id"], row["customer_number"], row["broker_number"], TEST_MINUTES),
    )
    _write(conn,
        """
        UPDATE onboarding_activation SET verified_at = statement_timestamp(), customer_passed_at = NULL,
            broker_passed_at = NULL, revision = revision + 1 WHERE draft_id = %s
        """, (row["draft_id"],),
    )
    _record(conn, row["draft_id"], "whatsapp_verified", reviewer, note)


def pass_check(conn, row, reviewer, note, *, broker=False):
    if not row["verified_at"] or (broker and not row["customer_passed_at"]):
        raise ActivationError("Record the call and pass the customer check before recording the broker check."
                              if broker else "Record the WhatsApp verification call first.")
    _agency(conn, row, require_route=True)
    phone = row["broker_number" if broker else "customer_number"]
    proof = conn.execute(
        """
        SELECT EXISTS (
            SELECT FROM inbound_event i JOIN job j ON j.inbound_event_id = i.id
            WHERE i.event_type = 'message' AND i.payload->'message'->>'from' = %s
              AND i.received_at >= w.started_at AND i.received_at < w.expires_at AND j.status = 'succeeded'
        ) AND EXISTS (
            SELECT FROM outbound_message o WHERE o.recipient_wa_id = %s AND o.sent_at >= w.started_at
              AND o.sent_at < w.expires_at AND o.status = 'sent'
        ) AS passed
        FROM onboarding_test_window w WHERE w.agency_id = %s AND w.expires_at > statement_timestamp()
        """, (phone, phone, row["agency_id"]),
    ).fetchone()
    if not proof or not proof["passed"]:
        raise ActivationError("Complete a WhatsApp exchange from the designated number during the open test window.")
    action = "broker_passed" if broker else "customer_passed"
    if broker:
        _write(conn, "UPDATE onboarding_activation SET broker_passed_at = statement_timestamp(), revision = revision + 1 "
               "WHERE draft_id = %s", (row["draft_id"],))
    else:
        _write(conn, "UPDATE onboarding_activation SET customer_passed_at = statement_timestamp(), revision = revision + 1 "
               "WHERE draft_id = %s", (row["draft_id"],))
    _record(conn, row["draft_id"], action, reviewer, note)


def launch(conn, row, reviewer, note):
    if not all(row[key] for key in ("approval", "imported_at", "verified_at", "customer_passed_at", "broker_passed_at")):
        raise ActivationError("Import the approved inventory, verify routing and pass both WhatsApp checks first.")
    _agency(conn, row, require_route=True)
    if conn.execute(
        "SELECT 1 FROM onboarding_test_window WHERE agency_id = %s AND expires_at > statement_timestamp()",
        (row["agency_id"],),
    ).fetchone() is None:
        raise ActivationError("The test window expired. Record a fresh verification call and repeat the two checks.")
    conn.execute("UPDATE agency SET is_active = true, updated_at = statement_timestamp() WHERE id = %s",
                 (row["agency_id"],))
    conn.execute("DELETE FROM onboarding_test_window WHERE agency_id = %s", (row["agency_id"],))
    _write(conn, "UPDATE onboarding_activation SET live_at = statement_timestamp(), revision = revision + 1 WHERE draft_id = %s",
           (row["draft_id"],))
    _record(conn, row["draft_id"], "went_live", reviewer, note)


def pause(conn, row, reviewer, note):
    _agency_scope(conn, row["agency_id"])
    _write(conn, """
        UPDATE agency SET is_active = false, updated_at = statement_timestamp()
        WHERE id = %s AND meta_phone_number_id = %s
        """, (row["agency_id"], row["phone_number_id"]))
    conn.execute("DELETE FROM onboarding_test_window WHERE agency_id = %s", (row["agency_id"],))
    cancelled = conn.execute(
        """
        UPDATE outbound_message SET status = 'cancelled', last_error_code = 'agency_inactive'
        WHERE agency_id = %s AND status = 'pending'
        """, (row["agency_id"],),
    ).rowcount
    _write(conn, "UPDATE onboarding_activation SET paused_at = statement_timestamp(), revision = revision + 1 "
           "WHERE draft_id = %s", (row["draft_id"],))
    _record(conn, row["draft_id"], "paused", reviewer, note, details={"cancelled_pending_sends": cancelled})
