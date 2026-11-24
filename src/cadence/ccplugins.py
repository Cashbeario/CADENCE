"""Claude Code-style plugins and marketplaces.

A *plugin* is a folder (usually fetched from a marketplace) with an optional manifest and any of these components:

    .claude-plugin/plugin.json   name, version, description, author … and optional component paths
    skills/<name>/SKILL.md       → skills            (added to the skill search path)
    commands/**/*.md             → slash commands    (/plugin:name args, or the `run_command` tool)
    agents/*.md                  → subagents         (`spawn_subagent` with agent=<name>)
    hooks/hooks.json             → lifecycle hooks   (PreToolUse, PostToolUse, UserPromptSubmit, SessionStart, Stop)
    .mcp.json                    → MCP servers       (stdio servers; started and stopped with the plugin)

A *marketplace* is a catalog, `.claude-plugin/marketplace.json`, listing plugins and where to get them (a relative
path inside the marketplace, a GitHub repo, a git URL, or a subfolder of one). Marketplaces are added from GitHub
(`owner/repo`), a git URL, a local folder, or a URL to a marketplace.json.

State lives under the Cadence home:
    marketplaces.json         known marketplaces            marketplaces/<name>/   their cached contents
    cc-plugins/<mkt>/<name>/  cached plugin files            cc-plugins.json        plugins installed globally
    <project>/.cadence/cc-plugins.json                    plugins installed for one project only

`${CLAUDE_PLUGIN_ROOT}` (and `${CADENCE_PLUGIN_ROOT}`) expand to the plugin folder in hook commands, MCP server
definitions and command bodies. Command bodies may contain !`shell` snippets: they run in the project's sandbox when the command is
invoked and their output replaces them. Not supported (reported as warnings): http/sse MCP servers, output styles,
LSP servers, hook events other than the five above.
"""

from __future__ import annotations

import asyncio
import json
import re
import shlex
import shutil
import stat
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml

from .config import HookConfig, McpServerConfig
from .skills import _FRONT, SkillError
from .skills import read_zip as _read_zip

MAX_DOWNLOAD = 50 * 1024 * 1024
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
REF_RE = re.compile(r"^[A-Za-z0-9_./-]{1,100}$")
COPY_SKIP = {".git", "node_modules", "__pycache__", ".venv", ".DS_Store"}
ARCHIVE_EXT = (".zip", ".skill", ".plugin")
COMPONENT_KEYS = ("skills", "commands", "agents", "hooks", "mcpServers")
# Claude Code tool names → ours, for hook matchers and subagent tool lists
TOOL_ALIASES = {"Bash": "bash", "Read": "read_file", "Write": "write_file", "Edit": "edit_file", "MultiEdit": "edit_file",
                "Glob": "list_files", "Grep": "grep", "Task": "spawn_subagent", "TodoWrite": "todo_write",
                "WebFetch": "browser_open", "WebSearch": "browser_open"}
TOOL_REVERSE = {"bash": "Bash", "read_file": "Read", "write_file": "Write", "edit_file": "Edit", "list_files": "Glob",
                "grep": "Grep", "spawn_subagent": "Task", "todo_write": "TodoWrite"}
EVENT_MAP = {"PreToolUse": "pre_tool", "PostToolUse": "post_tool", "UserPromptSubmit": "user_prompt",
             "SessionStart": "session_start", "Stop": "stop", "SubagentStop": "stop"}
EVENT_REVERSE = {"pre_tool": "PreToolUse", "post_tool": "PostToolUse", "user_prompt": "UserPromptSubmit",
                 "session_start": "SessionStart", "stop": "Stop"}


class PluginError(ValueError):
    """A problem the user or the model can act on."""


# ─────────────────────────────────────────────────────────────────── data
@dataclass
class Command:
    name: str          # "plugin:command"
    short: str         # "command"
    plugin: str
    description: str
    hint: str
    body: str
    path: Path
    allowed_tools: list[str] = field(default_factory=list)

    def expand(self, arguments: str = "") -> str:
        args = arguments.strip()
        try:
            parts = shlex.split(args)
        except ValueError:
            parts = args.split()
        text = self.body
        used = "$ARGUMENTS" in text
        text = text.replace("$ARGUMENTS", args)
        for i in range(9, 0, -1):  # $10+ is not a thing; replace high first so $1 never eats part of $10
            text = text.replace(f"${i}", parts[i - 1] if len(parts) >= i else "")
            used = used or f"${i}" in self.body
        if args and not used:
            text = f"{text.rstrip()}\n\nARGUMENTS: {args}"
        return text.strip()


