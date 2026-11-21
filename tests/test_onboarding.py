import base64
import hashlib
import hmac
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import timedelta
from io import BytesIO
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import psycopg
import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from PIL import Image
from psycopg.types.json import Jsonb

from app import onboarding, outbound, queue, whatsapp
from app import onboarding_activation as activation
from app import onboarding_auth as auth
from app import onboarding_invite as operator
from app import onboarding_questionnaire as questions
from app import onboarding_store as store
from app import onboarding_uploads as uploads
from app.db import tenant_transaction
from app.web import app

ORIGIN = "https://setup.example.test"
HEADERS = {"Origin": ORIGIN}
SETUP = "/client-setup"
POOL = "us-east-1_TestPool"


@pytest.fixture
def settings():
    return auth.Settings(ORIGIN, "https://cognito.example.test", POOL, "sampleclient",
                         "local-client-placeholder", b"local-test-cookie-key-only" * 2, "unused")


@pytest.fixture
def portal(monkeypatch, app_role_db):
    admin, runtime, _ = app_role_db
    monkeypatch.setenv("DATABASE_URL", runtime)
    monkeypatch.setenv("ONBOARDING_ENABLED", "true")
    monkeypatch.setenv("ONBOARDING_ORIGIN", ORIGIN)
    monkeypatch.setenv("ONBOARDING_COGNITO_ORIGIN", "https://cognito.example.test")
    monkeypatch.setenv("ONBOARDING_COGNITO_POOL_ID", POOL)
    monkeypatch.setenv("ONBOARDING_COGNITO_CLIENT_ID", "sampleclient")
    monkeypatch.setenv("ONBOARDING_COGNITO_CLIENT_SECRET", "local-client-placeholder")
    monkeypatch.setenv("ONBOARDING_COOKIE_SECRET", "local-test-cookie-key-only" * 2)
    identities = {}
    monkeypatch.setattr(auth, "verified_identity", lambda config, code, verifier: identities[code])
    return admin, runtime, identities


def invite(admin, email, name="Test Realty", ttl=timedelta(hours=1)):
    token = store.create_token()
    with store.connection(admin) as conn:
        draft = store.issue_invitation(conn, store.hash_token(token), ttl, agency_name=name, email=email)
    return draft, token


def state_from(url):
    return parse_qs(urlsplit(url).query)["state"][0]


def start(client, token=None):
    if token is None:
        response = client.get(f"{SETUP}/sign-in", follow_redirects=False)
        assert response.status_code == 303
        return state_from(response.headers["location"])
    response = client.post(f"{SETUP}/invite", json={"token": token}, headers=HEADERS)
    assert response.status_code == 200
    return state_from(response.json()["authorization_url"])


def finish(client, state, code):
    return client.get(f"{SETUP}/callback", params={"state": state, "code": code}, follow_redirects=False)


def complete_questionnaire(client, draft_id, *, sharing="None"):
    answers_by_step = {}
    for section in questions.SECTIONS:
        step, answers = section["id"], {}
        for field in section["fields"]:
            if not field["required"] or not questions.applies(field, answers) or field["type"] == "verified_email":
                continue
            kind = field["type"]
            answers[field["key"]] = {
                "select": field.get("options", [""])[0],
                "checkboxes": field.get("options", [])[:1],
                "phone": "+92 300 0000000",
                "whatsapp_number": "+92 300 0000000",
                "roster": [{"name": "Test", "phone": "+92 300 0000000", "role": "Broker", "coverage": "Test"}],
            }.get(kind, "Test answer")
        if step == 4:
            answers["inventory.sharing_restrictions"] = sharing
        answers_by_step[step] = answers
        response = client.put(f"{SETUP}/api/drafts/{draft_id}/questionnaire/{step}", json={
            "answers": answers, "expected_revision": step - 1, "advance": True,
        }, headers=HEADERS)
        assert response.status_code == 200, response.json()
    return answers_by_step


def test_setup_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("ONBOARDING_ENABLED", raising=False)
    with TestClient(app) as client:
        assert client.get(SETUP).status_code == 404
        assert client.get(f"{SETUP}/api/draft").status_code == 404
        assert client.get("/live").status_code == 200


def test_signed_flow_binds_state_and_pkce_and_expires(monkeypatch, settings):
    monkeypatch.setattr(auth.time, "time", lambda: 1000)
    invite_hash = store.hash_token(store.create_token())
    url, cookie = auth.begin_login(settings, invite_hash)
    params = parse_qs(urlsplit(url).query)
    state = params["state"][0]
    flow = auth.read_flow(settings, cookie, state)
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(flow["verifier"].encode()).digest(),
    ).decode().rstrip("=")
    assert flow["invite"] == invite_hash
    assert params["code_challenge"] == [expected]
    assert params["code_challenge_method"] == ["S256"]
    assert params["redirect_uri"] == [f"{ORIGIN}{SETUP}/callback"]
    assert params["scope"] == ["openid email"]
    with pytest.raises(auth.AuthenticationRejected):
        auth.read_flow(settings, cookie, store.create_token())
    with pytest.raises(auth.AuthenticationRejected):
        auth.read_flow(settings, "x" + cookie, state)
    monkeypatch.setattr(auth.time, "time", lambda: 1000 + auth.FLOW_SECONDS)
    with pytest.raises(auth.AuthenticationRejected):
        auth.read_flow(settings, cookie, state)


@pytest.mark.parametrize("verified", ["true", "false", None])
def test_cognito_exchanges_code_and_requires_verified_email(monkeypatch, settings, verified):
    requests = []
    subject = str(uuid4())

    def provider(request):
        requests.append(request)
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "test-access"})
        assert request.url.path == "/oauth2/userInfo"
        return httpx.Response(200, json={
            "sub": subject, "email": "Coordinator@Example.test", "email_verified": verified,
        })

    client_type = httpx.Client
    monkeypatch.setattr(auth.httpx, "Client", lambda **kwargs: client_type(
        transport=httpx.MockTransport(provider), **kwargs,
    ))
    if verified == "true":
        assert auth.verified_identity(settings, "test-code", "test-verifier") == (
            f"{POOL}:{subject}", "coordinator@example.test",
        )
    else:
        with pytest.raises(auth.EmailVerificationRequired):
            auth.verified_identity(settings, "test-code", "test-verifier")
    exchange, user_info = requests
    assert exchange.url.host == "cognito.example.test"
    assert parse_qs(exchange.content.decode()) == {
        "grant_type": ["authorization_code"], "code": ["test-code"],
        "redirect_uri": [f"{ORIGIN}{SETUP}/callback"], "code_verifier": ["test-verifier"],
    }
    assert exchange.headers["authorization"].startswith("Basic ")
    assert user_info.headers["authorization"] == "Bearer test-access"


