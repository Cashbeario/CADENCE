"""Growth: a record of what Cadence can do and how well, built from evidence.

Every finished task is an attempt in one or more *areas*. Areas come from the tools the agent used
(e.g. browser → "web research", an MCP server → its name, edits in a code project → "coding"), from skills
it loaded ("skill:pdf-forms") and from the reflection's own labels ("travel planning", "email triage").
The user's feedback on a reply or task counts too, and weighs more.

The record feeds back three ways:
  * a short "track record" in the system prompt: lean on strengths, slow down and verify in weak areas;
  * growth ideas on the heartbeat: an area that keeps failing and has no skill gets an idea to build one;
  * the Partner view, where the user sees the assistant's abilities develop over time.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .store import JsonStore

TOOL_AREAS = {
    "read_file": "files", "write_file": "files", "edit_file": "files", "list_files": "files", "grep": "files",
    "bash": "shell", "run_skill_script": "shell",
    "browser_open": "web research", "browser_click": "web research", "browser_type": "web research",
    "browser_snapshot": "web research", "browser_scroll": "web research", "browser_key": "web research",
    "browser_back": "web research", "browser_look": "web research",
    "canvas_write": "writing", "canvas_edit": "writing", "canvas_export": "writing",
    "view_image": "vision",
    "create_skill": "self-improvement", "update_skill": "self-improvement", "write_plugin": "self-improvement",
    "install_skill": "self-improvement", "install_plugin": "self-improvement",
    "schedule_add": "planning", "spawn_subagent": "delegation",
}
CODE_TOOLS = {"write_file", "edit_file", "bash"}
FEEDBACK_WEIGHT = 2  # a thumbs up/down from the user counts as this many observed outcomes


def slug(area: str) -> str:
    a = re.sub(r"[^a-z0-9:+ /-]", "", str(area).lower()).strip()
    return re.sub(r"\s+", " ", a)[:48]


@dataclass
class Capability:
    area: str
    attempts: int = 0
    successes: int = 0
    failures: int = 0          # failed or blocked
    streak: int = 0            # +n successes in a row, -n failures in a row
    praise: int = 0            # user feedback
    complaints: int = 0
    last: str = ""             # last outcome: done | failed | blocked | praised | criticised
    last_task: str = ""
    history: list[dict[str, Any]] = field(default_factory=list)  # [{at, outcome, title}] newest last, capped
    id: str = ""
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        self.id = self.id or self.area

    @property
    def score(self) -> float:
        """Smoothed success rate, user feedback counted double."""
        good = self.successes + FEEDBACK_WEIGHT * self.praise
        bad = self.failures + FEEDBACK_WEIGHT * self.complaints
        return (good + 1) / (good + bad + 2)

    @property
    def level(self) -> str:
        n = self.attempts + self.praise + self.complaints
        s = self.score
        if n < 3:
            return "new"
        if s < 0.5:
            return "struggling"
        if s >= 0.9 and n >= 15:
            return "expert"
        if s >= 0.8 and n >= 5:
            return "strong"
        return "capable"

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "score": round(self.score, 2), "level": self.level}


def areas_from_tools(tool_names: Iterable[str], *, code_project: bool = False) -> set[str]:
    out: set[str] = set()
    names = list(tool_names)
    for n in names:
        if n in TOOL_AREAS:
            out.add(TOOL_AREAS[n])
        elif n.startswith("mcp__") and n.count("__") >= 2:
            out.add(slug(n.split("__")[1]))
    if code_project and CODE_TOOLS & set(names):
        out.add("coding")
    return out


def tools_used(messages: list[dict[str, Any]], skills_out: set[str] | None = None) -> list[str]:
    """Tool names called in a transcript (and the skills loaded, into `skills_out`)."""
    names: list[str] = []
    for m in messages:
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            name = str(fn.get("name", ""))
            names.append(name)
            if name == "load_skill" and skills_out is not None:
                try:
                    skills_out.add(str(json.loads(fn.get("arguments") or "{}").get("name", "")))
                except (ValueError, AttributeError):
                    pass
    return names


class Growth:
    def __init__(self, state_dir: Path):
        self.caps = JsonStore(Path(state_dir) / "capabilities.json", Capability)

    def _cap(self, area: str) -> Capability:
        area = slug(area)
        cap = next((c for c in self.caps.all() if c.id == area), None)  # exact: JsonStore.get also matches prefixes
        return cap or self.caps.add(Capability(area=area))

    def record(self, areas: Iterable[str], outcome: str, title: str = "", task: str = "") -> list[Capability]:
        """outcome: done | failed | blocked."""
        touched = []
        for area in sorted({slug(a) for a in areas if slug(a)}):
            c = self._cap(area)
            ok = outcome == "done"
            streak = (max(c.streak, 0) + 1) if ok else (min(c.streak, 0) - 1)
            self.caps.update(c, attempts=c.attempts + 1, successes=c.successes + ok, failures=c.failures + (not ok),
                             streak=streak, last=outcome, last_task=task,
                             history=(c.history + [{"at": time.time(), "outcome": outcome, "title": title[:120]}])[-40:])
            touched.append(c)
        return touched

    def feedback(self, areas: Iterable[str], good: bool, note: str = "") -> list[Capability]:
        touched = []
        for area in sorted({slug(a) for a in areas if slug(a)}):
            c = self._cap(area)
            self.caps.update(c, praise=c.praise + good, complaints=c.complaints + (not good),
                             last="praised" if good else "criticised",
                             history=(c.history + [{"at": time.time(), "outcome": "praised" if good else "criticised",
                                                    "title": note[:120]}])[-40:])
            touched.append(c)
        return touched

    def all(self) -> list[Capability]:
        return sorted(self.caps.all(), key=lambda c: (-(c.attempts + c.praise + c.complaints), c.area))

    def struggling(self, min_failures: int = 3) -> list[Capability]:
        return [c for c in self.all() if c.level == "struggling" and c.failures >= min_failures]

    def render(self, budget: int = 900) -> str:
        caps = [c for c in self.all() if c.level != "new"]
        if not caps:
            return ""
        strong = [c for c in caps if c.level in ("strong", "expert")]
        weak = [c for c in caps if c.level == "struggling"]
        middle = [c for c in caps if c.level == "capable"]
        fmt = lambda c: f"{c.area} ({c.successes}/{c.attempts})"  # noqa: E731
        lines = []
        if strong:
            lines.append("- Strong: " + ", ".join(map(fmt, strong[:8])))
        if middle:
            lines.append("- Capable: " + ", ".join(map(fmt, middle[:8])))
        if weak:
            lines.append("- Struggling: " + ", ".join(map(fmt, weak[:6]))
                         + ". In these areas, slow down, check lessons and skills first, verify every step, and once you "
                           "find what works capture it with `create_skill`.")
        text = "\n".join(lines)
        return text[:budget]
