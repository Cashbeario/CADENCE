"""Ideas: an inbox of things worth doing, from the user or from the daemon's idea cycles.

An idea is cheap and unvetted. Nothing runs until it is promoted, either to a task (one concrete,
verifiable change) or to a goal (a long-horizon objective the planner works toward).
With `auto_approve_ideas: true`, ideas the daemon generates are promoted to tasks immediately.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .llm import LLMError, ModelRouter
from .memory import MemoryStore
from .projects import is_code_folder
from .store import JsonStore
from .tasks import Task, TaskStore, _jaccard, _tree_snapshot, extract_json

log = logging.getLogger(__name__)

IDEA_STATUSES = ("new", "promoted", "dismissed")

_IDEA_FORMAT = (
    'Reply with ONLY a JSON array of up to {n} objects: {"title","description","size":"task|goal",'
    '"acceptance":["..."],"verify_command":"shell command or empty"}. '
    "size=task for something you can finish in one sitting; size=goal for a multi-session objective. "
)

IDEA_SYSTEM = (
    "You are Cadence, a personal assistant, suggesting valuable things to do for the user in one area of their life or "
    "work (the project). Serve what you know they care about and are working toward. Mix quick wins with bigger ambitions, "
    "and include ways you could become more useful to them. " + _IDEA_FORMAT +
    "{focus} Ideas the user would need to act on outside the computer are fine if you can prepare them. "
    "Never propose destructive or out-of-project work. Do not repeat existing ideas, tasks or goals."
)
CODE_FOCUS = ("This is a code project. Prefer what moves it forward for the user: features it clearly wants, rough edges "
              "in how it is used, bug risks, missing tests, docs gaps, performance.")
PLACE_FOCUS = ("This is not a code project. Prefer: tidying and organising, preparing for upcoming events, research they "
               "would value, automating chores, reminders worth setting.")

LIFE_SYSTEM = (
    "You are Cadence, a personal assistant and long-term partner. Step back from any single project and look at the "
    "user's whole life: who they are, what they are working toward, what is coming up and what they have been doing "
    "lately. Suggest things that would genuinely make their life better or move their ambitions forward. Draw on whichever "
    "areas fit what you know: goals and career, learning and curiosity, health and routines, money and admin, people and "
    "upcoming events, creative work, their home and digital life, and connections between their projects they may not "
    "have noticed. Ground every idea in something specific from what you know and say in the description why it matters "
    "to them. Every idea must be something you can do or prepare on the computer: research and summarise, draft a plan, "
    "document or message, build a checklist or tracker, set up a reminder or a recurring check-in, or find out what you "
    "need to know to help more. Prepare, never act for them: no sending, buying, booking or posting without asking. "
    "If little is known about them yet, one idea may be getting to know them better (the questions worth asking). "
    "Leave code chores (bugs, tests, docs) to the project brainstorms. " + _IDEA_FORMAT +
    "verify_command is usually empty here. Do not repeat existing ideas, tasks or goals."
)


@dataclass
class Idea:
    title: str
    description: str = ""
    size: str = "task"          # task | goal: what the idea would most naturally become
    acceptance: list[str] = field(default_factory=list)
    verify_command: str = ""
    project: str = ""
    source: str = "user"        # user | auto | reflection | growth | dream  (whole-life ideas: source auto, tag "life")
    status: str = "new"         # new | promoted | dismissed
    promoted_to: str = ""       # "task:<id>" | "goal:<id>"
    tags: list[str] = field(default_factory=list)
    priority: int = 3           # carried onto the task or goal it is promoted to
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)


class IdeaStore(JsonStore[Idea]):
    def __init__(self, path: Path):
        super().__init__(path, Idea)

    def list(self, status: str | None = None, *, project: str | None = None) -> list[Idea]:
        return [i for i in self.all() if (not status or i.status == status) and (project is None or i.project == project)]


def promote_to_task(ideas: IdeaStore, tasks: TaskStore, idea: Idea) -> Task:
    task = tasks.add(Task(title=idea.title, description=idea.description or idea.title, acceptance=list(idea.acceptance),
                          verify_command=idea.verify_command, source="idea", project=idea.project, priority=idea.priority))
    ideas.update(idea, status="promoted", promoted_to=f"task:{task.id}")
    return task


async def ideate(router: ModelRouter, ideas: IdeaStore, tasks: TaskStore, memory: MemoryStore, *,
                 project: str, workspace: Path, goals: list[Any] = (), n: int = 3, auto_approve: bool = False,
                 about: str = "", code: bool | None = None) -> list[Idea]:
    """One idea cycle for a project. Returns the new ideas (already promoted when `auto_approve`).
    `code` picks the guidance (None: decided from the folder)."""
    if code is None:
        code = is_code_folder(workspace)
    seen = _seen(ideas, tasks, project, goals)
    recent = "\n".join(f"- {t}" for t in seen[-25:]) or "(none)"
    lessons = "\n".join(f"- {m.text}" for m in memory.recent(8, "procedural", project)) or "(none)"
    facts = "\n".join(f"- {m.text}" for m in memory.recent(6, "semantic", project)) or "(none)"
    aims = "\n".join(f"- (priority {g.priority}) {g.title}" for g in goals if getattr(g, "status", "") == "active") or "(none)"
    user = (f"About the user:\n{about or '(little known yet)'}\n\nProject files:\n{_tree_snapshot(workspace)}\n\nActive goals (ideas should serve these first):\n{aims}\n\n"
            f"What we know about the project:\n{facts}\n\nAlready known (do not repeat):\n{recent}\n\nLessons learned:\n{lessons}")
    system = IDEA_SYSTEM.replace("{focus}", CODE_FOCUS if code else PLACE_FOCUS).replace("{n}", str(n))
    items = await _brainstorm(router, system, user)
    return _file(items, ideas, tasks, project=project, seen=seen, n=n, auto_approve=auto_approve, tags=[])


async def ideate_life(router: ModelRouter, ideas: IdeaStore, tasks: TaskStore, *, project: str, context: str,
                      goals: list[Any] = (), n: int = 3, auto_approve: bool = False) -> list[Idea]:
    """A whole-life idea cycle, filed under Home. `context` is what the partner layer knows (see Runtime.life_context)."""
    seen = _seen(ideas, tasks, project, goals)
    recent = "\n".join(f"- {t}" for t in seen[-30:]) or "(none)"
    user = f"{context}\n\nAlready suggested or under way (do not repeat):\n{recent}"
    items = await _brainstorm(router, LIFE_SYSTEM.replace("{n}", str(n)), user)
    return _file(items, ideas, tasks, project=project, seen=seen, n=n, auto_approve=auto_approve, tags=["life"])


def _seen(ideas: IdeaStore, tasks: TaskStore, project: str, goals: list[Any]) -> list[str]:
    return [i.title for i in ideas.list(project=project)] + [t.title for t in tasks.list(project=project)] + \
        [g.title for g in goals]


async def _brainstorm(router: ModelRouter, system: str, user: str) -> list[Any] | None:
    items: Any = None
    for _attempt in range(2):  # a thinking model sometimes spends its budget or answers off-format: one retry
        try:
            comp = await router.big.complete([{"role": "system", "content": system}, {"role": "user", "content": user}],
                                             max_tokens=1200, temperature=0.7)
        except LLMError as exc:
            log.warning("brainstorm: model unavailable: %s", exc)
            return None
        items = extract_json(comp.content)
        if isinstance(items, dict):  # {"ideas":[...]}
            items = next((v for v in items.values() if isinstance(v, list)), None)
        if isinstance(items, list):
            return items
        log.warning("brainstorm: reply was not a JSON list (finish=%s, %d chars)", comp.finish_reason, len(comp.content))
    return None


def _file(items: list[Any] | None, ideas: IdeaStore, tasks: TaskStore, *, project: str, seen: list[str], n: int,
          auto_approve: bool, tags: list[str]) -> list[Idea]:
    if not isinstance(items, list):
        return []
    added: list[Idea] = []
    for it in items[:n]:
        if not isinstance(it, dict) or not str(it.get("title", "")).strip():
            continue
        title = str(it["title"]).strip()[:120]
        if any(_jaccard(title, e) >= 0.6 for e in seen):
            continue
        idea = ideas.add(Idea(title=title, description=str(it.get("description", "")),
                              size="goal" if it.get("size") == "goal" else "task",
                              acceptance=[str(a) for a in it.get("acceptance") or []][:6],
                              verify_command=str(it.get("verify_command", "") or ""), project=project, source="auto",
                              tags=list(tags)))
        if auto_approve and idea.size == "task":
            promote_to_task(ideas, tasks, idea)
        seen.append(title)
        added.append(idea)
    return added
