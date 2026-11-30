"""Runtime: wires config, models, tools, MCP, skills, memory, hooks, plugins, projects, goals and the daemon,
plus the partnership layer: the user's profile, the environment, schedules, the capability record and trust.

Tools are layered: the global registry holds MCP and plugin tools; each project's *scope* forks it and
adds the built-in file/shell tools, canvas and browser bound to that project's directory; each agent
forks its scope and adds its own (todos, memory, subagents). Forks see their parent live, so servers
and plugins added from the UI reach agents that are already running.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from .agent import CODING_GUIDE, Agent
from .environment import Environment
from .growth import Growth, areas_from_tools, tools_used
from .partner import CheckInStore, context_sections, growth_ideas, partner_tools, write_checkin
from .profile import Profile
from .schedule import ScheduleError, ScheduleStore
from .trust import Trust
from .autonomy import Daemon, Notify
from .browser import BrowserManager, browser_tools
from .canvas import CanvasStore, canvas_tools
from .config import Config, McpServerConfig, _apply, read_settings, write_settings
from .goals import GoalStore, Planner
from .hooks import Hooks
from .ideas import Idea, IdeaStore, ideate, ideate_life
from .llm import ModelRouter
from .mcp_host import McpHost
from .memory import MemoryStore, build_memory
from .reflect import reflect, transcript
from .dream import Dreamer
from . import dotagents
from .migrate import migrate_project
from .plugins import PluginManager
from .ccplugins import AgentDef, Command, PluginSpec, PluginStore
from .plugintools import plugin_tools
from .selfextend import self_extend_tools
from .projects import Project, ProjectStore
from .sandbox import Sandbox
from .skills import SkillRegistry, skill_tools
from .tasks import Task, TaskRunner, TaskStore
from .tools import ToolRegistry, Workspace, builtin_tools, truncate

Listener = Callable[[dict[str, Any]], Awaitable[None]]


log = logging.getLogger(__name__)

class ScopedConfig:
    """The global config seen from one project: `workspace` and `skill_dirs` differ, everything else is
    read live from the global config (so settings changed in the UI apply to every project)."""

    def __init__(self, base: Config, workspace: Path, skill_dirs: list[Path]):
        self.__dict__["_base"] = base
        self.__dict__["workspace"] = workspace
        self.__dict__["skill_dirs"] = skill_dirs

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._base, name, value)


class Scope:
    def __init__(self, rt: "Runtime", project: Project):
        self.project = project
        root = project.root
        base = rt.cfg
        self._rt = rt
        self._global_dirs = [d for d in base.skill_dirs if base.workspace not in Path(d).resolve().parents]
        self._dot_skills = base.agents_global / "skills" if base.agents_global is not None else None
        if self._dot_skills is not None:  # ~/.agents/skills: lowest precedence
            self._global_dirs = [self._dot_skills, *self._global_dirs]
        self._project_dirs = [root / ".cadence" / "skills"] + ([root / ".agents" / "skills"] if base.agents_project else [])
        self.cfg = ScopedConfig(base, root, self._global_dirs + self._project_dirs)
        self.commands: dict[str, Command] = {}   # Claude Code-style plugin slash commands, by "plugin:name"
        self.agents: dict[str, AgentDef] = {}    # plugin subagents, by name
        self.cc_specs: list[PluginSpec] = []     # plugins installed for this project only
        self.cc_errors: list[str] = []
        self.workspace = Workspace(root)
        self.sandbox = Sandbox(base.sandbox, root)  # shares the SandboxConfig object: mode changes apply live
        self.hooks = rt.hooks.scoped(root)
        self.skills = SkillRegistry(self.cfg.skill_dirs, base.disabled_skills)
        self.skills.scan()
        self.registry = rt.registry.fork()
        # <project>/.cadence/plugins load into this project's registry and hooks only
        self.plugins = PluginManager([root / ".cadence" / "plugins"], base.disabled_plugins, ns=f"{project.id}_", entry_points=False)
        self.mcp = McpHost([], self.registry)  # MCP servers of this project's marketplace plugins
        self.agents_mcp = McpHost([], self.registry)  # MCP servers of <project>/.agents/mcp.json
        for tool in builtin_tools(self.workspace, allow_shell=base.allow_shell, output_limit=base.tool_output_limit,
                                  sandbox=self.sandbox, vision=rt.router.vision):
            self.registry.register(tool)
        for tool in skill_tools(self.skills, self.workspace, self.sandbox, timeout=base.tool_timeout,
                                output_limit=base.tool_output_limit, allow_shell=base.allow_shell):
            self.registry.register(tool)
        for tool in canvas_tools(rt.canvas, project.id, rt.publish, self.workspace):
            self.registry.register(tool)
        if base.browser.get("enabled", True):
            for tool in browser_tools(rt.browser, project.id, rt.router.vision):
                self.registry.register(tool)
        for tool in partner_tools(rt, self):
            self.registry.register(tool)
        if base.self_extend:
            for tool in self_extend_tools(rt, self):
                self.registry.register(tool)
            for tool in plugin_tools(rt, self):
                self.registry.register(tool)
        if base.project_plugins:
            self.plugins.load(self.registry, self.hooks, self.cfg, rt.memory)  # last, so plugins may wrap anything
        self.apply_cc_sync()
        if any(s.mcp for s in self.cc_specs):
            try:
                self._mcp_task = asyncio.get_running_loop().create_task(self.mcp.sync([m for s in self.cc_specs for m in s.mcp]))
            except RuntimeError:  # no event loop yet (sync callers): servers start on the next reload
                pass
        if self.dotagents_mcp():
            try:
                self._agents_mcp_task = asyncio.get_running_loop().create_task(self.agents_mcp.sync(self.dotagents_mcp()))
            except RuntimeError:
                pass

    def dotagents_mcp(self) -> list[McpServerConfig]:
        """<project>/.agents/mcp.json servers (the global ~/.agents ones run in the runtime's own host)."""
        if not self._rt.cfg.agents_project:
            return []
        taken = {m.name for m in self._rt.cfg.mcp_servers}
        return [m for m in dotagents.mcp_servers(self.project.root / ".agents", None) if m.name not in taken]

    def apply_cc_sync(self) -> None:
        """Recompute everything marketplace plugins contribute to this project, in place (live agents see it)."""
        rt = self._rt
        if rt.cfg.project_plugins:
            self.cc_specs, self.cc_errors = rt.ccstore.load_active(rt.ccstore.project_file(self.project.root))
        else:
            self.cc_specs, self.cc_errors = [], []
        specs = [*rt.cc_global, *self.cc_specs]
        self.cfg.skill_dirs[:] = self._global_dirs + [d for s in specs for d in s.skill_dirs] + self._project_dirs
        self.skills.scan()
        self.commands.clear()
        self.agents.clear()
        g = rt.cfg.agents_global
        if g is not None:  # ~/.agents/agents first: anything more specific wins a name clash
            self.agents.update({a.name: a for a in dotagents.subagents(g, None)})
        for s in specs:  # project plugins come last, so they win a name clash
            self.commands.update({c.name: c for c in s.commands})
            self.agents.update({a.name: a for a in s.agents})
        if rt.cfg.agents_project:  # <project>/.agents/agents win over everything
            self.agents.update({a.name: a for a in dotagents.subagents(self.project.root / ".agents", None)})
        self.hooks.own_shell[:] = [h for s in self.cc_specs for h in s.hooks]

    async def apply_cc(self) -> None:
        self.apply_cc_sync()
        await self.mcp.sync([m for s in self.cc_specs for m in s.mcp])

    async def render_command(self, cmd: Command, arguments: str) -> str:
        from .ccplugins import run_inline_shell

        async def run(command: str) -> str:
            res = await self.sandbox.run(command, timeout=float(self._rt.cfg.tool_timeout))
            return truncate(res.output, 6000)
        return await run_inline_shell(cmd.expand(arguments), run)

    def find_command(self, name: str) -> Command | None:
        name = name.strip().lower()
        if name in self.commands:
            return self.commands[name]
        same = [c for c in self.commands.values() if c.short.lower() == name]
        return same[0] if len(same) == 1 else None

    def close(self) -> None:
        self.plugins.unload_all()
        for host in (self.mcp, self.agents_mcp):
            if host.connections:
                try:
                    asyncio.get_running_loop().create_task(host.stop())
                except RuntimeError:
                    pass

    def instructions(self) -> str:
        p = self.project
        if p.is_home:
            out = (f"## Space: {p.name}\nThis is the user's general space for everyday requests; your files live in {p.path}. "
                   "Requests that belong to one of their projects are best done there: suggest switching if it matters.")
        else:
            out = f"## Project: {p.name}\nAll work happens in {p.path}."
        if p.description:
            out += f"\n{p.description}"
        if p.instructions:
            out += f"\n\n{p.instructions}"
        if p.is_code:
            out += "\n\n" + CODING_GUIDE
        return out


class Runtime:
    def __init__(self, cfg: Config, router: ModelRouter | None = None, memory: MemoryStore | None = None):
        self.cfg = cfg
        self.router = router or ModelRouter.from_config(cfg)
        self.registry = ToolRegistry()  # global: MCP + plugin tools
        self.skills = SkillRegistry(cfg.skill_dirs, cfg.disabled_skills)
        self.memory = memory or build_memory(cfg)
        self.projects = ProjectStore(cfg.state_dir / "projects.json")
        self.tasks = TaskStore(cfg.state_dir / "tasks.json")
        self.goals = GoalStore(cfg.state_dir / "goals.json")
        self.ideas = IdeaStore(cfg.state_dir / "ideas.json")
        self.canvas = CanvasStore(cfg.state_dir / "canvas.json")
        self.mcp = McpHost(cfg.mcp_servers, self.registry)
        self.ccstore = PluginStore(cfg.home)          # marketplaces + Claude Code-style plugins
        self.cc_global: list[PluginSpec] = []          # plugins installed for every project
        self.cc_errors: list[str] = []
        self.cc_mcp = McpHost([], self.registry)       # their MCP servers
        self.agents_mcp = McpHost([], self.registry)   # ~/.agents/mcp.json servers
        self.dotagents_warnings: list[str] = []
        self.sandbox = Sandbox(cfg.sandbox, cfg.workspace)
        self.hooks = Hooks(cfg.hooks, cfg.workspace)
        self.plugins = PluginManager(cfg.plugin_dirs, cfg.disabled_plugins)
        self.browser = BrowserManager(cfg, self.publish)
        self.listeners: list[Listener] = []
        self._scopes: dict[str, Scope] = {}
        # the partnership layer
        self.profile = Profile(cfg.state_dir)
        self.environment = Environment(cfg.state_dir)
        self.schedules = ScheduleStore(cfg.state_dir / "schedules.json")
        self.growth = Growth(cfg.state_dir)
        self.checkins = CheckInStore(cfg.state_dir / "checkins.json")
        self.trust = Trust(cfg.state_dir, lambda: self.cfg.trust, self.publish)
        for p in self.projects.all():  # one-time Kestrel → Cadence: <project>/.kestrel → .cadence
            migrate_project(p.root)
        self.home_project = self._ensure_home()
        ws = cfg.workspace
        if ws in (Path.home().resolve(), Path("/"), cfg.home_space.resolve(), cfg.home.resolve()):
            self.default_project = self.home_project  # launched from ~ (or /): don't hand the whole home folder to the agent
        else:
            self.default_project = self.projects.ensure(ws)
        self.planner = Planner(self.router, self.goals, self.tasks, self.memory, cfg)
        self.planner.about_user = lambda: self.profile.render(1200)
        self.runner = TaskRunner(cfg, self.router, self.tasks, self.memory, self.new_agent, self.sandbox, self.hooks,
                                 sandbox_for=lambda pid: self.scope(pid).sandbox)
        self.runner.on_finish = self._task_finished
        self.daemon: Daemon | None = None
        self._idea_turn = 0
        self._reflect_lock = asyncio.Lock()
        self.dreamer = Dreamer(self.router, self.memory, self.ideas, cfg.state_dir,
                               consolidate=self.runner.consolidate_lessons, skill_names=lambda: set(self.skills.skills))
        self.restart_required: set[str] = set()

    def _ensure_home(self) -> Project:
        root = self.cfg.home_space
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError:
            log.warning("cannot create the Home folder %s", root)
        home = self.projects.home()
        if home and home.path != str(root.resolve()):
            self.projects.update(home, path=str(root.resolve()))  # home_dir was changed
            return home
        return home or self.projects.ensure(root, "Home", kind="home")

    async def start(self) -> "Runtime":
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        if self.cfg.learn_environment:
            await asyncio.to_thread(self.environment.refresh)
        self.sync_checkin_schedule()
        self.skills.scan()
        for d in self.canvas.all():  # drafts left open by a crash
            if d.streaming:
                self.canvas.update(d, streaming=False)
        dropped = self.memory.dedupe()  # consolidation used to pile up near-identical lessons
        if dropped:
            log.info("memory: dropped %d near-duplicate memories", dropped)
        await self.mcp.start()
        self.plugins.load(self.registry, self.hooks, self.cfg, self.memory)  # last, so plugins may wrap anything
        await self.reload_cc()
        await self.sync_dotagents()
        return self

    # -------------------------------------------------------------- .agents
    async def sync_dotagents(self) -> dict[str, Any]:
        """Re-read the .agents folders (see dotagents.py): global MCP servers, repeat tasks → schedules, memories,
        and subagents/skills of scopes already built. Runs at start-up and on every heartbeat. Never raises."""
        report: dict[str, Any] = {}
        try:
            # Turned off (or a layer switched off): the sync still runs, with nothing wanted, so what that layer
            # put in schedules and memory is removed again.
            warnings: list[str] = []
            g = self.cfg.agents_global
            taken = {m.name for m in self.cfg.mcp_servers}
            await self.agents_mcp.sync([m for m in dotagents.mcp_servers(g, None, warnings) if m.name not in taken] if g else [])
            projects = [p for p in self.projects.all() if not p.archived and p.root.is_dir()] if self.cfg.agents_project else []
            tasks = (dotagents.task_defs(g, "global") if g else []) + [
                d for p in projects for d in dotagents.task_defs(p.root / ".agents", p.id, p.id)]
            report["tasks"] = dotagents.sync_tasks(self.schedules, tasks)
            mems = (dotagents.memory_defs(g, "global") if g else []) + [
                d for p in projects for d in dotagents.memory_defs(p.root / ".agents", p.id, p.id)]
            live = {p.id for p in self.projects.all() if not p.archived}  # archived projects keep what they had
            report["memories"] = dotagents.sync_memories(self.memory, mems, {"global", *live})
            for sc in self._scopes.values():
                sc.apply_cc_sync()  # picks up new or changed subagents and skills
                await sc.agents_mcp.sync(sc.dotagents_mcp())
            self.dotagents_warnings = warnings
            if any(n for part in ("tasks", "memories") for n in report[part].values()):
                log.info(".agents sync: %s", report)
                await self.publish({"kind": "changed", "what": "schedules"})
                await self.publish({"kind": "memory", "project": ""})
        except Exception:  # noqa: BLE001 — a bad .agents file must not stop start-up or the daemon
            log.exception(".agents sync failed")
        return report

    # ---------------------------------------------------------------- events
    async def publish(self, msg: dict[str, Any]) -> None:
        for fn in list(self.listeners):
            await fn(msg)

    # -------------------------------------------------------------- projects
    def project(self, pid: str = "") -> Project:
        return self.projects.get(pid) if pid and self.projects.get(pid) else self.default_project

    def scope(self, pid: str = "") -> Scope:
        project = self.project(pid)
        cached = self._scopes.get(project.id)
        if cached is None or cached.project.path != project.path:
            if cached is not None:
                cached.close()
            cached = self._scopes[project.id] = Scope(self, project)
        cached.project = project  # name/instructions edits apply without a rebuild
        return cached

    def forget_scopes(self) -> None:
        """Rebuild scopes on next use (built-in tools captured settings such as allow_shell)."""
        for sc in self._scopes.values():
            sc.close()
        self._scopes.clear()

    def new_agent(self, name: str = "main", project: str = "") -> Agent:
        sc = self.scope(project)
        agent = Agent(sc.cfg, self.router, sc.registry, sc.skills, self.memory, name=name, hooks=sc.hooks,  # type: ignore[arg-type]
                      project=sc.project.id, extra_instructions=sc.instructions())
        agent.plugin_agents = sc.agents  # live dict: plugins installed later show up
        pid = sc.project.id
        agent.context = lambda: context_sections(self, pid)
        agent.gate = self._gate
        return agent

    # ----------------------------------------------------------------- trust
    async def _gate(self, agent: Agent, name: str, args: dict[str, Any], tool: Any) -> str | None:
        decision = await self.trust.check(
            tool=name, args=args, read_only=bool(tool and tool.read_only), source=getattr(tool, "source", "") or "",
            agent=agent.name, project=agent.project, session=agent.parent_session or agent.session_id,
            interactive=agent.interactive, task=agent.task_id, asker=agent.ask_approval)
        return None if decision.allow else decision.message

    async def resolve_approval(self, rid: str, approved: bool, always: bool = False):
        """Answer an approval request. `always` also sets the tool's policy (auto when approved, deny when declined).
        Approving a background task's request re-queues the task so it can take that step."""
        req = await self.trust.resolve(rid, approved, always)
        if req is None:
            return None
        if always:
            tools = {**(self.cfg.trust.get("tools") or {}), req.tool: "auto" if approved else "deny"}
            await self.apply_settings({"trust": {"tools": tools}})
        task = self.tasks.get(req.task) if req.task else None
        if task and approved and task.status in ("blocked", "failed", "done"):
            self.tasks.update(task, status="pending", result=f"approved {req.tool}; resuming", attempts=0, stalls=0, not_before=0.0)
            if self.daemon:
                self.daemon.wake()
        await self.publish({"kind": "changed", "what": "work"})
        return req

    def load_agent(self, session_id: str, name: str = "web") -> Agent:
        path = self.cfg.state_dir / "sessions" / f"{session_id}.json"
        data = json.loads(path.read_text(encoding="utf-8"))  # OSError / ValueError if unknown
        agent = self.new_agent(data.get("agent") or name, data.get("project", ""))
        agent.load_session(session_id)
        return agent

    async def reload_cc(self) -> None:
        """Re-read installed marketplace plugins (both scopes) and apply their skills, commands, agents, hooks and MCP servers."""
        self.cc_global, self.cc_errors = self.ccstore.load_active(self.ccstore.global_file)
        self.skills.dirs = [*self.cfg.skill_dirs, *[d for s in self.cc_global for d in s.skill_dirs]]
        self.skills.scan()
        self.hooks.plugin_shell[:] = [h for s in self.cc_global for h in s.hooks]
        await self.cc_mcp.sync([m for s in self.cc_global for m in s.mcp])
        for sc in list(self._scopes.values()):
            await sc.apply_cc()

    async def expand_command(self, pid: str, text: str) -> str | None:
        """'/plugin:command args' (or '/command args' when unambiguous) → the command's prompt, else None.
        !`shell` snippets in the command body run in the project's sandbox first."""
        if not text.startswith("/"):
            return None
        name, _, arg = text[1:].partition(" ")
        sc = self.scope(pid)
        cmd = sc.find_command(name)
        return await sc.render_command(cmd, arg) if cmd else None

    def reload_skills(self) -> None:
        self.skills.scan()
        for sc in self._scopes.values():
            sc.skills.scan()

    # --------------------------------------------------------------- settings
    async def apply_settings(self, patch: dict[str, Any]) -> set[str]:
        """Persist a partial config (same keys as config.yaml) to settings.json and apply it live.
        Returns the sections that only take effect after a restart."""
        stored = read_settings(self.cfg)
        for key, value in patch.items():
            if isinstance(value, dict) and isinstance(stored.get(key), dict) and key not in ("mcp_servers",):
                stored[key] = {**stored[key], **value}
            else:
                stored[key] = value
        write_settings(self.cfg, stored)
        old_memory = (self.cfg.memory.backend, self.cfg.memory.embed_model, self.cfg.memory.embed_url, self.cfg.memory.qdrant_url)
        _apply(self.cfg, patch, replace_lists=True)
        keys = set(patch)
        if keys & {"big", "small", "vision"}:
            self.router.reconfigure(self.cfg)
        if "hooks" in keys:
            self.hooks.set_shell(self.cfg.hooks)
        if "mcp_servers" in keys:
            await self.mcp.sync(self.cfg.mcp_servers)
        if keys & {"dotagents", "agents_home"}:
            self.forget_scopes()  # skill dirs and subagents are fixed per scope
            await self.sync_dotagents()
        if "plugins" in keys:
            self.plugins.sync(self.cfg.disabled_plugins)
            for sc in self._scopes.values():
                sc.plugins.sync(self.cfg.disabled_plugins)
        if "skills" in keys:
            self.reload_skills()
        if "checkin" in keys:
            self.sync_checkin_schedule()
        if "home_dir" in keys:
            self.home_project = self._ensure_home()
        if keys & {"allow_shell", "tool_output_limit", "browser"}:
            self.forget_scopes()
        if "memory" in keys and old_memory != (self.cfg.memory.backend, self.cfg.memory.embed_model,
                                                self.cfg.memory.embed_url, self.cfg.memory.qdrant_url):
            self.restart_required.add("memory")
        if self.daemon:
            self.daemon.wake()
        return set(self.restart_required)

    async def set_mcp(self, servers: list[McpServerConfig]) -> None:
        await self.apply_settings({"mcp_servers": {s.name: {"command": s.command, "args": s.args, "env": s.env,
                                                             "enabled": s.enabled} for s in servers}})

    # ----------------------------------------------------------------- daemon
    async def _ideate(self) -> int:
        """One idea cycle. Turns alternate between the whole-life brainstorm (filed under Home) and one project,
        rotating through projects (those with active goals first), so ideas are not all about code."""
        projects = [p for p in self.projects.all() if p.root.is_dir() and not p.archived and not p.is_home]
        projects.sort(key=lambda p: (not self.goals.list("active", project=p.id), -p.updated))
        turn = self._idea_turn
        self._idea_turn += 1
        if not projects or turn % 2 == 0:
            p = self.home_project
        else:
            p = projects[(turn // 2) % len(projects)]
        return len(await self.brainstorm(p.id, auto_approve=self.cfg.auto_approve_ideas))

    async def brainstorm(self, project: str = "", n: int = 3, auto_approve: bool = False) -> list[Idea]:
        """Ideas for a project; for Home, ideas about the user's whole life rather than its folder."""
        p = self.project(project)
        if p.is_home:
            added = await ideate_life(self.router, self.ideas, self.tasks, project=p.id, context=self.life_context(),
                                      goals=self.goals.list(project=p.id), n=n, auto_approve=auto_approve)
        else:
            added = await ideate(self.router, self.ideas, self.tasks, self.memory, project=p.id, workspace=p.root,
                                 goals=self.goals.list(project=p.id), n=n, auto_approve=auto_approve,
                                 about=self.profile.render(1200), code=p.is_code)
        if added:
            await self.publish({"kind": "ideas", "project": p.id, "count": len(added)})
        return added

    def life_context(self) -> str:
        """What the partner layer knows, for the whole-life brainstorm."""
        from .schedule import fmt_time

        now = time.time()
        names = {p.id: p.name for p in self.projects.all()}
        sections: list[tuple[str, str]] = [("Today", time.strftime("%A %d %B %Y", time.localtime(now)))]
        sections.append(("About the user", self.profile.render(2400) or "(little known yet: getting to know them is worth an idea)"))
        qs = self.profile.open_questions()[:6]
        if qs:
            sections.append(("Questions already waiting for them (do not re-ask)", "\n".join(f"- {q.text}" for q in qs)))
        goals = [g for g in self.goals.list("active")]
        sections.append(("What they are working toward, across every project",
                         "\n".join(f"- {g.title} [{names.get(g.project, 'Home')}, priority {g.priority}]" for g in goals[:15]) or "(no goals yet)"))
        projects = [p for p in self.projects.all() if not p.archived and not p.is_home]
        sections.append(("Their projects", "\n".join(f"- {p.name} ({'code' if p.is_code else 'folder'})"
                                                       + (f": {p.description[:120]}" if p.description else "") for p in projects[:15]) or "(none)"))
        upcoming = self.schedules.upcoming(8)
        if upcoming:
            sections.append(("Coming up", "\n".join(f"- {fmt_time(s.next_run, now)}: {s.title}" for s in upcoming)))
        lately = [m for m in self.memory.all("episodic") if m.created > now - 14 * 86400][-12:]
        if lately:
            sections.append(("What they have been doing lately", "\n".join(f"- [{names.get(m.project, 'Home')}] {m.text[:200]}" for m in lately)))
        facts = [m for m in self.memory.all("semantic") if not m.project][-10:]
        if facts:
            sections.append(("Other things you know", "\n".join(f"- {m.text[:200]}" for m in facts)))
        growth = self.growth.render(600)
        if growth:
            sections.append(("Where you (Cadence) are strong or struggling", growth))
        return "\n\n".join(f"{title}:\n{body}" for title, body in sections)

    async def _task_finished(self, agent: Agent, task: Task) -> None:
        """Growth: a finished task is evidence for every area it exercised. Then the usual reflection pass."""
        try:
            skills: set[str] = set()
            names = tools_used(agent.ctx.messages, skills)
            areas = areas_from_tools(names, code_project=self.project(task.project).is_code)
            areas |= {f"skill:{s}" for s in skills if s}
            for r in task.reflections[-1:]:
                areas |= set(r.get("areas") or [])
            if task.status in ("done", "failed", "blocked") and areas:
                self.growth.record(areas, task.status, task.title, task.id)
                await self.publish({"kind": "changed", "what": "partner"})
        except Exception:  # noqa: BLE001
            log.exception("growth record failed")
        await self.reflect_agent(agent)

    def sync_checkin_schedule(self) -> None:
        """Keep the system check-in schedule in line with `checkin` settings."""
        conf = self.cfg.checkin or {}
        mine = [s for s in self.schedules.all() if s.action == "checkin" and s.source == "system"]
        if not conf.get("enabled", True):
            for s in mine:
                self.schedules.update(s, enabled=False)
            return
        when = str(conf.get("when") or "daily 08:30")
        try:
            if not mine:
                self.schedules.create("Check-in", when, "checkin", source="system")
            elif mine[0].when != when or not mine[0].enabled:
                self.schedules.reschedule(mine[0], when)
        except ScheduleError as exc:
            log.warning("check-in schedule %r: %s", when, exc)

    async def fire_schedules(self, notify: Notify | None = None) -> int:
        """Act on every schedule whose time has come (called by the daemon on each tick)."""
        fired = 0
        for s in self.schedules.due():
            fired += 1
            try:
                if s.action == "reminder":
                    msg = f"⏰ {s.title}" + (f": {s.prompt}" if s.prompt else "")
                    if notify:
                        await notify("reminder", msg)
                elif s.action == "task":
                    task = Task(title=s.title, description=s.prompt or s.title, source="schedule",
                                project=s.project or self.home_project.id, priority=4,
                                context=f"Scheduled ({s.when}). Run {s.runs} of this schedule.")
                    if self.daemon:
                        self.daemon.submit(task)
                    else:
                        self.tasks.add(task)
                    if notify:
                        await notify("task", f"⏱ scheduled: {s.title}")
                elif s.action == "checkin":
                    item = await write_checkin(self)
                    if notify:
                        await notify("checkin", "☀ Check-in\n\n" + item.text)
            except Exception:  # noqa: BLE001 — one broken schedule must not stop the others
                log.exception("schedule %s failed", s.id)
        if fired:
            await self.publish({"kind": "changed", "what": "schedules"})
        return fired

    async def heartbeat_extras(self) -> int:
        """On the daemon's heartbeat: refresh the environment survey and turn weak areas into growth ideas."""
        if self.cfg.learn_environment:
            await asyncio.to_thread(self.environment.refresh)
        await self.sync_dotagents()
        added = growth_ideas(self)
        if added:
            await self.publish({"kind": "ideas", "project": self.home_project.id, "count": len(added)})
        return len(added)

    async def dream(self) -> dict[str, Any]:
        """One dream (see dream.py), serialised with reflection passes since both rewrite memory."""
        async with self._reflect_lock:
            report = await self.dreamer.dream()
        if any(report.get(k) for k in ("insights", "merged", "rewritten", "retired", "pruned", "consolidated")):
            await self.publish({"kind": "memory", "project": ""})
        if report.get("skills"):
            await self.publish({"kind": "ideas", "project": "", "count": report["skills"]})
        return report

    async def reflect_agent(self, agent: Agent) -> None:
        """Reflection pass over an agent's latest turn: files memories and ideas (see reflect.py). Never raises."""
        if not self.cfg.reflect_after_turns:
            return
        try:
            log_text = transcript(agent.ctx.messages)
            async with self._reflect_lock:  # one at a time: it is a model call and the server may be busy
                done = await reflect(self.router, self.memory, self.ideas, self.tasks, project=agent.project, log_text=log_text,
                                     profile=self.profile, environment=self.environment)
            if done["learned"] or done["questions"]:
                await self.publish({"kind": "changed", "what": "partner"})
            if done["memories"] or done["ideas"]:
                bits = [f"{n} {w}" for w, n in (("memory" if done["memories"] == 1 else "memories", done["memories"]),
                                                ("idea" if done["ideas"] == 1 else "ideas", done["ideas"])) if n]
                await self.hooks.emit("reflection", {"agent": agent.name, "project": agent.project, **done})
                await self.publish({"kind": "ideas", "project": agent.project, "count": done["ideas"]})
                await self.publish({"kind": "memory", "project": agent.project})
                await self.publish({"kind": "notice", "level": "info", "message": f"Reflection filed {' and '.join(bits)}", "at": time.time()})
        except Exception:  # noqa: BLE001
            log.exception("reflection failed")

    def make_daemon(self, notify: Notify | None = None, event_sink=None) -> Daemon:
        self.daemon = Daemon(self.cfg, self.runner, self.tasks, notify, event_sink, planner=self.planner,
                             workspace_for=lambda pid: self.project(pid).root, ideate=self._ideate,
                             archived=lambda: {p.id for p in self.projects.all() if p.archived},
                             schedules=lambda: self.fire_schedules(notify), extras=self.heartbeat_extras,
                             dream=self.dream)
        return self.daemon

    async def close(self) -> None:
        await self.browser.close()
        await self.mcp.stop()
        await self.cc_mcp.stop()
        await self.agents_mcp.stop()
        for sc in self._scopes.values():
            await sc.mcp.stop()
            await sc.agents_mcp.stop()
        await self.memory.aclose()
        await self.router.aclose()
