# HireVoice

HireVoice is an AI recruiter that phones job applicants. On each call it introduces itself as an AI, confirms consent, explains the job, runs the screening questions and books an interview. Recruiters then get structured results to review. The system never makes hiring decisions.

**Stack:** Python 3.12, FastAPI, SQLAlchemy 2.0 (async) + Alembic, PostgreSQL 16, Redis 7, the **OpenAI Realtime API** (ChatGPT speech-to-speech, `gpt-realtime`), **LiveKit Agents 1.9** for local simulation, and **Exotel AgentStream** for Indian phone calls.

| Phase | Scope | Status |
|---|---|---|
| 1 | Setup, models, migrations, config, health | ✅ |
| 2 | Auth (JWT + roles), campaigns, candidates, CSV upload, consent, data deletion | ✅ |
| 3 | Local voice simulation (LiveKit console + OpenAI Realtime) | ✅ |
| 4 | Agent tools, deterministic state machine, contextual prompts | ✅ |
| 5 | Exotel outbound calls, AgentStream WebSocket audio bridge, webhooks | ✅ |
| 6 | Interview slots, transactional booking, summaries, analytics | ✅ |
| 7 | Monitoring, hardening, deployment, CI, latency optimisation | ✅ |

## Architecture

```
Recruiter ──REST/JWT──► FastAPI ──► services ──► PostgreSQL
                          │
  POST /calls/initiate ───┤ consent + opt-out + calling hours + retry policy + idempotency
                          ▼
                   TelephonyProvider (Exotel | Mock)
                          │  Calls/connect (StreamUrl, StatusCallback, both HMAC-signed)
Candidate phone ◄─PSTN─► Exotel ─WSS PCM16─► /voice/exotel/stream ─► ExotelCallBridge ─WSS─► OpenAI Realtime
                          │                                              │
                          └─ StatusCallback ─► /webhooks/exotel/events   └─► RecruiterToolkit ─► state machine ─► DB

Local mic/speaker ─► LiveKit Agents (console) ─► OpenAI Realtime ─► same RecruiterToolkit
```

* **The LLM never changes workflow state directly.** Tools ask for transitions, and `app/agents/state_machine.py` validates them. Each transition is persisted under a row lock and recorded in `calls.state_context.history`.
* **No claimed success without confirmation.** Every tool returns `success: true/false` along with a `next_step` hint. `complete_call(outcome="interview_booked")` is rejected unless a booking actually exists, and the same check applies to callback and opt-out outcomes.
* **IDs are bound server-side.** The model can't read or change another candidate's data.
* **Confirmed, inferred and unanswered answers are tracked separately** in `screening_answers.confidence` and in the structured summary.

## Recruiter dashboard

Open **http://localhost:8000** after `docker compose up -d --build` and sign in, or create your organization. HR can do everything from the browser:

1. **New campaign**: role details, salary, skills, screening questions (number / yes-no / pick-one / text / date), calling hours, attempts, AI recruiter name and voice. Save as a draft, or **Save and launch**.
2. **Candidates tab**: drag and drop a CSV (a template is downloadable on the page). The upload report lists every rejected row by line number. You can also add people one at a time with their consent.
3. **Interview slots tab**: generate slots for a date range and set of times (e.g. 10:30, 15:00, weekdays). These are the slots the AI offers and books during calls.
4. **Start calling**: shows how many candidates are ready and how many are skipped for missing consent, then calls up to 5 / 10 / 25 / 50 people at once. Each row also has a **Call** button. The same safeguards apply as for API calls (consent, opt-out, calling hours, retry policy, test-number allowlist), and clicking twice never double-dials.
5. **Follow results**: candidate statuses and calls refresh live. A call page shows the summary, booked interview, answers split into confirmed / inferred / not answered, and the transcript. The Overview tab shows the funnel, outcomes and booking numbers.
6. **Team** (admins): add recruiters (read and write) and viewers (read only).
7. **Interview emails**: when an interview is booked (by the AI on a call, or by HR), the **candidate** and the **interviewer** each get an email with the details and a calendar invite (`.ics`, with a 30-minute reminder). The interviewer's email also includes the candidate's contact details, the answers they confirmed on the call, and a link to the call. **Cancel** sends a cancellation that removes the calendar event. The *Booked interviews* table shows each email as Sent, Sending, No email or Failed, with a **Resend emails** button.

**How email works.** Emails are written to an outbox table in the same database transaction as the booking, so they exist if and only if the booking does. They're sent right away in the background, the worker retries failures (1, 5, 15 and 60 minutes later, up to 5 attempts), and two senders can never send the same email. A missing address is recorded as "No email" rather than as a failure.

