"""Self-extension: the agent installs, creates and updates its own skills and plugins.

Two scopes, as in Claude Code:
  * global  → ~/.cadence/skills, ~/.cadence/plugins   (every project)
  * project → <project>/.cadence/skills, <project>/.cadence/plugins   (this project only)

Skills are SKILL.md folders (see skills.py); plugins are Python files or packages with `register(api)`
(see plugins.py). Changes apply immediately: skills are rescanned and plugins hot-reloaded, so the new
tools and instructions are available on the agent's next step. Plugins run arbitrary Python with the
agent's privileges, so the tool descriptions tell the model to install only what the user asked for.
Disable the whole feature with `self_extend: false` in config.yaml.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import yaml

from .skills import (NAME_RE, SkillError, github_zip_url, parse_skill, read_dir, read_zip, subtree, unpack, _safe_rel)
from .tools import Tool, ToolError, _schema

if TYPE_CHECKING:
    from .runtime import Runtime, Scope

MAX_DOWNLOAD = 25 * 1024 * 1024
PLUGIN_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
# a pip requirement: a name with optional extras and version specifiers, never a URL, path or option flag
REQUIREMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9,._-]+\])?([<>=!~]=?[A-Za-z0-9.*+!_-]+(,[<>=!~]=?[A-Za-z0-9.*+!_-]+)*)?$")
SCOPES = ("project", "global")
ARCHIVES = (".zip", ".skill", ".plugin")  # .plugin = a Claude Code plugin bundle (its skills/ folder is installed)


def _scope_arg(args: dict[str, Any]) -> str:
    scope = str(args.get("scope") or "project").lower()
    if scope not in SCOPES:
        raise ToolError("scope must be 'project' or 'global'")
    return scope


async def _download(url: str) -> bytes:
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise ToolError(f"download failed: {exc}") from None
    if len(resp.content) > MAX_DOWNLOAD:
        raise ToolError("download is too large")
    return resp.content


def _raw_url(url: str) -> str:
    """github.com/o/r/blob/ref/file.py → raw.githubusercontent.com/o/r/ref/file.py"""
    m = re.match(r"https://github\.com/([^/]+)/([^/]+)/blob/(.+)$", url)
    return f"https://raw.githubusercontent.com/{m.group(1)}/{m.group(2)}/{m.group(3)}" if m else url


def self_extend_tools(rt: "Runtime", scope: "Scope") -> list[Tool]:
    cfg = rt.cfg
    root = scope.project.root

    # ───────────────────────────────────────────────────────────── locations
    def skills_dir(which: str) -> Path:
        return (cfg.home if which == "global" else root / ".cadence") / "skills"

    def plugins_dir(which: str) -> Path:
        return (cfg.home if which == "global" else root / ".cadence") / "plugins"

    def manager(which: str):
        if which == "global":
            mgr = rt.plugins
            if plugins_dir("global") not in mgr.dirs:
                mgr.dirs.append(plugins_dir("global"))
            return mgr
        if not cfg.project_plugins:
            raise ToolError("project plugins are disabled (project_plugins: false)")
        return scope.plugins

    def rescan() -> None:
        rt.reload_skills()

    def find_skill_root(name: str, which: str | None) -> Path:
        if which:
            path = skills_dir(which) / name
            if not (path / "SKILL.md").is_file():
                raise ToolError(f"no {which} skill named '{name}'")
            return path
        for w in SCOPES:  # project beats global, as it does when the agent loads skills
            if (skills_dir(w) / name / "SKILL.md").is_file():
                return skills_dir(w) / name
        raise ToolError(f"unknown skill '{name}'. Editable skills live in {skills_dir('project')} and {skills_dir('global')}")

    def inside(base: Path, rel: str) -> Path:
        safe = _safe_rel(str(rel))
        if safe is None:
            raise ToolError(f"unsafe path '{rel}'")
        target = (base / safe).resolve()
        if base.resolve() not in target.parents:
            raise ToolError(f"'{rel}' is outside {base.name}")
        return target

    def write_skill_md(path: Path, name: str, description: str, body: str, extra: dict[str, Any] | None = None) -> None:
        meta = {"name": name, "description": " ".join(description.split()), **(extra or {})}
        front = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=10_000).strip()
        path.write_text(f"---\n{front}\n---\n\n{body.strip()}\n", encoding="utf-8")

    def write_files(base: Path, files: Any) -> list[str]:
        if not isinstance(files, dict):
            raise ToolError("files must be an object mapping relative paths to file contents")
        written = []
        for rel, content in files.items():
            if Path(str(rel)).name == "SKILL.md" and "/" not in str(rel):
                raise ToolError("write SKILL.md through description/body, not files")
            target = inside(base, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(content), encoding="utf-8")
            if Path(str(rel)).parts[0] == "scripts":
                target.chmod(target.stat().st_mode | 0o110)
            written.append(str(rel))
        return written

    # ──────────────────────────────────────────────────────────────── skills
    async def create_skill(args: dict[str, Any]) -> str:
        which, name = _scope_arg(args), str(args.get("name", "")).strip()
        if not NAME_RE.match(name) or len(name) > 64:
            raise ToolError("name must be lowercase letters, digits and single hyphens (max 64), e.g. 'api-testing'")
        description, body = str(args.get("description", "")).strip(), str(args.get("body", "")).strip()
        if not description or not body:
            raise ToolError("description (when to use the skill) and body (the instructions) are required")
        dest = skills_dir(which) / name
        if dest.exists() and not args.get("overwrite"):
            raise ToolError(f"{which} skill '{name}' already exists; use update_skill, or pass overwrite=true")
        backup = None
        if dest.exists():
            backup = dest.with_name(f".replaced-{name}")
            shutil.rmtree(backup, ignore_errors=True)
            dest.rename(backup)
        try:
            dest.mkdir(parents=True)
            write_skill_md(dest / "SKILL.md", name, description, body)
            written = write_files(dest, args.get("files") or {})
            parse_skill(dest / "SKILL.md")
        except (SkillError, ToolError, OSError) as exc:
            shutil.rmtree(dest, ignore_errors=True)
            if backup:
                backup.rename(dest)
            raise ToolError(f"skill not created: {exc}") from None
        if backup:
            shutil.rmtree(backup, ignore_errors=True)
        rescan()
        return f"created {which} skill '{name}' at {dest}" + (f" with {', '.join(written)}" if written else "") + ". It is available now (load_skill)."

    async def update_skill(args: dict[str, Any]) -> str:
        name = str(args.get("name", "")).strip()
        which = _scope_arg(args) if args.get("scope") else None
        base = find_skill_root(name, which)
        where = "global" if base.parent.parent == cfg.home else "project"
        current = parse_skill(base / "SKILL.md")
        changed = []
        if args.get("description") or args.get("body"):
            write_skill_md(base / "SKILL.md", name, str(args.get("description") or current.description),
                           str(args.get("body") or current.body), current.meta)
            changed.append("SKILL.md")
        if args.get("files"):
            changed += write_files(base, args["files"])
        for rel in args.get("delete_files") or []:
            target = inside(base, rel)
            if target.name == "SKILL.md" and target.parent == base.resolve():
                raise ToolError("use delete_skill to remove the whole skill")
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
            else:
                raise ToolError(f"no '{rel}' in skill '{name}'")
            changed.append(f"-{rel}")
        if not changed:
            raise ToolError("nothing to change: pass description, body, files or delete_files")
        try:
            parse_skill(base / "SKILL.md")
        except SkillError as exc:
            raise ToolError(f"saved, but the skill is now invalid: {exc}") from None
        rescan()
        return f"updated {where} skill '{name}': {', '.join(changed)}"

    async def delete_skill(args: dict[str, Any]) -> str:
        name = str(args.get("name", "")).strip()
        base = find_skill_root(name, _scope_arg(args) if args.get("scope") else None)
        shutil.rmtree(base)
        rescan()
        return f"deleted skill '{name}' ({base})"

    async def install_skill(args: dict[str, Any]) -> str:
        which, src = _scope_arg(args), str(args.get("source", "")).strip()
        if not src:
            raise ToolError("source is required: a GitHub folder URL, an https URL to a .zip/.skill/SKILL.md, or a project path")
        try:
            if src.startswith(("http://", "https://")):
                gh = github_zip_url(src) if "github.com/" in src and not src.lower().endswith(ARCHIVES) else None
                content = await _download(gh[0] if gh else src)
                if gh or src.lower().endswith(ARCHIVES) or content[:2] == b"PK":
                    files = subtree(read_zip(content), gh[1]) if gh else read_zip(content)
                else:
                    files = {Path("SKILL.md"): content}
            else:
                path = scope.workspace.resolve(src)
                if path.is_file() and (path.suffix.lower() in ARCHIVES or path.read_bytes()[:2] == b"PK"):
                    files = read_zip(path.read_bytes())
                else:
                    folder = path.parent if path.is_file() and path.name == "SKILL.md" else path
                    if not folder.is_dir():
                        raise ToolError(f"{src} is not a folder, .zip or SKILL.md")
                    files = read_dir(folder)
            base = skills_dir(which)
            base.mkdir(parents=True, exist_ok=True)
            names = unpack(files, base, overwrite=bool(args.get("overwrite")))
        except SkillError as exc:
            raise ToolError(str(exc)) from None
        rescan()
        return f"installed {which} skill(s): {', '.join(names)} (in {base}). Available now via load_skill."

    # ─────────────────────────────────────────────────────────────── plugins
    def check_source(name: str, source: str) -> None:
        try:
            compile(source, f"{name}.py", "exec")
        except SyntaxError as exc:
            raise ToolError(f"syntax error in {name}.py line {exc.lineno}: {exc.msg}") from None
        if "def register" not in source:
            raise ToolError("a plugin must define register(api); see the template in create_plugin's description")

    def plugin_target(which: str, name: str) -> Path:
        if not PLUGIN_NAME.match(name):
            raise ToolError("plugin name: lowercase letters, digits and _ (start with a letter)")
        return plugins_dir(which) / f"{name}.py"

    def activate(which: str, name: str) -> str:
        mgr = manager(which)
        if name in cfg.disabled_plugins:
            return "It is on the disabled list, so it is not loaded."
        ok = mgr.reload(name)
        if ok:
            loaded = mgr.loaded[name]
            return f"Loaded: tools {', '.join(loaded.tools) or '(none)'}, {loaded.hooks} hook(s). Usable on your next step."
        err = next((e for e in mgr.errors if e.startswith(f"{name} (")), "it did not load")
        return f"NOT loaded: {err}. Fix it with write_plugin."

    async def write_plugin(args: dict[str, Any]) -> str:
        which, name, source = _scope_arg(args), str(args.get("name", "")).strip(), str(args.get("source", ""))
        path = plugin_target(which, name)
        pkg = plugins_dir(which) / name
        if pkg.is_dir():
            raise ToolError(f"'{name}' is a package plugin; edit its files with install_plugin or the file tools")
        check_source(name, source)
        manager(which)
        existed = path.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        await rt.publish({"kind": "changed", "what": "plugins"})
        return f"{'updated' if existed else 'created'} {which} plugin '{name}' ({path}). " + activate(which, name)

    async def read_plugin(args: dict[str, Any]) -> str:
        which, name = _scope_arg(args), str(args.get("name", "")).strip()
        path = plugin_target(which, name)
        if not path.is_file():
            path = plugins_dir(which) / name / "__init__.py"
        if not path.is_file():
            raise ToolError(f"no {which} plugin named '{name}'")
        return path.read_text(encoding="utf-8")

    async def remove_plugin(args: dict[str, Any]) -> str:
        which, name = _scope_arg(args), str(args.get("name", "")).strip()
        plugin_target(which, name)
        mgr = manager(which)
        file, pkg = plugins_dir(which) / f"{name}.py", plugins_dir(which) / name
        if not file.is_file() and not pkg.is_dir():
            raise ToolError(f"no {which} plugin named '{name}' to remove")
        mgr.unload(name)
        file.unlink(missing_ok=True)
        if pkg.is_dir():
            shutil.rmtree(pkg)
        await rt.publish({"kind": "changed", "what": "plugins"})
        return f"removed {which} plugin '{name}'"

    async def pip_install(requirements: list[str]) -> str:
        for req in requirements:
            if not REQUIREMENT.match(str(req)):
                raise ToolError(f"requirement '{req}' is not a plain package spec (names and version pins only)")
        proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-q", *requirements,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=300)
        except asyncio.TimeoutError:
            proc.kill()
            raise ToolError("pip install timed out") from None
        if proc.returncode:
            raise ToolError("pip install failed:\n" + out.decode("utf-8", "replace")[-1500:])
        return f"pip installed {', '.join(requirements)}"

    async def install_plugin(args: dict[str, Any]) -> str:
        which, src = _scope_arg(args), str(args.get("source", "")).strip()
        if not src:
            raise ToolError("source is required: a URL to a .py file, a GitHub repo/folder URL, a .zip URL, or a project path")
        wanted = str(args.get("name", "")).strip().replace("-", "_").lower()
        if src.startswith(("http://", "https://")):
            raw = _raw_url(src)
            if "github.com/" in raw and not raw.endswith((".zip", ".py")):
                gh = github_zip_url(raw)
                files = subtree(read_zip(await _download(gh[0])), gh[1]) if gh else {}
                default = Path(gh[1]).name if gh and gh[1] else ""
            elif raw.lower().endswith(ARCHIVES):
                files, default = read_zip(await _download(raw)), ""
            else:
                files, default = {Path(raw.rsplit("/", 1)[-1].split("?")[0] or "plugin.py"): await _download(raw)}, ""
        else:
            path = scope.workspace.resolve(src)
            if path.is_dir():
                files, default = {Path(*p.parts[1:]): b for p, b in read_dir(path).items()}, path.name  # read_dir prefixes the folder name
            elif path.is_file() and (path.suffix.lower() in ARCHIVES or path.read_bytes()[:2] == b"PK"):
                files, default = read_zip(path.read_bytes()), ""
            elif path.is_file():
                files, default = {Path(path.name): path.read_bytes()}, ""
            else:
                raise ToolError(f"{src} does not exist")
        # unwrap a single top-level folder ('<repo>-<ref>/' in archives)
        tops = {p.parts[0] for p in files if len(p.parts) > 1}
        if len(tops) == 1 and not any(len(p.parts) == 1 for p in files):
            default = default or next(iter(tops))
            files = {Path(*p.parts[1:]): b for p, b in files.items()}
        reqs = [str(r) for r in (args.get("requirements") or [])]
        if Path("requirements.txt") in files and not reqs:
            note = " (it ships a requirements.txt: pass requirements=[…] to install those packages)"
        else:
            note = ""
        if (any(p.name == "SKILL.md" for p in files) or any(p.parts[-2:] == (".claude-plugin", "plugin.json") for p in files)) \
                and not any(p.suffix == ".py" and len(p.parts) == 1 for p in files):
            # a Claude Code-style plugin (skills, commands, agents, hooks, MCP servers): full marketplace-plugin install
            from .ccplugins import PluginError, PluginStore

            store = rt.ccstore
            sfile = store.global_file if which == "global" else PluginStore.project_file(root)
            try:
                spec = await store.install_files(files, sfile, overwrite=bool(args.get("overwrite")))
            except PluginError as exc:
                raise ToolError(str(exc)) from None
            await rt.reload_cc()
            return f"'{src}' is a Claude Code-style plugin: installed {which} {spec.key} ({spec.summary()}). Active now."
        if Path("__init__.py") in files:  # a package plugin
            name = wanted or re.sub(r"[^a-z0-9_]", "_", default.lower()) or "plugin"
            if not PLUGIN_NAME.match(name):
                raise ToolError("could not derive a plugin name: pass name=")
            for p, b in files.items():
                if p.suffix == ".py":
                    try:
                        compile(b, str(p), "exec")
                    except SyntaxError as exc:
                        raise ToolError(f"syntax error in {p} line {exc.lineno}: {exc.msg}") from None
            if "def register" not in files[Path("__init__.py")].decode("utf-8", "replace"):
                raise ToolError("a package plugin's __init__.py must define register(api)")
            dest = plugins_dir(which) / name
            if (dest.exists() or dest.with_suffix(".py").exists()) and not args.get("overwrite"):
                raise ToolError(f"{which} plugin '{name}' already exists; pass overwrite=true to replace it")
            if reqs:
                await pip_install(reqs)
            manager(which)
            shutil.rmtree(dest, ignore_errors=True)
            dest.with_suffix(".py").unlink(missing_ok=True)
            for p, b in files.items():
                out = inside(dest, p.as_posix())
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b)
        else:
            pys = [p for p in files if len(p.parts) == 1 and p.suffix == ".py" and not p.name.startswith(("test_", "setup"))]
            if len(pys) != 1:
                raise ToolError("expected one plugin .py file (or a package with __init__.py); found: " + (", ".join(map(str, files)) or "nothing")[:300])
            name = wanted or re.sub(r"[^a-z0-9_]", "_", pys[0].stem.lower())
            if not PLUGIN_NAME.match(name):
                raise ToolError("could not derive a plugin name: pass name=")
            source = files[pys[0]].decode("utf-8", "replace")
            check_source(name, source)
            target = plugin_target(which, name)
            if (target.exists() or target.with_suffix("").is_dir()) and not args.get("overwrite"):
                raise ToolError(f"{which} plugin '{name}' already exists; pass overwrite=true to replace it")
            if reqs:
                await pip_install(reqs)
            manager(which)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source, encoding="utf-8")
        await rt.publish({"kind": "changed", "what": "plugins"})
        return f"installed {which} plugin '{name}' from {src}.{note} " + activate(which, name)

    async def list_extensions(args: dict[str, Any]) -> str:
        lines = []
        for which in SCOPES:
            sd, pd = skills_dir(which), plugins_dir(which)
            skills = sorted(p.parent.name for p in sd.glob("*/SKILL.md")) if sd.is_dir() else []
            plugins = sorted({*(p.stem for p in pd.glob("*.py") if not p.name.startswith("_")),
                              *(p.parent.name for p in pd.glob("*/__init__.py"))}) if pd.is_dir() else []
            mgr = rt.plugins if which == "global" else scope.plugins
            status = [f"{n}{'' if n in mgr.loaded else ' (not loaded)'}" for n in plugins]
            lines.append(f"{which}:\n  skills ({sd}): {', '.join(skills) or 'none'}\n  plugins ({pd}): {', '.join(status) or 'none'}")
        errors = [*scope.skills.errors, *rt.plugins.errors, *scope.plugins.errors]
        if errors:
            lines.append("problems:\n  " + "\n  ".join(errors[:10]))
        return "\n".join(lines)

    sc = {"type": "string", "enum": list(SCOPES), "description": "'project' (default): this project only; 'global': every project"}
    name_s = {"type": "string"}
    caution = " Only install code from sources the user asked for or clearly trusts: plugins run with your privileges."
    return [t for t in (
        Tool("create_skill", "Create a new skill (a SKILL.md folder) so you can reuse know-how later. `description` says WHEN to use it "
             "(it is what you see in the skill index); `body` is the markdown instructions; `files` maps relative paths like "
             "'references/api.md' or 'scripts/run.py' to contents. scope='project' (default) or 'global'.",
             _schema({"name": name_s, "description": {"type": "string"}, "body": {"type": "string"}, "scope": sc,
                      "files": {"type": "object", "description": "relative path → text content"}, "overwrite": {"type": "boolean"}},
                     ["name", "description", "body"]), create_skill, source="selfextend"),
        Tool("update_skill", "Edit an existing skill: change its description/body, add or replace bundled files, or delete files. "
             "Finds the skill in the project first, then global, unless scope is given. Use it to keep a skill correct after you learn "
             "something new while following it.",
             _schema({"name": name_s, "description": {"type": "string"}, "body": {"type": "string", "description": "the complete new body"},
                      "files": {"type": "object"}, "delete_files": {"type": "array", "items": {"type": "string"}}, "scope": sc}, ["name"]),
             update_skill, source="selfextend"),
        Tool("delete_skill", "Delete a project or global skill folder.", _schema({"name": name_s, "scope": sc}, ["name"]),
             delete_skill, source="selfextend"),
        Tool("install_skill", "Install skill(s) from a GitHub folder/repo URL, an https URL to a .zip/.skill/SKILL.md, or a path in the "
             "project into the project or global skills folder." + caution,
             _schema({"source": {"type": "string"}, "scope": sc, "overwrite": {"type": "boolean"}}, ["source"]),
             install_skill, source="selfextend"),
        Tool("write_plugin", "Create or replace a Python plugin that adds tools/hooks, then hot-load it. Source must define "
             "`register(api)`: `@api.tool(name, description, parameters_json_schema, read_only=False)` decorates a function "
             "taking the args dict and returning text; `@api.on(event, matcher)` adds a hook; `api.workspace`, `api.cfg` are available. "
             "New tools work on your next step. scope='project' (default) or 'global'.",
             _schema({"name": name_s, "source": {"type": "string", "description": "complete Python source"}, "scope": sc},
                     ["name", "source"]), write_plugin, source="selfextend"),
        Tool("read_plugin", "Read the source of a project or global plugin (to edit it with write_plugin).",
             _schema({"name": name_s, "scope": sc}, ["name"]), read_plugin, source="selfextend", read_only=True),
        Tool("install_plugin", "Install a plugin from a URL (.py file, GitHub repo/folder, .zip) or a project path into the project or "
             "global plugins folder and load it. `requirements` lists pip packages (names/version pins) to install first." + caution,
             _schema({"source": {"type": "string"}, "name": name_s, "scope": sc, "overwrite": {"type": "boolean"},
                      "requirements": {"type": "array", "items": {"type": "string"}}}, ["source"]),
             install_plugin, source="selfextend"),
        Tool("remove_plugin", "Unload and delete a project or global plugin.", _schema({"name": name_s, "scope": sc}, ["name"]),
             remove_plugin, source="selfextend"),
        Tool("list_extensions", "List the skills and plugins installed globally and in this project, and any load problems.",
             _schema({}, []), list_extensions, source="selfextend", read_only=True),
    )]
