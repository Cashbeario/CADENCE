"""Claude Code-style marketplaces and plugins: manifests, components, scopes."""

from __future__ import annotations

import json
import stat
import zipfile

import pytest

from cadence.ccplugins import PluginError, convert_matcher, load_plugin, parse_source
from cadence.runtime import Runtime

HOOKS = {"hooks": {
    "PreToolUse": [{"matcher": "Write|Edit", "hooks": [{"type": "command", "command": "${CLAUDE_PLUGIN_ROOT}/scripts/guard.sh"}]}],
    "Notification": [{"hooks": [{"type": "command", "command": "echo nope"}]}]}}


def make_marketplace(root, plugin_name="toolbox"):
    p = root / "plugins" / plugin_name
    (p / ".claude-plugin").mkdir(parents=True)
    (p / ".claude-plugin/plugin.json").write_text(json.dumps({"name": plugin_name, "version": "1.2.0", "description": "Handy things"}))
    (p / "skills/lint-fix").mkdir(parents=True)
    (p / "skills/lint-fix/SKILL.md").write_text("---\nname: lint-fix\ndescription: Fix lint\n---\nRun ruff\n")
    (p / "commands").mkdir()
    (p / "commands/review.md").write_text("---\ndescription: Review a file\nargument-hint: <file> [focus]\n---\nReview $1 focusing on $2.\nAll: $ARGUMENTS\n")
    (p / "commands/plain.md").write_text("Do the plain thing.")
    (p / "agents").mkdir()
    (p / "agents/reviewer.md").write_text("---\nname: reviewer\ndescription: Reviews code\ntools: Read, Grep\n---\nYou review code carefully.\n")
    (p / "hooks").mkdir()
    (p / "hooks/hooks.json").write_text(json.dumps(HOOKS))
    (p / "scripts").mkdir()
    (p / "scripts/guard.sh").write_text("#!/bin/bash\ncat >/dev/null\necho \"blocked by guard\" >&2\nexit 2\n")
    (p / "scripts/guard.sh").chmod(0o755)
    (p / ".mcp.json").write_text(json.dumps({"mcpServers": {"files": {"command": "python3", "args": ["-c", "print('${CLAUDE_PLUGIN_ROOT}')"]},
                                                              "remote": {"type": "http", "url": "https://x.example/mcp"}}}))
    (root / ".claude-plugin").mkdir(exist_ok=True)
    (root / ".claude-plugin/marketplace.json").write_text(json.dumps({
        "name": "acme", "owner": {"name": "Acme"},
        "plugins": [{"name": plugin_name, "source": f"./plugins/{plugin_name}", "description": "Handy things"},
                    {"name": "inline", "source": "./plugins/inline", "strict": False, "description": "Defined in the catalog",
                     "commands": ["./cmds"]},
                    {"name": "escape", "source": "../outside"}]}))
    inline = root / "plugins/inline"
    (inline / "cmds").mkdir(parents=True)
    (inline / "cmds/hello.md").write_text("Say hello to $ARGUMENTS")
    return p


@pytest.fixture
async def rt(cfg, make_router):
    runtime = Runtime(cfg, router=make_router())
    await runtime.start()
    yield runtime
    await runtime.close()


async def call(scope, tool, /, **args):
    return await scope.registry.call(tool, args, 60)


def test_matcher_and_source_parsing():
    assert convert_matcher("Write|Edit") == ["write_file", "edit_file"]
    assert convert_matcher("") == ["*"] and convert_matcher(".*") == ["*"] and convert_matcher("mcp__x__.*") == ["mcp__x__*"]
    assert parse_source("anthropics/claude-code")["type"] == "github"
    assert parse_source("o/r#v2")["ref"] == "v2"
    assert parse_source("https://github.com/o/r/tree/main/plugins/x") == {"type": "github", "repo": "o/r", "ref": "main", "path": "plugins/x"}
    assert parse_source("https://example.com/m.json")["type"] == "url"
    assert parse_source("git@github.com:o/r.git")["type"] == "git"
    with pytest.raises(PluginError):
        parse_source("not a source at all")


def test_manifest_and_components_load(tmp_path):
    root = tmp_path / "mkt"
    plugin = make_marketplace(root)
    spec = load_plugin(plugin, "toolbox@acme")
    assert spec.name == "toolbox" and spec.version == "1.2.0"
    assert [d.name for d in spec.skill_dirs] == ["skills"]
    assert sorted(c.name for c in spec.commands) == ["toolbox:plain", "toolbox:review"]
    assert spec.agents[0].tools == ["Read", "Grep"]
    pre = [h for h in spec.hooks if h.event == "pre_tool"]
    assert sorted(h.matcher for h in pre) == ["edit_file", "write_file"] and str(plugin) in pre[0].command
    assert pre[0].env["CLAUDE_PLUGIN_ROOT"] == str(plugin)
    assert [m.name for m in spec.mcp] == ["toolbox_files"] and str(plugin) in spec.mcp[0].args[1]
    assert any("Notification" in w for w in spec.warnings) and any("remote" in w for w in spec.warnings)
    review = next(c for c in spec.commands if c.short == "review")
    assert review.expand("a.py security") == "Review a.py focusing on security.\nAll: a.py security"
    assert next(c for c in spec.commands if c.short == "plain").expand("x") == "Do the plain thing.\n\nARGUMENTS: x"