**Development:** every email lands in the local **Mailpit** inbox at **http://localhost:8025**, and nothing reaches real inboxes. **Real email:** set `EMAIL_PROVIDER=smtp`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_SECURITY`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `EMAIL_FROM` and `EMAIL_REPLY_TO` in `.env`. For Gmail use `smtp.gmail.com:587`, `starttls` and an App Password. Production refuses to start while still pointed at Mailpit.

**Pause** stops new calls, **Resume** allows them again, and **Complete** closes the campaign. With `TELEPHONY_PROVIDER=mock` a banner says calls are recorded but no phone rings.

The dashboard is plain HTML/CSS/JavaScript in `app/web/`, served by FastAPI at `/ui/`, with no build step and no external CDNs. It runs under a strict Content-Security-Policy, and all data is rendered as text (no `innerHTML` with data). A browser end-to-end test of the full HR flow is in `scripts/e2e_dashboard.py`.

## Quick start (Docker)

```bash
cp .env.example .env            # edit secrets
docker compose up -d --build    # db, redis, migrate (one-shot), api, worker
curl http://localhost:8000/api/v1/health/ready
open http://localhost:8000/docs # interactive API (disabled in production)
```

Seed demo data (organization, admin login, campaign, slots, and a candidate with consent). Use **your own** phone number:

```bash
docker compose exec api python scripts/seed_demo.py --phone 98XXXXXXXX --name "Your Name"
```

## MODE A: local voice simulation (no phone call)

This mode runs on your host machine, because it needs your microphone and speakers. You need Python 3.10+ (3.12 recommended), `OPENAI_API_KEY` in `.env`, and Postgres running (`docker compose up -d db redis`).

```bash
python -m venv .venv && .venv\Scripts\activate        # Windows (source .venv/bin/activate elsewhere)
pip install -r requirements-agent.txt
python scripts/simulate_call.py --demo                 # talk to the agent
python scripts/simulate_call.py --demo --text          # type instead of speaking
```

The script creates a call record (consent is still checked) and starts the LiveKit agent in `console` mode. Barge-in, turn detection (server VAD), silence prompts and latency logging all work exactly as on a real call. Afterwards, look at `GET /api/v1/calls/{id}/summary` and `/transcript`.

LiveKit credentials are only needed for the `dev`/`start` modes (joining real LiveKit rooms). Console mode with the OpenAI plugin doesn't use them. `LIVEKIT_API_SECRET` must be the project's **API secret**, not a participant access token (JWT).

## MODE B: real phone calls via Exotel

1. Ask Exotel support to enable **Connect Voice AI API / AgentStream** on your account.
2. Expose the API publicly over HTTPS (for example `ngrok http 8000`) and set `PUBLIC_BASE_URL`.
3. Set `TELEPHONY_PROVIDER=exotel`, `EXOTEL_ACCOUNT_SID`, `EXOTEL_API_KEY`, `EXOTEL_API_TOKEN`, `EXOTEL_CALLER_ID` (your ExoPhone) and `EXOTEL_SUBDOMAIN` (`api.exotel.com` or `api.in.exotel.com`).
4. Place a call: `POST /api/v1/calls/initiate` with an `Idempotency-Key` header.

Protocol details were verified against Exotel's documentation:

* The outbound call uses `POST /v1/Accounts/{sid}/Calls/connect` (multipart form) with `From`, `CallerId`, `StreamUrl`, `StreamType=bidirectional` and `StatusCallback`, plus `StatusCallbackEvents[]` set to ringing, answered and terminal.
* Stream events: `connected`, `start`, `media`, `dtmf`, `mark` and `stop`. The bridge sends `media`, `mark` and `clear` back.
* Audio is base64 PCM16 little-endian mono at 8, 16 or 24 kHz (`?sample-rate=`). The default is **24 kHz**, which matches OpenAI Realtime so no resampling is needed. At 8 or 16 kHz the streaming resampler converts it.
* Outbound audio is sent in ~100 ms chunks that are multiples of 320 bytes (minimum 3,200 bytes), each followed by a `mark`. That lets barge-in truncate the model's memory to exactly what the candidate heard (`clear` → `response.cancel` → `conversation.item.truncate`).
* Exotel documents no signature on callbacks or stream connections. Every URL HireVoice hands to Exotel therefore carries a per-call HMAC token, and requests without a valid token are rejected (401 for webhooks, 403 for the WebSocket).

> Never use trial or development credentials with real candidates' personal data.

## API

