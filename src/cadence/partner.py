"""The partnership layer: what turns a capable agent into a personal assistant that knows the user, knows its
surroundings, keeps time and gets better.

  * context  — every agent's system prompt gets the user's profile, the environment, upcoming schedules and
               its own track record (see `context_sections`);
  * tools    — `profile_note`, `env_note`, `ask_later`, `schedule_add`, `schedule_list`, `schedule_remove`;
  * check-ins — a periodic letter to the user: what got done, what was learned, what is coming up, what it
               would like to ask, and what it suggests next (`write_checkin`);
  * growth   — after every task the capability record is updated, and on the heartbeat an area that keeps
               failing becomes an idea to build a skill for it (`growth_ideas`).
"""

from __future__ import annotations

import datetime as dt
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .environment import SECTION_HELP as ENV_HELP, SECTIONS as ENV_SECTIONS
from .ideas import Idea
from .llm import LLMError
from .profile import SECTION_HELP as PROFILE_HELP, SECTIONS as PROFILE_SECTIONS
from .schedule import ACTIONS, FORMATS, ScheduleError, describe, fmt_time
from .store import JsonStore
from .tools import Tool, ToolError, _schema, truncate

if TYPE_CHECKING:
    from .runtime import Runtime, Scope

log = logging.getLogger(__name__)

CHECKIN_SYSTEM = (
    "You are Cadence, a personal assistant and long-term partner, writing a short check-in to the user. "
    "Write it like a thoughtful colleague: warm, specific, no filler, no flattery. Use markdown with these sections, "
    "skipping any that would be empty: **Done** (what was finished, with results), **Learned** (new things about the user, "
    "their environment or how to do the work), **Coming up** (schedules and active goals), **Needs you** (approvals and "
    "blocked work), **Questions** (at most 3, from the list given; phrase them naturally), **Suggestions** (1-3 concrete "
    "next steps you could take, ideally tied to their aspirations). Under 250 words. Only state what the facts given support. "
    "In the facts, \"you\" means the user."
)


@dataclass
class CheckIn:
    text: str
    period_start: float = 0.0
    stats: dict[str, Any] = field(default_factory=dict)
    read: bool = False
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)


class CheckInStore(JsonStore[CheckIn]):
    def __init__(self, path: Path):
        super().__init__(path, CheckIn)

    def latest(self) -> CheckIn | None:
        items = self.all()
        return items[-1] if items else None


# ──────────────────────────────────────────────────────────────── context
def today_line() -> str:
    now = dt.datetime.now().astimezone()
    return f"{now:%A %d %B %Y}, {now:%H:00} ({now.tzname() or 'local time'})"


def context_sections(rt: "Runtime", project_id: str) -> list[tuple[int, str]]:
    """System-prompt sections (weight, text) that every agent gets. Weights: see agent.fit_by_weight."""
    out: list[tuple[int, str]] = []
    profile = rt.profile.render()
    out.append((8, "## About the user\n" + (profile or
                "(nothing yet. You are just getting to know them: notice what they tell you and record it with `profile_note`.)")))
    services = sorted({t.source.split(":", 1)[1] for t in rt.registry.all().values() if t.source.startswith("mcp:")})
    env = rt.environment.render(services)
    if env:
        out.append((6, "## Your environment\n" + env))
    upcoming = rt.schedules.upcoming(6, project_id)
    if upcoming:
        out.append((6, "## Scheduled\n" + "\n".join(
            f"- {fmt_time(s.next_run)} · {s.action}: {s.title} ({describe(s.rule)}) [{s.id}]" for s in upcoming)))
    record = rt.growth.render()
    if record:
        out.append((5, "## Your track record\n" + record))
    qs = rt.profile.open_questions()
    if qs:
        out.append((3, "## Things you'd like to learn about the user (ask only when it fits naturally)\n"
                    + "\n".join(f"- {q.text}" for q in qs[:5])))
    pending = rt.trust.pending()
    if pending:
        out.append((4, "## Waiting for the user's approval\n" + "\n".join(f"- {a.summary()} [{a.id}]" for a in pending[:5])))
    return out


