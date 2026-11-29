"""The self-improvement loop: balanced recall, outcome feedback on recalled memories, and dreaming."""

from __future__ import annotations

import json
import time

from cadence.dream import Dreamer
from cadence.ideas import IdeaStore
from cadence.llm import Completion
from cadence.memory import MemoryStore
from cadence.tasks import Task


def test_usage_counters_survive_a_restart(tmp_path):
    path = tmp_path / "m.jsonl"
    mem = MemoryStore(path)
    a = mem.add("procedural", "Run the tests before committing changes")
    mem.search("tests committing")
    mem.reinforce({a.id}, success=True)
    mem.reinforce({a.id}, success=False)
    again = MemoryStore(path).get(a.id)
    assert again is not None and again.hits == 1 and again.last_used > 0
    assert (again.helped, again.hurt) == (1, 1)


def test_loads_old_rows_and_ignores_unknown_fields(tmp_path):
    path = tmp_path / "m.jsonl"
    path.write_text(json.dumps({"kind": "semantic", "text": "old fact", "id": "x1", "future_field": 3}) + "\n")
    mem = MemoryStore(path)
    assert mem.get("x1").text == "old fact" and mem.get("x1").helped == 0


def test_episodic_memories_are_never_credited(tmp_path):
    mem = MemoryStore(tmp_path / "m.jsonl")
    e = mem.add("episodic", "Booked the dentist appointment for Tuesday")
    assert mem.reinforce({e.id}, success=True) == 0


async def test_recall_gives_every_kind_a_seat(tmp_path):
    mem = MemoryStore(tmp_path / "m.jsonl")
    for i in range(8):  # lots of strongly matching episodes that would crowd out everything else
        mem.add("episodic", f"Episode {i}: garden watering schedule garden watering plants number{i}")
    fact = mem.add("semantic", "The garden has tomatoes and basil")
    howto = mem.add("procedural", "Water the garden early in the morning")
    got = await mem.arecall("garden watering")
    assert fact in got and howto in got
    assert sum(m.kind == "episodic" for m in got) <= 6


async def test_proven_memory_outranks_an_equal_but_doubtful_one(tmp_path):
    mem = MemoryStore(tmp_path / "m.jsonl")
    bad = mem.add("procedural", "For invoices use template alpha")
    good = mem.add("procedural", "For invoices use template beta")
    mem.reinforce({good.id}, success=True)
    mem.reinforce({good.id}, success=True)
    mem.reinforce({bad.id}, success=False)
    assert mem.search("invoices template", k=1, touch=False) == [good]


async def test_task_outcome_credits_what_was_recalled(cfg, make_router):
    from test_tasks import make_runner, reflection

    router = make_router(big_script=[Completion(content="done it"), reflection("done")])
    runner, store, memory = make_runner(cfg, router)
    lesson = memory.add("procedural", "When renaming photos keep the original date in the name")
    unrelated = memory.add("procedural", "Pay the electricity bill before the 5th")
    task = await runner.run(store.add(Task(title="rename holiday photos with date")))
    assert task.status == "done"
    assert memory.get(lesson.id).helped == 1
    assert memory.get(unrelated.id).helped == 0  # not recalled, so not credited
    # the first agent message is the system prompt: recalled memories appear labelled by kind
    assert "(how-to) When renaming photos" in router.big.calls[0][0]["content"]


def _dreamer(tmp_path, router, mem, ideas, **kw):
    return Dreamer(router, mem, ideas, tmp_path / "state", **kw)