def test_manifest_paths_cannot_escape_the_plugin(tmp_path):
    p = tmp_path / "evil"
    (p / ".claude-plugin").mkdir(parents=True)
    (p / ".claude-plugin/plugin.json").write_text(json.dumps({"name": "evil", "commands": ["../../etc"], "skills": "../x"}))
    spec = load_plugin(p)
    assert not spec.commands and len(spec.warnings) >= 2


async def test_marketplace_install_applies_components_per_scope(rt, cfg, tmp_path):
    mk = cfg.workspace / "market"
    make_marketplace(mk)
    sc = rt.scope()
    out = await call(sc, "marketplace_add", source="market")
    assert "added marketplace 'acme'" in out and "toolbox" in out
    assert "has no plugin 'nope'" in await call(sc, "install_marketplace_plugin", plugin="nope@acme")

    out = await call(sc, "install_marketplace_plugin", plugin="toolbox@acme")  # project scope by default
    assert "installed (project) toolbox@acme" in out and "/toolbox:review" in out
    assert "lint-fix" in sc.skills.skills and "toolbox:review" in sc.commands and "reviewer" in sc.agents
    other_root = tmp_path / "other"
    other_root.mkdir()
    other = rt.scope(rt.projects.ensure(other_root).id)
    assert "toolbox:review" not in other.commands and "lint-fix" not in other.skills.skills  # project-scoped
    cmd = await call(sc, "run_command", name="review", arguments="a.py perf")
    assert "Review a.py focusing on perf." in cmd

    # a global install reaches every project, and project hooks stay project-local
    await call(sc, "install_marketplace_plugin", plugin="inline@acme", scope="global")
    assert "inline:hello" in other.commands and await rt.expand_command(other.project.id, "/inline:hello World") == "Say hello to World"
    assert await rt.expand_command(sc.project.id, "/hello Bob") == "Say hello to Bob" and await rt.expand_command(sc.project.id, "/nope") is None
    assert sc.hooks.own_shell and not other.hooks.own_shell


async def test_plugin_hook_blocks_with_claude_payload(rt, cfg):
    mk = cfg.workspace / "market"
    make_marketplace(mk)
    sc = rt.scope()
    await call(sc, "marketplace_add", source="market")
    await call(sc, "install_marketplace_plugin", plugin="toolbox@acme")
    res = await sc.hooks.emit("pre_tool", {"tool": "write_file", "arguments": {"path": "a"}}, key="write_file")
    assert res.block and "blocked by guard" in res.reason
    assert not (await sc.hooks.emit("pre_tool", {"tool": "read_file", "arguments": {}}, key="read_file")).block  # matcher is Write|Edit


async def test_manage_enable_disable_uninstall_and_update(rt, cfg):
    make_marketplace(cfg.workspace / "market")
    sc = rt.scope()
    await call(sc, "marketplace_add", source="market")
    await call(sc, "install_marketplace_plugin", plugin="toolbox")  # bare name, unique across marketplaces
    assert "already installed" in await call(sc, "install_marketplace_plugin", plugin="toolbox@acme")
    await call(sc, "manage_marketplace_plugin", name="toolbox", action="disable")
    assert "toolbox:review" not in sc.commands and "lint-fix" not in sc.skills.skills
    await call(sc, "manage_marketplace_plugin", name="toolbox", action="enable")
    assert "toolbox:review" in sc.commands
    (cfg.workspace / "market/plugins/toolbox/commands/new.md").write_text("Brand new")
    assert "updated" in await call(sc, "manage_marketplace_plugin", name="toolbox", action="update")
    assert "toolbox:new" in sc.commands
    await call(sc, "manage_marketplace_plugin", name="toolbox", action="uninstall")
    assert not sc.commands and "toolbox" not in await call(sc, "marketplace_list", name="nonexistent")
    assert "ERROR" in await call(sc, "manage_marketplace_plugin", name="toolbox", action="enable")


async def test_bad_sources_and_escaping_marketplace_entries_are_refused(rt, cfg, tmp_path):
    make_marketplace(cfg.workspace / "market")
    sc = rt.scope()
    await call(sc, "marketplace_add", source="market")
    assert "outside the marketplace" in await call(sc, "install_marketplace_plugin", plugin="escape@acme")
    outside = tmp_path / "elsewhere"
    make_marketplace(outside)
    assert "outside the project" in await call(sc, "marketplace_add", source=str(outside))
    assert "ERROR" in await call(sc, "marketplace_add", source="not a source")
    assert "ERROR" in await call(sc, "install_marketplace_plugin", plugin="x", scope="everywhere")