def test_callback_queries_are_redacted():
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "%s", (
        f"{SETUP}/callback?code=opaque&state=opaque",
    ), None)
    onboarding.RedactCallbackQueryFilter().filter(record)
    assert record.getMessage() == f"{SETUP}/callback"


def test_coordinators_accept_invites_resume_and_stay_isolated(portal):
    admin, runtime, identities = portal
    identities["pearl"] = (f"{POOL}:{uuid4()}", "pearl@example.test")
    identities["cedar"] = (f"{POOL}:{uuid4()}", "cedar@example.test")
    a, link_a = invite(admin, identities["pearl"][1], name="Pearl Realty")
    b, link_b = invite(admin, identities["cedar"][1], name="Cedar Realty")

    with TestClient(app, base_url=ORIGIN) as first, TestClient(app, base_url=ORIGIN) as second:
        assert first.get(f"{SETUP}/api/draft").status_code == 401
        accepted = finish(first, start(first, link_a), "pearl")
        assert accepted.status_code == 303
        session_header = accepted.headers.get_list("set-cookie")[-1]
        assert "__Host-manzil_setup_session=" in session_header
        assert "Secure" in session_header and "HttpOnly" in session_header and "SameSite=lax" in session_header
        summary = first.get(SETUP)
        assert "Pearl Realty" in summary.text
        assert summary.headers["Referrer-Policy"] == "same-origin"
        assert accepted.headers["Referrer-Policy"] == "no-referrer"
        assert finish(second, start(second, link_b), "cedar").status_code == 303

        progress = {"current_step": 3, "expected_revision": 0}
        assert first.patch(f"{SETUP}/api/drafts/{a}/progress", json=progress).status_code == 403
        own = first.patch(f"{SETUP}/api/drafts/{a}/progress", json=progress, headers=HEADERS)
        assert own.json()["revision"] == 1 and own.json()["current_step"] == 3
        assert first.patch(f"{SETUP}/api/drafts/{a}/progress", json=progress, headers=HEADERS).status_code == 409
        assert second.get(f"{SETUP}/api/drafts/{a}").status_code == 404
        assert second.patch(f"{SETUP}/api/drafts/{a}/progress", json=progress, headers=HEADERS).status_code == 404
        assert first.get(f"{SETUP}/api/drafts/{b}").status_code == 404

        assert first.post(f"{SETUP}/sign-out", headers=HEADERS, follow_redirects=False).status_code == 303
        assert first.get(f"{SETUP}/api/draft").status_code == 401
    with TestClient(app, base_url=ORIGIN) as another_device:
        assert finish(another_device, start(another_device), "pearl").status_code == 303
        resumed = another_device.get(f"{SETUP}/api/draft").json()
        assert resumed["id"] == str(a) and resumed["current_step"] == 3 and resumed["revision"] == 1

    with store.connection(runtime) as conn:
        assert store.get_draft(conn) is None
        assert conn.execute("SELECT * FROM onboarding_membership").fetchall() == []
        assert conn.execute("SELECT * FROM onboarding_invitation").fetchall() == []
        assert conn.execute("SELECT * FROM onboarding_session").fetchall() == []
    with store.connection(admin) as conn:
        for table in ("agency", "staff", "inbound_event", "job", "outbound_message"):
            assert conn.execute(f"SELECT count(*) AS total FROM {table}").fetchone()["total"] == 0


def test_expired_wrong_account_and_reused_invites(portal):
    admin, _, identities = portal
    identities["right"] = (f"{POOL}:{uuid4()}", "right@example.test")
    identities["other"] = (f"{POOL}:{uuid4()}", "other@example.test")
    _, expired = invite(admin, "expired@example.test", ttl=timedelta(seconds=-1))
    draft, token = invite(admin, identities["right"][1])
    with TestClient(app, base_url=ORIGIN) as client:
        for unavailable in (expired, store.create_token()):
            response = client.post(f"{SETUP}/invite", json={"token": unavailable}, headers=HEADERS)
            assert response.status_code == 410
        assert finish(client, start(client), "other").status_code == 403
        assert finish(client, start(client, token), "other").status_code == 403
        assert client.get(f"{SETUP}/api/draft").status_code == 401
        assert finish(client, start(client, token), "right").status_code == 303
        assert client.get(f"{SETUP}/api/draft").json()["id"] == str(draft)
        assert client.post(f"{SETUP}/invite", json={"token": token}, headers=HEADERS).status_code == 410


def test_invite_is_rechecked_after_login_starts(portal):
    admin, _, identities = portal
    identities["right"] = (f"{POOL}:{uuid4()}", "right@example.test")
    draft, token = invite(admin, identities["right"][1])
    with TestClient(app, base_url=ORIGIN) as client:
        state = start(client, token)
        with store.connection(admin) as conn:
            conn.execute("UPDATE onboarding_invitation SET expires_at = now() WHERE draft_id = %s", (draft,))
        assert finish(client, state, "right").status_code == 410
        assert client.get(f"{SETUP}/api/draft").status_code == 401


def test_acceptance_is_atomic(portal):
    admin, runtime, _ = portal
    email = "coordinator@example.test"
    draft, token = invite(admin, email)
    principal = f"{POOL}:{uuid4()}"

    def accept():
        try:
            with store.connection(runtime) as conn:
                store.start_session(conn, principal, store.create_token(),
                                    invite_hash=store.hash_token(token), email=email)
        except store.InvitationUnavailable:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(accept) for _ in range(2)]
        assert sorted(attempt.result() for attempt in attempts) == [False, True]
    with store.connection(admin) as conn:
        assert conn.execute("SELECT draft_id FROM onboarding_membership").fetchone()["draft_id"] == draft
        assert conn.execute("SELECT count(*) AS total FROM onboarding_session").fetchone()["total"] == 1


