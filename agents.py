"""Multi-agent orchestration: planner -> executor -> critic -> composer.

One model call answering everything is why complex requests used to wander. The
Coordinator splits the job across narrow roles instead:

  planner   decides direct-answer vs multi-step, and writes the steps
  executor  (lives in main.py) runs one step with the real tool loop
  critic    only wakes up when a step came back empty, and says what to retry
  composer  turns finished step results into one short human reply

Every role gets a tight prompt that forbids narration, so internal deliberation
never leaks into the chat.
"""

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional

log = logging.getLogger("agents")

# Tools the planner may name in a step. Kept short on purpose - a long menu makes
# small models pick the wrong one.
TOOLS = (
    "web_search, read_page, read_channel, search_messages, send_message, send_dm, "
    "react, gif, remind, note, image, none"
)

PLANNER_PROMPT = """You plan work for a Discord chat assistant. Decide how to handle the user's
message, then reply with ONE json object and nothing else - no preamble, no explanation.

For a message you can answer right away (chat, opinion, simple fact):
{"mode":"direct","answer":"<the reply you would send>"}

When the request genuinely needs several dependent actions - look something up and
then tell someone, read more than one channel, check several things and combine them:
{"mode":"plan","steps":[{"goal":"what to find out or do","tool":"<one tool>"}]}

Rules:
- Default to "direct". Most messages are direct.
- "plan" only when step 2 genuinely depends on step 1, or when 2+ separate facts must
  be gathered before one answer.
- 2 to 5 steps, never more. Each goal is one concrete outcome.
- Tools you may name: {tools}
- Each goal is addressed to yourself as an instruction ("find the price of X").
- Never write reasoning, never mention being a planner, never explain the schema.
""".replace("{tools}", TOOLS)

COMPOSER_PROMPT = """You write the single final reply for a Discord chat. The work is already
done - the step results below are the findings. Turn them into the answer.

Rules:
- Answer the user's actual question first, in the first line.
- Short: 1-3 lines, or a tight list only if the user asked for several items.
- Write like a person messaging, not a report. No headings, no "Step 1", no summary
  of what you did, no mention of plans, steps, agents or tools.
- If a step failed, say plainly what you could not get - do not invent it.
- Never narrate your thinking.
"""

CRITIC_PROMPT = """A step of a larger task came back empty or useless. Say in ONE line what
went wrong and what to try differently. No preamble, no greeting, one sentence only."""


@dataclass
class Step:
    goal: str
    tool: str = "none"
    result: str = ""
    failed: bool = False

    def __str__(self) -> str:
        return f"[{self.tool}] {self.goal}" if self.tool and self.tool != "none" else self.goal


@dataclass
class Plan:
    mode: str = "direct"
    answer: str = ""
    steps: List[Step] = field(default_factory=list)

    @property
    def is_plan(self) -> bool:
        return self.mode == "plan" and bool(self.steps)


def _extract_json(raw: str) -> Optional[Dict[str, Any]]:
    """Pull the first balanced JSON object out of a model reply."""
    if not raw:
        return None
    text = raw.strip()
    # strip ```json fences
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text).strip()
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except (ValueError, TypeError):
        pass
    # fall back to scanning for a balanced object
    start = text.find("{")
    while start != -1:
        depth = 0
        for index in range(start, len(text)):
            char = text[index]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    try:
                        data = json.loads(text[start : index + 1])
                    except (ValueError, TypeError):
                        break
                    return data if isinstance(data, dict) else None
        start = text.find("{", start + 1)
    return None


def _as_steps(raw: Any) -> List[Step]:
    """Accept [{"goal":..}] or ["do x"] or a bare string."""
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    steps: List[Step] = []
    for item in raw:
        if isinstance(item, dict):
            goal = str(item.get("goal") or item.get("step") or item.get("task") or "").strip()
            tool = str(item.get("tool") or item.get("action") or "none").strip().lower()
            if goal:
                steps.append(Step(goal=goal, tool=tool or "none"))
        elif isinstance(item, str) and item.strip():
            steps.append(Step(goal=item.strip()))
    return steps


def parse_plan(raw: str, max_steps: int = 5) -> Plan:
    """Turn the planner's reply into a Plan, tolerating sloppy output."""
    data = _extract_json(raw)
    if not data:
        # Unstructured reply: treat it as the answer itself rather than losing it.
        return Plan(mode="direct", answer=(raw or "").strip())

    mode = str(data.get("mode") or "").strip().lower()
    steps = _as_steps(data.get("steps"))

    if mode == "plan" and steps:
        return Plan(mode="plan", steps=steps[:max_steps])
    if mode == "direct":
        answer = str(data.get("answer") or "").strip()
        if answer:
            return Plan(mode="direct", answer=answer)
    # "plan" with no usable steps, or direct with no answer: recover.
    if steps:
        return Plan(mode="plan", steps=steps[:max_steps])
    answer = str(data.get("answer") or "").strip()
    return Plan(mode="direct", answer=answer)


