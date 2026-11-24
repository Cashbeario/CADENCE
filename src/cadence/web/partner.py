"""Routes for the partnership layer: the user's profile and questions, the environment, schedules,
check-ins, the capability record, feedback and approvals."""

from __future__ import annotations

from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from aiohttp import web

from ..environment import SECTION_HELP as ENV_HELP
from ..growth import areas_from_tools, tools_used
from ..profile import SECTION_HELP as PROFILE_HELP, norm_section
from ..schedule import ACTIONS, ScheduleError, describe, fmt_time

if TYPE_CHECKING:
    from ..runtime import Runtime
    from .server import Hub


def routes(r: web.RouteTableDef, rt: "Runtime", hub: "Hub") -> None:
    from .server import body

    async def changed(what: str = "partner") -> None:
        await hub.broadcast({"kind": "changed", "what": what})

    def schedule_dict(s) -> dict[str, Any]:
        return {**asdict(s), "recurring": s.recurring, "describe": describe(s.rule), "next": fmt_time(s.next_run)}

    def approval_dict(a) -> dict[str, Any]:
        return {**asdict(a), "summary": a.summary()}

    # ──────────────────────────────────────────────────────────── overview
    @r.get("/api/partner")
    async def overview(_req: web.Request) -> web.Response:
        return web.json_response({
            "profile": [asdict(f) for f in rt.profile.facts.all()],
            "profile_sections": PROFILE_HELP,
            "questions": [asdict(q) for q in rt.profile.questions.all() if q.status == "open"],
            "environment": rt.environment.as_dict(),
            "environment_sections": ENV_HELP,
            "capabilities": [c.as_dict() for c in rt.growth.all()],
            "checkins": [asdict(c) for c in rt.checkins.all()[-10:]][::-1],
            "schedules": [schedule_dict(s) for s in sorted(rt.schedules.all(), key=lambda s: (not s.enabled, s.next_run or 9e18))],
            "approvals": [approval_dict(a) for a in rt.trust.pending()],
            "trust": rt.trust.status(),
            "home": rt.home_project.id,
        })

    # ───────────────────────────────────────────────────────────── profile
    @r.post("/api/profile")
    async def add_fact(req: web.Request) -> web.Response:
        data = await body(req)
        try:
            fact, _ = rt.profile.note(str(data.get("text", "")), norm_section(str(data.get("section", ""))),
                                      confidence="confirmed", source="user")
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from None
        await changed()
        return web.json_response(asdict(fact))

    @r.patch("/api/profile/{id}")
    async def edit_fact(req: web.Request) -> web.Response:
        data = await body(req)
        fact = rt.profile.confirm(req.match_info["id"], data.get("text"), data.get("section"))
        if fact is None:
            raise web.HTTPNotFound(text="no such fact")
        await changed()
        return web.json_response(asdict(fact))

    @r.delete("/api/profile/{id}")
    async def forget_fact(req: web.Request) -> web.Response:
        if not rt.profile.forget(req.match_info["id"]):
            raise web.HTTPNotFound(text="no such fact")
        await changed()
        return web.json_response({"ok": True})

    @r.post("/api/questions")
    async def add_question(req: web.Request) -> web.Response:
        data = await body(req)
        try:
            q, _ = rt.profile.ask(str(data.get("text", "")), str(data.get("why", "")), str(data.get("section", "identity")), "user")
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from None
        await changed()
        return web.json_response(asdict(q))

    @r.post("/api/questions/{id}/answer")
    async def answer(req: web.Request) -> web.Response:
        data = await body(req)
        fact = rt.profile.answer(req.match_info["id"], str(data.get("answer", "")))
        if fact is None:
            raise web.HTTPBadRequest(text="unknown question or empty answer")
        await changed()
        return web.json_response(asdict(fact))

    @r.post("/api/questions/{id}/dismiss")
    async def dismiss(req: web.Request) -> web.Response:
        if not rt.profile.dismiss(req.match_info["id"]):
            raise web.HTTPNotFound(text="no such question")
        await changed()
        return web.json_response({"ok": True})

    # ───────────────────────────────────────────────────────── environment
    @r.post("/api/environment")
    async def add_env(req: web.Request) -> web.Response:
        data = await body(req)
        try:
            note, _ = rt.environment.note(str(data.get("text", "")), str(data.get("section", "places")), source="user")
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from None
        await changed()
        return web.json_response(asdict(note))

    @r.delete("/api/environment/{id}")
    async def forget_env(req: web.Request) -> web.Response:
        if not rt.environment.forget(req.match_info["id"]):
            raise web.HTTPNotFound(text="no such note")
        await changed()
        return web.json_response({"ok": True})

    @r.post("/api/environment/survey")
    async def resurvey(_req: web.Request) -> web.Response:
        import asyncio

        facts = await asyncio.to_thread(rt.environment.refresh, True)
        await changed()
        return web.json_response(facts)

    # ─────────────────────────────────────────────────────────── schedules
    @r.get("/api/schedules")
    async def schedules(_req: web.Request) -> web.Response:
        return web.json_response([schedule_dict(s) for s in rt.schedules.all()])

    @r.post("/api/schedules")
    async def add_schedule(req: web.Request) -> web.Response:
        data = await body(req)
        action = str(data.get("action", "reminder"))
        if action not in ACTIONS:
            raise web.HTTPBadRequest(text=f"action must be one of {', '.join(ACTIONS)}")
        project = str(data.get("project", "")) if action == "task" else ""
        try:
            s = rt.schedules.create(str(data.get("title", "")), str(data.get("when", "")), action,
                                    prompt=str(data.get("prompt", "")), project=rt.project(project).id if project else "")
        except ScheduleError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from None
        if rt.daemon:
            rt.daemon.wake()
        await changed("schedules")
        return web.json_response(schedule_dict(s))

    @r.patch("/api/schedules/{id}")
    async def edit_schedule(req: web.Request) -> web.Response:
        s = rt.schedules.get(req.match_info["id"])
        if s is None:
            raise web.HTTPNotFound(text="no such schedule")
        data = await body(req)
        try:
            if data.get("when") and data["when"] != s.when:
                rt.schedules.reschedule(s, str(data["when"]))
            changes = {k: str(data[k]).strip() for k in ("title", "prompt") if k in data}
            if "enabled" in data:
                if data["enabled"] and not s.next_run:
                    rt.schedules.reschedule(s, s.when)
                changes["enabled"] = bool(data["enabled"])  # type: ignore[assignment]
            if changes:
                rt.schedules.update(s, **changes)
        except ScheduleError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from None
        await changed("schedules")
        return web.json_response(schedule_dict(s))

    @r.delete("/api/schedules/{id}")
    async def delete_schedule(req: web.Request) -> web.Response:
        if not rt.schedules.delete(req.match_info["id"]):
            raise web.HTTPNotFound(text="no such schedule")
        await changed("schedules")
        return web.json_response({"ok": True})

    @r.post("/api/schedules/{id}/run")
    async def run_schedule(req: web.Request) -> web.Response:
        import time

        s = rt.schedules.get(req.match_info["id"])
        if s is None:
            raise web.HTTPNotFound(text="no such schedule")
        keep = s.next_run
        rt.schedules.update(s, next_run=time.time() - 1, enabled=True)
        await rt.fire_schedules((rt.daemon.notify if rt.daemon else None) or hub.notify)
        if s.recurring:
            rt.schedules.update(s, next_run=keep)  # running it now does not skip its next regular time
        return web.json_response(schedule_dict(s))

    # ──────────────────────────────────────────────────────────── check-ins
    @r.post("/api/checkins")
    async def checkin_now(_req: web.Request) -> web.Response:
        from ..partner import write_checkin

        item = await write_checkin(rt)
        return web.json_response(asdict(item))

    @r.post("/api/checkins/{id}/read")
    async def checkin_read(req: web.Request) -> web.Response:
        c = rt.checkins.get(req.match_info["id"])
        if c is None:
            raise web.HTTPNotFound(text="no such check-in")
        rt.checkins.update(c, read=True)
        return web.json_response({"ok": True})

    # ───────────────────────────────────────────────────── growth/feedback
    @r.get("/api/capabilities")
    async def capabilities(_req: web.Request) -> web.Response:
        return web.json_response([c.as_dict() for c in rt.growth.all()])

    @r.post("/api/feedback")
    async def feedback(req: web.Request) -> web.Response:
        """Thumbs up/down on a chat reply or a task. It counts toward the areas that work exercised and is
        remembered as an episodic memory, so the assistant learns what the user values."""
        data = await body(req)
        good = bool(data.get("good"))
        note = str(data.get("note", "")).strip()[:500]
        messages, project, title = [], "", ""
        if data.get("task"):
            task = rt.tasks.get(str(data["task"]))
            if task is None:
                raise web.HTTPNotFound(text="no such task")
            project, title = task.project, task.title
            if task.session:
                try:
                    messages = hub.get(task.session).agent.ctx.messages
                except (OSError, ValueError):
                    messages = []
        elif data.get("session"):
            try:
                live = hub.get(str(data["session"]))
            except (OSError, ValueError):
                raise web.HTTPNotFound(text="no such session") from None
            messages, project = live.agent.ctx.messages, live.agent.project
            title = next((m["content"] for m in messages if m.get("role") == "user" and isinstance(m.get("content"), str)), "")[:100]
        else:
            raise web.HTTPBadRequest(text="give a task or a session")
        skills: set[str] = set()
        areas = areas_from_tools(tools_used(messages[-60:], skills), code_project=rt.project(project).is_code)
        areas |= {f"skill:{s}" for s in skills if s} | {"conversation"}
        rt.growth.feedback(areas, good, note or title)
        verdict = "liked" if good else "was unhappy with"
        rt.memory.add("episodic", f"The user {verdict} how '{title or 'a conversation'}' went." + (f" They said: {note}" if note else ""),
                      ["feedback"], project)
        if note and not good:
            rt.memory.add("procedural", f"User feedback to apply next time: {note}", ["feedback"], project)
        await changed()
        return web.json_response({"ok": True, "areas": sorted(areas)})

    # ──────────────────────────────────────────────────────────── approvals
    @r.get("/api/approvals")
    async def approvals(_req: web.Request) -> web.Response:
        return web.json_response([approval_dict(a) for a in rt.trust.pending()])

    @r.post("/api/approvals/{id}")
    async def decide(req: web.Request) -> web.Response:
        data = await body(req)
        res = await rt.resolve_approval(req.match_info["id"], bool(data.get("approved")), bool(data.get("always")))
        if res is None:
            raise web.HTTPNotFound(text="no pending request with that id")
        return web.json_response(approval_dict(res))