def test_operator_reissues_link_for_same_draft(portal, monkeypatch, tmp_path, capsys):
    admin, runtime, _ = portal
    monkeypatch.setenv("ONBOARDING_OPERATOR_DATABASE_URL", admin)
    original = tmp_path / "original.txt"
    replacement = tmp_path / "replacement.txt"
    assert operator.main([
        "--agency", "Pearl Realty", "--email", "Coordinator@Example.test", "--private-link-file", str(original),
    ]) == 0
    with store.connection(admin) as conn:
        draft = conn.execute("SELECT draft_id FROM onboarding_invitation").fetchone()["draft_id"]
    assert operator.main(["--reissue", str(draft), "--private-link-file", str(replacement)]) == 0
    old_token = urlsplit(original.read_text().strip()).fragment
    new_token = urlsplit(replacement.read_text().strip()).fragment
    assert old_token != new_token
    output = capsys.readouterr().out
    assert old_token not in output and new_token not in output
    with store.connection(runtime) as conn:
        assert not store.invitation_pending(conn, store.hash_token(old_token))
        assert store.invitation_pending(conn, store.hash_token(new_token))


def test_questionnaire_saves_persists_and_keeps_agencies_isolated(portal, monkeypatch):
    admin, _, identities = portal
    identities["pearl"] = (f"{POOL}:{uuid4()}", "pearl@example.test")
    identities["cedar"] = (f"{POOL}:{uuid4()}", "cedar@example.test")
    a, link_a = invite(admin, identities["pearl"][1], name="Pearl Realty")
    _, link_b = invite(admin, identities["cedar"][1], name="Cedar Realty")
    monkeypatch.setenv("ONBOARDING_QUESTIONNAIRE_ENABLED", "true")
    url = f"{SETUP}/api/drafts/{a}/questionnaire/1"
    payload = {"answers": {"agency.name": "Pearl Realty"}, "expected_revision": 0}

    with TestClient(app, base_url=ORIGIN) as first, TestClient(app, base_url=ORIGIN) as second:
        assert first.get(f"{SETUP}/api/questionnaire").status_code == 401
        response = finish(first, start(first, link_a), "pearl")
        assert response.headers["location"] == "/onboarding"
        assert finish(second, start(second, link_b), "cedar").status_code == 303

        opened = first.get(f"{SETUP}/api/questionnaire").json()
        assert opened["verified_email"] == "pearl@example.test"
        assert opened["completed_steps"] == [] and opened["questionnaire"] == {}
        assert [len(section["fields"]) for section in opened["sections"]] == [12, 8, 7, 7, 9]
        assert second.get(f"{SETUP}/api/questionnaire").json()["verified_email"] == "cedar@example.test"
        assert second.put(url, json=payload, headers=HEADERS).status_code == 404
        assert first.put(url, json=payload).status_code == 403

        invalid = first.put(url, json=payload | {"advance": True}, headers=HEADERS)
        assert invalid.status_code == 422
        assert "coordinator.phone" in invalid.json()["detail"]["fields"]
        bad_email = payload | {"answers": {"coordinator.email": "different@example.test"}}
        assert first.put(url, json=bad_email, headers=HEADERS).status_code == 422
        assert first.put(url, json=payload, headers=HEADERS).json()["current_step"] == 1
        assert first.put(url, json=payload, headers=HEADERS).status_code == 409

        complete = {
            "agency.name": "Pearl Realty", "agency.display_name": "Pearl", "agency.office_address": "Karachi",
            "agency.business_hours": "Weekdays", "coordinator.name": "A. Coordinator",
            "coordinator.phone": "+92 300 0000000", "agency.approver": "A. Coordinator",
            "agency.office_count": "One office", "agency.initial_branches": "Karachi",
        }
        result = first.put(url, json={"answers": complete, "expected_revision": 1, "advance": True},
                           headers=HEADERS).json()
        assert result["completed_steps"] == [1] and result["current_step"] == 2
        assert result["revision"] == 2
        assert "questionnaire" not in first.get(f"{SETUP}/api/draft").json()

    with TestClient(app, base_url=ORIGIN) as another_device:
        assert finish(another_device, start(another_device), "pearl").status_code == 303
        resumed = another_device.get(f"{SETUP}/api/questionnaire").json()
        assert resumed["id"] == str(a) and resumed["current_step"] == 2
        assert resumed["questionnaire"] == {"1": complete}


