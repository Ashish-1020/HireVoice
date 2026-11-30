"""Start a local voice simulation (MODE A) — talk to the agent with your mic.

    python scripts/simulate_call.py --demo
    python scripts/simulate_call.py --campaign-id <uuid> --candidate-id <uuid>
    python scripts/simulate_call.py --demo --text      # type instead of speaking

Creates a Call record (provider=livekit_simulation; consent is still checked,
no phone call is made) and launches the LiveKit agent in console mode.
Needs: pip install -r requirements-agent.txt, OPENAI_API_KEY in .env,
Postgres running (docker compose up -d db redis).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from app.database.session import dispose_engine, get_session_factory  # noqa: E402
from app.models import Call, CampaignCandidate, Candidate  # noqa: E402
from app.models.enums import CallStatus, ConversationState, TelephonyProvider  # noqa: E402
from app.services.consent_service import assert_can_call  # noqa: E402


async def create_sim_call(campaign_id: uuid.UUID, candidate_id: uuid.UUID) -> uuid.UUID:
    sf = get_session_factory()
    async with sf() as s:
        cand = await s.get(Candidate, candidate_id)
        if cand is None:
            raise SystemExit("candidate not found")
        await assert_can_call(s, cand)
        cc = (await s.execute(select(CampaignCandidate).where(CampaignCandidate.campaign_id == campaign_id,
                                                              CampaignCandidate.candidate_id == candidate_id))).scalar_one_or_none()
        if cc is None:
            raise SystemExit("candidate is not enrolled in this campaign")
        call = Call(organization_id=cand.organization_id, campaign_id=campaign_id, candidate_id=candidate_id,
                    campaign_candidate_id=cc.id, idempotency_key=f"sim-{uuid.uuid4()}",
                    provider=TelephonyProvider.LIVEKIT_SIMULATION, to_number=cand.phone_number,
                    status=CallStatus.IN_PROGRESS, conversation_state=ConversationState.INITIALIZING,
                    attempt_number=cc.attempt_count + 1)
        s.add(call)
        await s.commit()
        return call.id


async def prepare(args) -> uuid.UUID:
    try:
        if args.demo:
            from scripts.seed_demo import seed
            ids = await seed(args.phone, args.name)
            campaign_id, candidate_id = uuid.UUID(ids["campaign_id"]), uuid.UUID(ids["candidate_id"])
        else:
            campaign_id, candidate_id = uuid.UUID(args.campaign_id), uuid.UUID(args.candidate_id)
        return await create_sim_call(campaign_id, candidate_id)
    finally:
        await dispose_engine()


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--demo", action="store_true")
    p.add_argument("--campaign-id")
    p.add_argument("--candidate-id")
    p.add_argument("--phone", default="+919999900001")
    p.add_argument("--name", default="Test Candidate")
    p.add_argument("--text", action="store_true", help="text-only console (no microphone)")
    args = p.parse_args()
    if not args.demo and not (args.campaign_id and args.candidate_id):
        p.error("use --demo or both --campaign-id and --candidate-id")

    call_id = asyncio.run(prepare(args))
    print(f"\nSimulated call {call_id}\nAfterwards: GET /api/v1/calls/{call_id}/summary\n")
    cmd = [sys.executable, "-m", "app.agents.recruiter_agent", "console"]
    if args.text:
        cmd.append("--text")
    env = {**os.environ, "HIREVOICE_CALL_ID": str(call_id), "PYTHONPATH": str(ROOT)}
    raise SystemExit(subprocess.call(cmd, cwd=ROOT, env=env))


if __name__ == "__main__":
    main()
