""".agents protocol: Cadence reads ~/.agents and <project>/.agents (skills, instructions, MCP, subagents, tasks, memories)."""

from __future__ import annotations

import json
import time
from pathlib import Path

from cadence import dotagents
from cadence.memory import MemoryStore
from cadence.schedule import ScheduleStore
from cadence.skills import SkillRegistry


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_frontmatter_is_simple_key_values_with_csv_or_json_lists():
    meta, body = dotagents.frontmatter("---\nid: a1\ntags: db, orm\nlist: [\"x\", \"y\"]\nenabled: false\nn: 60\n---\nBody here\n")
    assert meta["id"] == "a1" and meta["n"] == 60 and meta["enabled"] is False and body == "Body here"
    assert dotagents.as_list(meta["tags"]) == ["db", "orm"] and dotagents.as_list(meta["list"]) == ["x", "y"]
    # not valid YAML (a bare colon in the value): the line format still reads it
    meta, _ = dotagents.frontmatter("---\nname: Review: strict\ntags: [a, b\n---\nx")
    assert meta["name"] == "Review: strict"


def test_lowercase_skill_md_loads_with_id_as_its_name(tmp_path):
    root = tmp_path / "skills"
    write(root / "code-review" / "skill.md", "---\nid: code-review\nname: Code Review Expert\ndescription: Thorough code review\nenabled: true\n---\nReview for security.\n")
    write(root / "off" / "skill.md", "---\nid: off\ndescription: hidden\nenabled: false\n---\nx\n")
    write(root / "classic" / "SKILL.md", "---\nname: classic\ndescription: an Agent Skill\n---\nbody\n")
    reg = SkillRegistry([root])
    reg.scan()
    assert set(reg.skills) == {"code-review", "classic"}
    assert reg.get("code-review").body == "Review for security." and reg.get("code-review").meta["name"] == "Code Review Expert"


def test_mcp_json_layers_with_the_workspace_winning(tmp_path):
    g, ws = tmp_path / "g", tmp_path / "proj"
    write(g / "mcp.json", json.dumps({"mcpServers": {"fs": {"command": "npx", "args": ["a"]},
                                                      "gh": {"url": "https://x", "transport": "streamable-http"}}}))
    write(ws / ".agents" / "mcp.json", json.dumps({"mcpServers": {"fs": {"command": "uvx", "args": ["b"]}}}))
    warnings: list[str] = []
    servers = dotagents.mcp_servers(g, ws, warnings)
    assert [(s.name, s.command, s.args) for s in servers] == [("fs", "uvx", ["b"])]
    assert any("gh" in w for w in warnings)


def test_tasks_become_schedules_and_follow_their_files(tmp_path):
    store = ScheduleStore(tmp_path / "s.json")
    folder = tmp_path / ".agents"
    f = write(folder / "tasks" / "daily-review" / "task.md",
              "---\nkind: task\nid: daily-review\nname: Daily Review\nintervalMinutes: 60\nenabled: true\nrunOnStartup: true\n---\nReview open PRs.\n")
    now = time.time()
    assert dotagents.sync_tasks(store, dotagents.task_defs(folder, "global"), now)["added"] == 1
    [s] = store.all()
    assert (s.title, s.when, s.action, s.prompt) == ("Daily Review", "every 60m", "task", "Review open PRs.")
    assert s.next_run <= now  # runOnStartup
    assert dotagents.sync_tasks(store, dotagents.task_defs(folder, "global"), now) == {"added": 0, "updated": 0, "removed": 0}
    f.write_text(f.read_text().replace("60", "120"))
    assert dotagents.sync_tasks(store, dotagents.task_defs(folder, "global"), now)["updated"] == 1
    assert store.all()[0].when == "every 120m"
    f.write_text(f.read_text().replace("enabled: true", "enabled: false"))
    assert dotagents.sync_tasks(store, dotagents.task_defs(folder, "global"), now)["removed"] == 1 and store.all() == []