def test_private_upload_retries_validation_and_isolation(portal, monkeypatch):
    admin, _, identities = portal
    identities["pearl"] = (f"{POOL}:{uuid4()}", "pearl@example.test")
    identities["cedar"] = (f"{POOL}:{uuid4()}", "cedar@example.test")
    draft, pearl = invite(admin, identities["pearl"][1])
    _, cedar = invite(admin, identities["cedar"][1])
    monkeypatch.setenv("ONBOARDING_UPLOAD_BUCKET", "test-uploads")
    monkeypatch.setenv("ONBOARDING_UPLOAD_AWS_PROFILE", "portal-only")
    monkeypatch.setenv("S3_BUCKET", "test-active-media")
    monkeypatch.setenv("S3_REGION", "us-east-1")
    objects = {}
    grants = []

    class S3:
        def generate_presigned_post(self, *, Bucket, Key, Fields, Conditions, ExpiresIn):
            assert Bucket == "test-uploads"
            assert ExpiresIn == 300
            assert all({name: value} in Conditions for name, value in Fields.items())
            grants.append(Conditions)
            return {"url": "https://test-uploads.example.test", "fields": Fields | {"key": Key}}

        def get_object(self, *, Bucket, Key):
            assert Bucket == "test-uploads"
            if Key not in objects:
                raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
            data, mime = objects[Key]
            return {"Body": BytesIO(data), "ContentLength": len(data), "ContentType": mime, "VersionId": "v1"}

    class AWS:
        def __init__(self, *, profile_name):
            assert profile_name == "portal-only"

        def client(self, service, *, region_name, config):
            assert service == "s3" and region_name == "us-east-1"
            assert config.signature_version == "s3v4"
            return S3()

    monkeypatch.setattr(uploads.boto3, "Session", AWS)
    url = f"{SETUP}/api/drafts/{draft}/uploads"
    upload_id = uuid4()
    grant_url = f"{url}/{upload_id}/grant"
    image = BytesIO()
    Image.new("RGB", (2, 2)).save(image, format="PNG")
    data = image.getvalue()
    payload = {"kind": "photo", "filename": "front.png", "size_bytes": len(data),
               "sha256": hashlib.sha256(data).hexdigest(), "property_reference": "P-102"}

    with TestClient(app, base_url=ORIGIN) as first, TestClient(app, base_url=ORIGIN) as second:
        assert finish(first, start(first, pearl), "pearl").status_code == 303
        assert finish(second, start(second, cedar), "cedar").status_code == 303
        assert second.get(url).status_code == 404
        assert second.put(grant_url, json=payload, headers=HEADERS).status_code == 404
        assert first.put(grant_url, json=payload).status_code == 403
        assert first.put(grant_url, json=payload | {"property_reference": None}, headers=HEADERS).status_code == 422
        assert not grants

        first_grant = first.put(grant_url, json=payload, headers=HEADERS).json()
        attempt = first_grant["file"]["attempt_id"]
        assert first_grant["file"]["status"] == "pending"
        assert first_grant["upload"]["fields"]["key"] == f"staged/{draft}/{upload_id}/{attempt}"
        assert first_grant["upload"]["fields"]["x-amz-checksum-sha256"] == base64.b64encode(
            hashlib.sha256(data).digest(),
        ).decode()
        assert ["content-length-range", len(data), len(data)] in grants[0]
        old_completion = f"{url}/{upload_id}/attempts/{attempt}/complete"
        assert second.post(old_completion, headers=HEADERS).status_code == 404
        assert first.post(old_completion, headers=HEADERS).status_code == 409

        retry = first.put(grant_url, json=payload, headers=HEADERS).json()
        assert retry["file"]["attempt_id"] != attempt
        assert first.post(old_completion, headers=HEADERS).status_code == 409
        fields = retry["upload"]["fields"]
        objects[fields["key"]] = (data, fields["Content-Type"])
        completion = f"{url}/{upload_id}/attempts/{retry['file']['attempt_id']}/complete"
        result = first.post(completion, headers=HEADERS).json()
        assert result["status"] == "staged" and result["property_reference"] == "P-102"
        assert first.post(completion, headers=HEADERS).json() == result
        assert first.put(grant_url, json=payload, headers=HEADERS).json() == {"file": result, "upload": None}

        invalid = b"fake PDF"
        other_id = uuid4()
        receipt = first.put(f"{url}/{other_id}/grant", json={
            "kind": "brochure", "filename": "brochure.pdf", "size_bytes": len(invalid),
            "sha256": hashlib.sha256(invalid).hexdigest(),
        }, headers=HEADERS).json()
        fields = receipt["upload"]["fields"]
        objects[fields["key"]] = (invalid, fields["Content-Type"])
        rejection = first.post(f"{url}/{other_id}/attempts/{receipt['file']['attempt_id']}/complete", headers=HEADERS)
        assert rejection.status_code == 422 and "PDF" in rejection.json()["detail"]
        files = {entry["id"]: entry for entry in first.get(url).json()["files"]}
        assert files[str(upload_id)] == result
        assert files[str(other_id)]["status"] == "rejected"

    with store.connection(admin) as conn:
        assert conn.execute("SELECT s3_version FROM onboarding_upload WHERE id = %s", (upload_id,)).fetchone() == {
            "s3_version": "v1",
        }
        assert conn.execute("SELECT count(*) AS total FROM property_media").fetchone()["total"] == 0
        assert conn.execute("SELECT count(*) AS total FROM property").fetchone()["total"] == 0


def test_review_round_trip_is_idempotent_and_scoped(portal, monkeypatch):
    admin, _, identities = portal
    for person in ("pearl", "cedar", "staff"):
        identities[person] = (f"{POOL}:{uuid4()}", f"{person}@example.test")
    draft_id, pearl = invite(admin, identities["pearl"][1], name="Pearl Realty")
    _, cedar = invite(admin, identities["cedar"][1], name="Cedar Realty")
    monkeypatch.setenv("ONBOARDING_REVIEW_ENABLED", "true")
    monkeypatch.setenv("ONBOARDING_REVIEWER_EMAILS", "staff@example.test, backup@example.test")
    url = f"{SETUP}/api/drafts/{draft_id}"
    queue = f"{SETUP}/api/review/queue"
    detail = f"{queue}/{draft_id}"
    file_id, attempt_id = uuid4(), uuid4()
    with store.connection(admin) as conn:
        conn.execute(
            """
            INSERT INTO onboarding_upload (
                draft_id, id, attempt_id, kind, filename, size_bytes, content_type, sha256,
                property_reference, bucket, status, s3_version
            ) VALUES
                (%s, %s, %s, 'photo', 'front.png', 100, 'image/png', %s, 'P-102', 'test-bucket', 'staged', 'v42'),
                (%s, %s, %s, 'inventory', 'pending.csv', 140, 'text/csv', %s, NULL, 'test-bucket', 'pending', NULL)
            """,
            (draft_id, file_id, attempt_id, "0" * 64, draft_id, uuid4(), uuid4(), "0" * 64),
        )

    with (TestClient(app, base_url=ORIGIN) as client, TestClient(app, base_url=ORIGIN) as other,
          TestClient(app, base_url=ORIGIN) as team):
        assert finish(client, start(client, pearl), "pearl").status_code == 303
        assert finish(other, start(other, cedar), "cedar").status_code == 303
        assert client.get(queue).status_code == 401
        state = state_from(client.get(f"{SETUP}/review/sign-in", follow_redirects=False).headers["location"])
        assert finish(client, state, "pearl").status_code == 403
        assert client.get(queue).status_code == 401
        state = state_from(team.get(f"{SETUP}/review/sign-in", follow_redirects=False).headers["location"])
        assert finish(team, state, "staff").headers["location"] == "/onboarding-review"
        assert team.get(f"{SETUP}/api/questionnaire").status_code == 401
        assert team.get(queue).json()["items"] == []
        assert team.get(detail).status_code == 404
        assert other.post(f"{url}/submit", headers=HEADERS, json={"expected_revision": 0}).status_code == 404
        assert client.post(f"{url}/submit", headers=HEADERS, json={"expected_revision": 0}).status_code == 422

        answers_by_step = complete_questionnaire(client, draft_id)

        with ThreadPoolExecutor(max_workers=2) as threads:
            responses = list(threads.map(lambda _: client.post(f"{url}/submit", headers=HEADERS, json={
                "expected_revision": 5,
            }), range(2)))
        assert [response.status_code for response in responses] == [200, 200]
        receipt = responses[0].json()
        assert [event["action"] for event in receipt["review"]["history"]] == ["submitted"]
        assert team.get(queue).json()["items"][0]["owner"] == "pearl@example.test"
        assert team.get(detail).json()["files"] == [{
            "id": str(file_id), "kind": "photo", "filename": "front.png", "size_bytes": 100, "property_reference": "P-102",
        }]
        assert client.put(f"{url}/questionnaire/2", headers=HEADERS, json={
            "expected_revision": receipt["revision"], "answers": answers_by_step[2],
        }).status_code == 409

        review = team.post(detail, headers=HEADERS, json={
            "action": "return", "section": 2, "note": "Update the verification contact.", "expected_revision": 6,
        })
        assert review.status_code == 200, review.json()
        assert review.json()["review"]["reviewer"] == "staff@example.test"
        returned = client.get(f"{SETUP}/api/questionnaire").json()
        assert returned["review"]["status"] == "changes_requested"
        assert returned["review"]["history"][0]["note"] == "Update the verification contact."
        assert returned["review"]["history"][0]["actor_email"] is None
        assert client.put(f"{url}/questionnaire/1", headers=HEADERS, json={
            "expected_revision": 7, "answers": answers_by_step[1],
        }).status_code == 409
        updated_answers = answers_by_step[2] | {"whatsapp.verification_contact": "Updated contact"}
        updated = client.put(f"{url}/questionnaire/2", headers=HEADERS, json={
            "expected_revision": 7, "answers": updated_answers, "advance": True,
        })
        assert updated.status_code == 200, updated.json()
        assert team.get(detail).json()["questionnaire"]["2"] == answers_by_step[2]
        submitted = client.post(f"{url}/submit", headers=HEADERS, json={"expected_revision": 8}).json()
        assert submitted["review"]["status"] == "submitted"
        assert team.get(detail).json()["questionnaire"]["2"] == updated_answers
        assert team.post(detail, headers=HEADERS, json={"expected_revision": 8, "action": "approve"}).status_code == 409
        approval = team.post(detail, headers=HEADERS, json={"expected_revision": 9, "action": "approve"}).json()
        assert approval["review"]["status"] == "approved"
        approved = client.get(f"{SETUP}/api/questionnaire").json()
        assert [event["action"] for event in approved["review"]["history"]] == [
            "approved", "resubmitted", "returned", "submitted",
        ]
        assert team.get(queue).json()["items"][0]["status"] == approved["review"]["status"]
        monkeypatch.setenv("ONBOARDING_REVIEWER_EMAILS", "backup@example.test")
        assert team.get(queue).status_code == 401

    with store.connection(admin) as conn:
        snapshot = conn.execute(
            "SELECT snapshot FROM onboarding_review_event WHERE draft_id = %s AND action = 'submitted'",
            (draft_id,),
        ).fetchone()["snapshot"]
        assert snapshot["files"][0]["version"] == "v42"
        assert snapshot["files"][0]["key"] == f"staged/{draft_id}/{file_id}/{attempt_id}"
        assert snapshot["questionnaire"]["2"] == answers_by_step[2]


