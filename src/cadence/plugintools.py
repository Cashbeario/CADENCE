"""Agent tools for Claude Code-style marketplaces and plugins (see ccplugins.py).

Scope: 'project' (default) installs for the current project only; 'global' installs for every project.
Marketplaces themselves are shared (they are just catalogs); what is *installed* is per scope.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .ccplugins import PluginError, PluginSpec
from .tools import Tool, ToolError, _schema

if TYPE_CHECKING:
    from .runtime import Runtime, Scope

SCOPES = ("project", "global")
BARE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(@[A-Za-z0-9][A-Za-z0-9._-]*)?$")


def _describe(spec: PluginSpec) -> str:
    out = f"{spec.key}{' v' + spec.version if spec.version else ''}: {spec.summary()}"
    if spec.commands:
        out += "\n  commands: " + ", ".join("/" + c.name for c in spec.commands)
    if spec.agents:
        out += "\n  agents: " + ", ".join(a.name for a in spec.agents) + " (spawn_subagent agent=<name>)"
    if spec.mcp:
        out += "\n  MCP servers: " + ", ".join(m.name for m in spec.mcp)
    if spec.warnings:
        out += "\n  warnings: " + "; ".join(spec.warnings[:6])
    return out


def plugin_tools(rt: "Runtime", scope: "Scope") -> list[Tool]:
    store = rt.ccstore
    root = scope.project.root

    def scope_file(args: dict[str, Any]) -> tuple[str, Path]:
        which = str(args.get("scope") or "project").lower()
        if which not in SCOPES:
            raise ToolError("scope must be 'project' or 'global'")
        if which == "project" and not rt.cfg.project_plugins:
            raise ToolError("project plugins are disabled (project_plugins: false)")
        return which, (store.global_file if which == "global" else store.project_file(root))

    async def applied(spec_text: str) -> str:
        await rt.reload_cc()
        await rt.publish({"kind": "changed", "what": "plugins"})
        return spec_text + "\nActive now: its skills, commands, agents, hooks and MCP servers are available on your next step."

    async def marketplace_add(args: dict[str, Any]) -> str:
        try:
            name = await store.add_marketplace(str(args.get("source", "")), local_root=root)
            entries = store.entries(name)
        except PluginError as exc:
            raise ToolError(str(exc)) from None
        lines = [f"- {e['name']}: {str(e.get('description', ''))[:100]}" for e in entries[:40]]
        return f"added marketplace '{name}' with {len(entries)} plugin(s):\n" + "\n".join(lines) + f"\nInstall one with install_marketplace_plugin plugin=<name>@{name}."

    async def marketplace_remove(args: dict[str, Any]) -> str:
        try:
            store.remove_marketplace(str(args.get("name", "")))
        except PluginError as exc:
            raise ToolError(str(exc)) from None
        return "removed (plugins already installed from it keep working)"

    async def marketplace_update(args: dict[str, Any]) -> str:
        names = [str(args["name"])] if args.get("name") else list(store.marketplaces())
        done = []
        for n in names:
            try:
                await store.update_marketplace(n, local_root=root)
                done.append(f"{n}: {len(store.entries(n))} plugin(s)")
            except PluginError as exc:
                done.append(f"{n}: FAILED {exc}")
        return "\n".join(done) or "no marketplaces added yet"

    async def marketplace_list(args: dict[str, Any]) -> str:
        known = store.marketplaces()
        lines: list[str] = []
        pick = str(args.get("name", "")).strip()
        for name, info in known.items():
            if pick and name != pick:
                continue
            try:
                entries = store.entries(name)
            except PluginError as exc:
                lines.append(f"{name} ({info['source']}): {exc}")
                continue
            lines.append(f"{name} ({info['source']}) — {len(entries)} plugin(s)")
            for e in entries[:60 if pick else 15]:
                lines.append(f"  - {e['name']}: {str(e.get('description', ''))[:100]}")
            if len(entries) > (60 if pick else 15):
                lines.append(f"  … {len(entries) - (60 if pick else 15)} more (marketplace_list name=\"{name}\")")
        if not known:
            lines.append("no marketplaces added. Use marketplace_add (owner/repo, a git URL, a folder or a marketplace.json URL).")
        for which, path in (("global", store.global_file), ("project", store.project_file(root))):
            rows = store.rows(path)
            if rows:
                lines.append(f"installed ({which}):")
                for r in rows:
                    lines.append(f"  - {r['key']}{' v' + r['version'] if r['version'] else ''} [{'on' if r['enabled'] else 'off'}] {r['summary']}"
                                 + (f" (warnings: {'; '.join(r['warnings'][:3])})" if r["warnings"] else ""))
        errors = [*rt.cc_errors, *scope.cc_errors]
        if errors:
            lines.append("problems: " + "; ".join(errors[:5]))
        return "\n".join(lines)

    async def install_marketplace_plugin(args: dict[str, Any]) -> str:
        which, path = scope_file(args)
        ref = str(args.get("plugin") or args.get("source") or "").strip()
        if not ref:
            raise ToolError("plugin is required: 'name@marketplace', a bare name, or a source (owner/repo, URL, .zip/.plugin, project folder)")
        overwrite = bool(args.get("overwrite"))
        try:
            if BARE_REF.match(ref) and not (root / ref).exists():
                spec = await store.install(ref, path, local_root=root, overwrite=overwrite)
            else:
                spec = await store.install_direct(ref, path, local_root=root, overwrite=overwrite)
        except PluginError as exc:
            raise ToolError(str(exc)) from None
        return await applied(f"installed ({which}) " + _describe(spec))

    async def manage_marketplace_plugin(args: dict[str, Any]) -> str:
        which, path = scope_file(args)
        action, name = str(args.get("action", "")), str(args.get("name", "")).strip()
        try:
            key = store.resolve_key(name, path)
            if action in ("enable", "disable"):
                store.set_enabled(key, path, action == "enable")
                return await applied(f"{action}d {key} ({which})")
            if action == "uninstall":
                store.uninstall(key, path)
                return await applied(f"uninstalled {key} ({which})")
            if action == "update":
                spec = await store.update(key, path, local_root=root)
                return await applied(f"updated ({which}) " + _describe(spec))
        except PluginError as exc:
            raise ToolError(str(exc)) from None
        raise ToolError("action must be enable, disable, uninstall or update")

    async def run_command(args: dict[str, Any]) -> str:
        name = str(args.get("name", "")).strip().lstrip("/")
        cmd = scope.find_command(name)
        if cmd is None:
            raise ToolError(f"unknown command '{name}'. Available: " + (", ".join("/" + n for n in scope.commands) or "none installed"))
        extra = f"\n(allowed tools suggested by the command: {', '.join(cmd.allowed_tools)})" if cmd.allowed_tools else ""
        body = await scope.render_command(cmd, str(args.get("arguments", "")))
        return f"Command /{cmd.name}: {cmd.description}\nFollow these instructions now:\n\n{body}{extra}"

    sc = {"type": "string", "enum": list(SCOPES), "description": "'project' (default) or 'global'"}
    caution = " Plugins can run code (hooks, MCP servers, scripts): install only what the user asked for or trusts."
    return [
        Tool("marketplace_add", "Add a Claude Code-style plugin marketplace (a catalog of plugins): owner/repo, a GitHub or git URL, a project folder, "
             "or a URL to a marketplace.json. Then list it and install plugins from it.",
             _schema({"source": {"type": "string"}}, ["source"]), marketplace_add, source="plugins"),
        Tool("marketplace_list", "List known marketplaces with their plugins (pass name for one marketplace's full list) and the plugins installed "
             "globally and in this project.", _schema({"name": {"type": "string"}}, []), marketplace_list, source="plugins", read_only=True),
        Tool("marketplace_update", "Refresh one marketplace (or all) from its source.", _schema({"name": {"type": "string"}}, []),
             marketplace_update, source="plugins"),
        Tool("marketplace_remove", "Forget a marketplace.", _schema({"name": {"type": "string"}}, ["name"]), marketplace_remove, source="plugins"),
        Tool("install_marketplace_plugin", "Install a Claude Code-style plugin (skills, slash commands, subagents, hooks, MCP servers) as "
             "'name@marketplace', or straight from a source (owner/repo, GitHub URL, .zip/.plugin URL, project folder). scope='project' (default) "
             "or 'global'." + caution,
             _schema({"plugin": {"type": "string"}, "scope": sc, "overwrite": {"type": "boolean"}}, ["plugin"]),
             install_marketplace_plugin, source="plugins"),
        Tool("manage_marketplace_plugin", "Enable, disable, uninstall or update an installed marketplace plugin.",
             _schema({"name": {"type": "string"}, "action": {"type": "string", "enum": ["enable", "disable", "uninstall", "update"]}, "scope": sc},
                     ["name", "action"]), manage_marketplace_plugin, source="plugins"),
        Tool("run_command", "Fetch the instructions of a plugin slash command (e.g. 'review:pr') with its arguments filled in, then follow them.",
             _schema({"name": {"type": "string"}, "arguments": {"type": "string"}}, ["name"]), run_command, source="plugins", read_only=True),
    ]