INLINE_SHELL = re.compile(r"!`([^`\n]+)`")


async def run_inline_shell(text: str, runner) -> str:
    """Replace each !`command` in a command body with the command's output (Claude Code's context-gathering idiom).
    `runner` is an async callable (command → output text), normally the project's sandbox."""
    out, last = [], 0
    for m in INLINE_SHELL.finditer(text):
        out.append(text[last:m.start()])
        try:
            out.append((await runner(m.group(1))).strip())
        except Exception as exc:  # noqa: BLE001 — a failing command becomes visible text, not a crash
            out.append(f"(command failed: {exc})")
        last = m.end()
    out.append(text[last:])
    return "".join(out)


@dataclass
class AgentDef:
    name: str
    plugin: str
    description: str
    prompt: str
    tools: list[str] | None = None  # None = every tool the parent has


@dataclass
class PluginSpec:
    key: str                       # "name@marketplace"
    name: str
    version: str
    description: str
    root: Path
    skill_dirs: list[Path] = field(default_factory=list)
    commands: list[Command] = field(default_factory=list)
    agents: list[AgentDef] = field(default_factory=list)
    hooks: list[HookConfig] = field(default_factory=list)
    mcp: list[McpServerConfig] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> str:
        skills = sum(1 for d in self.skill_dirs for _ in d.glob("*/SKILL.md"))
        bits = [f"{n} {label}" for n, label in ((skills, "skills"), (len(self.commands), "commands"), (len(self.agents), "agents"),
                                                 (len(self.hooks), "hooks"), (len(self.mcp), "MCP servers")) if n]
        return ", ".join(bits) or "no components"


# ───────────────────────────────────────────────────────────── helpers
def _inside(root: Path, rel: str) -> Path:
    """A path from a manifest, which must stay inside the plugin folder."""
    target = (root / str(rel).strip()).resolve()
    if target != root.resolve() and root.resolve() not in target.parents:
        raise PluginError(f"'{rel}' points outside the plugin folder")
    return target


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _subst(value: Any, root: Path) -> Any:
    if isinstance(value, str):
        return value.replace("${CLAUDE_PLUGIN_ROOT}", str(root)).replace("${CADENCE_PLUGIN_ROOT}", str(root))
    if isinstance(value, list):
        return [_subst(v, root) for v in value]
    if isinstance(value, dict):
        return {k: _subst(v, root) for k, v in value.items()}
    return value


