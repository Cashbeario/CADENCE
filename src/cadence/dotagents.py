""".agents protocol support (dotagentsprotocol.com, draft 2026-02): Cadence can read the vendor-neutral `.agents/`
folders alongside its own `~/.cadence/` state. Optional: the `dotagents` setting is off | project | global | both
(off by default), and a layer is only read when its folder exists. The project layer wins over the global one:

    ~/.agents/            (config.agents_home; CADENCE_AGENTS_HOME overrides)    global
    <project>/.agents/                                                       per project

    agents.md, system-prompt.md   → added to the system prompt (global first, then the project's)
    skills/<id>/skill.md          → skills (SKILL.md works too); `id` (or the folder) is the skill name
    mcp.json                      → MCP servers (stdio ones); Cadence's own settings win a name clash
    agents/<id>/agent.md          → named subagents for `spawn_subagent` (agents/<id>.md works too)
    tasks/<id>/task.md            → recurring schedules that queue a task (`intervalMinutes`, `runOnStartup`)
    memories/*.md                 → memories (semantic unless `kind` says procedural), re-synced when files change

Reading only: Cadence never writes into `.agents/`. Files are re-read when the runtime starts and on every
daemon heartbeat; tasks and memories that come from a file carry its key, so a changed file updates them and
a deleted or disabled one removes them.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from .config import McpServerConfig

if TYPE_CHECKING:
    from .ccplugins import AgentDef
    from .memory import MemoryStore
    from .schedule import ScheduleStore

log = logging.getLogger(__name__)

DIR = ".agents"
_FRONT = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.S)
SOURCE = ".agents"          # AgentDef.plugin for subagents from .agents
TAG = "agents"              # memories from .agents carry this tag and "agents:<key>"


# ──────────────────────────────────────────────────────────────── parsing
def _scalar(raw: str) -> Any:
    v = raw.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    low = v.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    if re.fullmatch(r"-?\d+\.\d+", v):
        return float(v)
    if v.startswith("["):
        try:
            return json.loads(v)
        except json.JSONDecodeError:
            pass
    return v


def frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """The protocol's `---` block of `key: value` lines (not full YAML) and the body. YAML is tried first, since
    most files are valid YAML too, then the simple line format."""
    m = _FRONT.match(text.lstrip("﻿"))
    if not m:
        return {}, text.strip()
    head, body = m.group(1), m.group(2).strip()
    try:
        meta = yaml.safe_load(head)
        if isinstance(meta, dict):
            return {str(k): v for k, v in meta.items()}, body
    except yaml.YAMLError:
        pass
    meta = {}
    for line in head.splitlines():
        if ":" in line and not line.lstrip().startswith("#"):
            k, v = line.split(":", 1)
            meta[k.strip()] = _scalar(v)
    return meta, body


def as_list(value: Any) -> list[str]:
    """List fields accept a list, a JSON array or CSV ("a, b, c")."""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        s = value.strip()
        if s.startswith("["):
            try:
                value = json.loads(s)
            except json.JSONDecodeError:
                value = s.strip("[]").split(",")
        else:
            value = s.split(",")
    if not isinstance(value, (list, tuple)):
        value = [value]
    return [str(x).strip().strip("\"'") for x in value if str(x).strip()]


def enabled(meta: dict[str, Any]) -> bool:
    v = meta.get("enabled", True)
    return not (v is False or str(v).strip().lower() in ("false", "no", "0", "off"))


def _read(path: Path) -> tuple[dict[str, Any], str] | None:
    try:
        return frontmatter(path.read_text(encoding="utf-8", errors="replace"))
    except OSError as exc:
        log.warning(".agents: cannot read %s: %s", path, exc)
        return None


def _entries(folder: Path, filename: str) -> list[Path]:
    """`<folder>/<id>/<filename>` (the protocol's layout) and `<folder>/<id>.md`."""
    if not folder.is_dir():
        return []
    found = []
    for p in sorted(folder.iterdir()):
        if p.is_dir() and (p / filename).is_file():
            found.append(p / filename)
        elif p.is_file() and p.suffix == ".md":
            found.append(p)
    return found


def _ident(path: Path, meta: dict[str, Any]) -> str:
    stem = path.parent.name if path.name in ("agent.md", "task.md", "skill.md", "SKILL.md") else path.stem
    return str(meta.get("id") or stem).strip()


# ─────────────────────────────────────────────────────────── the two layers
def layers(global_dir: Path | None, workspace: Path | None) -> list[Path]:
    """The `.agents` folders that apply, lowest precedence first. None leaves a layer out (the `dotagents` setting)."""
    out = [Path(global_dir)] if global_dir is not None else []
    if workspace is not None:
        ws = Path(workspace) / DIR
        if not out or ws.resolve() != out[0].resolve():
            out.append(ws)
    return [d for d in out if d.is_dir()]


def instructions(global_dir: Path | None, workspace: Path | None, budget: int = 6000) -> list[tuple[str, str]]:
    """(label, text) for agents.md and system-prompt.md in each layer."""
    out = []
    for d in layers(global_dir, workspace):
        where = "global" if global_dir is not None and d == Path(global_dir) else "project"
        for name in ("system-prompt.md", "agents.md"):
            p = d / name
            if p.is_file():
                got = _read(p)
                if got and got[1]:
                    out.append((f"{where} .agents/{name}", got[1][:budget]))
    return out


def skill_dirs(global_dir: Path | None, workspace: Path | None) -> list[Path]:
    return [d / "skills" for d in layers(global_dir, workspace)]


def mcp_servers(global_dir: Path | None, workspace: Path | None, warnings: list[str] | None = None) -> list[McpServerConfig]:
    """Servers from mcp.json in each layer; the workspace wins a name clash. Only stdio servers are supported."""
    servers: dict[str, McpServerConfig] = {}
    for d in layers(global_dir, workspace):
        p = d / "mcp.json"
        if not p.is_file():
            continue
        try:
            table = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            (warnings if warnings is not None else []).append(f"{p}: {exc}")
            continue
        entries = table.get("mcpServers", {}) if isinstance(table, dict) else {}
        for name, conf in entries.items() if isinstance(entries, dict) else []:
            if not isinstance(conf, dict):
                continue
            transport = str(conf.get("transport") or conf.get("type") or "stdio")
            if not conf.get("command") or transport != "stdio":
                if warnings is not None:
                    warnings.append(f"{p}: MCP server '{name}' skipped (only stdio servers with a command are supported)")
                continue
            servers[str(name)] = McpServerConfig(
                name=re.sub(r"[^A-Za-z0-9_-]", "_", str(name)), command=str(conf["command"]),
                args=[str(a) for a in conf.get("args") or []],
                env={str(k): str(v) for k, v in (conf.get("env") or {}).items()},
                enabled=not conf.get("disabled", False) and enabled(conf))
    return list(servers.values())


def subagents(global_dir: Path | None, workspace: Path | None) -> list["AgentDef"]:
    """agents/<id>/agent.md profiles: frontmatter + the subagent's system prompt."""
    from .ccplugins import AgentDef

    found: dict[str, AgentDef] = {}
    for d in layers(global_dir, workspace):
        for p in _entries(d / "agents", "agent.md"):
            got = _read(p)
            if not got:
                continue
            meta, body = got
            if not enabled(meta) or not body:
                continue
            ident = _ident(p, meta)
            tools = as_list(meta.get("tools")) or None
            found[ident] = AgentDef(name=ident, plugin=SOURCE, prompt=body, tools=tools,
                                    description=str(meta.get("description") or meta.get("name") or "").strip())
    return list(found.values())


# ───────────────────────────────────────────────────── tasks → schedules
@dataclass
class TaskDef:
    key: str           # "<project id or 'global'>:<id>": how the schedule it became is found again
    name: str
    prompt: str
    minutes: float
    run_on_startup: bool = False
    project: str = ""


def task_defs(folder: Path, scope: str, project: str = "") -> list[TaskDef]:
    out = []
    for p in _entries(folder / "tasks", "task.md"):
        got = _read(p)
        if not got:
            continue
        meta, body = got
        try:
            minutes = float(meta.get("intervalMinutes") or meta.get("interval_minutes") or 0)
        except (TypeError, ValueError):
            minutes = 0
        if not enabled(meta) or not body or minutes <= 0:
            continue
        ident = _ident(p, meta)
        out.append(TaskDef(key=f"{scope}:{ident}", name=str(meta.get("name") or ident).strip(), prompt=body,
                           minutes=minutes, run_on_startup=bool(meta.get("runOnStartup")), project=project))
    return out


def sync_tasks(schedules: "ScheduleStore", defs: list[TaskDef], now: float | None = None) -> dict[str, int]:
    """Make the schedules with source `.agents:<key>` match `defs`: create, update or remove."""
    now = time.time() if now is None else now
    wanted = {f"{SOURCE}:{d.key}": d for d in defs}
    have = {s.source: s for s in schedules.all() if s.source.startswith(f"{SOURCE}:")}
    counts = {"added": 0, "updated": 0, "removed": 0}
    for src, s in have.items():
        if src not in wanted:
            schedules.delete(s.id)
            counts["removed"] += 1
    for src, d in wanted.items():
        mins = int(d.minutes) if float(d.minutes).is_integer() else d.minutes
        when = f"every {mins}m"
        s = have.get(src)
        if s is None:
            s = schedules.create(d.name, when, "task", prompt=d.prompt, project=d.project, source=src, now=now)
            if d.run_on_startup:
                schedules.update(s, next_run=now)
            counts["added"] += 1
        elif (s.title, s.when, s.prompt, s.project) != (d.name[:160], when, d.prompt, d.project):
            if s.when != when:
                schedules.reschedule(s, when, now)
            schedules.update(s, title=d.name[:160], prompt=d.prompt, project=d.project)
            counts["updated"] += 1
    return counts


# ──────────────────────────────────────────────────── memories → memory
@dataclass
class MemoryDef:
    key: str
    kind: str
    text: str
    tags: list[str] = field(default_factory=list)
    project: str = ""


def memory_defs(folder: Path, scope: str, project: str = "") -> list[MemoryDef]:
    d = folder / "memories"
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("*.md")):
        got = _read(p)
        if not got:
            continue
        meta, body = got
        title = str(meta.get("title") or "").strip()
        content = str(meta.get("content") or "").strip()
        parts = [f"{title}: {content}" if title and content else (title or content), body]
        text = "\n".join(x for x in parts if x).strip()
        if not text or not enabled(meta):
            continue
        kind = str(meta.get("kind") or meta.get("type") or "semantic").lower()
        kind = kind if kind in ("semantic", "procedural", "episodic") else "semantic"
        tags = as_list(meta.get("tags"))
        if meta.get("importance"):
            tags.append(f"importance:{meta['importance']}")
        out.append(MemoryDef(key=f"{scope}:{_ident(p, meta)}", kind=kind, text=text[:2000], tags=tags, project=project))
    return out


def sync_memories(memory: "MemoryStore", defs: list[MemoryDef], scopes: set[str]) -> dict[str, int]:
    """Make memories tagged `agents:<key>` (for keys under `scopes`) match `defs`."""
    marker = lambda key: f"{TAG}:{key}"  # noqa: E731
    wanted = {marker(d.key): d for d in defs}
    have: dict[str, Any] = {}
    for m in memory.all():
        for t in m.tags:
            if t.startswith(f"{TAG}:") and t.split(":", 2)[1] in scopes:
                have[t] = m
    counts = {"added": 0, "updated": 0, "removed": 0}
    for tag, m in have.items():
        if tag not in wanted:
            memory.delete(m.id, "its .agents memory file was removed or disabled")
            counts["removed"] += 1
    for tag, d in wanted.items():
        m = have.get(tag)
        if m is None:
            item = memory.add(d.kind, d.text, [TAG, tag, *d.tags], d.project)
            if tag not in item.tags:  # it matched a memory Cadence already had: mark that one as coming from the file
                item.tags.extend([TAG, tag])
                memory._dirty = True  # noqa: SLF001
                memory.save()
            counts["added"] += 1
        elif m.text != d.text:
            memory.update(m.id, d.text)
            counts["updated"] += 1
    return counts
