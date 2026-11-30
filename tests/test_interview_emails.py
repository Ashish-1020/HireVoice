"""Interview confirmation emails: transactional outbox, content, calendar invite,
retries, cancellation, resend, and the AI booking path."""

from __future__ import annotations

import email
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import EmailNotification
from app.models.enums import NotificationKind, NotificationStatus, RecipientRole
from app.notifications.email_sender import ConsoleEmailSender, EmailSendError
from app.notifications.templates import build_ics
from app.services import interview_service, notification_service
from tests.factories import create_campaign, create_candidate, create_slots


class FlakySender:
    def __init__(self, fail_times: int = 0, permanent: bool = False) -> None:
        self.fail_times, self.permanent, self.sent = fail_times, permanent, []

    async def send(self, message) -> None:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise EmailSendError("smtp down", permanent=self.permanent)
        self.sent.append(message)


@pytest.fixture
async def booked(session_factory, org):
    async with session_factory() as s:
        camp = await create_campaign(s, org.id, company_name="Koi", job_title="Android Engineer Intern")
        cand = await create_candidate(s, org.id, campaign_id=camp.id, full_name="Ashish Yadav", email="ashish@example.com")
        slots = await create_slots(s, camp.id, 2)
        for sl in slots:
            sl.interviewer_email = "karan@koi.example"
            sl.interviewer_name = "Karan Mehta"
        await s.commit()
        booking = await interview_service.book_interview(s, campaign_id=camp.id, candidate_id=cand.id, slot_id=slots[0].id)
    return {"campaign": camp, "candidate": cand, "slots": slots, "booking": booking}


async def outbox(sf, booking_id):
    async with sf() as s:
        return list((await s.execute(select(EmailNotification).where(EmailNotification.booking_id == booking_id)
                                     .order_by(EmailNotification.recipient_role))).scalars())


async def test_booking_queues_both_emails_in_same_transaction(session_factory, booked) -> None:
    rows = await outbox(session_factory, booked["booking"].id)
    assert {(r.recipient_role, r.status, r.recipient_email) for r in rows} == {
        (RecipientRole.CANDIDATE, NotificationStatus.PENDING, "ashish@example.com"),
        (RecipientRole.INTERVIEWER, NotificationStatus.PENDING, "karan@koi.example")}


async def test_dispatch_sends_with_calendar_invite(session_factory, booked) -> None:
    sender = ConsoleEmailSender()
    res = await notification_service.dispatch_pending(session_factory, sender=sender)
    assert res["sent"] == 2
    to_candidate = next(m for m in sender.sent if "ashish@example.com" in m["To"])
    to_interviewer = next(m for m in sender.sent if "karan@koi.example" in m["To"])
    assert "Interview confirmed: Android Engineer Intern at Koi" in to_candidate["Subject"]
    assert "New interview: Ashish Yadav" in to_interviewer["Subject"]
    body = to_interviewer.get_body(("plain",)).get_content()
    assert "+91" in body and "Screening highlights" in body
    parsed = email.message_from_bytes(to_candidate.as_bytes())
    ics = next(p for p in parsed.walk() if p.get_content_type() == "text/calendar")
    text = ics.get_payload(decode=True).decode()
    assert "METHOD:REQUEST" in text and f"UID:{booked['booking'].id}@hirevoice" in text
    assert "ATTENDEE;CN=Ashish Yadav" in text and "STATUS:CONFIRMED" in text
    assert all(r.status == NotificationStatus.SENT for r in await outbox(session_factory, booked["booking"].id))
    # Nothing is sent twice.
    again = await notification_service.dispatch_pending(session_factory, sender=sender)
    assert again["sent"] == 0 and len(sender.sent) == 2


