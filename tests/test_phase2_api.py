"""Phase 2: auth, campaigns, candidates, CSV upload, consent, data deletion."""

from __future__ import annotations

import uuid

import httpx
import pytest

from app.utils.phone import normalize_phone

CAMPAIGN = {
    "name": "Backend Hiring",
    "company_name": "Acme",
    "company_introduction": "Acme builds payments software.",
    "job_title": "Python Developer",
    "job_description": "Build APIs.",
    "job_location": "Pune",
    "compensation_info": "INR 10-14 LPA",
    "required_skills": ["python"],
    "status": "active",
    "screening_questions": [
        {"question_key": "experience_years", "question_text": "Years of Python?", "answer_type": "number"},
        {"question_key": "notice_period", "question_text": "Notice period?"},
    ],
}


# ---------------------------------------------------------------- phone utils
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("9876543210", "+919876543210"),
        ("098765 43210", "+919876543210"),
        ("+91 98765-43210", "+919876543210"),
        ("919876543210", "+919876543210"),
        ("0044 7700 900123", "+447700900123"),
    ],
)
def test_normalize_phone(raw: str, expected: str) -> None:
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize("raw", ["12345", "abc9876543210", "+915876543210", ""])
def test_normalize_phone_rejects(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_phone(raw)


# ---------------------------------------------------------------- auth
async def test_requires_authentication(client: httpx.AsyncClient) -> None:
    assert (await client.get("/api/v1/campaigns")).status_code == 401
    r = await client.get("/api/v1/campaigns", headers={"Authorization": "Bearer not-a-jwt"})
    assert r.status_code == 401


async def test_login_and_roles(api: httpx.AsyncClient) -> None:
    me = (await api.get("/api/v1/auth/me")).json()
    assert me["role"] == "admin"

    email = f"viewer-{uuid.uuid4().hex[:6]}@example.com"
    r = await api.post("/api/v1/auth/users", json={"full_name": "V", "email": email,
                                                   "password": "viewer-password-1", "role": "viewer"})
    assert r.status_code == 201

    bad = await api.post("/api/v1/auth/token", data={"username": email, "password": "wrong-password"})
    assert bad.status_code == 401
    tok = await api.post("/api/v1/auth/token", data={"username": email, "password": "viewer-password-1"})
    assert tok.status_code == 200
    viewer_headers = {"Authorization": f"Bearer {tok.json()['access_token']}"}

    # Viewers can read but not write.
    assert (await api.get("/api/v1/campaigns", headers=viewer_headers)).status_code == 200
    assert (await api.post("/api/v1/campaigns", json=CAMPAIGN, headers=viewer_headers)).status_code == 403


async def test_tenant_isolation(api: httpx.AsyncClient, client: httpx.AsyncClient) -> None:
    created = (await api.post("/api/v1/campaigns", json=CAMPAIGN)).json()
    # A second organization must not see the first one's campaign.
    slug = f"t-{uuid.uuid4().hex[:12]}"
    r = await client.post("/api/v1/auth/register", json={
        "organization_name": "Other", "organization_slug": slug, "full_name": "O",
        "email": f"{slug}@example.com", "password": "another-password-1"})
    other = {"Authorization": f"Bearer {r.json()['access_token']}"}
    try:
        assert (await client.get(f"/api/v1/campaigns/{created['id']}", headers=other)).status_code == 404
    finally:
        from tests.conftest import _delete_orgs
        me = (await client.get("/api/v1/auth/me", headers=other)).json()
        await _delete_orgs(uuid.UUID(me["organization_id"]))


# ---------------------------------------------------------------- campaigns
async def test_campaign_crud(api: httpx.AsyncClient) -> None:
    r = await api.post("/api/v1/campaigns", json=CAMPAIGN)
    assert r.status_code == 201, r.text
    c = r.json()
    assert [q["question_key"] for q in c["screening_questions"]] == ["experience_years", "notice_period"]
    assert c["agent_configuration"]["agent_name"] == "Asha"

    listing = (await api.get("/api/v1/campaigns")).json()
    assert listing["total"] == 1

    got = (await api.get(f"/api/v1/campaigns/{c['id']}")).json()
    assert got["compensation_info"] == "INR 10-14 LPA"

    patched = (await api.patch(f"/api/v1/campaigns/{c['id']}", json={"status": "paused"})).json()
    assert patched["status"] == "paused"

    q = await api.post(f"/api/v1/campaigns/{c['id']}/screening-questions",
                       json={"question_key": "relocation", "question_text": "Open to relocate?"})
    assert q.status_code == 201 and q.json()["position"] == 3
    dup = await api.post(f"/api/v1/campaigns/{c['id']}/screening-questions",
                         json={"question_key": "relocation", "question_text": "Again?"})
    assert dup.status_code == 409


async def test_campaign_validation(api: httpx.AsyncClient) -> None:
    bad = dict(CAMPAIGN, calling_window_start="20:00", calling_window_end="09:00")
    assert (await api.post("/api/v1/campaigns", json=bad)).status_code == 422
    bad_tz = dict(CAMPAIGN, timezone="Mars/Olympus")
    assert (await api.post("/api/v1/campaigns", json=bad_tz)).status_code == 422
    dup_q = dict(CAMPAIGN, screening_questions=[{"question_key": "a", "question_text": "abc"}] * 2)
    assert (await api.post("/api/v1/campaigns", json=dup_q)).status_code == 422


# ---------------------------------------------------------------- candidates
async def test_candidate_create_enroll_and_consent(api: httpx.AsyncClient) -> None:
    campaign = (await api.post("/api/v1/campaigns", json=CAMPAIGN)).json()
    body = {"full_name": "Anita Sharma", "phone_number": "98765 43210", "campaign_id": campaign["id"],
            "calling_consent": True, "consent_source": "web_form", "consent_evidence": "form-123"}
    r = await api.post("/api/v1/candidates", json=body)
    assert r.status_code == 201, r.text
    cand = r.json()
    assert cand["phone_number"] == "+919876543210"

    # Same phone again -> existing candidate returned, not duplicated.
    again = await api.post("/api/v1/candidates", json=body)
    assert again.status_code == 200 and again.json()["id"] == cand["id"]

    enrolled = (await api.get(f"/api/v1/campaigns/{campaign['id']}/candidates")).json()
    assert enrolled["total"] == 1 and enrolled["items"][0]["status"] == "pending"

    consents = (await api.get(f"/api/v1/candidates/{cand['id']}/consents")).json()
    assert consents[0]["consent_type"] == "calling" and consents[0]["status"] == "granted"

    revoke = await api.post(f"/api/v1/candidates/{cand['id']}/consents",
                            json={"consent_type": "calling", "status": "revoked", "source": "manual"})
    assert revoke.status_code == 201
    consents = (await api.get(f"/api/v1/candidates/{cand['id']}/consents")).json()
    assert consents[0]["status"] == "revoked"


async def test_candidate_invalid_phone(api: httpx.AsyncClient) -> None:
    r = await api.post("/api/v1/candidates", json={"full_name": "X", "phone_number": "12345"})
    assert r.status_code == 422


CSV_OK = (
    "full_name,phone_number,email,total_experience_years,skills,consent_calling\n"
    "Ravi Kumar,9876500001,ravi@example.com,4.5,python;django,yes\n"
    "Meena Iyer,+91 98765 00002,,2,,no\n"
    ",9876500003,,,,yes\n"                      # missing name
    "Bad Phone,12345,,,,yes\n"                 # invalid phone
    "Bad Email,9876500004,not-an-email,,,yes\n"  # invalid email
    "Dup,9876500001,,,,yes\n"                  # duplicate within file
    "Bad Consent,9876500005,,,,maybe\n"         # invalid flag
)


async def test_csv_upload_validation(api: httpx.AsyncClient) -> None:
    campaign = (await api.post("/api/v1/campaigns", json=CAMPAIGN)).json()
    files = {"file": ("candidates.csv", CSV_OK.encode(), "text/csv")}
    r = await api.post("/api/v1/candidates/upload", files=files, data={"campaign_id": campaign["id"]})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["total_rows"] == 7
    assert res["created"] == 2 and res["enrolled"] == 2 and res["consents_recorded"] == 1
    assert sorted(e["row"] for e in res["errors"]) == [4, 5, 6, 7, 8]

    # Re-uploading is idempotent: nothing new created/enrolled.
    r2 = (await api.post("/api/v1/candidates/upload", files=files, data={"campaign_id": campaign["id"]})).json()
    assert r2["created"] == 0 and r2["existing"] == 2 and r2["enrolled"] == 0


@pytest.mark.parametrize(
    "content,fragment",
    [
        (b"name,phone\nA,9876500001\n", "missing required column"),
        (b"\xff\xfe\x00bad", "UTF-8"),
    ],
)
async def test_csv_upload_rejects_bad_files(api: httpx.AsyncClient, content: bytes, fragment: str) -> None:
    r = await api.post("/api/v1/candidates/upload", files={"file": ("c.csv", content, "text/csv")})
    assert r.status_code == 400 and fragment in r.json()["detail"]


async def test_csv_upload_rejects_non_csv(api: httpx.AsyncClient) -> None:
    r = await api.post("/api/v1/candidates/upload", files={"file": ("c.xlsx", b"x", "application/octet-stream")})
    assert r.status_code == 400


async def test_candidate_data_deletion(api: httpx.AsyncClient) -> None:
    cand = (await api.post("/api/v1/candidates", json={"full_name": "Delete Me", "phone_number": "9876511111",
                                                       "email": "d@example.com"})).json()
    assert (await api.delete(f"/api/v1/candidates/{cand['id']}")).status_code == 204
    after = (await api.get(f"/api/v1/candidates/{cand['id']}")).json()
    assert after["full_name"] == "[deleted]" and after["email"] is None
    assert after["opted_out"] is True and after["anonymized_at"] is not None
    assert after["phone_number"] != "+919876511111"