| Method | Path | Notes |
|---|---|---|
| POST | `/api/v1/auth/register` · `/auth/token` · `/auth/users` · GET `/auth/me` | JWT bearer; roles admin / recruiter / viewer |
| POST/GET | `/api/v1/campaigns` · GET/PATCH `/campaigns/{id}` | campaign config + agent persona + questions |
| POST | `/api/v1/campaigns/{id}/screening-questions` | |
| POST | `/api/v1/candidates` · `/candidates/upload` (CSV) | dedupe by phone, consent capture, enrollment |
| GET/POST | `/api/v1/candidates/{id}/consents` · DELETE `/candidates/{id}` | consent audit trail · right to erasure |
| GET | `/api/v1/campaigns/{id}/candidates` | per-campaign status |
| POST | `/api/v1/calls/initiate` | all safety checks, idempotent |
| GET | `/api/v1/calls/{id}` · `/transcript` · `/summary` | |
| POST/GET | `/api/v1/campaigns/{id}/interview-slots` | |
| POST | `/api/v1/interviews/book` · `/interviews/{id}/cancel` | transactional |
| GET | `/api/v1/campaigns/{id}/analytics` | funnel, outcomes, booking rate, latency |
| POST | `/api/v1/webhooks/exotel/status` · `/webhooks/exotel/events` | token-verified, idempotent |
| WS | `/api/v1/voice/exotel/stream` | Exotel AgentStream |

**CSV columns:** `full_name`\*, `phone_number`\*, `email`, `current_location`, `current_company`, `total_experience_years`, `skills` (separated by `;`), `external_ref`, `consent_calling` (yes/no), `consent_recording` (yes/no).

## Safety and reliability