# ────────────────────────────────────────────────────────────────── tools
def partner_tools(rt: "Runtime", scope: "Scope") -> list[Tool]:
    pid = scope.project.id

    async def profile_note(args: dict[str, Any]) -> str:
        text = str(args.get("text", "")).strip()
        if not text:
            raise ToolError("text required")
        confidence = "confirmed" if args.get("user_said") else "tentative"
        fact, new = rt.profile.note(text, str(args.get("section", "identity")), confidence=confidence, source="agent")
        await rt.publish({"kind": "changed", "what": "partner"})
        return f"{'noted' if new else 'updated'} {fact.section} fact {fact.id} ({fact.confidence})"

    async def env_note(args: dict[str, Any]) -> str:
        text = str(args.get("text", "")).strip()
        if not text:
            raise ToolError("text required")
        n, new = rt.environment.note(text, str(args.get("section", "places")), source="agent")
        await rt.publish({"kind": "changed", "what": "partner"})
        return f"{'noted' if new else 'already known'}: {n.section} note {n.id}"

    async def ask_later(args: dict[str, Any]) -> str:
        q, new = rt.profile.ask(str(args.get("question", "")), str(args.get("why", "")), str(args.get("section", "identity")))
        await rt.publish({"kind": "changed", "what": "partner"})
        return f"question {q.id} {'saved for the next check-in' if new else 'is already on the list'}"

    async def schedule_add(args: dict[str, Any]) -> str:
        action = str(args.get("action", "reminder"))
        try:
            s = rt.schedules.create(str(args.get("title", "")), str(args.get("when", "")), action,
                                    prompt=str(args.get("prompt", "")), project="" if action == "reminder" else pid, source="agent")
        except ScheduleError as exc:
            raise ToolError(str(exc)) from None
        await rt.publish({"kind": "changed", "what": "schedules"})
        if rt.daemon:
            rt.daemon.wake()
        return f"scheduled {s.action} {s.id} '{s.title}': next {fmt_time(s.next_run)} ({describe(s.rule)})"

    async def schedule_list(args: dict[str, Any]) -> str:
        items = rt.schedules.upcoming(40)
        now = f"Now: {today_line()}"
        if not items:
            return now + "\n(no schedules)"
        return now + "\n" + "\n".join(f"[{s.id}] {fmt_time(s.next_run)} · {s.action}: {s.title} ({describe(s.rule)})"
                                      + (f" → {truncate(s.prompt, 120)}" if s.prompt else "") for s in items)

    async def schedule_remove(args: dict[str, Any]) -> str:
        s = rt.schedules.get(str(args.get("id", "")))
        if s is None:
            raise ToolError("no such schedule; see schedule_list")
        rt.schedules.delete(s.id)
        await rt.publish({"kind": "changed", "what": "schedules"})
        return f"removed schedule {s.id} '{s.title}'"

    return [
        Tool("profile_note", "Remember something about the user: who they are, preferences, routines, people, work, "
             "aspirations, how they like to communicate, boundaries. Set user_said=true only when they told you directly; "
             "otherwise it is kept as unconfirmed until they confirm it. Sections: "
             + "; ".join(f"{k} = {v}" for k, v in PROFILE_HELP.items()),
             _schema({"text": {"type": "string"}, "section": {"type": "string", "enum": list(PROFILE_SECTIONS)},
                      "user_said": {"type": "boolean"}}, ["text", "section"]), profile_note, source="partner"),
        Tool("env_note", "Remember something about the user's environment: their machine, tools, services, important "
             "folders, accounts (never secrets), other devices, how things are set up. Sections: "
             + "; ".join(f"{k} = {v}" for k, v in ENV_HELP.items()),
             _schema({"text": {"type": "string"}, "section": {"type": "string", "enum": list(ENV_SECTIONS)}}, ["text", "section"]),
             env_note, source="partner"),
        Tool("ask_later", "Save a non-urgent question for the user (asked at the next check-in), for things that would help "
             "you serve them better over time. Don't use it for questions the current task needs answered now.",
             _schema({"question": {"type": "string"}, "why": {"type": "string"},
                      "section": {"type": "string", "enum": list(PROFILE_SECTIONS)}}, ["question"]), ask_later, source="partner"),
        Tool("schedule_add", "Schedule something: action=reminder tells the user `title` at that time; action=task runs "
             "`prompt` as a background task then; action=checkin writes them a check-in. `when` formats: " + FORMATS + ".",
             _schema({"title": {"type": "string"}, "when": {"type": "string"},
                      "action": {"type": "string", "enum": list(ACTIONS)}, "prompt": {"type": "string"}}, ["title", "when"]),
             schedule_add, source="partner"),
        Tool("schedule_list", "List upcoming reminders, recurring tasks and check-ins, with the current time.",
             _schema({}, []), schedule_list, source="partner", read_only=True),
        Tool("schedule_remove", "Remove a schedule by id.", _schema({"id": {"type": "string"}}, ["id"]), schedule_remove,
             source="partner"),
    ]