async def test_missing_address_is_skipped_not_failed(session_factory, org) -> None:
    async with session_factory() as s:
        camp = await create_campaign(s, org.id)
        cand = await create_candidate(s, org.id, campaign_id=camp.id)  # no email
        (slot,) = await create_slots(s, camp.id, 1)  # no interviewer email
        b = await interview_service.book_interview(s, campaign_id=camp.id, candidate_id=cand.id, slot_id=slot.id)
    rows = await outbox(session_factory, b.id)
    assert {r.status for r in rows} == {NotificationStatus.SKIPPED}
    assert all("no " in r.last_error for r in rows)


async def test_transient_failure_retries_then_succeeds(session_factory, booked) -> None:
    sender = FlakySender(fail_times=2)
    res = await notification_service.dispatch_pending(session_factory, sender=sender)
    assert res["retry"] == 2 and res["sent"] == 0
    rows = await outbox(session_factory, booked["booking"].id)
    assert all(r.status == NotificationStatus.PENDING and r.attempts == 1 for r in rows)
    assert all(r.next_attempt_at > datetime.now(UTC) for r in rows)  # backoff, not immediately
    async with session_factory() as s:  # time passes
        for r in rows:
            (await s.get(EmailNotification, r.id)).next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
        await s.commit()
    res = await notification_service.dispatch_pending(session_factory, sender=sender)
    assert res["sent"] == 2


async def test_permanent_failure_stops_retrying(session_factory, booked) -> None:
    res = await notification_service.dispatch_pending(session_factory, sender=FlakySender(fail_times=9, permanent=True))
    assert res["failed"] == 2
    assert all(r.status == NotificationStatus.FAILED for r in await outbox(session_factory, booked["booking"].id))


async def test_cancellation_sends_cancel_invite_and_resend(session_factory, booked) -> None:
    sender = ConsoleEmailSender()
    await notification_service.dispatch_pending(session_factory, sender=sender)
    async with session_factory() as s:
        await interview_service.cancel_booking(s, booked["booking"].id)
    sender.sent.clear()
    await notification_service.dispatch_pending(session_factory, sender=sender)
    assert len(sender.sent) == 2 and all("ancel" in m["Subject"] for m in sender.sent)
    text = next(p for p in email.message_from_bytes(sender.sent[0].as_bytes()).walk()
                if p.get_content_type() == "text/calendar").get_payload(decode=True).decode()
    assert "METHOD:CANCEL" in text and "STATUS:CANCELLED" in text and "SEQUENCE:1" in text
    # Resend re-sends the current (cancellation) emails.
    async with session_factory() as s:
        assert await notification_service.requeue(s, booked["booking"].id) == 2
    sender.sent.clear()
    assert (await notification_service.dispatch_pending(session_factory, sender=sender))["sent"] == 2


async def test_rolled_back_booking_queues_nothing(session_factory, booked) -> None:
    """A second booking for the same candidate fails -> no stray emails for it."""
    from app.core.errors import ConflictError
    async with session_factory() as s:
        with pytest.raises(ConflictError):
            await interview_service.book_interview(s, campaign_id=booked["campaign"].id,
                                                   candidate_id=booked["candidate"].id, slot_id=booked["slots"][1].id)
        total = (await s.execute(select(EmailNotification))).scalars().all()
    assert {r.booking_id for r in total if r.booking_id == booked["booking"].id} == {booked["booking"].id}
    assert len([r for r in total if r.booking_id == booked["booking"].id]) == 2


def test_ics_folds_long_lines_and_escapes() -> None:
    from app.notifications.templates import InterviewDetails
    d = InterviewDetails(booking_id="b1", kind=NotificationKind.INTERVIEW_BOOKED, company_name="Koi, Inc; India",
                         job_title="Android Engineer Intern " * 5, timezone="Asia/Kolkata",
                         start_time=datetime(2030, 1, 7, 5, 0, tzinfo=UTC), end_time=datetime(2030, 1, 7, 5, 45, tzinfo=UTC),
                         candidate_name="Ashish", candidate_email="a@x.com", candidate_phone="+91",
                         interviewer_name="Karan", interviewer_email="k@x.com", location_or_link="Meet")
    ics = build_ics(d, "hr@koi.example")
    assert all(len(line.encode()) <= 75 for line in ics.split("\r\n"))
    assert "Koi\\, Inc\\; India" in ics.replace("\r\n ", "")
    assert "DTSTART:20300107T050000Z" in ics