async def test_dream_merges_rewrites_retires_and_learns(tmp_path, make_router):
    mem = MemoryStore(tmp_path / "m.jsonl")
    ideas = IdeaStore(tmp_path / "ideas.json")
    a = mem.add("procedural", "Send the weekly report on Friday afternoon", project="p")
    b = mem.add("procedural", "Weekly status emails go out before the weekend", project="p")
    stale = mem.add("semantic", "Alex is the team manager", project="p")
    vague = mem.add("procedural", "Check the calendar", project="p")
    proven = mem.add("semantic", "The office closes at 6pm", project="p")
    for _ in range(2):
        mem.reinforce({proven.id}, success=True)
    mem.add("episodic", "Sent the weekly report; Sam (the new manager) replied", project="p")
    mem.add("episodic", "Scheduled a 1:1 with Sam after checking shared calendar for conflicts", project="p")
    reply = {
        "insights": [{"kind": "semantic", "text": "Sam is now the team manager"}],
        "merge": [{"ids": [a.id, b.id], "text": "Send the weekly report on Friday afternoon, before the weekend"}],
        "rewrite": [{"id": vague.id, "text": "Check the shared calendar for conflicts before scheduling a meeting"}],
        "retire": [{"id": stale.id, "why": "Sam replaced Alex"}, {"id": proven.id, "why": "model got it wrong"},
                   {"id": "nope", "why": "unknown id"}],
        "skills": [],
        "summary": "Learned the manager changed and tightened the weekly report routine.",
    }
    router = make_router(small_script=[Completion(content=json.dumps(reply))])
    report = await _dreamer(tmp_path, router, mem, ideas).dream()
    assert (report["merged"], report["rewritten"], report["retired"], report["insights"]) == (1, 1, 1, 1)
    texts = [m.text for m in mem.all()]
    assert "Sam is now the team manager" in texts
    assert "Send the weekly report on Friday afternoon, before the weekend" in texts
    assert mem.get(a.id) is None and mem.get(b.id) is None and mem.get(stale.id) is None
    assert mem.get(proven.id) is not None  # proven memories are never retired by a dream
    assert mem.get(vague.id).text.startswith("Check the shared calendar")
    retired = (tmp_path / "m.retired.jsonl").read_text()
    assert "Sam replaced Alex" in retired  # retired memories are kept, with the reason
    assert "NEW EPISODES" in router.small.calls[0][1]["content"] and f"[{proven.id}]" in router.small.calls[0][1]["content"]


async def test_dream_only_replays_new_episodes(tmp_path, make_router):
    mem = MemoryStore(tmp_path / "m.jsonl")
    ideas = IdeaStore(tmp_path / "ideas.json")
    mem.add("episodic", "Tidied the downloads folder")
    mem.add("episodic", "Archived old receipts into a dated folder")
    router = make_router(small_script=[Completion(content=json.dumps({"summary": "ok"}))])
    d = _dreamer(tmp_path, router, mem, ideas)
    await d.dream()
    assert len(router.small.calls) == 1
    await d.dream()  # nothing new since: no model call
    assert len(router.small.calls) == 1
    assert len(d.journal()) == 2 and d.last_dream > time.time() - 60


async def test_dream_prunes_misleading_memories_without_a_model(tmp_path, make_router):
    mem = MemoryStore(tmp_path / "m.jsonl")
    bad = mem.add("procedural", "Always use the old VPN profile")
    for _ in range(2):
        mem.reinforce({bad.id}, success=False)
    router = make_router()
    report = await _dreamer(tmp_path, router, mem, IdeaStore(tmp_path / "i.json")).dream()
    assert report["pruned"] == 1 and mem.get(bad.id) is None and router.small.calls == []


async def test_dream_proposes_skills_from_lessons_that_keep_helping(tmp_path, make_router):
    mem = MemoryStore(tmp_path / "m.jsonl")
    ideas = IdeaStore(tmp_path / "i.json")
    good = mem.add("procedural", "Export bank statements as CSV then categorise by merchant", project="p")
    for _ in range(3):
        mem.reinforce({good.id}, success=True)
    d = _dreamer(tmp_path, make_router(), mem, ideas, skill_names=lambda: set())
    report = await d.dream()
    assert report["skills"] == 1
    [idea] = ideas.list()
    assert idea.title.startswith("Capture a skill:") and idea.source == "dream" and idea.project == "p"
    assert "create_skill" in idea.description and good.text in idea.description
    assert (await d.dream())["skills"] == 0  # proposed once, not every dream


async def test_dream_runs_consolidation_first(tmp_path, make_router):
    calls = []

    async def consolidate() -> int:
        calls.append(1)
        return 2

    mem = MemoryStore(tmp_path / "m.jsonl")
    report = await _dreamer(tmp_path, make_router(), mem, IdeaStore(tmp_path / "i.json"), consolidate=consolidate).dream()
    assert calls == [1] and report["consolidated"] == 2


async def test_daemon_heartbeat_dreams(cfg, make_router):
    import asyncio

    from cadence.autonomy import Daemon
    from test_tasks import make_runner

    runner, store, _memory = make_runner(cfg, make_router())
    dreamt = []

    async def dream():
        dreamt.append(1)
        return {"consolidated": 1, "insights": 2, "merged": 1, "rewritten": 0, "retired": 0, "pruned": 0, "skills": 1}

    notes: list[str] = []

    async def notify(kind, msg):
        notes.append(msg)

    daemon = Daemon(cfg, runner, store, notify, dream=dream)
    t = asyncio.create_task(daemon.run_forever())
    for _ in range(50):
        await asyncio.sleep(0.02)
        if dreamt:
            break
    daemon.stop()
    await asyncio.wait_for(t, 5)
    assert dreamt and any("3 lesson(s) learned" in n and "1 memories reorganised" in n for n in notes)