# ─────────────────────────────────────────────────────────────── check-ins
def digest(rt: "Runtime", since: float) -> tuple[str, dict[str, Any]]:
    """Plain facts for the check-in writer, and counts for the UI."""
    done = [t for t in rt.tasks.all() if t.finished >= since and t.status == "done"]
    failed = [t for t in rt.tasks.all() if t.finished >= since and t.status in ("failed", "blocked")]
    facts = [f for f in rt.profile.facts.all() if f.created >= since]
    env = [n for n in rt.environment.notes.all() if n.created >= since]
    lessons = [m for m in rt.memory.recent(30) if m.created >= since and m.kind == "procedural"]
    goals = rt.goals.list("active")
    paused = [g for g in rt.goals.list("paused") if g.question]
    upcoming = rt.schedules.upcoming(6)
    approvals = rt.trust.pending()
    questions = rt.profile.open_questions()[:3]
    ideas = [i for i in rt.ideas.list("new")][-5:]
    grown = [c for c in rt.growth.all() if c.updated >= since and c.level != "new"]
    names = {p.id: p.name for p in rt.projects.all()}

    def where(pid: str) -> str:
        return f" [{names.get(pid, 'Home')}]" if pid else ""

    lines = [f"Period: since {fmt_time(since) if since else 'the beginning'}. Now: {today_line()}."]
    sect = [
        ("Finished tasks", [f"{t.title}{where(t.project)} → {truncate(t.result, 200)}" for t in done[-8:]]),
        ("Failed or blocked tasks", [f"{t.title}{where(t.project)} ({t.status}): {truncate(t.result, 160)}" for t in failed[-5:]]),
        ("Learned about you", [f"({f.section}, {f.confidence}) {f.text}" for f in facts[-8:]]),
        ("Learned about your setup", [f"({n.section}) {n.text}" for n in env[-6:]]),
        ("Lessons learned", [m.text for m in lessons[-5:]]),
        ("Active goals", [f"{g.title}{where(g.project)}: {g.progress}% — {truncate(g.assessment, 160)}" for g in goals[:6]]),
        ("Goals waiting on you", [f"{g.title}: {g.question}" for g in paused[:4]]),
        ("Waiting for your approval", [a.summary() for a in approvals[:5]]),
        ("Coming up", [f"{fmt_time(s.next_run)} {s.action}: {s.title}" for s in upcoming]),
        ("Questions for you", [q.text for q in questions]),
        ("Ideas in the inbox", [i.title for i in ideas]),
        ("Abilities that changed", [f"{c.area}: {c.level} ({c.successes}/{c.attempts})" for c in grown[:6]]),
    ]
    for title, items in sect:
        if items:
            lines.append(f"\n{title}:\n" + "\n".join(f"- {x}" for x in items))
    stats = {"done": len(done), "failed": len(failed), "learned": len(facts) + len(env) + len(lessons),
             "approvals": len(approvals), "questions": len(questions), "upcoming": len(upcoming)}
    return "\n".join(lines), stats


def _fallback_letter(facts: str) -> str:
    return "Here's where things stand.\n\n" + facts.split("\n", 1)[-1].strip()


async def write_checkin(rt: "Runtime") -> CheckIn:
    last = rt.checkins.latest()
    since = last.created if last else 0.0
    facts, stats = digest(rt, since)
    profile = rt.profile.render(1200)
    user = (f"What you know about the user:\n{profile or '(little so far)'}\n\nFacts for this check-in:\n{facts}")
    try:
        comp = await rt.router.big.complete([{"role": "system", "content": CHECKIN_SYSTEM}, {"role": "user", "content": user}],
                                            max_tokens=900 + rt.cfg.big.reasoning_headroom, temperature=0.4)
        text = comp.content.strip() or _fallback_letter(facts)
    except LLMError as exc:
        log.warning("check-in written without the model: %s", exc)
        text = _fallback_letter(facts)
    item = rt.checkins.add(CheckIn(text=text, period_start=since, stats=stats))
    await rt.publish({"kind": "checkin", "checkin": {"id": item.id, "text": item.text, "created": item.created, "stats": stats}})
    return item


# ────────────────────────────────────────────────────────────────── growth
def growth_ideas(rt: "Runtime") -> list[Idea]:
    """Areas that keep failing become ideas to get better at them (once per area while the idea is open)."""
    known = {i.title.lower() for i in rt.ideas.all() if i.status != "dismissed"}
    skills = {s.lower() for s in rt.skills.skills}
    added = []
    for c in rt.growth.struggling():
        if c.area.startswith("skill:") and c.area[6:] in skills:
            title = f"Improve the {c.area[6:]} skill: it keeps failing"
        else:
            title = f"Get better at {c.area}"
        if title.lower() in known:
            continue
        recent = "; ".join(h["title"] for h in c.history[-5:] if h.get("outcome") in ("failed", "blocked") and h.get("title"))
        added.append(rt.ideas.add(Idea(
            title=title, size="task", source="growth", tags=["growth"], priority=2, project=rt.home_project.id,
            description=(f"{c.failures} of {c.attempts} recent attempts in '{c.area}' failed or got stuck"
                         + (f" (e.g. {recent})" if recent else "") + ". Review what went wrong in those tasks and the lessons "
                         "in memory, work out a reliable approach, test it, and capture it as a skill with `create_skill` "
                         "(or fix the existing one) so next time goes better."),
            acceptance=["a skill describes a tested approach for this area", "the approach was tried at least once successfully"])))
    return added