def test_assisted_activation_import_and_launch_are_gated(portal, monkeypatch):
    admin, _, identities = portal
    identities["client"] = (f"{POOL}:{uuid4()}", "client@example.test")
    identities["staff"] = (f"{POOL}:{uuid4()}", "staff@example.test")
    draft, invite_token = invite(admin, identities["client"][1])
    monkeypatch.setenv("ONBOARDING_REVIEW_ENABLED", "true")
    monkeypatch.setenv("ONBOARDING_REVIEWER_EMAILS", identities["staff"][1])
    monkeypatch.setenv("ONBOARDING_ACTIVATION_ENABLED", "true")
    monkeypatch.setenv("S3_BUCKET", "test-active-media")
    monkeypatch.setenv("META_APP_SECRET", "local-test-webhook-key")
    monkeypatch.delenv("WEBHOOK_SENDER_AGENCIES", raising=False)
    files = [
        {"id": str(uuid4()), "kind": kind, "filename": name, "property_reference": reference, "sha256": digest,
         "size_bytes": 100, "content_type": "text/csv" if kind == "inventory" else "image/png",
         "bucket": "test-private", "key": f"staged/{draft}/{name}", "version": "pinned-v1"}
        for kind, name, reference, digest in (
            ("inventory", "inventory.csv", None, "0" * 64),
            ("photo", "matching.png", "p-1", "1" * 64),
            ("photo", "restricted.png", "P-2", "2" * 64),
            ("photo", "missing.png", "P-X", "3" * 64),
        )
    ]
    image = BytesIO()
    Image.new("RGB", (10, 10)).save(image, format="PNG")
    data = b"""property_reference,area,property_type,purpose,status,price_pkr,size,size_unit,bedrooms,customer_sharing_restrictions
P-1,CLF,apartment,sale,active,1000000,100,sq_yd,2,None
P-2,CLF,apartment,sale,active,1000000,100,sq_yd,2,Keep private
DUP,CLF,plot,sale,active,1000000,100,sq_yd,,
dup,CLF,plot,sale,active,1000000,100,sq_yd,,
BROKEN,CLF,plot,sale,active,unknown,100,sq_yd,,
UNSELECTED,CLF,plot,sale,active,1000000,100,sq_yd,,
"""
    reads, writes = [], []

    def read_file(file):
        reads.append(file["id"])
        assert file["version"] == "pinned-v1"
        return data if file["kind"] == "inventory" else image.getvalue()

    class MediaStore:
        def __init__(self, bucket, region, endpoint):
            assert bucket == "test-active-media"

        def put(self, key, body, content_type, cache_control):
            assert content_type == "image/jpeg" and cache_control == "private, no-store"
            writes.append(key)
            if len(writes) == 1:
                raise ClientError({"Error": {"Code": "InternalError"}}, "PutObject")

    monkeypatch.setattr(activation, "staged_file", read_file)
    monkeypatch.setattr(activation.media, "S3Storage", MediaStore)

    with store.connection(admin) as conn:
        city = conn.execute("INSERT INTO location (level, name, city_code) VALUES ('city', 'Karachi', 'KHI') "
                            "RETURNING id").fetchone()["id"]
        area = conn.execute(
            "INSERT INTO location (level, parent_id, parent_level, name, code) "
            "VALUES ('area', %s, 'city', 'Clifton', 'CLF') RETURNING id", (city,),
        ).fetchone()["id"]
        conn.execute("INSERT INTO location_alias (location_id, alias) VALUES (%s, 'Clifton')", (area,))

    path = f"{SETUP}/api/review/queue/{draft}/activation"
    with TestClient(app, base_url=ORIGIN) as team, TestClient(app, base_url=ORIGIN) as client:
        assert finish(client, start(client, invite_token), "client").status_code == 303
        assert client.get(path).status_code == 401
        state = state_from(team.get(f"{SETUP}/review/sign-in", follow_redirects=False).headers["location"])
        assert finish(team, state, "staff").status_code == 303
        assert team.get(path).status_code == 404
        with store.connection(admin) as conn:
            snapshot = {"agency_name": "Test Realty", "owner": identities["client"][1], "files": files,
                        "questionnaire": {"4": {"inventory.sharing_restrictions": "None",
                        "inventory.material_permission": "Yes - permission confirmed for all supplied material"}}}
            conn.execute("UPDATE onboarding_draft SET review_status = 'approved', revision = 2 WHERE id = %s", (draft,))
            conn.execute(
                """
                INSERT INTO onboarding_review_event (draft_id, source_revision, action, actor_email, snapshot)
                VALUES (%s, 1, 'submitted', %s, %s)
                """, (draft, identities["client"][1], Jsonb(snapshot)),
            )

        def run(action, revision, **values):
            return team.post(path, headers=HEADERS, json={"expected_revision": revision, "action": action, **values})

        assert run("launch", 0, note="Approval", signed_off=True).status_code == 409
        assert run("preview", 0, file_id=str(uuid4())).status_code == 422
        response = run("preview", 0, file_id=files[0]["id"])
        assert response.status_code == 200, response.json()
        preview = response.json()["preview"]
        assert [row["row"] for row in preview["rows"] if row["errors"]] == [4, 5, 6]
        assert "Duplicate" in preview["rows"][2]["errors"][0]
        assert preview["rows"][1]["status"] == "on_hold"
        assert [photo["private_reason"] is None for photo in preview["photos"]] == [True, False, False]
        assert run("approve", 1, preview_id=preview["id"], row_numbers=[4], note="Review").status_code == 422
        assert run("approve", 1, preview_id=preview["id"], row_numbers=[2, 3],
                   photo_ids=[files[2]["id"]], note="Review").status_code == 422
        assert run("approve", 1, preview_id=preview["id"], row_numbers=[2, 3],
                   photo_ids=[files[1]["id"]], note="Reviewed file sharing").status_code == 200
        phone = "1234567890"
        customer, broker = "923000000001", "923000000002"
        prepared = run("prepare", 2, phone_number_id=phone, customer_number="+" + customer,
                       broker_number="+" + broker, broker_name="Test Broker")
        assert prepared.status_code == 200, prepared.json()
        agency = prepared.json()["agency_id"]
        assert run("import", 3).status_code == 503
        with store.connection(admin) as conn:
            assert conn.execute("SELECT count(*) AS n FROM property WHERE agency_id = %s",
                                (agency,)).fetchone()["n"] == 0
        imported = run("import", 3)
        assert imported.status_code == 200, imported.json()
        assert run("import", 3).json()["imported_at"] == imported.json()["imported_at"]
        assert reads == [files[0]["id"], files[1]["id"], files[1]["id"]]
        assert writes == [f"tenant/{agency}/activation/{files[1]['id']}.jpg"] * 2

        def webhook(senders):
            body = json.dumps({"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": {
                "metadata": {"phone_number_id": phone},
                "messages": [{"id": f"wamid.{uuid4()}", "from": number, "type": "text", "text": {"body": "Test"}}
                             for number in senders],
            }}]}]}).encode()
            signature = "sha256=" + hmac.new(b"local-test-webhook-key", body, hashlib.sha256).hexdigest()
            return client.post("/webhook", content=body, headers={"X-Hub-Signature-256": signature})

        assert run("verify_call", 4, note="Verified on call").status_code == 409
        monkeypatch.setenv("WEBHOOK_SENDER_AGENCIES", f"{phone}={agency}")
        assert webhook([customer]).status_code == 200
        with store.connection(admin) as conn:
            assert conn.execute("SELECT is_active FROM agency WHERE id = %s", (agency,)).fetchone() == {"is_active": False}
            assert conn.execute("SELECT status FROM property WHERE agency_id = %s ORDER BY listing_code",
                                (agency,)).fetchall() == [{"status": "active"}, {"status": "on_hold"}]
            assert conn.execute("SELECT count(*) AS n FROM inbound_event WHERE agency_id = %s",
                                (agency,)).fetchone()["n"] == 0
        assert run("verify_call", 4, note="Verified on call").status_code == 200
        assert run("broker", 5, note="Checked").status_code == 409
        assert run("customer", 5, note="Checked").status_code == 409
        assert webhook([customer, broker, "923000000003"]).status_code == 200
        with store.connection(admin) as conn:
            assert conn.execute("SELECT count(*) AS n FROM inbound_event WHERE agency_id = %s",
                                (agency,)).fetchone()["n"] == 2
            conn.execute("UPDATE job SET status = 'succeeded', completed_at = now() WHERE agency_id = %s", (agency,))
            for number in (customer, broker):
                conversation = conn.execute("INSERT INTO conversation (agency_id, customer_wa_id) VALUES (%s, %s) "
                                            "RETURNING id", (agency, number)).fetchone()["id"]
                message = conn.execute("INSERT INTO message (agency_id, conversation_id, direction, message_type) "
                                       "VALUES (%s, %s, 'outbound', 'text') RETURNING id",
                                       (agency, conversation)).fetchone()["id"]
                conn.execute(
                    """
                    INSERT INTO outbound_message (agency_id, conversation_id, message_id, dedupe_key, recipient_wa_id,
                        payload, status, provider_message_id, sent_at)
                    VALUES (%s, %s, %s, %s, %s, '{}'::jsonb, 'sent', %s, now())
                    """, (agency, conversation, message, number, number, f"wamid.test.{number}"),
                )
        assert run("customer", 5, note="Received property reply").status_code == 200
        assert run("broker", 6, note="Received brief and took handoff").status_code == 200
        assert run("launch", 7, note="Agency approver signed").status_code == 422
        monkeypatch.setenv("WEBHOOK_SENDER_AGENCIES", f"{phone}={uuid4()}")
        assert run("launch", 7, note="Agency approver signed", signed_off=True).status_code == 409
        monkeypatch.setenv("WEBHOOK_SENDER_AGENCIES", f"{phone}={agency}")
        launched = run("launch", 7, note="Agency approver signed and Manzil approved.", signed_off=True)
        assert launched.status_code == 200, launched.json()
        assert client.get(f"{SETUP}/api/questionnaire").json()["review"]["status"] == "live"
        assert team.get(f"{SETUP}/api/review/queue").json()["items"][0]["status"] == "live"
        assert run("launch", 7, note="Retry", signed_off=True).json()["live_at"] == launched.json()["live_at"]

    with store.connection(admin) as conn:
        assert conn.execute("SELECT is_active FROM agency WHERE id = %s", (agency,)).fetchone() == {"is_active": True}
        assert conn.execute("SELECT 1 FROM onboarding_test_window WHERE agency_id = %s", (agency,)).fetchone() is None
        assert conn.execute("SELECT count(*) AS n FROM property_media WHERE agency_id = %s", (agency,)).fetchone()["n"] == 1


