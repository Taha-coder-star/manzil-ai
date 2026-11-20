"""Invite entry, managed login, and tenant-scoped draft progress endpoints."""

import base64
import hashlib
import logging
import re
from contextlib import contextmanager
from datetime import datetime
from html import escape
from typing import Annotated
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from app import onboarding_auth as auth
from app import onboarding_questionnaire as questions
from app import onboarding_store as store
from app import onboarding_uploads as uploads

PATH = auth.PORTAL_PATH
logger = logging.getLogger(__name__)

INVITE_SCRIPT = """
const button = document.querySelector('#start');
const status = document.querySelector('#status');
const token = location.hash.slice(1);
if (!/^[A-Za-z0-9_-]{43}$/.test(token)) {
  button.disabled = true;
  status.textContent = 'Open the full invitation link from your Manzil setup contact.';
}
button.addEventListener('click', async () => {
  button.disabled = true;
  status.textContent = '';
  try {
    const response = await fetch('/client-setup/invite', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({token}),
    });
    if (response.status === 410) {
      status.textContent = 'This invitation is unavailable. Contact Manzil for a new link.';
      return;
    }
    if (!response.ok) throw new Error('Invite request failed');
    const result = await response.json();
    history.replaceState(null, '', location.pathname);
    location.assign(result.authorization_url);
  } catch {
    status.textContent = 'Setup could not start. Try again.';
    button.disabled = false;
  }
});
"""
SCRIPT_HASH = base64.b64encode(hashlib.sha256(INVITE_SCRIPT.encode()).digest()).decode()


class SetupRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def secure_response(request):
            try:
                response = await handle(request)
            except HTTPException as exc:
                response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
            except RequestValidationError:
                response = JSONResponse({"detail": "Invalid setup request"}, status_code=422)
            except psycopg.Error as exc:
                logger.error("Client setup database unavailable: %s", type(exc).__name__)
                response = JSONResponse({"detail": "Setup is temporarily unavailable"}, status_code=503)
            response.headers.update({
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": (
                    "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
                    f"form-action 'self'; connect-src 'self'; style-src 'unsafe-inline'; "
                    f"script-src 'sha256-{SCRIPT_HASH}'"
                ),
            })
            response.headers.setdefault("Referrer-Policy", "no-referrer")
            return response

        return secure_response


class RedactCallbackQueryFilter(logging.Filter):
    """Cognito sends its short-lived authorization code in the callback query."""

    query = re.compile(r"(/client-setup/callback)\?[^\s\"]*")

    def filter(self, record):
        if isinstance(record.args, tuple):
            record.args = tuple(
                self.query.sub(r"\1", value) if isinstance(value, str) else value
                for value in record.args
            )
        if isinstance(record.msg, str):
            record.msg = self.query.sub(r"\1", record.msg)
        return True


router = APIRouter(prefix=PATH, route_class=SetupRoute)


class InvitationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(max_length=128)


class ProgressRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    current_step: int = Field(ge=1, le=5)
    expected_revision: int = Field(ge=0, lt=2**31 - 1)


class Draft(BaseModel):
    id: UUID
    agency_name: str
    current_step: int
    revision: int
    updated_at: datetime


Answer = str | list[str] | list[dict[str, str]]


class SectionSave(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=0, lt=2**31 - 1)
    advance: bool = False
    answers: dict[str, Answer] = Field(max_length=20)


class QuestionnaireDraft(Draft):
    questionnaire: dict[str, dict[str, Answer]]
    verified_email: str
    completed_steps: list[int]
    sections: list[dict]


def config():
    try:
        settings = auth.settings()
    except auth.SetupConfigurationError:
        logger.error("Client setup configuration is incomplete or invalid")
        raise HTTPException(503, "Setup is temporarily unavailable") from None
    if settings is None:
        raise HTTPException(404, "Not found")
    return settings


SetupSettings = Annotated[auth.Settings, Depends(config)]


def cookie_name(settings, purpose):
    prefix = "__Host-" if settings.secure_cookies else ""
    return f"{prefix}manzil_setup_{purpose}"


def set_cookie(response, settings, purpose, value, seconds):
    response.set_cookie(cookie_name(settings, purpose), value, max_age=seconds,
                        secure=settings.secure_cookies, httponly=True, samesite="lax")


