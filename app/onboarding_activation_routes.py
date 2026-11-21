"""Authenticated Manzil actions for assisted activation."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import Field

from app import location
from app import onboarding_activation as service
from app import onboarding_inventory as inventory
from app import onboarding_review as review
from app import onboarding_uploads as uploads
from app.onboarding import (
    PATH,
    ExpectedRevision,
    SetupRoute,
    SetupSettings,
    lock_draft,
    require_origin,
    reviewer_connection,
)

router = APIRouter(prefix=PATH, route_class=SetupRoute)
BASE = "/api/review/queue/{draft_id}/activation"


class ActivationDecision(ExpectedRevision):
    action: Literal["preview", "approve", "return_inventory", "prepare", "import", "verify_call", "customer",
                    "broker", "launch", "pause"]
    file_id: str | None = Field(default=None, max_length=40)
    preview_id: str | None = Field(default=None, max_length=40)
    row_numbers: list[int] = Field(default_factory=list, max_length=inventory.MAX_ROWS)
    photo_ids: list[str] = Field(default_factory=list, max_length=inventory.MAX_PHOTOS)
    phone_number_id: str | None = Field(default=None, max_length=32)
    waba_id: str | None = Field(default=None, max_length=32)
    broker_name: str | None = Field(default=None, max_length=200)
    customer_number: str | None = Field(default=None, max_length=32)
    broker_number: str | None = Field(default=None, max_length=32)
    marla_sqft: Literal["225", "272.25"] = "225"
    note: str | None = Field(default=None, max_length=2000)
    signed_off: bool = False


def _approved(conn, draft_id):
    draft = lock_draft(conn, draft_id)
    if draft["review_status"] != "approved":
        raise HTTPException(409, "Approve the questionnaire review before starting assisted activation.")
    submission = review.latest_submission(conn, draft_id)
    if submission is None:
        raise HTTPException(404, "Submission not found.")
    return draft, submission


@router.get(BASE)
def read_activation(draft_id: UUID, request: Request, settings: SetupSettings):
    with reviewer_connection(request, settings) as (conn, _):
        _, submission = _approved(conn, draft_id)
        result = service.view(conn, draft_id, submission)
        if not service.enabled() and not result["live_at"]:
            raise HTTPException(404, "Assisted activation is unavailable.")
        return result


@router.get(BASE + "/files/{file_id}")
def download_file(draft_id: UUID, file_id: UUID, request: Request, settings: SetupSettings):
    with reviewer_connection(request, settings) as (conn, _):
        if not service.enabled():
            raise HTTPException(404, "Submitted file downloads are unavailable.")
        _, submission = _approved(conn, draft_id)
        file = next((file for file in submission["snapshot"]["files"] if file["id"] == str(file_id)), None)
        if file is None:
            raise HTTPException(404, "File not found.")
        store = uploads.config()
        try:
            if store is None:
                raise uploads.StorageUnavailable
            target = uploads.StagingStorage(store).download_submitted(file)
        except uploads.StorageUnavailable:
            raise HTTPException(503, "The submitted file version could not be opened.") from None
        return RedirectResponse(target, status_code=303)


def _do_action(conn, draft, submission, row, decision, reviewer):
    action = decision.action
    snapshot = submission["snapshot"]
    note = decision.note or None
    if action in {"approve", "return_inventory", "verify_call", "customer", "broker", "launch", "pause"} and not note:
        raise service.ActivationError("Record a note for this step.", 422)
    if any("\x00" in text for text in (note or "", decision.broker_name or "")):
        raise service.ActivationError("Remove unsupported characters.", 422)
    if action == "return_inventory":
        if row and row["agency_id"]:
            raise service.ActivationError("Contact the Manzil operator to reconcile the prepared agency.")
        if not review.record(conn, draft, "returned", reviewer, status="changes_requested", note=note,
                             section=4, reviewer=reviewer):
            raise service.ActivationError("Reload the current review before returning inventory.")
        return {"returned": True}
    if action == "preview":
        if row and row["agency_id"]:
            raise service.ActivationError("The approved set is locked after agency preparation.")
        file = service.select_file(snapshot, decision.file_id, "inventory")
        data = service.staged_file(file)
        try:
            prepared = inventory.preview(conn, file, snapshot, data)
        except inventory.InventoryError as exc:
            raise service.ActivationError(str(exc), 422) from None
        except location.GazetteerError:
            raise service.ActivationError("Load the supported location gazetteer before previewing inventory.", 503) from None
        service.save_preview(conn, draft["id"], submission, prepared, reviewer)
        return None
    if not row or row["submission_revision"] != submission["source_revision"] or not row["preview"]:
        raise service.ActivationError("Preview inventory from the current approved submission first.")
    if action == "approve":
        service.approve_inventory(conn, row, snapshot, decision, reviewer)
    elif action == "prepare":
        service.prepare_agency(conn, row, snapshot, decision, reviewer)
    elif action == "import":
        service.import_inventory(conn, row, snapshot, reviewer)
    elif action == "verify_call":
        service.verify_call(conn, row, reviewer, note)
    elif action in {"customer", "broker"}:
        service.pass_check(conn, row, reviewer, note, broker=action == "broker")
    elif action == "launch":
        if not decision.signed_off:
            raise service.ActivationError("Confirm the agency sign-off and Manzil launch approval.", 422)
        service.launch(conn, row, reviewer, note)
    elif action == "pause":
        if not decision.signed_off:
            raise service.ActivationError("Confirm that WhatsApp service should be paused for this agency.", 422)
        if not row["live_at"]:
            raise service.ActivationError("Only a launched agency can be paused here.")
        service.pause(conn, row, reviewer, note)
    return None


@router.post(BASE)
def decide_activation(draft_id: UUID, decision: ActivationDecision, request: Request, settings: SetupSettings):
    require_origin(request, settings)
    with reviewer_connection(request, settings) as (conn, reviewer):
        draft, submission = _approved(conn, draft_id)
        row = service.get(conn, draft_id)
        if not service.enabled() and decision.action != "pause":
            raise HTTPException(404, "Assisted activation is unavailable.")
        if row and ((decision.action == "import" and row["imported_at"])
                    or (decision.action == "launch" and row["live_at"])
                    or (decision.action == "pause" and row["paused_at"])):
            return service.view(conn, draft_id, submission)
        if decision.expected_revision != (row["revision"] if row else 0):
            raise HTTPException(409, "This activation changed. Reload it before continuing.")
        if row and row["live_at"] and decision.action != "pause":
            raise HTTPException(409, "This agency has already been launched.")
        try:
            outcome = _do_action(conn, draft, submission, row, decision, reviewer)
        except service.ActivationError as exc:
            raise HTTPException(exc.status, str(exc)) from None
        return outcome or service.view(conn, draft_id, submission)