async def test_direct_install_of_plugin_zip_with_all_components(rt, cfg):
    p = cfg.workspace / "bundle"
    make_marketplace(p)
    plugin_dir = p / "plugins/toolbox"
    zpath = cfg.workspace / "toolbox.plugin"
    with zipfile.ZipFile(zpath, "w") as z:
        for f in plugin_dir.rglob("*"):
            if f.is_file():
                info = zipfile.ZipInfo(f.relative_to(plugin_dir).as_posix())
                info.external_attr = (f.stat().st_mode & 0xFFFF) << 16
                z.writestr(info, f.read_bytes())
    sc = rt.scope()
    out = await call(sc, "install_marketplace_plugin", plugin="toolbox.plugin", scope="global")
    assert "toolbox@direct" in out and "toolbox:review" in sc.commands and "reviewer" in sc.agents
    guard = next(cfg.home.glob("cc-plugins/direct/toolbox/scripts/guard.sh"))
    assert guard.stat().st_mode & stat.S_IXUSR  # hook scripts stay executable
    assert (await sc.hooks.emit("pre_tool", {"tool": "edit_file", "arguments": {}}, key="edit_file")).block


async def test_plugin_agent_restricts_subagent_tools(rt, cfg):
    make_marketplace(cfg.workspace / "market")
    sc = rt.scope()
    await call(sc, "marketplace_add", source="market")
    await call(sc, "install_marketplace_plugin", plugin="toolbox")
    agent = rt.new_agent()
    assert "reviewer" in agent.plugin_agents
    assert "unknown agent" in await agent.registry.call("spawn_subagent", {"task": "x", "agent": "ghost"}, 30)


async def test_github_marketplace_and_remote_plugin_sources(rt, cfg, monkeypatch, tmp_path):
    """GitHub marketplaces are fetched as zips; entries may point at other repos or subfolders of one."""
    from cadence import ccplugins

    def zip_of(files: dict[str, str]) -> bytes:
        import io
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for name, body in files.items():
                z.writestr(name, body)
        return buf.getvalue()

    catalog = {"name": "hub", "plugins": [
        {"name": "sub", "source": {"source": "git-subdir", "url": "acme/mono", "path": "plugins/sub", "ref": "v1"}},
        {"name": "remote", "source": {"source": "github", "repo": "acme/remote"}}]}
    plugin_files = {"plugins/sub/.claude-plugin/plugin.json": json.dumps({"name": "sub"}), "plugins/sub/commands/go.md": "Go $ARGUMENTS",
                    "plugins/other/commands/x.md": "x"}
    urls: list[str] = []

    async def fake_download(url: str) -> bytes:
        urls.append(url)
        if url.endswith("acme/market/zip/HEAD"):
            return zip_of({"market-main/.claude-plugin/marketplace.json": json.dumps(catalog)})
        if url.endswith("acme/mono/zip/v1"):
            return zip_of({f"mono-v1/{k}": v for k, v in plugin_files.items()})
        if url.endswith("acme/remote/zip/HEAD"):
            return zip_of({"remote-main/commands/hi.md": "Hi", "remote-main/.claude-plugin/plugin.json": json.dumps({"name": "remote"})})
        raise ccplugins.PluginError("unexpected " + url)

    monkeypatch.setattr(ccplugins, "_download", fake_download)
    sc = rt.scope()
    assert "added marketplace 'hub'" in await call(sc, "marketplace_add", source="acme/market")
    out = await call(sc, "install_marketplace_plugin", plugin="sub@hub")
    assert "installed (project) sub@hub" in out and "sub:go" in sc.commands and "plugins/other" not in out
    assert not (cfg.home / "cc-plugins/hub/sub/plugins").exists()  # only the subfolder was kept
    await call(sc, "install_marketplace_plugin", plugin="remote@hub", scope="global")
    assert "remote:hi" in sc.commands
    assert any(u.endswith("acme/mono/zip/v1") for u in urls)
    assert "ERROR" in await call(sc, "marketplace_add", source="https://example.com/x.git;rm -rf")  # not a usable git/http source


async def test_command_inline_shell_runs_in_the_project(rt, cfg):
    mk = cfg.workspace / "market"
    make_marketplace(mk)
    (mk / "plugins/inline/cmds/status.md").write_text("---\ndescription: s\n---\nFiles: !`ls | head -3`\nBranch: !`echo main`\nNow review $ARGUMENTS")
    sc = rt.scope()
    (cfg.workspace / "marker.txt").write_text("x")
    await call(sc, "marketplace_add", source="market")
    await call(sc, "install_marketplace_plugin", plugin="inline@acme")
    text = await rt.expand_command(sc.project.id, "/inline:status the diff")
    assert "marker.txt" in text and "Branch: main" in text and text.endswith("Now review the diff") and "!`" not in text
    assert "Branch: main" in await call(sc, "run_command", name="inline:status")
