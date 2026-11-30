"""HR-defined qualification rules for the screening round (deterministic).

The AI never decides who qualifies. HR attaches a rule to a question; this
module checks the saved answer against it. If the campaign has
``book_only_if_qualified``, interview slots are offered only when every rule is
met; otherwise the call ends politely and the recruiter reviews the result.

Rule shapes (per answer type):
  number  -> {"min": 1, "max": 10}
  boolean -> {"equals": true}
  choice  -> {"one_of": ["Intermediate", "Advanced"]}
  text    -> {"must_mention": ["kotlin", "jetpack compose|compose"], "match": "all"|"any"}
             ("a|b" = either spelling counts)

Guard against a model paraphrasing an answer into something the candidate never
said: a must_mention term only counts if it ALSO appears in what the candidate
actually said on this call (the transcript), when a transcript is available.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CallTranscript, ScreeningAnswer, ScreeningQuestion
from app.models.enums import AnswerConfidence, AnswerType, Speaker

_YES = {"yes", "y", "true", "1", "haan", "ha", "sure", "yeah", "yep", "comfortable", "okay", "ok"}
_NO = {"no", "n", "false", "0", "nahi", "nope", "not"}


@dataclass
class RuleResult:
    question_key: str
    question_text: str
    met: bool
    reason: str
    answer: str | None


@dataclass
class Qualification:
    has_rules: bool
    qualified: bool
    results: list[RuleResult] = field(default_factory=list)

    @property
    def unmet(self) -> list[RuleResult]:
        return [r for r in self.results if not r.met]

    def as_dict(self) -> dict[str, Any]:
        return {"has_rules": self.has_rules, "qualified": self.qualified,
                "results": [r.__dict__ for r in self.results]}


def _term_present(term: str, text: str) -> bool:
    return any(re.search(rf"(?<![a-z0-9]){re.escape(alt.strip().lower())}(?![a-z0-9])", text)
               for alt in term.split("|") if alt.strip())


def _number(answer: ScreeningAnswer) -> float | None:
    if isinstance(answer.normalized_value, (int, float)) and not isinstance(answer.normalized_value, bool):
        return float(answer.normalized_value)
    text = (answer.answer_text or "").lower()
    if re.search(r"\b(no|zero|none|fresher|nil)\b", text) and not re.search(r"\d", text):
        return 0.0
    m = re.search(r"-?\d+(?:\.\d+)?", text)
    return float(m.group()) if m else None


def _boolean(answer: ScreeningAnswer) -> bool | None:
    if isinstance(answer.normalized_value, bool):
        return answer.normalized_value
    words = set(re.findall(r"[a-z]+", (answer.answer_text or "").lower()))
    if words & _NO and not words & {"comfortable", "yes"}:
        return False
    if words & _YES:
        return True
    return None


def evaluate_rule(q: ScreeningQuestion, a: ScreeningAnswer | None, candidate_said: str | None) -> RuleResult:
    rule = q.qualifying_rule or {}
    shown = (a.answer_text if a else None)
    res = lambda met, why: RuleResult(q.question_key, q.question_text, met, why, shown)  # noqa: E731
    if a is None or a.confidence == AnswerConfidence.UNANSWERED:
        return res(False, "not answered")

    if q.answer_type == AnswerType.NUMBER:
        value = _number(a)
        if value is None:
            return res(False, "no clear number given")
        if rule.get("min") is not None and value < rule["min"]:
            return res(False, f"{value:g} is below the minimum of {rule['min']:g}")
        if rule.get("max") is not None and value > rule["max"]:
            return res(False, f"{value:g} is above the maximum of {rule['max']:g}")
        return res(True, f"{value:g} is within the required range")

    if q.answer_type == AnswerType.BOOLEAN:
        value = _boolean(a)
        if value is None:
            return res(False, "no clear yes/no given")
        want = bool(rule.get("equals", True))
        return res(value == want, "matches the required answer" if value == want
                   else f"answered {'yes' if value else 'no'}, required {'yes' if want else 'no'}")

    if q.answer_type == AnswerType.CHOICE and rule.get("one_of"):
        value = str(a.normalized_value or a.answer_text or "").strip().lower()
        allowed = [str(x).lower() for x in rule["one_of"]]
        ok = value in allowed
        return res(ok, "acceptable option" if ok else f"'{value}' is not one of {', '.join(rule['one_of'])}")

    terms = [t for t in (rule.get("must_mention") or []) if str(t).strip()]
    if terms:
        saved = f"{a.answer_text or ''} {a.normalized_value or ''}".lower()
        said = (candidate_said or "").lower()
        found, missing, unverified = [], [], []
        for t in terms:
            label = t.split("|")[0].strip()
            if not _term_present(t, saved):
                missing.append(label)
            elif candidate_said is not None and not _term_present(t, said):
                unverified.append(label)  # in the saved answer, but the candidate never said it
            else:
                found.append(label)
        need_all = rule.get("match", "all") == "all"
        ok = (not missing and not unverified) if need_all else bool(found)
        if ok:
            return res(True, f"mentioned {', '.join(found)}")
        parts = []
        if missing:
            parts.append(f"did not mention {', '.join(missing)}")
        if unverified:
            parts.append(f"{', '.join(unverified)} not heard in the candidate's own words on the call")
        return res(False, "; ".join(parts))

    return res(True, "no rule")


async def evaluate_candidate(
    session: AsyncSession, campaign_id: uuid.UUID, candidate_id: uuid.UUID, call_id: uuid.UUID | None = None,
) -> Qualification:
    questions = (await session.execute(
        select(ScreeningQuestion).where(ScreeningQuestion.campaign_id == campaign_id,
                                        ScreeningQuestion.is_active.is_(True),
                                        ScreeningQuestion.qualifying_rule.is_not(None))
        .order_by(ScreeningQuestion.position))).scalars().all()
    if not questions:
        return Qualification(has_rules=False, qualified=True)
    answers = {a.question_id: a for a in (await session.execute(
        select(ScreeningAnswer).where(ScreeningAnswer.campaign_id == campaign_id,
                                      ScreeningAnswer.candidate_id == candidate_id))).scalars()}
    said = None
    if call_id is not None:
        lines = (await session.execute(
            select(CallTranscript.text).where(CallTranscript.call_id == call_id,
                                              CallTranscript.speaker == Speaker.CANDIDATE))).scalars().all()
        said = " ".join(lines) if lines else None  # no transcript (e.g. simulation) -> trust saved answer
    results = [evaluate_rule(q, answers.get(q.id), said) for q in questions]
    return Qualification(has_rules=True, qualified=all(r.met for r in results), results=results)


def validate_rule(answer_type: AnswerType, rule: dict[str, Any] | None, choices: list[str] | None) -> dict | None:
    """Normalise/validate a rule for its question type (raises ValueError)."""
    if not rule:
        return None
    allowed = {AnswerType.NUMBER: {"min", "max"}, AnswerType.BOOLEAN: {"equals"},
               AnswerType.CHOICE: {"one_of"}, AnswerType.TEXT: {"must_mention", "match"},
               AnswerType.DATE: set()}[answer_type]
    extra = set(rule) - allowed
    if extra:
        raise ValueError(f"rule keys {sorted(extra)} don't apply to {answer_type.value} questions")
    clean = {k: v for k, v in rule.items() if v not in (None, "", [])}
    if answer_type == AnswerType.NUMBER and "min" in clean and "max" in clean and clean["min"] > clean["max"]:
        raise ValueError("rule min is greater than max")
    if answer_type == AnswerType.CHOICE and clean.get("one_of"):
        unknown = [x for x in clean["one_of"] if x not in (choices or [])]
        if unknown:
            raise ValueError(f"acceptable options {unknown} are not among the question's choices")
    if answer_type == AnswerType.TEXT and "must_mention" in clean:
        clean["must_mention"] = [str(t).strip() for t in clean["must_mention"] if str(t).strip()][:20]
        clean.setdefault("match", "all")
        if clean["match"] not in ("all", "any"):
            raise ValueError("match must be 'all' or 'any'")
    return clean or None
