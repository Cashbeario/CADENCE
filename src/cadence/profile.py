"""What Cadence knows about the user, and the questions it would like to ask them.

The profile is global: it follows the user into every project, and a short rendering of it sits in every
agent's system prompt. Facts come from three places:
  * the user (Partner view, or answering a question)  → confirmed
  * the agent (`profile_note` when the user says something about themselves) → confirmed or tentative
  * reflection after a chat turn or task              → tentative until the user confirms it

Repeating a tentative fact counts as more evidence for it; the user can confirm, edit or forget any fact.
Questions are the non-urgent things the agent would like to know; check-ins surface them and an answer
becomes a confirmed fact.
"""

from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .store import JsonStore

SECTIONS = ("identity", "preferences", "routines", "people", "interests", "work", "aspirations", "communication", "boundaries")
SECTION_HELP = {
    "identity": "who they are: name, where they live, languages, life situation",
    "preferences": "likes, dislikes, tastes, how they want things done",
    "routines": "schedules, habits, recurring commitments",
    "people": "family, friends, colleagues and how they relate",
    "interests": "hobbies, topics they follow",
    "work": "job, projects, tools they use, responsibilities",
    "aspirations": "what they are working toward, what growth means to them",
    "communication": "how they like to be talked to: tone, length, channels, when not to disturb",
    "boundaries": "things Cadence must never do or must always ask about",
}
CONFIDENCE = ("tentative", "confirmed")
SIMILAR = 0.6  # token overlap at which two facts are treated as the same fact
_WORD = re.compile(r"[a-z0-9]{3,}")


def _overlap(a: str, b: str) -> float:
    wa, wb = set(_WORD.findall(a.lower())), set(_WORD.findall(b.lower()))
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def norm_section(section: str) -> str:
    s = str(section or "").strip().lower()
    return s if s in SECTIONS else "identity"


@dataclass
class Fact:
    text: str
    section: str = "identity"
    confidence: str = "tentative"   # tentative | confirmed
    source: str = "reflection"      # user | agent | reflection | question
    evidence: int = 1               # how many times it has been observed
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)


@dataclass
class Question:
    text: str
    why: str = ""
    section: str = "identity"       # where the answer is filed
    status: str = "open"            # open | answered | dismissed
    answer: str = ""
    source: str = "agent"
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)


class Profile:
    def __init__(self, state_dir: Path):
        self.facts = JsonStore(Path(state_dir) / "profile.json", Fact)
        self.questions = JsonStore(Path(state_dir) / "questions.json", Question)

    # ------------------------------------------------------------------ facts
    def similar(self, text: str, section: str | None = None) -> Fact | None:
        best, score = None, 0.0
        for f in self.facts.all():
            if section and f.section != section:
                continue
            s = 1.0 if f.text.strip().lower() == text.strip().lower() else _overlap(f.text, text)
            if s > score:
                best, score = f, s
        return best if score >= SIMILAR else None

    def note(self, text: str, section: str = "identity", *, confidence: str = "tentative", source: str = "agent") -> tuple[Fact, bool]:
        """Record a fact. Returns (fact, is_new). A near-duplicate adds evidence instead of a second copy;
        a confirmed restatement replaces the wording and confirms it."""
        text = " ".join(str(text).split())[:400]
        if not text:
            raise ValueError("empty fact")
        section = norm_section(section)
        confidence = confidence if confidence in CONFIDENCE else "tentative"
        same = self.similar(text, section)
        if same:
            changes: dict = {"evidence": same.evidence + 1}
            if confidence == "confirmed":
                changes.update(confidence="confirmed", text=text, source=source)
            self.facts.update(same, **changes)
            return same, False
        return self.facts.add(Fact(text=text, section=section, confidence=confidence, source=source)), True

    def confirm(self, fid: str, text: str | None = None, section: str | None = None) -> Fact | None:
        f = self.facts.get(fid)
        if f is None:
            return None
        changes: dict = {"confidence": "confirmed"}
        if text is not None and text.strip():
            changes["text"] = " ".join(text.split())[:400]
        if section:
            changes["section"] = norm_section(section)
        return self.facts.update(f, **changes)

    def forget(self, fid: str) -> bool:
        return self.facts.delete(fid)

    def by_section(self) -> dict[str, list[Fact]]:
        out: dict[str, list[Fact]] = {s: [] for s in SECTIONS}
        for f in self.facts.all():
            out.setdefault(f.section, []).append(f)
        return out

    def render(self, budget: int = 2800) -> str:
        """Prompt text: confirmed facts first, tentative ones marked, boundaries always kept."""
        lines: list[str] = []
        groups = self.by_section()
        order = ["boundaries", "communication", "identity", "preferences", "routines", "work", "people", "aspirations", "interests"]
        for section in order:
            facts = sorted(groups.get(section, []), key=lambda f: (f.confidence != "confirmed", -f.evidence, -f.updated))
            if not facts:
                continue
            lines.append(f"{section.capitalize()}:")
            for f in facts:
                lines.append(f"- {f.text}" + ("" if f.confidence == "confirmed" else " (unconfirmed)"))
        text = "\n".join(lines)
        if len(text) > budget:
            text = text[:budget].rsplit("\n", 1)[0] + "\n…"
        return text

    # -------------------------------------------------------------- questions
    def ask(self, text: str, why: str = "", section: str = "identity", source: str = "agent") -> tuple[Question, bool]:
        text = " ".join(str(text).split())[:300]
        if not text:
            raise ValueError("empty question")
        for q in self.questions.all():
            if q.status == "open" and _overlap(q.text, text) >= SIMILAR:
                return q, False
            if q.status == "answered" and _overlap(q.text, text) >= 0.8:
                return q, False  # already asked and answered
        return self.questions.add(Question(text=text, why=str(why)[:300], section=norm_section(section), source=source)), True

    def open_questions(self) -> list[Question]:
        return [q for q in self.questions.all() if q.status == "open"]

    def answer(self, qid: str, answer: str) -> Fact | None:
        q = self.questions.get(qid)
        if q is None or not answer.strip():
            return None
        self.questions.update(q, status="answered", answer=answer.strip()[:600])
        fact, _ = self.note(f"{q.text.rstrip('?')}: {answer.strip()}", q.section, confidence="confirmed", source="question")
        return fact

    def dismiss(self, qid: str) -> bool:
        q = self.questions.get(qid)
        if q is None:
            return False
        self.questions.update(q, status="dismissed")
        return True