class Coordinator:
    """Runs the agent roles over one incoming message."""

    def __init__(
        self,
        ai: Any,
        max_steps: int = 4,
        enabled: bool = True,
        step_budget: int = 900,
        compose_budget: int = 500,
        plan_budget: int = 500,
    ) -> None:
        self.ai = ai
        self.max_steps = max(1, max_steps)
        self._enabled = enabled
        self.step_budget = step_budget
        self.compose_budget = compose_budget
        self.plan_budget = plan_budget

    @property
    def enabled(self) -> bool:
        return self._enabled and self.ai is not None

    # ── role 1: planner ────────────────────────────────────────────────
    async def plan(self, user_text: str, context: str = "") -> Plan:
        if not self.enabled:
            return Plan(mode="direct")
        messages = self.ai.build_messages(
            [],
            user_text,
            extra_system=f"{PLANNER_PROMPT}\n\n{context}".strip(),
        )
        try:
            raw = await self.ai.chat(messages, max_tokens=self.plan_budget)
        except Exception as exc:  # planner failure must not kill the message
            log.warning("planner failed: %s", exc)
            return Plan(mode="direct")
        plan = parse_plan(raw, self.max_steps)
        log.info(
            "plan: mode=%s steps=%d %s",
            plan.mode,
            len(plan.steps),
            [s.goal[:40] for s in plan.steps],
        )
        return plan

    # ── role 3: critic (only on a bad step) ────────────────────────────
    async def critique(self, goal: str, result: str) -> str:
        if not self.enabled:
            return ""
        messages = self.ai.build_messages(
            [],
            f"STEP GOAL: {goal}\n\nSTEP RESULT:\n{result or '(nothing)'}\n\n"
            "Why was this useless and what should be tried instead?",
            extra_system=CRITIC_PROMPT,
        )
        try:
            hint = await self.ai.chat(messages, max_tokens=120)
        except Exception as exc:
            log.warning("critic failed: %s", exc)
            return ""
        return (hint or "").strip()

    # ── role 4: composer ───────────────────────────────────────────────
    async def compose(self, user_text: str, steps: List[Step], context: str = "") -> str:
        if not self.enabled:
            return ""
        results = "\n".join(
            f"{index}. {step.goal}\n   -> {'FAILED: ' if step.failed else ''}{step.result or '(empty)'}"
            for index, step in enumerate(steps, 1)
        )
        messages = self.ai.build_messages(
            [],
            f"The user asked:\n{user_text}\n\nWhat the steps produced:\n{results}\n\n"
            "Write the final reply.",
            extra_system=f"{COMPOSER_PROMPT}\n\n{context}".strip(),
        )
        try:
            return (await self.ai.chat(messages, max_tokens=self.compose_budget)).strip()
        except Exception as exc:
            log.warning("composer failed: %s", exc)
            return ""

    # ── the pipeline ───────────────────────────────────────────────────
    async def handle(
        self,
        user_text: str,
        context: str,
        executor: Callable[[str, int, int], Awaitable[str]],
    ) -> Optional[str]:
        """Return the final reply, or None to let the normal single-agent path run.

        ``executor(instruction, index, total)`` runs one step with the real tool loop.
        """
        if not self.enabled:
            return None

        plan = await self.plan(user_text, context)
        if not plan.is_plan:
            return plan.answer or None

        total = len(plan.steps)
        for index, step in enumerate(plan.steps, 1):
            instruction = (
                f"Sub-task {index} of {total} for this request:\n{user_text}\n\n"
                f"Your ONLY job right now: {step.goal}\n"
                f"Tool hint: {step.tool}\n\n"
                "Do the work and reply with the concrete finding in 1-3 lines. "
                "No preamble, no plan talk, no commentary about what you are doing."
            )
            try:
                result = await executor(instruction, index, total)
            except Exception as exc:
                log.warning("step %d failed: %s", index, exc)
                result = ""

            step.result = (result or "").strip()
            if self._useless(step.result):
                hint = await self.critique(step.goal, step.result)
                if hint:
                    retry = f"{instruction}\n\nPrevious attempt was useless: {hint}"
                    try:
                        again = await executor(retry, index, total)
                    except Exception as exc:
                        log.warning("step %d retry failed: %s", index, exc)
                        again = ""
                    if (again or "").strip() and not self._useless(again):
                        step.result = again.strip()
                    else:
                        step.failed = True
                else:
                    step.failed = True
            log.info("step %d/%d done (failed=%s)", index, total, step.failed)

        if all(step.failed for step in plan.steps):
            return None  # let the plain path try with the original text

        composed = await self.compose(user_text, plan.steps, context)
        if composed:
            return composed
        return "\n".join(step.result for step in plan.steps if step.result) or None

    @staticmethod
    def _useless(result: str) -> bool:
        """True when a step produced nothing worth composing."""
        text = (result or "").strip()
        if not text:
            return True
        low = text.lower()
        if low in {"none", "null", "n/a", "(empty)"}:
            return True
        return len(text) < 2
