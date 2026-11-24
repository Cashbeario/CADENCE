"""The partnership layer: profile, environment, schedules, check-ins, growth and trust."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import time
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from cadence.environment import Environment, survey
from cadence.growth import Growth, areas_from_tools, tools_used
from cadence.llm import Completion
from cadence.memory import MemoryStore
from cadence.profile import Profile
from cadence.reflect import reflect
from cadence.ideas import IdeaStore
from cadence.runtime import Runtime
from cadence.schedule import ScheduleError, ScheduleStore, describe, next_after, parse
from cadence.tasks import Task, TaskStore
from cadence.tools import Tool, _schema
from cadence.trust import Trust, classify, classify_shell
from cadence.web.server import build_app

from conftest import ScriptedLLM, tool_call

ORIGIN = {"Origin": "http://127.0.0.1"}


@pytest.fixture
async def rt(cfg, make_router):
    runtime = Runtime(cfg, router=make_router(), memory=MemoryStore(cfg.state_dir / "m.jsonl"))
    await runtime.start()
    yield runtime
    await runtime.close()


def at(y, mo, d, h=0, mi=0) -> float:
    return dt.datetime(y, mo, d, h, mi).timestamp()


# ─────────────────────────────────────────────────────────────── schedule
def test_schedule_formats_and_next_times():
    thu = at(2026, 11, 19, 10, 0)  # a Thursday
    assert next_after(parse("daily 08:30"), thu) == at(2026, 11, 20, 8, 30)
    assert next_after(parse("every day at 18:00"), thu) == at(2026, 11, 19, 18, 0)
    assert next_after(parse("weekdays 09:00"), at(2026, 11, 20, 10)) == at(2026, 11, 23, 9)  # Fri → Mon
    assert next_after(parse("weekends 10:00"), thu) == at(2026, 11, 21, 10)
    assert next_after(parse("mon,wed,fri 18:00"), thu) == at(2026, 11, 20, 18)
    assert next_after(parse("weekly mon 9am"), thu) == at(2026, 11, 23, 9)
    assert next_after(parse("monthly 31 09:00"), at(2026, 11, 19)) == at(2026, 11, 30, 9)  # clamped to November
    assert next_after(parse("every 2h"), thu + 1, thu) == thu + 7200
    assert next_after(parse("in 20m"), thu, thu) == thu + 1200
    assert next_after(parse("2026-12-01 09:00"), thu) == at(2026, 12, 1, 9)
    assert next_after(parse("2026-01-01 09:00"), thu) == 0.0  # in the past
    assert describe(parse("weekdays 09:00")) == "weekdays at 09:00" and describe(parse("every 2h")) == "every 2 hours"
    for bad in ("", "sometimes", "every 10s", "daily 25:00", "monthly 40 09:00"):
        with pytest.raises(ScheduleError):
            parse(bad)


def test_due_schedules_fire_once_and_recurring_ones_advance(tmp_path):
    store = ScheduleStore(tmp_path / "s.json")
    now = time.time()
    once = store.create("call mum", "in 5m", now=now)
    daily = store.create("standup", "every 1d", "task", prompt="summarise", now=now)
    assert store.due(now) == []
    fired = store.due(now + 400)
    assert [s.id for s in fired] == [once.id]
    assert not store.get(once.id).enabled and store.get(once.id).runs == 1
    fired = store.due(now + 86400 + 1)
    assert [s.id for s in fired] == [daily.id] and store.get(daily.id).next_run == pytest.approx(now + 2 * 86400)
    with pytest.raises(ScheduleError):
        store.create("past", "2020-01-01 09:00")


# ──────────────────────────────────────────────────────────────── profile
def test_profile_dedups_confirms_and_answers(tmp_path):
    p = Profile(tmp_path)
    f, new = p.note("Prefers short answers without bullet points", "communication")
    assert new and f.confidence == "tentative"
    f2, new = p.note("prefers short answers without bullet points", "communication")
    assert not new and f2.id == f.id and f2.evidence == 2
    p.note("Prefers short answers, no bullet points at all", "communication", confidence="confirmed", source="user")
    assert p.facts.get(f.id).confidence == "confirmed" and len(p.facts) == 1
    q, new = p.ask("Which city do you live in?", "for weather and travel")
    assert new and not p.ask("Which city do you live in?")[1]
    fact = p.answer(q.id, "Lisbon")
    assert fact.confidence == "confirmed" and "Lisbon" in fact.text and not p.open_questions()
    p.note("Never email my boss without asking", "boundaries")
    text = p.render()
    assert text.index("Boundaries:") < text.index("Communication:") and "(unconfirmed)" in text


def test_environment_survey_notes_and_render(tmp_path):
    (tmp_path / "Documents").mkdir()
    (tmp_path / "Documents" / "a.txt").write_text("x")
    facts = survey(tmp_path)
    assert facts["user_dirs"] == {"Documents": 1} and isinstance(facts["programs"], list)
    env = Environment(tmp_path / "state", user_home=tmp_path)
    env.refresh()
    n, new = env.note("Photos sync to ~/Pictures/phone", "places")
    assert new and not env.note("photos sync to ~/Pictures/phone", "places")[1]
    out = env.render(["gmail"])
    assert "~/Documents (1)" in out and "gmail" in out and "Photos sync" in out
    assert Environment(tmp_path / "state").facts["user_dirs"] == {"Documents": 1}  # survey persisted


# ───────────────────────────────────────────────────────────────── growth
def test_growth_levels_and_areas(tmp_path):
    g = Growth(tmp_path)
    for _ in range(6):
        g.record(["web research"], "done", "find flights")
    for _ in range(4):
        g.record(["email triage"], "failed", "sort inbox")
    caps = {c.area: c for c in g.all()}
    assert caps["web research"].level == "strong" and caps["email triage"].level == "struggling"
    assert caps["email triage"].streak == -4 and [c.area for c in g.struggling()] == ["email triage"]
    g.feedback(["email triage"], True, "much better")
    assert g.caps.get("email triage").praise == 1
    assert "Strong: web research (6/6)" in g.render() and "Struggling" in g.render()
    assert areas_from_tools(["edit_file", "mcp__gmail__send", "browser_open"], code_project=True) == \
        {"files", "gmail", "web research", "coding"}
    msgs = [{"role": "assistant", "tool_calls": [{"function": {"name": "load_skill", "arguments": '{"name": "pdf"}'}}]}]
    skills: set[str] = set()
    assert tools_used(msgs, skills) == ["load_skill"] and skills == {"pdf"}


# ────────────────────────────────────────────────────────────────── trust
def test_risk_classification():
    assert classify_shell("ls -la")[0] == "shell"
    assert classify_shell("rm -rf build dist")[0] == "shell"
    assert classify_shell("rm notes.txt")[0] == "shell"
    assert classify_shell("rm -rf ~/photos")[0] == "irreversible"
    assert classify_shell("rm -r src")[0] == "irreversible"
    assert classify_shell("git push origin main")[0] == "outbound"
    assert classify_shell("sudo apt install x")[0] == "irreversible"
    assert classify_shell("curl -X POST https://x")[0] == "outbound"
    assert classify("mcp__gmail__send_message", {})[0] == "outbound"
    assert classify("mcp__gmail__search_threads", {})[0] == "read"
    assert classify("mcp__bank__make_payment", {})[0] == "irreversible"
    assert classify("mcp__x__do_thing", {})[0] == "outbound"  # unknown external action: ask
    assert classify("write_file", {})[0] == "local" and classify("browser_open", {})[0] == "web"
    assert classify("install_skill", {})[0] == "irreversible"
    assert classify("delete_skill", {"scope": "project"})[0] == "local"
    assert classify("anything", {}, read_only=True)[0] == "read"


async def test_trust_modes_earning_and_background_requests(tmp_path):
    settings = {"mode": "balanced", "earn_after": 2, "tools": {}}
    events = []

    async def publish(m):
        events.append(m)

    trust = Trust(tmp_path, lambda: settings, publish)
    common = dict(args={}, read_only=False, source="mcp:gmail", agent="a", project="p", session="s")
    assert (await trust.check(tool="write_file", interactive=False, **{**common, "source": ""})).allow
    # background: filed, refused with an explanation
    d = await trust.check(tool="mcp__gmail__send_message", interactive=False, task="t1", **common)
    assert not d.allow and "NEEDS APPROVAL" in d.message and trust.pending()[0].task == "t1"
    await trust.resolve(trust.pending()[0].id, True)
    assert (await trust.check(tool="mcp__gmail__send_message", interactive=False, **common)).allow  # one-time pass
    # interactive: waits for the answer
    pending = asyncio.create_task(trust.check(tool="mcp__gmail__send_message", interactive=True, **common))
    await asyncio.sleep(0.01)
    await trust.resolve(trust.pending()[0].id, True)
    assert (await pending).allow
    assert trust.earned("mcp__gmail__send_message")  # approved twice: earned
    assert (await trust.check(tool="mcp__gmail__send_message", interactive=False, **common)).allow
    # irreversible is never earned; deny overrides everything
    assert trust.needs("mcp__bank__make_payment", "irreversible") == "ask"
    settings["tools"] = {"mcp__gmail__send_message": "deny"}
    assert "does not allow" in (await trust.check(tool="mcp__gmail__send_message", interactive=False, **common)).message
    settings["mode"] = "cautious"
    assert trust.needs("bash", "shell") == "ask"
    assert any(e["kind"] == "approval" for e in events)


async def test_terminal_style_asker_answers_inline(tmp_path):
    trust = Trust(tmp_path, lambda: {"mode": "balanced"})

    async def no(_req):
        return False

    d = await trust.check(tool="mcp__x__post", args={}, read_only=False, source="mcp:x", agent="a", project="p", session="s",
                          interactive=True, asker=no)
    assert not d.allow and "declined" in d.message and trust.ledger["mcp__x__post"]["denied"] == 1


# ──────────────────────────────────────────────────────────────── runtime
async def test_home_space_and_prompt_sections(rt, cfg):
    home = rt.home_project
    assert home.is_home and Path(home.path) == (cfg.home / "home").resolve() and Path(home.path).is_dir()
    assert rt.default_project.id != home.id  # launched from a project folder: that stays the default
    rt.profile.note("Lives in Lisbon", "identity", confidence="confirmed")
    rt.environment.note("The NAS is at 192.168.1.20", "devices")
    rt.schedules.create("water plants", "daily 19:00")
    prompt = rt.new_agent("x", home.id).system_prompt()
    assert "personal assistant" in prompt and "## Space: Home" in prompt and "Lives in Lisbon" in prompt
    assert "NAS is at" in prompt and "water plants" in prompt and "Working on code" not in prompt
    (cfg.workspace / "pyproject.toml").write_text("[project]\n")
    assert "Working on code in this project" in rt.new_agent("y").system_prompt()


async def test_launching_from_the_home_folder_uses_the_home_space(cfg, make_router):
    cfg.workspace = Path.home().resolve()
    runtime = Runtime(cfg, router=make_router(), memory=MemoryStore(cfg.state_dir / "m.jsonl"))
    assert runtime.default_project.is_home
    await runtime.close()


async def test_partner_tools_record_and_schedule(rt):
    sc = rt.scope()
    out = await sc.registry.call("profile_note", {"text": "Has two cats", "section": "people", "user_said": True}, 10)
    assert "confirmed" in out and rt.profile.facts.all()[0].text == "Has two cats"
    assert "noted" in await sc.registry.call("env_note", {"text": "Uses Firefox", "section": "tools"}, 10)
    assert "saved" in await sc.registry.call("ask_later", {"question": "What do you do for work?"}, 10)
    out = await sc.registry.call("schedule_add", {"title": "stretch", "when": "every 2h"}, 10)
    assert "scheduled reminder" in out
    assert "ERROR" in await sc.registry.call("schedule_add", {"title": "x", "when": "whenever"}, 10)
    assert "stretch" in await sc.registry.call("schedule_list", {}, 10)


async def test_schedules_fire_reminders_tasks_and_checkins(rt):
    said = []

    async def notify(kind, msg):
        said.append((kind, msg))

    now = time.time()
    rt.schedules.create("drink water", "in 1m", now=now - 120)
    rt.schedules.create("tidy downloads", "in 1m", "task", prompt="sort ~/Downloads", now=now - 120)
    rt.schedules.create("morning", "in 1m", "checkin", now=now - 120)
    rt.router.big.script.append(Completion(content="**Done**\n- nothing yet"))
    fired = await rt.fire_schedules(notify)
    assert fired == 3
    assert ("reminder", "⏰ drink water") in said
    task = next(t for t in rt.tasks.all() if t.source == "schedule")
    assert task.title == "tidy downloads" and task.project == rt.home_project.id
    assert rt.checkins.latest().text.startswith("**Done**") and any(k == "checkin" for k, _ in said)


async def test_system_checkin_schedule_follows_settings(rt):
    mine = [s for s in rt.schedules.all() if s.action == "checkin" and s.source == "system"]
    assert len(mine) == 1 and mine[0].when == "daily 08:30"
    await rt.apply_settings({"checkin": {"when": "weekdays 07:45"}})
    assert [s.when for s in rt.schedules.all() if s.source == "system"] == ["weekdays 07:45"]
    await rt.apply_settings({"checkin": {"enabled": False}})
    assert not any(s.enabled for s in rt.schedules.all() if s.source == "system")


async def test_finished_task_grows_capabilities_and_struggles_become_ideas(rt):
    for i in range(3):
        task = rt.tasks.add(Task(title=f"book a table {i}", status="failed",
                                 reflections=[{"verdict": "retry", "areas": ["restaurant booking"]}]))
        agent = rt.new_agent(f"task-{task.id}")
        agent.ctx.messages = [{"role": "assistant", "tool_calls": [{"function": {"name": "browser_open", "arguments": "{}"}}]}]
        await rt._task_finished(agent, task)
    cap = next(c for c in rt.growth.all() if c.area == "restaurant booking")
    assert cap.failures == 3 and cap.level == "struggling"
    assert "web research" in {c.area for c in rt.growth.all()}
    await rt.heartbeat_extras()
    idea = next(i for i in rt.ideas.all() if i.source == "growth" and "restaurant booking" in i.title)
    assert idea.project == rt.home_project.id
    await rt.heartbeat_extras()
    assert sum(1 for i in rt.ideas.all() if "restaurant booking" in i.title) == 1  # not repeated


async def test_reflection_learns_about_the_user_and_environment(cfg, make_router):
    reply = {"summary": "Planned a trip to Porto.", "facts": [], "lessons": [],
             "user": [{"section": "preferences", "text": "Prefers trains over planes"}],
             "environment": [{"section": "places", "text": "Travel documents live in ~/Documents/travel"}],
             "questions": [{"text": "Do you have a rail card?", "why": "cheaper tickets"}], "ideas": []}
    router = make_router(small_script=[Completion(content=json.dumps(reply))])
    profile, env = Profile(cfg.state_dir), Environment(cfg.state_dir)
    done = await reflect(router, MemoryStore(cfg.state_dir / "m.jsonl"), IdeaStore(cfg.state_dir / "i.json"),
                         TaskStore(cfg.state_dir / "t.json"), project="p", log_text="USER: plan Porto\n" * 10,
                         profile=profile, environment=env)
    assert done["learned"] == 2 and done["questions"] == 1
    assert profile.facts.all()[0].confidence == "tentative" and env.notes.all()[0].section == "places"


async def test_background_agent_files_approval_and_task_resumes_when_approved(rt):
    sent = []

    async def send(args):
        sent.append(args)
        return "sent"

    rt.registry.register(Tool("mcp__mail__send_email", "send", _schema({"to": {"type": "string"}}, ["to"]), send, source="mcp:mail"))
    task = rt.tasks.add(Task(title="email the landlord"))
    agent = rt.new_agent("task-x")
    agent.task_id = task.id
    rt.router.big.script[:] = [tool_call("mcp__mail__send_email", to="landlord@example.com"), Completion(content="awaiting approval")]
    events = [e async for e in agent.run("email the landlord")]
    result = next(e for e in events if e.type == "tool_result").data["result"]
    assert result.startswith("NEEDS APPROVAL") and not sent
    req = rt.trust.pending()[0]
    assert req.task == task.id and req.arguments == {"to": "landlord@example.com"}
    rt.tasks.update(task, status="blocked")
    await rt.resolve_approval(req.id, True)
    assert rt.tasks.get(task.id).status == "pending"
    assert await rt.registry.call("mcp__mail__send_email", {"to": "x"}, 5) == "sent"  # (direct calls are not gated)


async def test_always_allow_sets_the_tool_policy(rt):
    rt.registry.register(Tool("mcp__chat__post_message", "post", _schema({}, []), lambda a: asyncio.sleep(0, "ok"), source="mcp:chat"))
    agent = rt.new_agent("task-y")
    rt.router.big.script[:] = [tool_call("mcp__chat__post_message"), Completion(content="done")]
    [e async for e in agent.run("post it")]
    await rt.resolve_approval(rt.trust.pending()[0].id, True, always=True)
    assert rt.cfg.trust["tools"]["mcp__chat__post_message"] == "auto"
    assert rt.trust.needs("mcp__chat__post_message", "outbound") == "auto"


# ──────────────────────────────────────────────────────────────────── web
async def test_partner_api(cfg, make_router):
    rt = await Runtime(cfg, router=make_router(), memory=MemoryStore(cfg.state_dir / "m.jsonl")).start()
    client = TestClient(TestServer(build_app(rt)))
    await client.start_server()
    try:
        f = await (await client.post("/api/profile", json={"text": "Vegetarian", "section": "preferences"}, headers=ORIGIN)).json()
        assert f["confidence"] == "confirmed"
        q = await (await client.post("/api/questions", json={"text": "Favourite cuisine?"}, headers=ORIGIN)).json()
        assert (await client.post(f"/api/questions/{q['id']}/answer", json={"answer": "Thai"}, headers=ORIGIN)).status == 200
        s = await (await client.post("/api/schedules", json={"title": "bins", "when": "weekly tue 19:00"}, headers=ORIGIN)).json()
        assert s["describe"] == "Tue at 19:00"
        assert (await client.post("/api/schedules", json={"title": "x", "when": "nope"}, headers=ORIGIN)).status == 400
        assert (await client.patch(f"/api/schedules/{s['id']}", json={"enabled": False}, headers=ORIGIN)).status == 200
        data = await (await client.get("/api/partner")).json()
        assert {p["text"] for p in data["profile"]} >= {"Vegetarian"} and data["questions"] == []
        assert any(x["title"] == "bins" and not x["enabled"] for x in data["schedules"])
        assert data["trust"]["mode"] == "balanced" and data["home"] == rt.home_project.id
        assert (await client.patch("/api/settings", json={"trust": {"mode": "reckless"}}, headers=ORIGIN)).status == 400
        st = await (await client.patch("/api/settings", json={"trust": {"mode": "autonomous"}, "checkin": {"when": "daily 07:00"}},
                                        headers=ORIGIN)).json()
        assert st["trust"]["mode"] == "autonomous" and st["checkin"]["when"] == "daily 07:00"
        projects = await (await client.get("/api/projects")).json()
        home = next(p for p in projects if p["is_home"])
        assert (await client.delete(f"/api/projects/{home['id']}", headers=ORIGIN)).status == 409
        task = rt.tasks.add(Task(title="t", status="done"))
        fb = await (await client.post("/api/feedback", json={"task": task.id, "good": False, "note": "too slow"}, headers=ORIGIN)).json()
        assert "conversation" in fb["areas"] and any("too slow" in m.text for m in rt.memory.recent(5))
    finally:
        await client.close()
        await rt.close()