def _frontmatter(path: Path) -> tuple[dict[str, Any], str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    m = _FRONT.match(text)
    if not m:
        return {}, text.strip()
    try:
        meta = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError:
        meta = {}
    return (meta if isinstance(meta, dict) else {}), m.group(2).strip()


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PluginError(f"{path.name}: {exc}") from None


def convert_matcher(matcher: str) -> list[str]:
    """A Claude Code hook matcher (a regex on the tool name, e.g. "Write|Edit") → glob patterns on our tool names."""
    matcher = (matcher or "").strip()
    if matcher in ("", "*", ".*", ".+"):
        return ["*"]
    out = []
    for alt in matcher.split("|"):
        alt = alt.strip().removeprefix("^").removesuffix("$").replace(".*", "*")
        if alt:
            out.append(TOOL_ALIASES.get(alt, alt))
    return out or ["*"]


def claude_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Extra keys so hook scripts written for Claude Code find the fields they expect."""
    extra: dict[str, Any] = {"hook_event_name": EVENT_REVERSE.get(payload.get("event", ""), payload.get("event", "")),
                             "cwd": payload.get("workspace", ""), "session_id": payload.get("agent", "")}
    if "tool" in payload:
        extra["tool_name"] = TOOL_REVERSE.get(payload["tool"], payload["tool"])
        extra["tool_input"] = payload.get("arguments", {})
    if "result" in payload:
        extra["tool_response"] = payload["result"]
    return extra


# ───────────────────────────────────────────────────────── loading a plugin
def _discover_md(root: Path, default: str, manifest_value: Any, warnings: list[str]) -> list[Path]:
    paths: list[Path] = []
    candidates: list[Path] = [root / default]
    for item in _as_list(manifest_value):
        try:
            candidates.append(_inside(root, item if isinstance(item, str) else item.get("source", "")))
        except (PluginError, AttributeError) as exc:
            warnings.append(str(exc))
    for c in candidates:
        if c.is_file() and c.suffix == ".md":
            paths.append(c)
        elif c.is_dir():
            paths.extend(sorted(p for p in c.rglob("*.md") if not any(part in COPY_SKIP for part in p.relative_to(c).parts)))
    seen: set[Path] = set()
    return [p for p in paths if not (p in seen or seen.add(p))]


def _load_hooks(root: Path, manifest: dict[str, Any], warnings: list[str]) -> list[HookConfig]:
    sources: list[Any] = []
    default = root / "hooks" / "hooks.json"
    if default.is_file():
        sources.append(_read_json(default))
    for item in _as_list(manifest.get("hooks")):
        if isinstance(item, dict):
            sources.append(item)
        elif isinstance(item, str):
            try:
                sources.append(_read_json(_inside(root, item)))
            except PluginError as exc:
                warnings.append(str(exc))
    hooks: list[HookConfig] = []
    env = {"CLAUDE_PLUGIN_ROOT": str(root), "CADENCE_PLUGIN_ROOT": str(root)}
    for src in sources:
        table = src.get("hooks", src) if isinstance(src, dict) else {}
        for event, groups in table.items() if isinstance(table, dict) else []:
            ours = EVENT_MAP.get(event)
            if ours is None:
                warnings.append(f"hook event {event} is not supported and was skipped")
                continue
            for group in _as_list(groups):
                if not isinstance(group, dict):
                    continue
                patterns = convert_matcher(str(group.get("matcher", "*"))) if ours in ("pre_tool", "post_tool") else ["*"]
                for h in _as_list(group.get("hooks")):
                    if not isinstance(h, dict) or h.get("type", "command") != "command" or not h.get("command"):
                        warnings.append(f"{event}: only command hooks are supported")
                        continue
                    for pattern in patterns:
                        hooks.append(HookConfig(event=ours, command=str(_subst(h["command"], root)), matcher=pattern,
                                                timeout=float(h.get("timeout", 30)), env=dict(env)))
    return hooks


def _load_mcp(root: Path, plugin: str, manifest: dict[str, Any], warnings: list[str]) -> list[McpServerConfig]:
    tables: list[dict[str, Any]] = []
    default = root / ".mcp.json"
    if default.is_file():
        tables.append(_read_json(default))
    for item in _as_list(manifest.get("mcpServers")):
        if isinstance(item, dict):
            tables.append(item)
        elif isinstance(item, str):
            try:
                tables.append(_read_json(_inside(root, item)))
            except PluginError as exc:
                warnings.append(str(exc))
    servers: list[McpServerConfig] = []
    for table in tables:
        entries = table.get("mcpServers", table) if isinstance(table, dict) else {}
        for name, conf in entries.items() if isinstance(entries, dict) else []:
            if not isinstance(conf, dict) or not conf.get("command") or conf.get("type", "stdio") != "stdio":
                warnings.append(f"MCP server '{name}': only stdio servers (with a command) are supported")
                continue
            conf = _subst(conf, root)
            safe = re.sub(r"[^A-Za-z0-9_-]", "_", f"{plugin}_{name}")
            servers.append(McpServerConfig(name=safe, command=str(conf["command"]), args=[str(a) for a in conf.get("args", [])],
                                           env={str(k): str(v) for k, v in (conf.get("env") or {}).items()}))
    return servers


def find_plugin_root(folder: Path) -> Path:
    """The plugin folder inside a fetched tree (archives often add a top-level folder)."""
    markers = (".claude-plugin/plugin.json", "skills", "commands", "agents", "hooks/hooks.json", ".mcp.json")
    if (folder / ".claude-plugin" / "plugin.json").is_file():
        return folder
    for depth in (1, 2, 3):
        for p in sorted(folder.glob("/".join(["*"] * depth) + "/.claude-plugin/plugin.json")):
            return p.parent.parent
    if any((folder / m).exists() for m in markers):
        return folder
    subs = [d for d in folder.iterdir() if d.is_dir() and d.name not in COPY_SKIP]
    if len(subs) == 1:
        return find_plugin_root(subs[0])
    raise PluginError("no plugin found here (expected .claude-plugin/plugin.json, skills/, commands/, agents/, hooks/ or .mcp.json)")


def load_plugin(root: Path, key: str = "", entry: dict[str, Any] | None = None) -> PluginSpec:
    root = Path(root)
    warnings: list[str] = []
    manifest: dict[str, Any] = {}
    manifest_file = root / ".claude-plugin" / "plugin.json"
    if manifest_file.is_file():
        manifest = _read_json(manifest_file)
        if not isinstance(manifest, dict):
            raise PluginError("plugin.json must be an object")
    for k, v in (entry or {}).items():  # a marketplace entry may define or extend the manifest
        if k in COMPONENT_KEYS:
            manifest[k] = v
        elif k in ("description", "version", "author", "keywords", "license", "homepage"):
            manifest.setdefault(k, v)
    name = str(manifest.get("name") or (entry or {}).get("name") or root.name).strip()
    if not NAME_RE.match(name):
        raise PluginError(f"invalid plugin name '{name}'")
    spec = PluginSpec(key=key or f"{name}@local", name=name, version=str(manifest.get("version", "")),
                      description=str(manifest.get("description", "")), root=root, warnings=warnings)
    # skills: <root>/skills plus any manifest paths; each is a folder of <skill>/SKILL.md folders
    skill_dirs = [root / "skills"]
    for item in _as_list(manifest.get("skills")):
        try:
            skill_dirs.append(_inside(root, item))
        except PluginError as exc:
            warnings.append(str(exc))
    for d in skill_dirs:
        if d.is_dir() and (d / "SKILL.md").is_file():
            d = d.parent
        if d.is_dir() and d not in spec.skill_dirs and any(d.glob("*/SKILL.md")):
            spec.skill_dirs.append(d)
    # commands
    for path in _discover_md(root, "commands", manifest.get("commands"), warnings):
        meta, body = _frontmatter(path)
        short = path.stem
        spec.commands.append(Command(
            name=f"{name}:{short}", short=short, plugin=name, description=str(meta.get("description", "")).strip(),
            hint=str(meta.get("argument-hint", "")).strip(), body=str(_subst(body, root)), path=path,
            allowed_tools=[t.strip() for t in str(meta.get("allowed-tools", "")).split(",") if t.strip()]))
    # agents
    for path in _discover_md(root, "agents", manifest.get("agents"), warnings):
        meta, body = _frontmatter(path)
        tools = meta.get("tools")
        tool_list = [t.strip() for t in (tools.split(",") if isinstance(tools, str) else tools or []) if str(t).strip()] if tools else None
        spec.agents.append(AgentDef(name=str(meta.get("name") or path.stem), plugin=name,
                                    description=str(meta.get("description", "")).strip(), prompt=str(_subst(body, root)), tools=tool_list))
    spec.hooks = _load_hooks(root, manifest, warnings)
    spec.mcp = _load_mcp(root, name, manifest, warnings)
    for unsupported in ("outputStyles", "lspServers"):
        if manifest.get(unsupported):
            warnings.append(f"{unsupported} are not supported and were ignored")
    return spec


# ─────────────────────────────────────────────────────────────── sources
def parse_source(src: str, base: Path | None = None) -> dict[str, str]:
    """A user-supplied marketplace or plugin source → {"type": github|git|url|archive|local, …}.
    A relative path is looked up under `base` (the project) first."""
    src = src.strip()
    if not src:
        raise PluginError("a source is required")
    if not src.startswith(("http://", "https://", "git@", "ssh://")):
        local = (Path(src).expanduser() if src.startswith(("/", "~")) else (base or Path.cwd()) / src)
        if local.exists():
            return {"type": "local", "path": str(local.resolve())}
    m = re.match(r"^https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/(?:tree|blob)/([\w./-]+?))?/?$", src)
    if m:
        ref, _, sub = (m.group(3) or "").partition("/")
        return {"type": "github", "repo": f"{m.group(1)}/{m.group(2)}", "ref": ref, "path": sub}
    if src.startswith(("/", "./", "../", "~")):
        return {"type": "local", "path": src}
    m = re.match(r"^([\w.-]+/[\w.-]+)(?:#([\w./-]+))?$", src)
    if m:
        return {"type": "github", "repo": m.group(1), "ref": m.group(2) or "", "path": ""}
    if src.startswith(("https://", "http://")):
        if src.lower().split("?")[0].endswith(".json"):
            return {"type": "url", "url": src}
        if src.lower().split("?")[0].endswith(ARCHIVE_EXT):
            return {"type": "archive", "url": src}
        if src.startswith("https://") and (src.endswith(".git") or "git" in src.split("/")[2]):
            return {"type": "git", "url": src, "ref": ""}
        return {"type": "url", "url": src}
    if src.startswith(("git@", "ssh://")):
        return {"type": "git", "url": src, "ref": ""}
    raise PluginError(f"don't know how to use '{src}': give owner/repo, a GitHub or git URL, a .zip URL, a marketplace.json URL or a folder path")


def entry_source(entry_src: Any) -> dict[str, str] | str:
    """The `source` of a marketplace entry: a relative path (str) or a remote spec."""
    if isinstance(entry_src, str):
        return entry_src
    if not isinstance(entry_src, dict):
        raise PluginError("plugin entry has no usable source")
    kind = str(entry_src.get("source", ""))
    ref = str(entry_src.get("ref", ""))
    if kind == "github":
        return {"type": "github", "repo": str(entry_src.get("repo", "")), "ref": ref, "path": ""}
    if kind in ("url", "git"):
        url = str(entry_src.get("url", ""))
        return parse_source(url) | ({"ref": ref} if ref else {})
    if kind == "git-subdir":
        spec = parse_source(str(entry_src.get("url", "")))
        return spec | {"ref": ref or spec.get("ref", ""), "path": str(entry_src.get("path", ""))}
    raise PluginError(f"plugin source type '{kind}' is not supported (use a relative path, github, url or git-subdir)")


async def _download(url: str) -> bytes:
    if not url.startswith("https://") and not url.startswith("http://"):
        raise PluginError("only http(s) downloads are allowed")
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise PluginError(f"download failed: {exc}") from None
    if len(resp.content) > MAX_DOWNLOAD:
        raise PluginError("download is too large")
    return resp.content


def read_zip(data: bytes) -> dict[Path, bytes]:
    try:
        return _read_zip(data)
    except SkillError as exc:
        raise PluginError(str(exc)) from None


def write_tree(files: dict[Path, bytes], dest: Path) -> None:
    for rel, data in files.items():
        out = (dest / rel).resolve()
        if dest.resolve() not in out.parents:
            raise PluginError(f"unsafe path in archive: {rel}")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        if data[:2] == b"#!" or rel.suffix in (".sh", ".py", ".js") and rel.parts[0] in ("scripts", "hooks", "bin"):
            out.chmod(out.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _copy_tree(src: Path, dest: Path) -> None:
    def ignore(_d: str, names: list[str]) -> list[str]:
        return [n for n in names if n in COPY_SKIP]
    shutil.copytree(src, dest, ignore=ignore, symlinks=False, dirs_exist_ok=True)
    for p in list(dest.rglob("*")):  # a symlink could point anywhere on this machine
        if p.is_symlink():
            p.unlink()


def _strip_top(files: dict[Path, bytes]) -> dict[Path, bytes]:
    tops = {p.parts[0] for p in files if len(p.parts) > 1}
    if len(tops) == 1 and not any(len(p.parts) == 1 for p in files):
        return {Path(*p.parts[1:]): b for p, b in files.items()}
    return files


async def fetch(spec: dict[str, str], dest: Path, *, local_root: Path | None = None) -> None:
    """Materialise a source into the (new, empty) folder `dest`."""
    dest.mkdir(parents=True, exist_ok=True)
    kind = spec["type"]
    sub = "" if kind == "local" else spec.get("path", "")  # for a local source `path` is the source itself
    if kind == "github":
        if not REPO_RE.match(spec["repo"]) or (spec.get("ref") and not REF_RE.match(spec["ref"])):
            raise PluginError("invalid GitHub repo or ref")
        data = await _download(f"https://codeload.github.com/{spec['repo']}/zip/{spec.get('ref') or 'HEAD'}")
        files = _strip_top(read_zip(data))
    elif kind == "archive":
        files = _strip_top(read_zip(await _download(spec["url"])))
    elif kind == "git":
        url, ref = spec["url"], spec.get("ref", "")
        if url.startswith("-") or not url.startswith(("https://", "git@", "ssh://")) or (ref and not REF_RE.match(ref)):
            raise PluginError("git sources must be https://, ssh:// or git@ URLs")
        cmd = ["git", "clone", "--depth", "1", *(["--branch", ref] if ref else []), "--", url, str(dest / "_clone")]
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                                    env={"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(Path.home())})
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), 180)
        except asyncio.TimeoutError:
            proc.kill()
            raise PluginError("git clone timed out") from None
        if proc.returncode:
            raise PluginError("git clone failed: " + out.decode("utf-8", "replace")[-400:])
        clone = dest / "_clone"
        shutil.rmtree(clone / ".git", ignore_errors=True)
        _copy_tree(clone / sub if sub else clone, dest)
        shutil.rmtree(clone, ignore_errors=True)
        return
    elif kind == "local":
        path = Path(spec["path"]).expanduser().resolve()
        if local_root is not None and path != local_root.resolve() and local_root.resolve() not in path.parents:
            raise PluginError(f"{spec['path']} is outside the project; copy it into the project first")
        if path.is_file() and (path.suffix.lower() in ARCHIVE_EXT or path.read_bytes()[:2] == b"PK"):
            files = _strip_top(read_zip(path.read_bytes()))
        elif path.is_dir():
            _copy_tree(path / sub if sub else path, dest)
            return
        else:
            raise PluginError(f"{spec['path']} is not a folder or archive")
    elif kind == "url":
        raise PluginError("a marketplace.json URL cannot be used as a plugin source")
    else:
        raise PluginError(f"unsupported source type {kind}")
    if sub:
        prefix = Path(sub)
        files = {p.relative_to(prefix): b for p, b in files.items() if prefix in p.parents}
        if not files:
            raise PluginError(f"'{sub}' was not found in that source")
    write_tree(files, dest)


# ─────────────────────────────────────────────────────────────────── store
class PluginStore:
    """Marketplaces and installed plugins, on disk under the Cadence home."""

    def __init__(self, home: Path):
        self.home = Path(home)
        self.marketplaces_file = self.home / "marketplaces.json"
        self.market_dir = self.home / "marketplaces"
        self.cache_dir = self.home / "cc-plugins"
        self.global_file = self.home / "cc-plugins.json"

    @staticmethod
    def project_file(root: Path) -> Path:
        return Path(root) / ".cadence" / "cc-plugins.json"

    # --- json state
    def _load(self, path: Path) -> dict[str, Any]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)

    # --- marketplaces
    def marketplaces(self) -> dict[str, dict[str, Any]]:
        return self._load(self.marketplaces_file)

    def market_root(self, name: str) -> Path:
        info = self.marketplaces().get(name)
        if not info:
            raise PluginError(f"unknown marketplace '{name}'. Known: {', '.join(self.marketplaces()) or 'none'}")
        return Path(info["path"])

    def catalog(self, name: str) -> dict[str, Any]:
        root = self.market_root(name)
        for cand in (root / ".claude-plugin" / "marketplace.json", root / "marketplace.json"):
            if cand.is_file():
                data = _read_json(cand)
                if isinstance(data, dict):
                    return data
        raise PluginError(f"marketplace '{name}' has no .claude-plugin/marketplace.json")

    def entries(self, name: str) -> list[dict[str, Any]]:
        return [e for e in self.catalog(name).get("plugins", []) if isinstance(e, dict) and e.get("name")]

    async def add_marketplace(self, source: str, *, local_root: Path | None = None) -> str:
        spec = parse_source(source, local_root)
        self.market_dir.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=".adding-", dir=self.market_dir))
        try:
            if spec["type"] == "url":
                (tmp / ".claude-plugin").mkdir()
                data = await _download(spec["url"])
                (tmp / ".claude-plugin" / "marketplace.json").write_bytes(data)
            elif spec["type"] == "local" and Path(spec["path"]).is_dir():
                path = Path(spec["path"]).resolve()
                if local_root is not None and path != local_root.resolve() and local_root.resolve() not in path.parents:
                    raise PluginError(f"{source} is outside the project; copy it into the project first")
                _copy_tree(path, tmp)
            else:
                await fetch(spec, tmp, local_root=local_root)
            mf = tmp / ".claude-plugin" / "marketplace.json"
            if not mf.is_file():
                raise PluginError("no .claude-plugin/marketplace.json in that source")
            data = _read_json(mf)
            name = str(data.get("name", "")).strip() if isinstance(data, dict) else ""
            if not NAME_RE.match(name):
                raise PluginError("marketplace.json needs a valid 'name'")
            if not isinstance(data.get("plugins"), list):
                raise PluginError("marketplace.json needs a 'plugins' list")
            dest = self.market_dir / name
            shutil.rmtree(dest, ignore_errors=True)
            tmp.rename(dest)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        known = self.marketplaces()
        known[name] = {"source": spec.get("path") or source, "path": str(dest), "updated": time.time()}
        self._save(self.marketplaces_file, known)
        return name

    async def update_marketplace(self, name: str, *, local_root: Path | None = None) -> str:
        info = self.marketplaces().get(name)
        if not info:
            raise PluginError(f"unknown marketplace '{name}'")
        return await self.add_marketplace(info["source"], local_root=local_root)

    def remove_marketplace(self, name: str) -> None:
        known = self.marketplaces()
        if name not in known:
            raise PluginError(f"unknown marketplace '{name}'")
        shutil.rmtree(known.pop(name)["path"], ignore_errors=True)
        self._save(self.marketplaces_file, known)

    # --- installing
    def _resolve_ref(self, ref: str) -> tuple[str, str]:
        """'name@marketplace' or a bare 'name' found in exactly one marketplace → (name, marketplace)."""
        if "@" in ref:
            name, mkt = ref.rsplit("@", 1)
            return name, mkt
        hits = [(ref, m) for m in self.marketplaces() if any(e["name"] == ref for e in self.entries(m))]
        if len(hits) == 1:
            return hits[0]
        if not hits:
            raise PluginError(f"no marketplace lists a plugin named '{ref}'")
        raise PluginError(f"'{ref}' is in several marketplaces ({', '.join(m for _, m in hits)}): use {ref}@<marketplace>")

    async def _materialize(self, mkt: str, entry: dict[str, Any], dest: Path, local_root: Path | None) -> None:
        src = entry_source(entry.get("source", ""))
        if isinstance(src, str):
            root = self.market_root(mkt)
            base = str((self.catalog(mkt).get("metadata") or {}).get("pluginRoot", "") or "")
            rel = src.removeprefix("./")
            for cand in (root / rel, root / base / rel):
                cand = cand.resolve()
                if root.resolve() not in cand.parents and cand != root.resolve():
                    raise PluginError(f"plugin source '{src}' points outside the marketplace")
                if cand.is_dir():
                    _copy_tree(cand, dest)
                    return
            raise PluginError(f"plugin source '{src}' was not found in marketplace '{mkt}' "
                              "(a marketplace added from a bare marketplace.json URL can only list remote sources)")
        await fetch(src, dest, local_root=local_root)

    async def install(self, ref: str, scope_file: Path, *, local_root: Path | None = None, overwrite: bool = False) -> PluginSpec:
        """Install `name@marketplace` (or a bare name) into the scope whose state file is `scope_file`."""
        name, mkt = self._resolve_ref(ref.strip())
        entry = next((e for e in self.entries(mkt) if e["name"] == name), None)
        if entry is None:
            raise PluginError(f"marketplace '{mkt}' has no plugin '{name}'. It lists: "
                              + ", ".join(e["name"] for e in self.entries(mkt))[:300])
        key = f"{name}@{mkt}"
        return await self._install(key, name, mkt, entry, scope_file, local_root, overwrite,
                                   lambda dest: self._materialize(mkt, entry, dest, local_root))

    async def install_direct(self, source: str, scope_file: Path, *, local_root: Path | None = None, overwrite: bool = False) -> PluginSpec:
        """Install a plugin straight from a source (GitHub repo/folder, .zip/.plugin URL, local folder) with no marketplace."""
        spec = parse_source(source, local_root)

        async def get(dest: Path) -> None:
            await fetch(spec, dest, local_root=local_root)
        return await self._install("", "", "direct", {}, scope_file, local_root, overwrite, get)

    async def install_files(self, files: dict[Path, bytes], scope_file: Path, *, overwrite: bool = False) -> PluginSpec:
        async def put(dest: Path) -> None:
            write_tree(_strip_top(files), dest)
        return await self._install("", "", "direct", {}, scope_file, None, overwrite, put)

    async def _install(self, key: str, name: str, mkt: str, entry: dict[str, Any], scope_file: Path, local_root: Path | None,
                       overwrite: bool, get) -> PluginSpec:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=".installing-", dir=self.cache_dir))
        try:
            await get(tmp)
            root = tmp if entry else find_plugin_root(tmp)  # a marketplace entry names the plugin folder itself
            spec = load_plugin(root, key or "", entry)  # validates the manifest and components
            name = name or spec.name
            key = key or f"{name}@{mkt}"
            if not NAME_RE.match(name):
                raise PluginError(f"invalid plugin name '{name}'")
            installed = self._load(scope_file).setdefault("installed", {})
            if key in installed and not overwrite:
                raise PluginError(f"{key} is already installed here (use update, or pass overwrite=true)")
            dest = self.cache_dir / mkt / name
            shutil.rmtree(dest, ignore_errors=True)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(root), str(dest))
            if entry:
                (dest / ".cadence-entry.json").write_text(json.dumps(entry), encoding="utf-8")
            state = self._load(scope_file)
            state.setdefault("installed", {})[key] = {"path": str(dest), "version": spec.version, "enabled": True,
                                                       "installed": time.time(), "marketplace": mkt}
            self._save(scope_file, state)
            return load_plugin(dest, key, entry)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def installed(self, scope_file: Path) -> dict[str, dict[str, Any]]:
        return dict(self._load(scope_file).get("installed", {}))

    def set_enabled(self, key: str, scope_file: Path, enabled: bool) -> None:
        state = self._load(scope_file)
        if key not in state.get("installed", {}):
            raise PluginError(f"{key} is not installed in this scope. Installed: {', '.join(state.get('installed', {})) or 'none'}")
        state["installed"][key]["enabled"] = enabled
        self._save(scope_file, state)

    def uninstall(self, key: str, scope_file: Path) -> None:
        state = self._load(scope_file)
        if key not in state.get("installed", {}):
            raise PluginError(f"{key} is not installed in this scope")
        del state["installed"][key]
        self._save(scope_file, state)

    def resolve_key(self, name: str, scope_file: Path) -> str:
        installed = self.installed(scope_file)
        if name in installed:
            return name
        hits = [k for k in installed if k.split("@")[0] == name]
        if len(hits) == 1:
            return hits[0]
        raise PluginError(f"'{name}' is not installed in this scope. Installed: {', '.join(installed) or 'none'}")

    async def update(self, key: str, scope_file: Path, *, local_root: Path | None = None) -> PluginSpec:
        key = self.resolve_key(key, scope_file)
        name, mkt = key.rsplit("@", 1)
        if mkt == "direct":
            raise PluginError("plugins installed directly have no marketplace to update from: reinstall with overwrite=true")
        if mkt in self.marketplaces():
            await self.update_marketplace(mkt, local_root=local_root)
        return await self.install(key, scope_file, local_root=local_root, overwrite=True)

    def load_active(self, scope_file: Path) -> tuple[list[PluginSpec], list[str]]:
        specs, errors = [], []
        for key, info in self.installed(scope_file).items():
            if not info.get("enabled", True):
                continue
            path = Path(info.get("path", ""))
            entry_file = path / ".cadence-entry.json"
            try:
                entry = json.loads(entry_file.read_text(encoding="utf-8")) if entry_file.is_file() else None
                specs.append(load_plugin(path, key, entry))
            except (PluginError, OSError, ValueError) as exc:
                errors.append(f"{key}: {exc}")
        return specs, errors

    def rows(self, scope_file: Path) -> list[dict[str, Any]]:
        out = []
        for key, info in self.installed(scope_file).items():
            try:
                spec = load_plugin(Path(info["path"]), key, None)
                summary, warns = spec.summary(), spec.warnings
            except (PluginError, OSError) as exc:
                summary, warns = f"unreadable: {exc}", []
            out.append({"key": key, "version": info.get("version", ""), "enabled": info.get("enabled", True),
                        "summary": summary, "warnings": warns})
        return out


__all__ = ["AgentDef", "Command", "PluginError", "PluginSpec", "PluginStore", "claude_payload", "convert_matcher",
           "load_plugin", "parse_source"]
