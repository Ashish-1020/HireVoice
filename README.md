# HireVoice

**An AI voice recruiter that phones job applicants, runs the first screening call, and books interviews automatically.**

Recruiters spend hours on repetitive first-round calls: *"Are you interested? How much experience do you have? What's your notice period? When can you interview?"* HireVoice automates that call. A recruiter uploads a list of applicants, clicks **Start calling**, and an AI recruiter phones each candidate over the real phone network, has a natural spoken conversation, checks their answers against the role's requirements, and books an interview with the ones who qualify. Both the candidate and the interviewer then receive an email with a calendar invite.

The recruiter gets a transcript, structured answers and a summary for every call. **HireVoice never makes hiring decisions.** It applies the screening criteria the HR team defines, and recruiters review every result.

---

## What it does

| | |
|---|---|
| 📞 **Calls candidates** | Places real outbound phone calls (India) and holds a live, two-way voice conversation with about **0.9 s average response time**, measured on real calls. |
| 🗣️ **Talks naturally** | Introduces itself as an AI, explains the role, asks screening questions with follow-ups, answers questions from the job details, and stops talking when interrupted. |
| ✅ **Screens fairly** | HR sets a pass criterion per question (e.g. *"must mention Kotlin and Jetpack Compose"*, *"at least 1 year"*). Interviews are offered only to candidates who meet every criterion, and claims are verified against what the candidate actually said. |
| 📅 **Books interviews** | Offers open slots that match the candidate's preferences, confirms the exact time before booking, and never double-books a slot. |
| ✉️ **Sends confirmations** | Emails the candidate and the interviewer with an *Add to calendar* invite. Cancellations remove the event. |
| 🖥️ **Recruiter dashboard** | Create campaigns, upload candidates (CSV), start calling, follow calls live, read transcripts and answers, and view analytics. |
| 🛡️ **Safe by design** | Calls only people who gave consent, only during permitted hours, and honours *"don't call me again"* instantly. Supports data deletion and never stores call recordings without consent. |

## How it works

```mermaid
flowchart LR
    HR([Recruiter]) -->|Dashboard| API[HireVoice<br/>FastAPI backend]
    API -->|Place call| EX[Exotel<br/>phone network]
    EX <-->|Phone call| C([Candidate])
    EX <-->|Live audio stream| BR[Voice bridge]
    BR <-->|Speech-to-speech| AI[OpenAI<br/>Realtime API]
    BR --> TOOLS[Recruiter tools<br/>+ state machine]
    TOOLS --> DB[(PostgreSQL)]
    API --> DB
    API --> MAIL[Email +<br/>calendar invites]
    API --> R[(Redis)]
```

1. **Campaign setup:** HR describes the role, screening questions, pass criteria, calling hours and interview slots.
2. **Calling:** HireVoice checks consent and calling hours, then asks Exotel to dial the candidate.
3. **Conversation:** the candidate's audio streams to the AI in real time, and the AI's voice streams back. When the candidate interrupts, the AI stops mid-sentence.
4. **Actions:** the AI can't change anything directly. It calls validated backend tools (save an answer, check slots, book an interview), and a **state machine** enforces the order: consent → job explanation → screening → availability → booking.
5. **Results:** answers, transcript, screening result and booking are saved, emails go out, and the dashboard updates live.

## Tech stack

| Area | Technologies |
|---|---|
| **Backend** | Python 3.12, FastAPI, asyncio, Pydantic v2 |
| **Data** | PostgreSQL 16, SQLAlchemy 2.0 (async), Alembic migrations, Redis |
| **Voice AI** | OpenAI Realtime API (speech-to-speech, server-side voice activity detection), LiveKit Agents (local voice testing) |
| **Telephony** | Exotel Voice API + AgentStream (bidirectional WebSocket audio, PCM16) |
| **Frontend** | HTML, CSS, JavaScript (ES modules, no framework), strict Content-Security-Policy |
| **Infrastructure** | Docker, Docker Compose, Caddy (HTTPS), GitHub Actions CI |
| **Observability** | Prometheus metrics, structured JSON logs, alert rules |
| **Testing** | pytest (189 tests), Playwright browser tests, Ruff |

## Engineering highlights

- **Real-time audio pipeline:** streams phone audio between Exotel and OpenAI over WebSockets, with resampling, sized audio chunks, playback tracking, and *barge-in* (cancelling and truncating the AI's speech the moment the candidate talks).
- **LLM guard-rails:** a deterministic 14-state conversation state machine and 9 schema-validated tools. The AI can't skip consent, claim a booking that didn't happen, or record skills the candidate never mentioned.
- **No double booking, even under load:** row-level locks, partial unique indexes and database check constraints, verified with concurrent-booking tests.
- **Reliable delivery:** idempotent call initiation and webhooks (a repeated request never dials twice), a transactional *outbox* for emails with retry and backoff, and automatic recovery of dropped or stuck calls.
- **Multi-tenant and secure:** JWT authentication with admin / recruiter / viewer roles, per-organization data isolation, HMAC-signed provider callbacks, rate limiting, and a startup check that refuses unsafe production settings.
- **Tested end to end:** 189 automated tests, including full simulated phone calls with a mock phone line and mock AI model (no cost per test run), plus browser tests of the dashboard.

## Project structure

```
app/
  api/            REST + WebSocket endpoints
  agents/         AI recruiter: prompts, tools, conversation state machine
  voice/          real-time audio bridge (Exotel ⇄ OpenAI), resampling, protocols
  telephony/      phone provider interface, Exotel client, webhooks
  services/       business logic: calls, screening rules, booking, emails, analytics
  models/         database tables (15)
  web/            recruiter dashboard
  workers/        background jobs: email retries, stuck-call recovery, data retention
migrations/       database schema history
tests/            automated tests, mock phone line + mock AI
deploy/           HTTPS proxy and monitoring configuration
```

## Run it locally

```bash
cp .env.example .env          # add your keys (OpenAI, Exotel) — demo mode works without them
docker compose up -d --build  # database, cache, API, background worker, test mail inbox
```

- Dashboard: **http://localhost:8000**
- Test email inbox: **http://localhost:8025**
- API documentation: **http://localhost:8000/docs**

Without phone credentials, HireVoice runs in **demo mode**. Everything works except that no phone actually rings. To talk to the AI recruiter through your microphone instead of a phone, run `python scripts/simulate_call.py --demo`.

Run the tests with:

```bash
docker compose run --rm -v "$PWD:/app" api pytest -q
```

---

*Responsible AI: HireVoice always discloses that it is an AI, calls only candidates who consented, applies criteria defined by humans, and leaves every hiring decision to recruiters.*