def clear_cookie(response, settings, purpose):
    response.delete_cookie(cookie_name(settings, purpose), secure=settings.secure_cookies,
                           httponly=True, samesite="lax")


def require_origin(request, settings):
    if request.headers.get("origin") != settings.portal_origin:
        raise HTTPException(403, "Request origin is not allowed")


@contextmanager
def member_connection(request, settings):
    token = request.cookies.get(cookie_name(settings, "session"))
    if store.hash_token(token) is None:
        raise HTTPException(401, "Sign in to access your draft")
    with store.connection(settings.database_url) as conn:
        if not store.authorize_session(conn, token, settings.pool_id):
            raise HTTPException(401, "Sign in to access your draft")
        yield conn


def page(title, body, *, status=200):
    return HTMLResponse(f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} | Manzil AI</title>
<style>
  body {{ font: 1rem/1.55 system-ui, sans-serif; color: #153c30; background: #edf5ef; margin: 0; }}
  main {{ max-width: 34rem; margin: clamp(1rem, 7vw, 5rem) auto; background: white;
          padding: clamp(1rem, 5vw, 2.75rem); border: 1px solid #ceded3; border-radius: 1rem; }}
  header {{ font-weight: 750; }}
  h1 {{ margin: 1rem 0 .5rem; line-height: 1.2; overflow-wrap: anywhere; }}
  a {{ color: #154c38; }}
  button, .primary {{ display: inline-block; font: inherit; font-weight: 650; cursor: pointer;
    color: white; background: #154c38; padding: .65rem 1rem; border: 0; border-radius: .5rem;
    text-decoration: none; }}
  button:disabled {{ cursor: default; background: #567366; }}
  :focus-visible {{ outline: 3px solid #287056; outline-offset: 3px; }}
  @media (max-width: 40rem) {{ main {{ margin-inline: 1rem; }} }}
</style>
<main><header>Manzil AI</header><h1>{title}</h1>{body}</main>
</html>""", status_code=status)


def sign_in_page():
    return page("Client sign in", f"""
<p>Use the email address on your Manzil invitation.</p>
<a class="primary" href="{PATH}/sign-in">Continue to sign in</a>
<p>First visit or need help? Contact the Manzil team member who invited you.</p>""")


@router.get("", include_in_schema=False)
def setup_home(request: Request, settings: SetupSettings):
    try:
        with member_connection(request, settings) as conn:
            draft = store.get_draft(conn)
    except HTTPException as exc:
        if exc.status_code != 401:
            raise
        return sign_in_page()
    if draft is None:
        return sign_in_page()
    if settings.questionnaire_enabled:
        return RedirectResponse(settings.landing_path, status_code=303)
    response = page("Your agency setup", f"""
<h2>{escape(draft['agency_name'])}</h2>
<p>Draft saved. Step {draft['current_step']} of 5.</p>
<form method="post" action="{PATH}/sign-out"><button>Sign out</button></form>
<p>Need help? Contact your Manzil setup coordinator.</p>""")
    # With no-referrer, browsers send Origin: null for a POST form navigation.
    response.headers["Referrer-Policy"] = "same-origin"
    return response


@router.get("/invite", include_in_schema=False, dependencies=[Depends(config)])
def invite_page():
    return page("Set up your agency", f"""
<p>Use the invited email to sign in and open your setup draft.</p>
<button type="button" id="start">Start setup</button><p id="status" role="status"></p>
<p>Already started? <a href="{PATH}">Client sign in</a></p>
<script>{INVITE_SCRIPT}</script>""")


@router.post("/invite", include_in_schema=False)
def invite_start(invite: InvitationRequest, request: Request, settings: SetupSettings):
    require_origin(request, settings)
    token_hash = store.hash_token(invite.token)
    with store.connection(settings.database_url) as conn:
        if not store.invitation_pending(conn, token_hash):
            raise HTTPException(410, "This invitation is unavailable")
    url, cookie = auth.begin_login(settings, token_hash)
    response = JSONResponse({"authorization_url": url})
    set_cookie(response, settings, "flow", cookie, auth.FLOW_SECONDS)
    return response


@router.get("/sign-in", include_in_schema=False)
def sign_in(settings: SetupSettings):
    url, cookie = auth.begin_login(settings)
    response = RedirectResponse(url, status_code=303)
    set_cookie(response, settings, "flow", cookie, auth.FLOW_SECONDS)
    return response


@router.get("/callback", include_in_schema=False)
def callback(request: Request, settings: SetupSettings):
    flow_cookie = request.cookies.get(cookie_name(settings, "flow"))
    params = request.query_params
    try:
        flow = auth.read_flow(settings, flow_cookie, params.get("state"))
        code = params.get("code")
        if not code or len(code) > 2048 or params.get("error"):
            raise auth.AuthenticationRejected
        principal, email = auth.verified_identity(settings, code, flow["verifier"])
        session = store.create_token()
        with store.connection(settings.database_url) as conn:
            store.start_session(conn, principal, session, invite_hash=flow["invite"], email=email)
            # Rotate the browser's session on every successful sign-in.
            store.end_session(conn, request.cookies.get(cookie_name(settings, "session")))
    except auth.AuthenticationRejected:
        return callback_error(settings, "Sign-in could not be completed. Start again.", 401)
    except auth.EmailVerificationRequired:
        return callback_error(settings, "Sign in with your verified invitation email.", 403)
    except auth.ProviderUnavailable:
        return callback_error(settings, "Sign-in is temporarily unavailable. Try again.", 503)
    except store.InvitationUnavailable:
        return callback_error(settings, "This invitation is unavailable. Contact Manzil for a new link.", 410)
    except (store.InvitationEmailMismatch, store.MembershipRequired):
        return callback_error(settings, "Open your invitation and use the email address it was sent to.", 403)
    except store.CoordinatorAlreadyAssigned:
        return callback_error(settings, "This sign-in already has a setup draft. Contact Manzil for help.", 409)
    response = RedirectResponse(settings.landing_path, status_code=303)
    clear_cookie(response, settings, "flow")
    set_cookie(response, settings, "session", session, store.SESSION_SECONDS)
    return response


def callback_error(settings, message, status):
    response = page("Client sign in", f'<p>{message}</p><p><a href="{PATH}">Return to setup</a></p>',
                    status=status)
    clear_cookie(response, settings, "flow")
    return response


@router.post("/sign-out", include_in_schema=False)
def sign_out(request: Request, settings: SetupSettings):
    require_origin(request, settings)
    token = request.cookies.get(cookie_name(settings, "session"))
    if store.hash_token(token) is not None:
        with store.connection(settings.database_url) as conn:
            store.end_session(conn, token)
    response = RedirectResponse(settings.landing_path, status_code=303)
    clear_cookie(response, settings, "flow")
    clear_cookie(response, settings, "session")
    return response


@router.get("/api/draft", response_model=Draft)
def my_draft(request: Request, settings: SetupSettings):
    with member_connection(request, settings) as conn:
        draft = store.get_draft(conn)
        if draft is None:
            raise HTTPException(404, "Draft not found")
        return draft


@router.get("/api/drafts/{draft_id}", response_model=Draft)
def read_draft(draft_id: UUID, request: Request, settings: SetupSettings):
    with member_connection(request, settings) as conn:
        draft = store.get_draft(conn, draft_id)
        if draft is None:
            raise HTTPException(404, "Draft not found")
        return draft


@router.patch("/api/drafts/{draft_id}/progress", response_model=Draft)
def update_progress(draft_id: UUID, progress: ProgressRequest, request: Request,
                    settings: SetupSettings):
    require_origin(request, settings)
    with member_connection(request, settings) as conn:
        draft = store.save_progress(conn, draft_id, progress.current_step, progress.expected_revision)
        if draft is not None:
            return draft
        if store.get_draft(conn, draft_id) is None:
            raise HTTPException(404, "Draft not found")
        raise HTTPException(409, "Draft progress changed. Reload your draft and try again.")


def questionnaire_for_member(conn):
    draft = store.get_questionnaire(conn)
    if draft is None:
        raise HTTPException(404, "Draft not found")
    draft["completed_steps"] = questions.completed_steps(draft["questionnaire"], draft["verified_email"])
    draft["sections"] = questions.SECTIONS
    return draft


@router.get("/api/questionnaire", response_model=QuestionnaireDraft)
def read_questionnaire(request: Request, settings: SetupSettings):
    with member_connection(request, settings) as conn:
        return questionnaire_for_member(conn)


@router.put("/api/drafts/{draft_id}/questionnaire/{step}", response_model=QuestionnaireDraft)
def save_section(draft_id: UUID, step: Annotated[int, Path(ge=1, le=questions.LAST_STEP)],
                 progress: SectionSave, request: Request, settings: SetupSettings):
    require_origin(request, settings)
    with member_connection(request, settings) as conn:
        draft = questionnaire_for_member(conn)
        if draft["id"] != draft_id:
            raise HTTPException(404, "Draft not found")
        answers, errors = questions.validate(step, progress.answers, draft["verified_email"],
                                              complete=progress.advance)
        if errors:
            raise HTTPException(422, {"message": "Check the answers marked below.", "fields": errors})
        current_step = min(step + int(progress.advance), questions.LAST_STEP)
        if store.save_questionnaire(conn, draft_id, step, answers, progress.expected_revision,
                                    current_step) is None:
            raise HTTPException(409, "Draft progress changed. Reload your draft and try again.")
        return questionnaire_for_member(conn)


def upload_storage_settings():
    storage = uploads.config()
    if storage is None:
        raise HTTPException(503, "Private uploads are temporarily unavailable.")
    return storage


@router.get("/api/drafts/{draft_id}/uploads", response_model=uploads.FileList)
def list_uploads(draft_id: UUID, request: Request, settings: SetupSettings):
    with member_connection(request, settings) as conn:
        if store.get_draft(conn, draft_id) is None:
            raise HTTPException(404, "Draft not found")
        return {"available": uploads.config() is not None, "files": uploads.list_files(conn, draft_id)}


@router.put("/api/drafts/{draft_id}/uploads/{upload_id}/grant", response_model=uploads.UploadGrant)
def grant_upload(draft_id: UUID, upload_id: UUID, upload: uploads.UploadRequest,
                 request: Request, settings: SetupSettings):
    require_origin(request, settings)
    with member_connection(request, settings) as conn:
        if store.get_draft(conn, draft_id) is None:
            raise HTTPException(404, "Draft not found")
        storage_settings = upload_storage_settings()
        try:
            media_type = uploads.validate_request(upload)
            row = uploads.prepare_file(conn, draft_id, upload_id, upload, media_type, storage_settings.bucket)
            if row is None:
                raise HTTPException(409, "Choose the same file to retry, or add the new file separately.")
            form = None if row["status"] == "staged" else uploads.StagingStorage(storage_settings).grant(row)
        except uploads.InvalidFile as exc:
            raise HTTPException(422, str(exc)) from None
        except uploads.StorageUnavailable:
            raise HTTPException(503, "Could not start the upload. Try again.") from None
        return {"file": row, "upload": form}


@router.post("/api/drafts/{draft_id}/uploads/{upload_id}/attempts/{attempt_id}/complete",
             response_model=uploads.DraftFile)
def complete_upload(draft_id: UUID, upload_id: UUID, attempt_id: UUID,
                    request: Request, settings: SetupSettings):
    require_origin(request, settings)
    with member_connection(request, settings) as conn:
        row = uploads.read_file(conn, draft_id, upload_id)
    if row is None:
        raise HTTPException(404, "File not found")
    if row["attempt_id"] != attempt_id:
        raise HTTPException(409, "A newer upload attempt is available. Refresh the file list and try again.")
    if row["status"] == "staged":
        return row
    if row["status"] == "rejected":
        raise HTTPException(422, row["validation_error"])

    storage_settings = upload_storage_settings()
    if row["bucket"] != storage_settings.bucket:
        raise HTTPException(409, "Upload the file again to use the current staging bucket.")
    version, error = None, None
    try:
        version = uploads.StagingStorage(storage_settings).verify(row)
    except uploads.FileMissing:
        raise HTTPException(409, "The file has not reached storage yet. Check again or reselect it to retry.") from None
    except uploads.InvalidFile as exc:
        error = str(exc)
    except uploads.StorageUnavailable:
        raise HTTPException(503, "Could not verify the file. Try again.") from None

    with member_connection(request, settings) as conn:
        stored = uploads.finish_file(conn, row, version=version, error=error)
        if stored is None:
            stored = uploads.read_file(conn, draft_id, upload_id)
    if stored is None or stored["attempt_id"] != attempt_id or stored["status"] == "pending":
        raise HTTPException(409, "A newer upload attempt is available. Refresh the file list and try again.")
    if stored["status"] == "rejected":
        raise HTTPException(422, stored["validation_error"])
    return stored
