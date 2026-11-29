"""Dreaming: the offline half of Cadence's self-improvement loop.

While the daemon is idle, on its heartbeat, Cadence replays what happened since it last dreamed and reorganises
what it knows. The loop closes like this:

    work ─► reflection files episodes, facts and lessons ─► recall puts them in front of later work
      ▲                                                               │
      └── dreaming merges, rewrites and retires memories ◄── outcomes credit (or blame) what was recalled
                     and proposes skills from lessons that keep proving useful

One dream:
1. Consolidate: distil recent task critiques into rules (`TaskRunner.consolidate_lessons`).
2. Prune: retire how-tos and facts that were in context when work failed more often than when it succeeded.
3. Replay, per project with new episodes: the small model reads the new episodes beside what is already known
   (with each memory's track record) and returns insights to keep, memories to merge, rewrite or retire, and
   lessons worth turning into a skill (filed as ideas, so a person or the auto-approve setting decides).

Every change is bounded per dream, retired memories are kept in `memory.retired.jsonl`, and a journal of dreams
is kept in `state/dreams.jsonl`.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from .ideas import Idea, IdeaStore
from .llm import LLMError, ModelRouter
from .memory import MemoryItem, MemoryStore
from .tasks import _jaccard, extract_json

log = logging.getLogger(__name__)

MAX_CHANGES = 5          # per kind of change (merge, rewrite, retire, insight) per project per dream
MAX_PROJECTS = 3         # projects replayed per dream
MAX_KNOWN = 50           # existing memories shown to the model per project
MIN_EPISODES = 2         # new episodes needed before a project is worth replaying
DOUBTFUL = -2            # usefulness at or below which a how-to or fact is retired without asking the model
SKILL_EVIDENCE = 3       # related procedural memories (or one proven one) before a skill is proposed

DREAM_SYSTEM = (
    "You are the dreaming stage of Cadence, a personal assistant. While idle you replay recent experience and reorganise "
    "long-term memory so future work goes better. You see NEW EPISODES (what happened) and KNOWN memories, each with an id, "
    "a kind and a track record (+helped/-hurt: how often work it was recalled into succeeded or failed). "
    'Reply with ONLY JSON: {"insights":[{"kind":"semantic|procedural","text":"..."}],'
    '"merge":[{"ids":["..."],"text":"..."}],"rewrite":[{"id":"...","text":"..."}],"retire":[{"id":"...","why":"..."}],'
    '"skills":[{"name":"kebab-case","description":"...","from":["id", "..."]}],"summary":"..."}. '
    "insights: general facts or reusable how-tos that the episodes show and that are not already known (patterns across "
    "episodes are worth more than one-offs). merge: known memories that say the same thing, combined into one better "
    "text. rewrite: a known memory the episodes show is incomplete or slightly wrong, corrected. retire: known memories "
    "the episodes contradict, that are obsolete, or whose track record shows they mislead. skills: a repeatable procedure "
    "that several procedural memories describe, worth capturing as a skill. summary: one sentence on what you learned. "
    "Each text is self-contained, under 300 characters. Be conservative: change only what the evidence supports. "
    "Never retire a memory only because it is old. Use empty lists where nothing qualifies."
)


def _record(m: MemoryItem) -> str:
    bits = [f"+{m.helped}" if m.helped else "", f"-{m.hurt}" if m.hurt else "", f"used {m.hits}x" if m.hits else ""]
    return " ".join(b for b in bits if b) or "untested"


class Dreamer:
    def __init__(self, router: ModelRouter, memory: MemoryStore, ideas: IdeaStore, state_dir: Path, *,
                 consolidate: Callable[[], Awaitable[int]] | None = None,
                 skill_names: Callable[[], set[str]] | None = None):
        self.router, self.memory, self.ideas = router, memory, ideas
        self.consolidate = consolidate
        self.skill_names = skill_names or set
        self.state_path = Path(state_dir) / "dream.json"
        self.journal_path = Path(state_dir) / "dreams.jsonl"

    # ------------------------------------------------------------------ state
    @property
    def last_dream(self) -> float:
        try:
            return float(json.loads(self.state_path.read_text(encoding="utf-8")).get("last", 0.0))
        except (OSError, ValueError, json.JSONDecodeError):
            return 0.0

    def journal(self, limit: int = 20) -> list[dict[str, Any]]:
        try:
            lines = self.journal_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for line in lines[-limit:]:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out[::-1]

    def _finish(self, since: float, report: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps({"last": report["at"]}), encoding="utf-8")
        with self.journal_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({**report, "since": since}, ensure_ascii=False) + "\n")

    # ------------------------------------------------------------------ dream
    async def dream(self) -> dict[str, Any]:
        """One dream. Returns counts (and per-project summaries). Never raises on model trouble."""
        since = self.last_dream
        report: dict[str, Any] = {"at": time.time(), "consolidated": 0, "pruned": 0, "insights": 0, "merged": 0,
                                  "rewritten": 0, "retired": 0, "skills": 0, "summaries": []}
        if self.consolidate:
            try:
                report["consolidated"] = await self.consolidate()
            except Exception:  # noqa: BLE001
                log.exception("lesson consolidation failed")
        report["pruned"] = self.prune()
        for project in self._projects_to_replay(since):
            try:
                await self._replay(project, since, report)
            except LLMError as exc:
                log.warning("dream skipped for project %r: %s", project, exc)
                break
        report["skills"] += self._propose_skills_from_record()
        self.memory.dedupe()
        self.memory.save()
        self._finish(since, report)
        return report

    def prune(self) -> int:
        """Retire how-tos and facts whose track record says they mislead."""
        n = 0
        for m in list(self.memory.all()):
            if m.kind != "episodic" and m.usefulness <= DOUBTFUL:
                n += self.memory.delete(m.id, f"misleading track record (+{m.helped}/-{m.hurt})")
        return n

    def _projects_to_replay(self, since: float) -> list[str]:
        counts: dict[str, int] = {}
        for m in self.memory.all("episodic"):
            if m.created > since:
                counts[m.project] = counts.get(m.project, 0) + 1
        ready = [p for p, n in counts.items() if n >= MIN_EPISODES]
        return sorted(ready, key=lambda p: -counts[p])[:MAX_PROJECTS]

    async def _replay(self, project: str, since: float, report: dict[str, Any]) -> None:
        episodes = [m for m in self.memory.all("episodic", project) if m.created > since][-25:]
        known = [m for m in self.memory.all(project=project) if m.kind != "episodic"]
        known.sort(key=lambda m: (m.project != project, -abs(m.usefulness), -m.hits, -m.created))
        known = known[:MAX_KNOWN]
        ids = {m.id for m in known}
        user = ("NEW EPISODES:\n" + "\n".join(f"- {m.text[:400]}" for m in episodes)
                + "\n\nKNOWN:\n" + ("\n".join(f"- [{m.id}] ({m.kind}; {_record(m)}) {m.text[:300]}" for m in known) or "(nothing yet)")
                + "\n\nEXISTING SKILLS: " + (", ".join(sorted(self.skill_names())) or "(none)"))
        comp = await self.router.small.complete([{"role": "system", "content": DREAM_SYSTEM}, {"role": "user", "content": user}],
                                                max_tokens=1800, temperature=0.2)
        data = extract_json(comp.content)
        if not isinstance(data, dict):
            log.warning("dream reply for project %r was not JSON", project)
            return
        self._apply(project, data, ids, report)

    def _apply(self, project: str, data: dict[str, Any], ids: set[str], report: dict[str, Any]) -> None:
        def items(key: str) -> list[dict[str, Any]]:
            raw = data.get(key) or []
            return [x for x in raw if isinstance(x, dict)][:MAX_CHANGES] if isinstance(raw, list) else []

        touched: set[str] = set()  # one change per memory per dream
        for it in items("retire"):
            mid = str(it.get("id", ""))
            m = self.memory.get(mid)
            if mid in ids and m and mid not in touched and m.usefulness < 2:  # proven memories are only rewritten, not retired
                touched.add(mid)
                report["retired"] += self.memory.delete(mid, "dream: " + str(it.get("why", ""))[:200])
        for it in items("merge"):
            group = [str(i) for i in it.get("ids") or [] if str(i) in ids and str(i) not in touched]
            text = str(it.get("text", "")).strip()[:600]
            olds = [m for m in (self.memory.get(i) for i in group) if m]
            if len(olds) < 2 or not text:
                continue
            kinds = {m.kind for m in olds}
            kind = "procedural" if "procedural" in kinds else olds[0].kind
            # the merged memory is new text, so it starts its own record; the originals' credit carries over
            for m in olds:
                touched.add(m.id)
                self.memory.delete(m.id, "dream: merged")
            merged = self.memory.add(kind, text, sorted({t for m in olds for t in m.tags} | {"dream"}),
                                     project if all(m.project == project for m in olds) else "")
            merged.helped += sum(m.helped for m in olds)
            merged.hurt += sum(m.hurt for m in olds)
            merged.hits += sum(m.hits for m in olds)
            self.memory._dirty = True  # noqa: SLF001 — counters changed on a fresh item
            report["merged"] += 1
        for it in items("rewrite"):
            mid = str(it.get("id", ""))
            if mid in ids and mid not in touched and self.memory.update(mid, str(it.get("text", ""))[:600]):
                touched.add(mid)
                report["rewritten"] += 1
        for it in items("insights"):
            kind = str(it.get("kind", "semantic"))
            text = str(it.get("text", "")).strip()
            if kind in ("semantic", "procedural") and text:
                before = len(self.memory)
                self.memory.add(kind, text[:600], ["dream", "insight"], project)
                report["insights"] += len(self.memory) - before
        for it in items("skills"):
            report["skills"] += self._propose_skill(project, str(it.get("name", "")), str(it.get("description", "")),
                                                    [m for m in (self.memory.get(str(i)) for i in it.get("from") or []) if m])
        summary = str(data.get("summary", "")).strip()
        if summary:
            report["summaries"].append({"project": project, "text": summary[:300]})

    # ----------------------------------------------------------------- skills
    def _propose_skills_from_record(self) -> int:
        """Without a model: a how-to that keeps helping is worth capturing as a skill."""
        n = 0
        for m in self.memory.all("procedural"):
            if m.helped >= SKILL_EVIDENCE and m.usefulness >= SKILL_EVIDENCE and "skill-proposed" not in m.tags:
                name = "-".join(w for w in m.text.lower().split()[:4] if w.isalnum())[:40] or "proven-procedure"
                if self._propose_skill(m.project, name, m.text[:200], [m]):
                    n += 1
                m.tags.append("skill-proposed")
                self.memory._dirty = True  # noqa: SLF001
        return n

    def _propose_skill(self, project: str, name: str, description: str, sources: list[MemoryItem]) -> int:
        name = name.strip().lower().replace(" ", "-")[:48]
        if not name or not sources or name in self.skill_names():
            return 0
        title = f"Capture a skill: {name}"
        seen = [i.title for i in self.ideas.list(project=project)]
        if any(_jaccard(title, t) >= 0.6 for t in seen):
            return 0
        lessons = "\n".join(f"- {m.text}" for m in sources)
        self.ideas.add(Idea(
            title=title, project=project, source="dream", size="task", priority=2, tags=["self-improvement"],
            description=(f"{description}\n\nThese lessons keep coming up in my work; capturing them as a skill with "
                         f"`create_skill` (scope='project' for this project's specifics, 'global' otherwise) means I follow "
                         f"them reliably instead of rediscovering them.\n\nLessons:\n{lessons}"),
            acceptance=[f"A skill named '{name}' exists and its instructions cover the lessons above"]))
        return 1