@pytest.mark.parametrize("sender_source", ["environment", "database"])
def test_two_agency_pilot_rehearsal(portal, monkeypatch, sender_source):
    admin, runtime, identities = portal
    flags = {
        "ONBOARDING_REVIEW_ENABLED": "true", "ONBOARDING_REVIEWER_EMAILS": "reviewer@example.test",
        "ONBOARDING_ACTIVATION_ENABLED": "true", "ONBOARDING_UPLOAD_BUCKET": "fixture-staging",
        "S3_REGION": "us-east-1", "META_APP_SECRET": "fixture-pilot-key",
        "WHATSAPP_SENDER_SOURCE": sender_source,
    }
    for key, value in flags.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("ONBOARDING_UPLOAD_AWS_PROFILE", raising=False)
    monkeypatch.delenv("WEBHOOK_SENDER_AGENCIES", raising=False)
    for name in ("pearl", "cedar", "reviewer"):
        identities[name] = (f"{POOL}:{uuid4()}", f"{name}@example.test")
    objects, delivered, routes = {}, [], {}

    class Staging:
        def generate_presigned_post(self, *, Bucket, Key, Fields, Conditions, ExpiresIn):
            assert Bucket == "fixture-staging"
            return {"url": "https://storage.example.test", "fields": Fields | {"key": Key}}

        def get_object(self, *, Bucket, Key, VersionId=None):
            assert Bucket == "fixture-staging" and VersionId in {None, "v1"}
            data, content_type = objects[Key]
            return {"Body": BytesIO(data), "ContentLength": len(data), "ContentType": content_type, "VersionId": "v1"}

    class WhatsApp:
        def send(self, recipient, payload, *, reply_to=None):
            delivered.append(recipient)
            return f"wamid.{uuid4()}"

    monkeypatch.setattr(uploads.boto3, "client", lambda *args, **kwargs: Staging())
    with store.connection(admin) as conn:
        city = conn.execute("INSERT INTO location (level, name, city_code) VALUES ('city', 'Karachi', 'KHI') "
                            "RETURNING id").fetchone()["id"]
        place = conn.execute("INSERT INTO location (level, parent_id, parent_level, name, code) "
                             "VALUES ('area', %s, 'city', 'Clifton', 'CLF') RETURNING id", (city,)).fetchone()["id"]
        conn.execute("INSERT INTO location_alias (location_id, alias) VALUES (%s, 'Clifton')", (place,))

    def deliver(client, sender, number):
        event = {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": {
            "metadata": {"phone_number_id": sender}, "messages": [
                {"id": f"wamid.{uuid4()}", "from": number, "type": "text", "text": {"body": "Pilot test"}},
            ],
        }}]}]}
        body = json.dumps(event).encode()
        signature = "sha256=" + hmac.new(b"fixture-pilot-key", body, hashlib.sha256).hexdigest()
        assert client.post("/webhook", content=body, headers={"X-Hub-Signature-256": signature}).status_code == 200

    def simulate_reply(agency, number, key):
        with store.connection(admin) as conn:
            conn.execute("UPDATE job SET status = 'succeeded', completed_at = now() "
                         "WHERE agency_id = %s AND conversation_key = %s", (agency, number))
            conversation = conn.execute(
                """
                INSERT INTO conversation (agency_id, customer_wa_id, last_customer_message_at)
                VALUES (%s, %s, now()) ON CONFLICT (agency_id, customer_wa_id)
                DO UPDATE SET last_customer_message_at = now() RETURNING id
                """, (agency, number),
            ).fetchone()["id"]
        with psycopg.connect(runtime, autocommit=True) as conn:
            return outbound.send_message(conn, WhatsApp(), agency, conversation, number, whatsapp.text("Test reply"), key)

    with ExitStack() as session:
        team, pearl, cedar = [session.enter_context(TestClient(app, base_url=ORIGIN)) for _ in range(3)]
        state = state_from(team.get(f"{SETUP}/review/sign-in", follow_redirects=False).headers["location"])
        assert finish(team, state, "reviewer").status_code == 303
        queue_url = f"{SETUP}/api/review/queue"
        agencies = []
        for index, (name, client) in enumerate((("pearl", pearl), ("cedar", cedar)), 1):
            draft, token = invite(admin, identities[name][1], name=f"{name.title()} Test Realty")
            assert finish(client, start(client, token), name).status_code == 303
            url = f"{SETUP}/api/drafts/{draft}"
            answers = complete_questionnaire(client, draft)
            file_id = str(uuid4())
            inventory = (b"property_reference,area,property_type,purpose,status,price_pkr,size,size_unit\n"
                         b"P-102,CLF,plot,sale,active,1000000,100,sq_yd\n")
            grant = client.put(f"{url}/uploads/{file_id}/grant", headers=HEADERS, json={
                "kind": "inventory", "filename": "inventory.csv", "size_bytes": len(inventory),
                "sha256": hashlib.sha256(inventory).hexdigest(),
            }).json()
            fields = grant["upload"]["fields"]
            objects[fields["key"]] = (inventory, fields["Content-Type"])
            attempt = grant["file"]["attempt_id"]
            assert client.post(f"{url}/uploads/{file_id}/attempts/{attempt}/complete", headers=HEADERS).status_code == 200
            receipt = client.post(f"{url}/submit", headers=HEADERS, json={"expected_revision": 5}).json()
            detail = f"{queue_url}/{draft}"
            if index == 1:
                decision = team.post(detail, headers=HEADERS, json={
                    "action": "return", "section": 2, "note": "Confirm verification contact", "expected_revision": 6,
                })
                assert decision.status_code == 200, decision.json()
                updated = client.put(f"{url}/questionnaire/2", headers=HEADERS, json={
                    "answers": answers[2] | {"whatsapp.verification_contact": "Updated test contact"},
                    "expected_revision": 7, "advance": True,
                })
                assert updated.status_code == 200
                receipt = client.post(f"{url}/submit", headers=HEADERS, json={"expected_revision": 8}).json()
            assert team.post(detail, headers=HEADERS, json={
                "action": "approve", "expected_revision": receipt["revision"],
            }).status_code == 200
            path = f"{detail}/activation"

            def action(name, revision, *, endpoint=path, **values):
                response = team.post(endpoint, headers=HEADERS, json={
                    "expected_revision": revision, "action": name, **values,
                })
                assert response.status_code == 200, response.json()
                return response.json()

            preview = action("preview", 0, file_id=file_id)["preview"]
            action("approve", 1, preview_id=preview["id"], row_numbers=[2], note="Checked inventory and sharing")
            sender = f"7700000000{index}"
            customer, broker = f"155501001{index}1", f"155501001{index}2"
            agency = action("prepare", 2, phone_number_id=sender, customer_number=customer,
                            broker_number=broker, broker_name="Fictional Broker")["agency_id"]
            action("import", 3)
            routes[sender] = agency
            if sender_source == "environment":
                monkeypatch.setenv("WEBHOOK_SENDER_AGENCIES", ",".join(f"{key}={value}" for key, value in routes.items()))
            action("verify_call", 4, note="Verified on the simulated setup call")
            for revision, (step, number) in enumerate((("customer", customer), ("broker", broker)), 5):
                deliver(client, sender, number)
                assert simulate_reply(agency, number, f"check-{step}").status == "sent"
                action(step, revision, note="Observed the simulated exchange")
            action("launch", 7, signed_off=True, note="Fictional agency approved launch")
            agencies.append((draft, path, agency, sender, customer))
            assert client.get(f"{SETUP}/api/questionnaire").json()["review"]["status"] == "live"

        first, second = agencies
        with psycopg.connect(runtime, autocommit=True) as conn:
            for agency in (first[2], second[2]):
                with tenant_transaction(conn, agency):
                    queue.enqueue_job(conn, "pilot_probe", "hold-work")
        assert cedar.get(f"{SETUP}/api/drafts/{first[0]}/uploads").status_code == 404
        assert pearl.get(f"{SETUP}/api/drafts/{second[0]}").status_code == 404
        pause = {"action": "pause", "expected_revision": 8, "signed_off": True, "note": "Pilot pause drill"}
        monkeypatch.setenv("ONBOARDING_ACTIVATION_ENABLED", "false")
        assert team.post(first[1], headers=HEADERS, json=pause | {"signed_off": False}).status_code == 422
        pause_result = team.post(first[1], headers=HEADERS, json=pause)
        assert pause_result.status_code == 200, pause_result.json()
        receipt = team.post(first[1], headers=HEADERS, json=pause).json()
        assert receipt["paused_at"] == pause_result.json()["paused_at"]
        assert [item["action"] for item in receipt["history"]].count("paused") == 1
        assert pearl.get(f"{SETUP}/api/questionnaire").json()["review"]["status"] == "paused"
        assert cedar.get(f"{SETUP}/api/questionnaire").json()["review"]["status"] == "live"
        monkeypatch.setenv("ONBOARDING_ACTIVATION_ENABLED", "true")
        with psycopg.connect(runtime, autocommit=True) as conn:
            assert queue.claim_job(conn, first[2], ["pilot_probe"], "rehearsal") is None
            claimed = queue.claim_job(conn, second[2], ["pilot_probe"], "rehearsal")
            assert str(claimed.agency_id) == second[2]
            queue.finish_job(conn, claimed, "rehearsal")
        for _, _, agency, sender, number in agencies:
            deliver(team, sender, number)
        assert simulate_reply(first[2], first[4], "pause-check").status == "cancelled"
        assert simulate_reply(second[2], second[4], "pause-check").status == "sent"
        assert delivered == [first[4], "15550100112", second[4], "15550100122", second[4]]

    with store.connection(admin) as conn:
        assert conn.execute("SELECT count(*) AS total FROM inbound_event WHERE agency_id = %s",
                            (first[2],)).fetchone()["total"] == 2
        assert conn.execute("SELECT count(*) AS total FROM inbound_event WHERE agency_id = %s",
                            (second[2],)).fetchone()["total"] == 3


