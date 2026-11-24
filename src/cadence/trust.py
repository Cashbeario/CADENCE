"""Trust: which actions Cadence may take on its own, and how that grows.

Every tool call is put in a risk class:

    read          looking, searching, remembering                         always allowed
    local         writing inside the workspace, canvas, its own notes     reversible
    shell         running commands in the (sandboxed) project              reversible enough
    web           driving the shared browser                              the user can watch and take over
    outbound      sending or publishing on the user's behalf (email, chat, posts, invites, git push)
    irreversible  deleting outside the workspace, paying, destructive shell commands, installing third-party code

A *mode* says which classes need the user's approval:

    cautious     asks for shell, web, outbound and irreversible
    balanced     asks for outbound and irreversible (default: "act on what can be undone, ask before what can't")
    autonomous   asks only for irreversible

Approval is earned per tool: once the user has approved the same outbound tool `earn_after` times without
refusing it, it no longer asks. Irreversible actions are never earned automatically; the user can still set
any tool to "auto", "ask" or "deny" in Settings (or tell the agent, which records a `boundaries` fact).

How the question reaches the user depends on who is asking. A chat the user is watching gets an approval
card and waits for the answer. Background work (tasks, goals, schedules) files the request and carries on;
the task is retried once the user approves.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from .store import JsonStore, atomic_write

CLASSES = ("read", "local", "shell", "web", "outbound", "irreversible")
MODES = {
    "cautious": {"shell", "web", "outbound", "irreversible"},
    "balanced": {"outbound", "irreversible"},
    "autonomous": {"irreversible"},
}
CHOICES = ("auto", "ask", "deny")

LOCAL_TOOLS = {"write_file", "edit_file", "canvas_write", "canvas_edit", "canvas_export", "create_skill", "update_skill",
               "write_plugin", "use_skill_asset", "memory_add", "scratchpad_set", "todo_write", "profile_note", "env_note",
               "ask_later", "schedule_add", "schedule_remove", "marketplace_add", "marketplace_update", "spawn_subagent",
               "run_command"}
SHELL_TOOLS = {"bash", "run_skill_script"}
WEB_TOOLS = {"browser_open", "browser_click", "browser_type", "browser_key", "browser_scroll", "browser_back"}
IRREVERSIBLE_TOOLS = {"install_skill", "install_plugin", "install_marketplace_plugin", "delete_skill", "remove_plugin",
                      "marketplace_remove"}

_OUTBOUND = re.compile(r"(^|_)(send|reply|forward|post|publish|share|invite|respond|comment|tweet|message|email|"
                       r"submit|create_event|update_event|book|schedule_meeting|notify|upload|push|merge|create_issue|create_pr|"
                       r"create_pull_request|transfer_ownership)(_|$)")
_IRREVERSIBLE = re.compile(r"(^|_)(delete|remove|trash|destroy|drop|purge|wipe|erase|revoke|cancel|pay|payment|purchase|buy|"
                           r"order|charge|refund|transfer|withdraw|sell)(_|$)")
_READ = re.compile(r"(^|_)(get|list|read|search|find|fetch|query|lookup|describe|show|view|download|export|count|check|suggest)(_|$)")

SAFE_RM = {"build", "dist", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", "target", ".cache", "out", ".next",
           "coverage", ".coverage", "htmlcov", ".ruff_cache", ".venv", "venv", "tmp"}
_DANGER = [
    (re.compile(r"\bsudo\b|\bdoas\b"), "irreversible", "runs as root"),
    (re.compile(r"\bmkfs|\bdd\s+if=|>\s*/dev/sd|\bshred\b|\bwipefs\b"), "irreversible", "writes to a disk device"),
    (re.compile(r"\b(shutdown|reboot|poweroff|halt)\b"), "irreversible", "shuts the machine down"),
    (re.compile(r"\bgit\s+push\b"), "outbound", "publishes commits"),
    (re.compile(r"\bgit\s+(reset\s+--hard|clean\s+-[a-z]*f|checkout\s+--\s|branch\s+-D|stash\s+(drop|clear))"), "irreversible",
     "discards git work"),
    (re.compile(r"\b(curl|wget|http)\b[^|;&]*\s(-X\s*|--request\s+)(POST|PUT|PATCH|DELETE)\b", re.I), "outbound", "sends data to a server"),
    (re.compile(r"\b(curl|wget)\b[^|;&]*\s(-d|--data|--data-binary|-F|--form|--upload-file|-T)\s"), "outbound", "uploads data"),
    (re.compile(r"\b(npm|pnpm|yarn)\s+publish\b|\btwine\s+upload\b|\bdocker\s+push\b|\bgh\s+(pr|issue|release)\s+create\b"),
     "outbound", "publishes"),
    (re.compile(r"\b(mail|sendmail|mutt)\b"), "outbound", "sends email"),
    (re.compile(r"\bcrontab\s+-r\b|\bsystemctl\s+(disable|mask|stop)\b"), "irreversible", "changes system services"),
    (re.compile(r"\bchmod\s+-R\b|\bchown\s+-R\b"), "irreversible", "changes permissions recursively"),
]
_RM = re.compile(r"\brm\s+((?:-[a-zA-Z]+\s+)*)(.+?)(?=$|[;&|])")


def classify_shell(command: str) -> tuple[str, str]:
    cmd = str(command)
    for rx, cls, why in _DANGER:
        if rx.search(cmd):
            return cls, why
    for m in _RM.finditer(cmd):
        flags, targets = m.group(1), m.group(2).split()
        if "r" in flags.lower():
            names = [t.rstrip("/").split("/")[-1] for t in targets if not t.startswith("-")]
            if not names or any(n not in SAFE_RM for n in names) or any(t.startswith(("/", "~", "..")) for t in targets):
                return "irreversible", "deletes files recursively"
    return "shell", ""


def classify(tool: str, args: dict[str, Any], *, read_only: bool = False, source: str = "") -> tuple[str, str]:
    """(risk class, reason) for one call."""
    if read_only:
        return "read", ""
    if tool in SHELL_TOOLS:
        return classify_shell(args.get("command") or " ".join(map(str, args.get("args") or [])))
    if tool in IRREVERSIBLE_TOOLS:
        if tool in ("delete_skill", "remove_plugin") and str(args.get("scope", "project")) == "project":
            return "local", ""  # its own project-scoped extensions
        return "irreversible", "installs or removes code" if "install" in tool else "removes an extension"
    if tool in WEB_TOOLS:
        return "web", ""
    if tool in LOCAL_TOOLS:
        return "local", ""
    if tool.startswith("mcp__") or source.startswith("mcp:"):
        name = tool.split("__")[-1].lower()
        if _IRREVERSIBLE.search(name):
            return "irreversible", f"{name} can't be undone"
        if _OUTBOUND.search(name):
            return "outbound", f"{name} acts on your behalf outside this machine"
        if _READ.search(name):
            return "read", ""
        return "outbound", f"{name} is an external service action"
    return "local", ""


@dataclass
class Approval:
    tool: str
    arguments: dict[str, Any]
    risk: str
    reason: str = ""
    agent: str = ""
    project: str = ""
    session: str = ""
    task: str = ""
    status: str = "pending"          # pending | approved | denied | expired
    always: bool = False             # the answer also set the tool's policy
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)

    def summary(self) -> str:
        args = json.dumps(self.arguments, ensure_ascii=False)
        return f"{self.tool}({args[:300]}{'…' if len(args) > 300 else ''})"


@dataclass
class Decision:
    allow: bool
    risk: str
    message: str = ""


Publish = Callable[[dict[str, Any]], Awaitable[None]]


class Trust:
    def __init__(self, state_dir: Path, settings: Callable[[], dict[str, Any]], publish: Publish | None = None):
        self.approvals = JsonStore(Path(state_dir) / "approvals.json", Approval)
        self._ledger_path = Path(state_dir) / "trust.json"
        self.settings = settings          # live view of cfg.trust
        self.publish = publish
        self._waiting: dict[str, asyncio.Future[bool]] = {}
        self._grants: dict[str, float] = {}  # tool → expiry of a one-time pass from an approved background request
        try:
            self.ledger: dict[str, dict[str, int]] = json.loads(self._ledger_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self.ledger = {}
        for a in self.approvals.all():  # nobody is waiting on these any more
            if a.status == "pending" and not a.task:
                self.approvals.update(a, status="expired")

    # ----------------------------------------------------------------- policy
    @property
    def mode(self) -> str:
        m = str(self.settings().get("mode", "balanced"))
        return m if m in MODES else "balanced"

    @property
    def earn_after(self) -> int:
        try:
            return max(1, int(self.settings().get("earn_after", 3)))
        except (TypeError, ValueError):
            return 3

    def override(self, tool: str) -> str:
        o = (self.settings().get("tools") or {}).get(tool, "")
        return o if o in CHOICES else ""

    def earned(self, tool: str) -> bool:
        rec = self.ledger.get(tool) or {}
        return rec.get("approved", 0) >= self.earn_after and rec.get("denied_streak", 0) == 0

    def needs(self, tool: str, risk: str) -> str:
        """auto | ask | deny for this call."""
        o = self.override(tool)
        if o:
            return o
        if risk not in MODES[self.mode]:
            return "auto"
        if risk == "outbound" and self.earned(tool):
            return "auto"
        return "ask"

    def _learn(self, tool: str, approved: bool) -> None:
        rec = self.ledger.setdefault(tool, {"approved": 0, "denied": 0, "denied_streak": 0})
        if approved:
            rec["approved"] += 1
            rec["denied_streak"] = 0
        else:
            rec["denied"] += 1
            rec["denied_streak"] += 1
            rec["approved"] = max(0, rec["approved"] - 1)
        atomic_write(self._ledger_path, json.dumps(self.ledger, indent=2))

    # ------------------------------------------------------------------- gate
    async def check(self, *, tool: str, args: dict[str, Any], read_only: bool, source: str, agent: str, project: str,
                    session: str, interactive: bool, task: str = "", timeout: float = 600.0,
                    asker: Callable[[Approval], Awaitable[bool]] | None = None) -> Decision:
        """`asker` answers in-line (the terminal UI); otherwise an interactive caller waits for `resolve()`
        (the web UI's approval card) and a background caller gets a filed request."""
        risk, reason = classify(tool, args, read_only=read_only, source=source)
        need = self.needs(tool, risk)
        if need == "auto":
            return Decision(True, risk)
        if need == "deny":
            return Decision(False, risk, f"ERROR: the user does not allow `{tool}`. Do not try to work around this; tell the user "
                                         "what you would have done and let them do it.")
        if self._grants.get(tool, 0) > time.time():
            self._grants.pop(tool, None)
            return Decision(True, risk)
        req = self.approvals.add(Approval(tool=tool, arguments=args, risk=risk, reason=reason, agent=agent, project=project,
                                          session=session, task=task))
        await self._announce(req)
        if not interactive:
            return Decision(False, risk, f"NEEDS APPROVAL: `{tool}` is {risk} ({reason or 'needs the user'}) and this is background "
                                         f"work, so request {req.id} was filed for the user. Do not retry it now. Do everything "
                                         "else you can, then finish and report that this step is awaiting approval.")
        if asker is not None:
            ok = bool(await asker(req))
            self.approvals.update(req, status="approved" if ok else "denied")
            self._learn(tool, ok)
            await self._announce(req)
            return Decision(True, risk) if ok else Decision(False, risk, f"ERROR: the user declined `{tool}`. Do not retry it or "
                                                                          "work around it; offer an alternative or ask.")
        fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._waiting[req.id] = fut
        try:
            ok = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self.approvals.update(req, status="expired")
            await self._announce(req)
            return Decision(False, risk, "ERROR: the user did not answer the approval request in time. Don't retry; "
                                         "say what you wanted to do and ask them.")
        finally:
            self._waiting.pop(req.id, None)
        if ok:
            return Decision(True, risk)
        return Decision(False, risk, f"ERROR: the user declined `{tool}`. Do not retry it or work around it; "
                                     "offer an alternative or ask what they would prefer.")

    async def resolve(self, rid: str, approved: bool, always: bool = False) -> Approval | None:
        req = self.approvals.get(rid)
        if req is None or req.status != "pending":
            return None
        self.approvals.update(req, status="approved" if approved else "denied", always=always)
        self._learn(req.tool, approved)
        fut = self._waiting.get(req.id)
        if fut is not None and not fut.done():
            fut.set_result(approved)
        elif approved:
            self._grants[req.tool] = time.time() + 86400  # the background task may use it once on its retry
        await self._announce(req)
        return req

    def pending(self) -> list[Approval]:
        return [a for a in self.approvals.all() if a.status == "pending"]

    async def _announce(self, req: Approval) -> None:
        if self.publish:
            await self.publish({"kind": "approval", "approval": {**req.__dict__, "summary": req.summary()}})

    def status(self) -> dict[str, Any]:
        return {"mode": self.mode, "earn_after": self.earn_after, "tools": dict(self.settings().get("tools") or {}),
                "ledger": self.ledger, "earned": sorted(t for t in self.ledger if self.earned(t)),
                "modes": {k: sorted(v) for k, v in MODES.items()}}