async def test_dashboard_api_shows_status_and_resend(api, session_factory) -> None:
    camp = (await api.post("/api/v1/campaigns", json={
        "name": "Koi", "company_name": "Koi", "company_introduction": "Dating app.", "job_title": "Android Intern",
        "job_description": "Compose.", "status": "active"})).json()
    cand = (await api.post("/api/v1/candidates", json={"full_name": "Ashish Yadav", "phone_number": "8400933609",
                                                       "email": "ashish@example.com", "campaign_id": camp["id"]})).json()
    start = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0)
    slots = (await api.post(f"/api/v1/campaigns/{camp['id']}/interview-slots", json={"slots": [{
        "start_time": start.isoformat(), "end_time": (start + timedelta(minutes=45)).isoformat(),
        "interviewer_name": "Karan", "interviewer_email": "karan@koi.example"}]})).json()
    assert slots[0]["interviewer_email"] == "karan@koi.example"
    bad = await api.post(f"/api/v1/campaigns/{camp['id']}/interview-slots", json={"slots": [{
        "start_time": start.isoformat(), "end_time": (start + timedelta(minutes=45)).isoformat(),
        "interviewer_email": "not-an-email"}]})
    assert bad.status_code == 422
    b = (await api.post("/api/v1/interviews/book", json={"candidate_id": cand["id"], "slot_id": slots[0]["id"]})).json()
    # Booking sends immediately in the background; let that finish before resending.
    import asyncio
    await asyncio.gather(*list(notification_service._background), return_exceptions=True)
    sent = (await api.get(f"/api/v1/campaigns/{camp['id']}/bookings")).json()[0]["emails"]
    assert {e["status"] for e in sent} == {"sent"}
    r = (await api.post(f"/api/v1/interviews/{b['id']}/resend-emails")).json()
    assert r["queued"] == 2 and r["sent"] == 2 and {e["status"] for e in r["emails"]} == {"sent"}
    listing = (await api.get(f"/api/v1/campaigns/{camp['id']}/bookings")).json()
    assert listing[0]["interviewer_email"] == "karan@koi.example" and len(listing[0]["emails"]) == 2


async def test_ai_booking_tells_candidate_about_email(session_factory, org) -> None:
    from app.agents.campaign_context import load_call_context
    from app.agents.tools import RecruiterToolkit
    from app.services import call_service
    from tests.factories import create_call
    async with session_factory() as s:
        camp = await create_campaign(s, org.id)
        cand = await create_candidate(s, org.id, campaign_id=camp.id, email="ashish@example.com")
        await create_slots(s, camp.id, 1)
        call = await create_call(s, camp, cand)
        await call_service.mark_call_connected(s, call.id)
        ctx = await load_call_context(s, call.id)
    tk = RecruiterToolkit(session_factory, ctx)
    await tk.dispatch("confirm_identity_and_consent", {"is_correct_person": True, "agreed_to_continue": True})
    for key in ("experience_years", "notice_period", "relocation"):
        await tk.dispatch("save_screening_answer", {"question_key": key, "answer": "x", "confidence": "confirmed"})
    slot_id = (await tk.dispatch("get_available_interview_slots", {}))["slots"][0]["slot_id"]
    r = await tk.dispatch("book_interview", {"slot_id": slot_id, "candidate_confirmed": True})
    assert r["success"] and r["confirmation_email_queued"] is True
    assert "confirmation email" in r["next_step"] and "sent" not in r["next_step"].split("will be sent")[0]
    rows = (await outbox(session_factory, __import__("uuid").UUID(r["booking_id"])))
    assert {x.recipient_role for x in rows} == {RecipientRole.CANDIDATE, RecipientRole.INTERVIEWER}
