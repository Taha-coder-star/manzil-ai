"""Onboarding review state, append-only decisions, and pinned submissions."""

from psycopg.types.json import Jsonb

from app import onboarding_store as store
from app import onboarding_uploads as uploads

PATH = "/onboarding-review"
SUBMISSIONS = ("submitted", "resubmitted")
NEXT_ACTIONS = {
    "draft": "Complete the questionnaire",
    "submitted": "Manzil reviews the submission",
    "changes_requested": "Coordinator updates the returned section",
    "approved": "Manzil prepares assisted activation",
    "live": "WhatsApp setup is live",
    "paused": "Manzil is reviewing the paused WhatsApp service",
}


def start_session(conn, principal, email, token):
    token_hash = store.hash_token(token)
    store.scope(conn, review_token=token_hash)
    conn.execute(
        """
        INSERT INTO onboarding_reviewer_session (token_hash, principal, email, expires_at)
        VALUES (%s, %s, %s, now() + make_interval(secs => %s))
        """,
        (token_hash, principal, email, store.SESSION_SECONDS),
    )


def reviewer_for_session(conn, token, settings):
    if (token_hash := store.hash_token(token)) is None:
        return None
    store.scope(conn, review_token=token_hash)
    row = conn.execute(
        "SELECT principal, email FROM onboarding_reviewer_session WHERE expires_at > statement_timestamp()",
    ).fetchone()
    if row and row["principal"].startswith(f"{settings.pool_id}:") and row["email"] in settings.reviewer_emails:
        return row["email"]
    return None


def end_session(conn, token):
    if (token_hash := store.hash_token(token)) is not None:
        store.scope(conn, review_token=token_hash)
        conn.execute("DELETE FROM onboarding_reviewer_session WHERE token_hash = %s", (token_hash,))


def lock_draft(conn, draft_id):
    return conn.execute(
        """
        SELECT id, revision, review_status, reopened_section, reviewer_email, current_step
        FROM onboarding_draft WHERE id = %s FOR UPDATE
        """,
        (draft_id,),
    ).fetchone()


def editable(row, section):
    return row["review_status"] == "draft" or (
        row["review_status"] == "changes_requested" and row["reopened_section"] == section
    )


def history(conn, draft_id, *, staff=False):
    rows = conn.execute(
        """
        SELECT source_revision, action, actor_email, note, section, occurred_at
        FROM onboarding_review_event WHERE draft_id = %s ORDER BY source_revision DESC
        """,
        (draft_id,),
    ).fetchall()
    for event in rows:
        if not staff:
            event["actor_email"] = None
    return rows


def state(conn, row, *, enabled, staff=False):
    status = row["review_status"]
    if status == "approved":
        launch = conn.execute(
            "SELECT live_at, paused_at FROM onboarding_activation WHERE draft_id = %s", (row["id"],),
        ).fetchone()
        if launch and launch["live_at"]:
            status = "paused" if launch["paused_at"] else "live"
    return {
        "status": status,
        "reopened_section": row["reopened_section"],
        "reviewer": row["reviewer_email"] if staff else None,
        "next_action": NEXT_ACTIONS[status],
        "enabled": enabled,
        "history": history(conn, row["id"], staff=staff),
    }


def queue(conn):
    rows = conn.execute(
        """
        SELECT d.id, d.agency_name, i.email AS owner,
               CASE WHEN a.paused_at IS NOT NULL THEN 'paused' WHEN a.live_at IS NOT NULL THEN 'live'
                    ELSE d.review_status END AS status,
               d.reviewer_email AS reviewer, d.updated_at
        FROM onboarding_draft d JOIN onboarding_invitation i ON i.draft_id = d.id
        LEFT JOIN onboarding_activation a ON a.draft_id = d.id
        WHERE d.review_status <> 'draft' AND i.accepted_at IS NOT NULL
        ORDER BY CASE d.review_status WHEN 'submitted' THEN 0 WHEN 'changes_requested' THEN 1 ELSE 2 END,
                 d.updated_at DESC, d.id
        """,
    ).fetchall()
    for row in rows:
        row["next_action"] = NEXT_ACTIONS[row["status"]]
    return rows


def submission_exists(conn, draft_id, revision):
    return conn.execute(
        """
        SELECT 1 FROM onboarding_review_event
        WHERE draft_id = %s AND source_revision = %s AND action IN ('submitted', 'resubmitted')
        """,
        (draft_id, revision),
    ).fetchone() is not None


def latest_submission(conn, draft_id):
    return conn.execute(
        """
        SELECT snapshot, occurred_at, source_revision FROM onboarding_review_event
        WHERE draft_id = %s AND action IN ('submitted', 'resubmitted')
        ORDER BY source_revision DESC LIMIT 1
        """,
        (draft_id,),
    ).fetchone()


def submit(conn, row, draft):
    files = [
        {
            "id": str(file["id"]), "kind": file["kind"], "filename": file["filename"],
            "property_reference": file["property_reference"], "size_bytes": file["size_bytes"],
            "content_type": file["content_type"], "sha256": file["sha256"],
            "bucket": file["bucket"], "key": uploads.object_key(file), "version": file["s3_version"],
        }
        for file in uploads.list_files(conn, row["id"]) if file["status"] == "staged"
    ]
    action = "submitted" if row["review_status"] == "draft" else "resubmitted"
    snapshot = {"agency_name": draft["agency_name"], "owner": draft["verified_email"],
                "questionnaire": draft["questionnaire"], "files": files}
    return record(conn, row, action, draft["verified_email"], status="submitted", snapshot=snapshot)


def record(conn, row, action, actor, *, status, note=None, section=None, reviewer=None, snapshot=None):
    reopened = (section or row["reopened_section"]) if status == "changes_requested" else None
    updated = conn.execute(
        """
        UPDATE onboarding_draft
        SET review_status = %s, reopened_section = %s, reviewer_email = %s, current_step = %s,
            revision = revision + 1, updated_at = statement_timestamp()
        WHERE id = %s AND revision = %s
        """,
        (status, reopened, reviewer or row["reviewer_email"], reopened or row["current_step"],
         row["id"], row["revision"]),
    )
    if not updated.rowcount:
        return False
    conn.execute(
        """
        INSERT INTO onboarding_review_event (draft_id, source_revision, action, actor_email, note, section, snapshot)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (row["id"], row["revision"], action, actor, note, section, Jsonb(snapshot) if snapshot is not None else None),
    )
    return True
