"""The agent creating, updating and installing its own skills and plugins, globally and per project."""

from __future__ import annotations

import pytest

from cadence.runtime import Runtime

PLUGIN = '''
def register(api):
    @api.tool("{tool}", "says hi", {{"type": "object", "properties": {{}}}}, read_only=True)
    def hi(args):
        return "hi from {tool}"

    @api.on("pre_tool", "*")
    def hook(payload):
        return None
'''


@pytest.fixture
async def rt(cfg, make_router):
    runtime = Runtime(cfg, router=make_router())
    await runtime.start()
    yield runtime
    await runtime.close()


async def call(scope, tool, /, **args):
    return await scope.registry.call(tool, args, 30)


async def test_create_and_update_skill_in_project_and_global(rt, cfg):
    sc = rt.scope()
    out = await call(sc, "create_skill", name="api-tests", description="When testing the API", body="Run pytest -q", files={"references/notes.md": "n"})
    assert "created project skill" in out and (cfg.workspace / ".cadence/skills/api-tests/references/notes.md").is_file()
    assert "api-tests" in sc.skills.skills  # available immediately
    out = await call(sc, "create_skill", name="style", description="House style", body="Tabs", scope="global")
    assert (cfg.home / "skills/style/SKILL.md").is_file() and "style" in sc.skills.skills
    assert "already exists" in await call(sc, "create_skill", name="style", description="x", body="y", scope="global")
    out = await call(sc, "update_skill", name="api-tests", body="Run pytest -q -x", files={"scripts/run.sh": "echo hi"}, delete_files=["references/notes.md"])
    assert out.startswith("updated project skill") and sc.skills.skills["api-tests"].body.strip() == "Run pytest -q -x"
    assert (cfg.workspace / ".cadence/skills/api-tests/scripts/run.sh").is_file()
    assert not (cfg.workspace / ".cadence/skills/api-tests/references/notes.md").exists()
    assert "updated global skill" in await call(sc, "update_skill", name="style", description="Global house style")
    assert "unsafe path" in await call(sc, "update_skill", name="style", files={"../../evil": "x"})
    assert "ERROR" in await call(sc, "create_skill", name="Bad Name", description="x", body="y")
    assert "deleted" in await call(sc, "delete_skill", name="style", scope="global") and "style" not in sc.skills.skills


async def test_install_skill_from_project_folder(rt, cfg):
    src = cfg.workspace / "vendor" / "lint-fix"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text("---\nname: lint-fix\ndescription: Fix lint\n---\nRun ruff\n")
    out = await call(rt.scope(), "install_skill", source="vendor/lint-fix", scope="global")
    assert "installed global skill" in out and "lint-fix" in rt.scope().skills.skills
    assert "ERROR" in await call(rt.scope(), "install_skill", source="vendor/missing")


async def test_project_plugin_is_loaded_only_in_that_project(rt, cfg, tmp_path):
    other_root = tmp_path / "other"
    other_root.mkdir()
    other = rt.scope(rt.projects.ensure(other_root).id)
    sc = rt.scope()
    out = await call(sc, "write_plugin", name="proj_hi", source=PLUGIN.format(tool="proj_hi"))
    assert "Loaded" in out and sc.registry.get("proj_hi") and (cfg.workspace / ".cadence/plugins/proj_hi.py").is_file()
    assert other.registry.get("proj_hi") is None
    assert "hi from proj_hi" == await call(sc, "proj_hi")
    assert sc.hooks.count() > rt.hooks.count() and other.hooks.count() == rt.hooks.count()  # its hook is project-local


async def test_global_plugin_reaches_every_project_and_can_be_updated_and_removed(rt, cfg, tmp_path):
    other_root = tmp_path / "other2"
    other_root.mkdir()
    other = rt.scope(rt.projects.ensure(other_root).id)
    sc = rt.scope()
    await call(sc, "write_plugin", name="shared", source=PLUGIN.format(tool="shared_hi"), scope="global")
    assert sc.registry.get("shared_hi") and other.registry.get("shared_hi")
    await call(sc, "write_plugin", name="shared", source=PLUGIN.format(tool="shared_wave"), scope="global")
    assert other.registry.get("shared_wave") and not other.registry.get("shared_hi")
    assert "shared_wave" in await call(sc, "read_plugin", name="shared", scope="global")
    assert "global:" in await call(sc, "list_extensions") and "shared" in await call(sc, "list_extensions")
    await call(sc, "remove_plugin", name="shared", scope="global")
    assert not other.registry.get("shared_wave") and not (cfg.home / "plugins/shared.py").exists()


async def test_bad_plugin_is_rejected_or_reported(rt, cfg):
    sc = rt.scope()
    assert "syntax error" in await call(sc, "write_plugin", name="broken", source="def register(api) nope")
    assert "register(api)" in await call(sc, "write_plugin", name="norg", source="x = 1")
    assert not (cfg.workspace / ".cadence/plugins/broken.py").exists()
    out = await call(sc, "write_plugin", name="boom", source="def register(api):\n    raise RuntimeError('no')\n")
    assert "NOT loaded" in out and "RuntimeError" in out
    assert "ERROR" in await call(sc, "write_plugin", name="../x", source=PLUGIN.format(tool="t"))


async def test_install_plugin_from_project_file_and_package(rt, cfg):
    sc = rt.scope()
    (cfg.workspace / "get").mkdir()
    (cfg.workspace / "get" / "one.py").write_text(PLUGIN.format(tool="one_tool"))
    assert "Loaded" in await call(sc, "install_plugin", source="get/one.py")
    assert sc.registry.get("one_tool") and (cfg.workspace / ".cadence/plugins/one.py").is_file()
    assert "already exists" in await call(sc, "install_plugin", source="get/one.py")
    pkg = cfg.workspace / "get" / "pkgplug"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(PLUGIN.format(tool="pkg_tool"))
    (pkg / "helper.py").write_text("X = 1\n")
    assert "Loaded" in await call(sc, "install_plugin", source="get/pkgplug", scope="global")
    assert sc.registry.get("pkg_tool") and (cfg.home / "plugins/pkgplug/helper.py").is_file()
    assert "not a plain package spec" in await call(sc, "install_plugin", source="get/one.py", overwrite=True, requirements=["--index-url=http://evil"])


async def test_disabled_by_config(cfg, make_router):
    cfg.self_extend = False
    runtime = Runtime(cfg, router=make_router())
    await runtime.start()
    try:
        assert runtime.scope().registry.get("create_skill") is None
    finally:
        await runtime.close()


async def test_claude_code_plugin_bundle_installs_its_skills(rt, cfg):
    import zipfile
    bundle = cfg.workspace / "suite.plugin"
    with zipfile.ZipFile(bundle, "w") as z:
        z.writestr(".claude-plugin/plugin.json", '{"name": "suite"}')
        z.writestr("skills/plan-set/SKILL.md", "---\nname: plan-set\ndescription: Draw plans\n---\nDo it\n")
        z.writestr("skills/plan-set/template/body.html", "<p>x</p>")
        z.writestr("skills/setup/SKILL.md", "---\nname: setup\ndescription: Set up\n---\nSetup\n")
    sc = rt.scope()
    out = await call(sc, "install_skill", source="suite.plugin", scope="global")
    assert "plan-set" in out and "setup" in out and (cfg.home / "skills/plan-set/template/body.html").is_file()
    out = await call(sc, "install_plugin", source="suite.plugin", overwrite=True)  # install_plugin routes skill bundles too
    assert "Claude Code-style plugin" in out and "plan-set" in sc.skills.skills