def test_questionnaire_conditions_and_field_types():

    whatsapp = {
        "whatsapp.requested_number": "new number required",
        "whatsapp.current_connection": "New number / not registered",
        "whatsapp.keep_business_app": "No - this number can be dedicated to Manzil AI",
        "whatsapp.current_use": "New number / not yet used",
        "whatsapp.verification_contact": "A. Coordinator",
        "whatsapp.has_meta_portfolio": "No",
        "whatsapp.meta_admin_contact": "Previously entered contact",
        "whatsapp.accepts_dedicated_number": "No",
    }
    saved, errors = questions.validate(2, whatsapp, "coordinator@example.test", complete=True)
    assert errors == {} and saved["whatsapp.requested_number"] == "New number required"
    assert "whatsapp.meta_admin_contact" not in saved and "whatsapp.accepts_dedicated_number" not in saved
    whatsapp["whatsapp.has_meta_portfolio"] = "Yes"
    del whatsapp["whatsapp.meta_admin_contact"]
    assert "whatsapp.meta_admin_contact" in questions.validate(2, whatsapp, "", complete=True)[1]

    roster = {"name": "B. Agent", "phone": "+92 300 0000000", "role": "Broker", "coverage": "Karachi"}
    team = {"team.roster_method": "Providing the roster below", "team.roster_entries": [roster]}
    assert questions.validate(3, team, "", complete=False) == (team, {})
    team["team.roster_entries"] = [roster | {"phone": "03000000000"}]
    assert "team.roster_entries" in questions.validate(3, team, "", complete=False)[1]
    languages = {"customer.language_preferences": ["Urdu", "English", "Urdu"]}
    assert questions.validate(5, languages, "", complete=False)[0] == {
        "customer.language_preferences": ["English", "Urdu"],
    }