def test_memories_are_imported_updated_and_removed(tmp_path):
    mem = MemoryStore(tmp_path / "m.jsonl")
    folder = tmp_path / ".agents"
    f = write(folder / "memories" / "arch.md",
              "---\nid: arch_001\ntitle: Database Architecture\ncontent: PostgreSQL with Drizzle ORM\nimportance: high\ntags: database, orm\n---\nChosen for relational integrity.\n")
    write(folder / "memories" / "howto.md", "---\nid: h1\nkind: procedural\n---\nRun the migrations before deploying.\n")
    assert dotagents.sync_memories(mem, dotagents.memory_defs(folder, "global"), {"global"})["added"] == 2
    arch = next(m for m in mem.all() if "Drizzle" in m.text)
    assert arch.kind == "semantic" and "agents:global:arch_001" in arch.tags and "importance:high" in arch.tags
    assert next(m for m in mem.all() if "migrations" in m.text).kind == "procedural"
    f.write_text(f.read_text().replace("Drizzle", "Prisma"))
    assert dotagents.sync_memories(mem, dotagents.memory_defs(folder, "global"), {"global"})["updated"] == 1
    assert mem.get(arch.id).text.startswith("Database Architecture: PostgreSQL with Prisma")
    f.unlink()
    assert dotagents.sync_memories(mem, dotagents.memory_defs(folder, "global"), {"global"})["removed"] == 1
    assert mem.get(arch.id) is None


async def test_runtime_reads_both_layers(cfg, make_router):
    from cadence.runtime import Runtime

    g = cfg.agents_dir
    write(g / "agents.md", "---\nkind: agents\n---\nGLOBAL-GUIDE: answer briefly.\n")
    write(g / "skills" / "deploy" / "skill.md", "---\nid: deploy\ndescription: Our deployment workflow\n---\n1. test\n")
    write(g / "agents" / "reviewer" / "agent.md", "---\nid: reviewer\ndescription: global reviewer\n---\nGlobal prompt.\n")
    write(g / "tasks" / "tidy" / "task.md", "---\nid: tidy\nname: Tidy downloads\nintervalMinutes: 1440\n---\nTidy ~/Downloads.\n")
    ws = cfg.workspace / ".agents"
    write(ws / "system-prompt.md", "PROJECT-PROMPT: use pnpm.\n")
    write(ws / "agents" / "reviewer" / "agent.md", "---\nid: reviewer\ndescription: project reviewer\n---\nProject prompt.\n")
    write(ws / "memories" / "stack.md", "---\nid: stack\ntitle: Stack\ncontent: Vite and React\n---\n")
    cfg.dotagents = "both"
    rt = await Runtime(cfg, router=make_router(), memory=MemoryStore(cfg.state_dir / "m.jsonl")).start()
    try:
        agent = rt.new_agent()
        prompt = agent.system_prompt()
        assert "GLOBAL-GUIDE" in prompt and "PROJECT-PROMPT" in prompt
        assert prompt.index("GLOBAL-GUIDE") < prompt.index("PROJECT-PROMPT")
        assert "deploy" in agent.skills.skills
        assert agent.plugin_agents["reviewer"].description == "project reviewer"  # the workspace wins
        [s] = [s for s in rt.schedules.all() if s.source.startswith(".agents:")]
        assert s.title == "Tidy downloads" and s.project == "" and s.when == "every 1440m"
        stack = [m for m in rt.memory.all() if "Vite and React" in m.text]
        assert stack and stack[0].project == rt.default_project.id
    finally:
        await rt.close()


async def test_off_by_default_and_each_layer_is_optional(cfg, make_router):
    from cadence.runtime import Runtime

    assert cfg.dotagents_mode == "off"
    write(cfg.agents_dir / "agents.md", "GLOBAL-GUIDE\n")
    write(cfg.agents_dir / "tasks" / "t" / "task.md", "---\nintervalMinutes: 5\n---\ndo it\n")
    write(cfg.workspace / ".agents" / "agents.md", "PROJECT-GUIDE\n")
    write(cfg.workspace / ".agents" / "skills" / "p" / "skill.md", "---\ndescription: project skill\n---\nx\n")
    rt = await Runtime(cfg, router=make_router(), memory=MemoryStore(cfg.state_dir / "m.jsonl")).start()
    try:
        def seen():
            a = rt.new_agent()
            p = a.system_prompt()
            return ("GLOBAL-GUIDE" in p, "PROJECT-GUIDE" in p, "p" in a.skills.skills,
                    bool([s for s in rt.schedules.all() if s.source.startswith(".agents:")]))

        assert seen() == (False, False, False, False)
        await rt.apply_settings({"dotagents": "project"})
        assert seen() == (False, True, True, False)
        await rt.apply_settings({"dotagents": "global"})
        assert seen() == (True, False, False, True)
        await rt.apply_settings({"dotagents": "off"})  # switching a layer off removes what it scheduled
        assert seen() == (False, False, False, False)
    finally:
        await rt.close()


def test_old_boolean_setting_still_reads(cfg):
    cfg.dotagents = True
    assert cfg.dotagents_mode == "both"
    cfg.dotagents = False
    assert cfg.dotagents_mode == "off"