* **Before dialing,** a call requires all of the following: calling consent (latest record, not expired), no opt-out, an active campaign, enrollment in the campaign, and the call must fall inside the global *and* campaign calling hours (in the campaign's timezone).
* **Retry policy:** each campaign sets `max_attempts_per_candidate` and `retry_interval_minutes`. There is **no automatic redialing**; retries are scheduled (`next_attempt_at`) but only happen through `/calls/initiate`.
* **Opt-out:** spoken on a call or recorded via the API. It revokes consent and stops every campaign for that candidate.
* **Recording:** enabled only when the campaign allows it *and* the candidate has recording consent. The recording URL is stored only in that case.
* **Booking:** the slot row is locked with `SELECT … FOR UPDATE`. A partial unique index enforces one confirmed booking per candidate per campaign, and `CHECK booked_count <= capacity` guards capacity.
* **Webhooks:** stored first, with a unique `(provider, CallSid:EventType:Status)` key so retries are no-ops. Failed processing is retried on redelivery, and call status only ever moves forward.
* **Disconnects:** any end of the stream finalizes the call. If it ended mid-conversation it is marked `INCOMPLETE` (last live state recorded), partial answers are kept, the next call resumes from the first unanswered question, and the retry policy applies. The `worker` service recovers stale calls and enforces each organization's `data_retention_days`.

## Production deployment

```bash
# 1. On a server with Docker, point DNS for your domain at it, then:
cp .env.example .env
#    set: ENVIRONMENT=production, SECRET_KEY, POSTGRES_PASSWORD, DOMAIN, ALLOWED_HOSTS=<domain>,
#         CORS_ORIGINS, METRICS_TOKEN, ALLOW_SELF_REGISTRATION=false, PUBLIC_BASE_URL=https://<domain>,
#         OPENAI_API_KEY, TELEPHONY_PROVIDER=exotel, EXOTEL_*
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build

# 2. Create your organization + first admin (self-registration is disabled in production)
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec api \
  python scripts/create_admin.py --org-name "Acme Talent" --org-slug acme --email you@acme.com --name "You"
```

What the production stack does:

| Concern | How |
|---|---|
| TLS for `https://` and `wss://` (required by Exotel) | Caddy (`deploy/Caddyfile`), automatic Let's Encrypt certificates, long proxy timeouts for calls |
| Network exposure | Only Caddy publishes ports 80/443. Postgres, Redis and the API stay on the internal network. `/metrics` returns 404 at the edge. |
| Migrations | The one-shot `migrate` service runs before the API starts, never concurrently from replicas |
| Image | `python:3.12-slim`, non-root user, no test tools (`INSTALL_DEV=false`), built-in `HEALTHCHECK` |
| Deploys without dropping calls | `--timeout-graceful-shutdown 600` and `stop_grace_period: 10m`. On shutdown each live call is hung up cleanly and finalized as incomplete, so the retry policy applies. |
| Startup safety | The app refuses to start in production with a default `SECRET_KEY`, `DEBUG`, wildcard CORS, self-registration on, no `METRICS_TOKEN`, a non-https `PUBLIC_BASE_URL`, or a missing OpenAI key |
| Scaling | One async worker per container handles many concurrent calls (they're I/O-bound). Scale with more containers. Each call's stream is pinned to one container, and a Redis lock (`stream_registry`) refuses a duplicate stream for the same call on any replica. |
| Backups | `scripts/backup_db.sh` (cron it): gzipped `pg_dump`, 14-day rotation. The backups contain personal data, so store them encrypted. |

**Exotel hardening:** ask Exotel for their egress IP ranges and allow only those to reach `/api/v1/voice/*` and `/api/v1/webhooks/*` (for example in your firewall or with Caddy `remote_ip` matchers). This is in addition to the per-call HMAC tokens.

## Monitoring

`GET /metrics` serves Prometheus metrics and requires `Authorization: Bearer $METRICS_TOKEN`. An example scrape config and alert rules are in `deploy/prometheus.yml` and `deploy/alerts.yml`.

| Metric | Use |
|---|---|
| `hirevoice_agent_response_latency_seconds` | end of the candidate's speech to the first agent audio (alert at p95 > 1.5 s) |
| `hirevoice_greeting_latency_seconds` | stream start to the first words |
| `hirevoice_call_outcomes_total{outcome}` | booked, completed, callback, opted out, incomplete, … |
| `hirevoice_calls_initiated_total`, `hirevoice_calls_blocked_total{reason}` | dialing volume, and policy blocks (consent, hours, retries, test numbers) |
| `hirevoice_active_call_streams` | live calls (for capacity planning) |
| `hirevoice_tool_calls_total{tool,success}` | agent tool health |
| `hirevoice_barge_ins_total`, `hirevoice_realtime_reconnects_total{result}` | conversation quality and model connectivity |
| `hirevoice_webhooks_total{result}` | processed, duplicate, rejected, error |
| `hirevoice_http_requests_total`, `hirevoice_http_request_duration_seconds` | API traffic, labelled by route template |

Logs are JSON lines to stdout. Every line during a request or call carries `request_id` or `call_id`, so you can ship them to any log aggregator. Each call also stores its latency samples, stats and end reason in `calls.metrics`.

## Safety guard for testing

While `ENVIRONMENT` isn't `production`, the Exotel provider can only dial numbers listed in `TEST_PHONE_ALLOWLIST` (your own phones). A development or trial setup therefore can't ring a real candidate by accident. Other hardening: login is rate-limited to 10/min per IP and registration to 5/hour (Redis-backed and shared across replicas; if Redis is down, requests are allowed). Responses carry security headers (`nosniff`, `DENY` framing, `no-store` on the API, HSTS in production), and a `Host` header allowlist applies.

## Latency optimisations

* The bridge loads the campaign context and opens the OpenAI Realtime connection **while** Exotel is still sending `connected`/`start`, so the greeting starts as soon as media flows.
* With the default `EXOTEL_STREAM_SAMPLE_RATE=24000`, audio isn't resampled at all. When it is, a test enforces that each 100 ms frame converts in under 2 ms.
* Audio streams continuously into the model, and the server VAD detects turns, so there's no wait for a full transcription.
* 100 ms output chunks keep barge-in fast, because `clear` discards very little queued audio.
* Tool database round-trips are short transactions, with a 250 ms budget enforced by a test.
* Tuning knobs: `OPENAI_VAD_SILENCE_MS` (lower means snappier turns, but more risk of cutting people off) and `OPENAI_TURN_DETECTION=semantic_vad` (waits for complete thoughts).

## Tests and CI

```bash
docker compose run --rm -v "$PWD:/app" api pytest -q     # 151 tests, no external services or API spend
docker compose run --rm -v "$PWD:/app" api ruff check .
```

`.github/workflows/ci.yml` runs lint and the tests against Postgres and Redis service containers, then builds the production image.

The tests use mock telephony and a scripted mock of the OpenAI Realtime model. They include a complete simulated recruitment call through the real Exotel bridge (`tests/test_simulated_call.py`), covering barge-in, a candidate hanging up mid-screening, and the model connection dropping and reconnecting. `tests/test_booking.py` runs genuinely concurrent booking races.

## Migrations

```bash
docker compose run --rm -v "$PWD:/app" api alembic revision --autogenerate -m "change"
docker compose run --rm -v "$PWD:/app" api alembic upgrade head
```

`alembic check` runs as part of the test suite.
