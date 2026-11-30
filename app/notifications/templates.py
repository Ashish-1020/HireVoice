"""Interview email content + RFC 5545 calendar invite (.ics)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr
from zoneinfo import ZoneInfo

from app.models.enums import NotificationKind, RecipientRole


@dataclass
class InterviewDetails:
    booking_id: str
    kind: NotificationKind
    company_name: str
    job_title: str
    timezone: str
    start_time: datetime
    end_time: datetime
    candidate_name: str
    candidate_email: str | None
    candidate_phone: str
    interviewer_name: str | None
    interviewer_email: str | None
    location_or_link: str | None
    sequence: int = 0  # bumped for cancellations so calendars update the same event
    screening_highlights: list[tuple[str, str]] = field(default_factory=list)
    call_url: str | None = None


def _local(dt: datetime, tz: str) -> str:
    return dt.astimezone(ZoneInfo(tz)).strftime("%A, %d %B %Y, %I:%M %p").replace(" 0", " ")


def _time_range(d: InterviewDetails) -> str:
    end = d.end_time.astimezone(ZoneInfo(d.timezone)).strftime("%I:%M %p").lstrip("0")
    return f"{_local(d.start_time, d.timezone)} – {end} ({d.timezone})"


def _minutes(d: InterviewDetails) -> int:
    return int((d.end_time - d.start_time).total_seconds() // 60)


# ----------------------------------------------------------------------- ICS
def _ics_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(line: str) -> str:
    """RFC 5545: lines longer than 75 octets are folded with CRLF + space."""
    out, current = [], b""
    for ch in line:
        b = ch.encode("utf-8")
        if len(current) + len(b) > 75:
            out.append(current.decode("utf-8"))
            current = b" " + b
        else:
            current += b
    out.append(current.decode("utf-8"))
    return "\r\n".join(out)


def _ics_time(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def build_ics(d: InterviewDetails, organizer_email: str) -> str:
    cancelled = d.kind == NotificationKind.INTERVIEW_CANCELLED
    summary = f"Interview: {d.candidate_name} – {d.job_title} ({d.company_name})"
    description = (f"Interview for {d.job_title} at {d.company_name}.\n"
                   f"Candidate: {d.candidate_name}\n"
                   + (f"Interviewer: {d.interviewer_name}\n" if d.interviewer_name else "")
                   + (f"Where: {d.location_or_link}\n" if d.location_or_link else ""))
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//HireVoice//Interview Scheduling//EN",
        f"METHOD:{'CANCEL' if cancelled else 'REQUEST'}", "CALSCALE:GREGORIAN",
        "BEGIN:VEVENT",
        f"UID:{d.booking_id}@hirevoice",
        f"DTSTAMP:{_ics_time(datetime.now(UTC))}",
        f"DTSTART:{_ics_time(d.start_time)}",
        f"DTEND:{_ics_time(d.end_time)}",
        f"SEQUENCE:{d.sequence}",
        f"STATUS:{'CANCELLED' if cancelled else 'CONFIRMED'}",
        f"SUMMARY:{_ics_escape(summary)}",
        f"DESCRIPTION:{_ics_escape(description)}",
        f"ORGANIZER;CN={_ics_escape(d.company_name)}:mailto:{organizer_email}",
    ]
    if d.location_or_link:
        lines.append(f"LOCATION:{_ics_escape(d.location_or_link)}")
    for name, email in ((d.candidate_name, d.candidate_email), (d.interviewer_name or "Interviewer", d.interviewer_email)):
        if email:
            lines.append(f"ATTENDEE;CN={_ics_escape(name)};ROLE=REQ-PARTICIPANT;RSVP=TRUE:mailto:{email}")
    if not cancelled:
        lines += ["BEGIN:VALARM", "TRIGGER:-PT30M", "ACTION:DISPLAY", "DESCRIPTION:Interview in 30 minutes", "END:VALARM"]
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


# ----------------------------------------------------------------------- bodies
def _candidate_body(d: InterviewDetails) -> tuple[str, str]:
    first = d.candidate_name.split()[0] if d.candidate_name else "there"
    if d.kind == NotificationKind.INTERVIEW_CANCELLED:
        return (f"Interview cancelled: {d.job_title} at {d.company_name}",
                f"Hi {first},\n\nYour interview for the {d.job_title} role at {d.company_name}, scheduled for "
                f"{_time_range(d)}, has been cancelled.\n\nThe recruitment team will contact you about next steps.\n\n"
                f"Regards,\n{d.company_name} Recruitment Team\n")
    return (f"Interview confirmed: {d.job_title} at {d.company_name} – {_local(d.start_time, d.timezone)}",
            f"Hi {first},\n\nThank you for speaking with us. Your interview is confirmed.\n\n"
            f"  Role:        {d.job_title}\n  Company:     {d.company_name}\n"
            f"  When:        {_time_range(d)}\n  Duration:    {_minutes(d)} minutes\n"
            + (f"  Interviewer: {d.interviewer_name}\n" if d.interviewer_name else "")
            + f"  Where:       {d.location_or_link or 'Details will be shared by the recruiter'}\n\n"
            "A calendar invite is attached. If you can no longer attend, please reply to this email "
            "so we can offer another time.\n\n"
            f"All the best,\n{d.company_name} Recruitment Team\n")


def _interviewer_body(d: InterviewDetails) -> tuple[str, str]:
    greeting = f"Hi {d.interviewer_name.split()[0]}," if d.interviewer_name else "Hi,"
    if d.kind == NotificationKind.INTERVIEW_CANCELLED:
        return (f"Cancelled: interview with {d.candidate_name} ({d.job_title})",
                f"{greeting}\n\nThe interview with {d.candidate_name} for {d.job_title}, scheduled for "
                f"{_time_range(d)}, has been cancelled. The slot is open again.\n\n– HireVoice\n")
    highlights = "".join(f"  • {q}: {a}\n" for q, a in d.screening_highlights) or "  (no screening answers recorded)\n"
    return (f"New interview: {d.candidate_name} – {d.job_title} – {_local(d.start_time, d.timezone)}",
            f"{greeting}\n\nAn interview has been booked with you.\n\n"
            f"  Candidate:   {d.candidate_name}\n  Phone:       {d.candidate_phone}\n"
            f"  Email:       {d.candidate_email or 'not provided'}\n"
            f"  Role:        {d.job_title}\n  When:        {_time_range(d)}\n"
            f"  Where:       {d.location_or_link or 'not set'}\n\n"
            f"Screening highlights (confirmed by the candidate on the AI screening call):\n{highlights}\n"
            + (f"Full call summary and transcript: {d.call_url}\n\n" if d.call_url else "")
            + "A calendar invite is attached. HireVoice does not make hiring decisions; please review the "
            "candidate yourself.\n\n– HireVoice\n")


def build_message(d: InterviewDetails, role: RecipientRole, to_email: str, *, sender: str,
                  reply_to: str | None) -> EmailMessage:
    subject, body = (_candidate_body if role == RecipientRole.CANDIDATE else _interviewer_body)(d)
    to_name = d.candidate_name if role == RecipientRole.CANDIDATE else (d.interviewer_name or "")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = formataddr((to_name, to_email)) if to_name else to_email
    if reply_to:
        msg["Reply-To"] = reply_to
    msg["Message-ID"] = make_msgid(domain="hirevoice")
    msg.set_content(body)
    organizer = parseaddr(reply_to or sender)[1] or "no-reply@hirevoice.local"
    method = "CANCEL" if d.kind == NotificationKind.INTERVIEW_CANCELLED else "REQUEST"
    msg.add_attachment(build_ics(d, organizer).encode("utf-8"), maintype="text", subtype="calendar",
                       filename="invite.ics", params={"method": method})
    return msg
