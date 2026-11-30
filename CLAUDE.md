# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Cadence (formerly Kestrel) is a local-first personal assistant and long-term partner: long-running goals and
tasks, schedules and check-ins, a model of the user and their environment, earned autonomy, and a capability
record it grows from task outcomes. Coding is one strong capability among others (coding guidance only applies
in code projects). It is a Python package (`src/cadence`, entry point `cadence = cadence.cli:main`) plus a
React/Vite web UI (`web/`) whose build is shipped inside the package. It talks to local OpenAI-compatible model
servers (LM Studio by default). `README.md` is detailed and current; read it for user-facing behaviour.

Write prompts and UI copy for a personal assistant, not a "coding agent".

## Commands

```bash
pip install -e ".[dev]"                 # dev = pytest, pytest-asyncio, playwright
pytest -q                               # full suite (asyncio_mode=auto, pythonpath=src are set in pyproject)
pytest tests/test_goals.py -q           # one file
pytest tests/test_goals.py::test_name -q   # one test
pytest -k "planner and not browser" -q  # by keyword

cd web && npm install && npm run dev    # UI on :5173, proxies /api (incl. WebSocket) to a running `cadence web` on :8765
cd web && npm run build                 # tsc -b + vite build -> src/cadence/web/static/ (emptied first; this is committed output)
cd web && npm run typecheck

cadence doctor                          # checks models, memory, sandbox, plugins, MCP
cadence web --open                      # web app + daemon at http://127.0.0.1:8765
```

There is no linter or formatter configured.

Local environment: use `.venv/bin/python -m pytest` (Python 3.14, with the `[dev]` extras installed). The
`./pytest` wrapper points at `.venv311`, which doesn't exist, so it fails. After changing `web/src`, run
`cd web && npx tsc -b && npm run build`; the server serves the built files from `src/cadence/web/static/`.
That build output is tracked in git, so commit it with the `web/src` change.

## Testing conventions

- `tests/conftest.py` has an autouse fixture that points `cadence.config.HOME_DIR` at a temp dir. Tests must
  never touch the real `~/.cadence`. Use the `cfg` fixture (`Config(workspace=..., home=...)`) for config.
- Models are faked with `ScriptedLLM`: a queue of `Completion` objects (or callables taking `messages`), wrapped
  in `ModelRouter(big, small)` through the `make_router` fixture. `tool_call("name", **args)` builds a completion
  that calls a tool. Assertions often inspect `llm.calls`, the recorded message lists.
- Some tests need external binaries (bwrap, real Chrome through playwright).

## Architecture

The overview diagram and per-module notes are in the README's "Architecture" section. These points take
several files to piece together:

- **`runtime.py` is the composition root.** It wires config, `ModelRouter` (big/small/vision/embed roles),
  MCP host, plugins, Claude Code-style plugins, skills, memory, hooks, projects, goals, tasks, ideas and the
  `Daemon`. The CLI, web server and channels all go through a `Runtime`.
- **Layered tool registries.** Global registry (MCP + plugin tools) → per-project `Scope` (forks it, adds
  builtin file/shell tools from `tools.py`, canvas, browser, skill tools, self-extension and marketplace
  tools bound to that project dir) → per-`Agent` registry (todos, memory, subagents). Forks read their parent
  *live*, so anything added at runtime (MCP servers, hot-reloaded plugins) reaches agents that are already
  running. New tools are `Tool(name, description, parameters, handler, ...)` with schemas built through
  `tools._schema(props, required)`. Raise `ToolError` for model-visible failures.
- **Projects confine everything.** File tools are always confined to the project dir (`Workspace`). `bash` and
  verify commands go through `sandbox.py` (bwrap/docker/none). Per-project state lives in
  `<project>/.cadence/`, global state in `~/.cadence/` (`config.HOME_DIR`, overridable with `CADENCE_HOME`).
- **Autonomy pipeline.** `ideas.py` (inbox) → promoted to `tasks.py` (act → verify → reflect, where the verify
  command's exit code outranks the model) or to `goals.py` (the planner queues 1–3 tasks at a time and re-plans).
  `autonomy.py` (`Daemon`) runs them. `reflect.py` distils lessons into `memory.py`.
  Idea cycles (`Runtime._ideate` → `Runtime.brainstorm`) alternate between `ideate_life` (Home, fed by
  `Runtime.life_context()` from the partner layer) and `ideate` for one project (code or place guidance).
- **Self-improvement loop.** `Agent._recall` uses `MemoryStore.arecall` (a quota per memory kind) and records
  `agent.recalled_ids`. When a task finishes, `TaskRunner` credits those ids (`memory.reinforce`: `helped`/`hurt`,
  never for episodic memories), and the track record nudges ranking. On the daemon heartbeat, `dream.py`
  (`Runtime.dream`, under the same lock as reflection) consolidates critiques, prunes memories that keep
  misleading, replays new episodes to merge, rewrite or retire memories, and files "Capture a skill" ideas.
  Retired memories go to `memory.retired.jsonl`, and the dream journal is `state/dreams.jsonl`.
- **Two plugin systems, kept separate:**
  - `plugins.py`: native Python plugins with `register(api)`, `@api.tool`, `@api.on(event, matcher)`, hot-reloaded.
    Examples are in `examples/plugins/`.
  - `ccplugins.py` + `plugintools.py`: Claude Code-format plugins and marketplaces (`.claude-plugin/plugin.json`,
    `skills/`, `commands/`, `agents/`, `hooks/hooks.json`, `.mcp.json`). Their hook events map onto `hooks.py`
    events, and `${CLAUDE_PLUGIN_ROOT}` is expanded.
  - `selfextend.py`: the agent's own tools for creating and installing skills and native plugins in `project`
    or `global` scope.
- **.agents protocol** (`dotagents.py`): optional, `cfg.dotagents` = off (default) | project | global | both, read
  through `cfg.agents_global` (None when off or missing) and `cfg.agents_project`. Reads `~/.agents` (`cfg.agents_dir`;
  tests point `CADENCE_AGENTS_HOME` at a temp dir) and `<project>/.agents`, never writes them. Instructions are added in `Agent.system_prompt`, skills
  through the `Scope` skill dirs (`skill.md` parsing is in `skills.py`), subagents in `Scope.apply_cc_sync`, and MCP
  servers in separate `agents_mcp` hosts. `Runtime.sync_dotagents` (at start-up and on each heartbeat) mirrors tasks into
  schedules (`source=".agents:<scope>:<id>"`) and memories (tag `agents:<scope>:<id>`).
- **Hooks** (`hooks.py`) follow Claude Code's protocol: JSON on stdin, exit 0 adds stdout as context, exit 2
  blocks with stderr as the reason.
- **Config layering** (`config.py`): defaults < `~/.cadence/config.yaml` < `<project>/.cadence/config.yaml` <
  `~/.cadence/settings.json` (written by the web UI) < env vars (`CADENCE_*`, `LMSTUDIO_URL`).
- **Compaction** (`context.py`): at 70% of the context window the small model truncates, distils, then folds
  old turns into a rolling summary. Tool call/result pairs are never split, and a deterministic summary takes
  over when the small model is down. Keep that pairing invariant when you touch message history.
- **Memory** (`memory.py`): JSONL is the source of truth. Vectors (local sidecar or Qdrant) are a lazily built
  index, and retrieval falls back to keywords when the embedder is down.
- **Channels** (`channels/`: Telegram, WhatsApp) give each chat a persistent agent session through the runtime.
- **Web server** (`web/server.py` on aiohttp; `work.py`, `extensions.py`, `files.py` and `partner.py` each
  expose a `routes(r, rt, hub)` group that `server.py` registers).
  It binds to loopback and checks the `Host` and `Origin` headers. Project files are served with
  `CSP: sandbox`. Keep these checks when adding routes.
- **Partnership layer.** `partner.py` connects `profile.py` (facts about the user, plus questions), `environment.py`
  (machine survey and notes), `schedule.py` (a parser for "when" strings, plus a store; the daemon calls
  `Runtime.fire_schedules` on every tick), `growth.py` (the capability record) and `trust.py` (risk classes,
  modes, approvals). All of it is global state in `~/.cadence/state/`, not per project. `Runtime.new_agent` sets
  `agent.context` (extra prompt sections) and `agent.gate` (the trust check, run in `Agent._execute` after `pre_tool`
  hooks). Calling `registry.call()` directly bypasses the gate, which tests rely on. `agent.interactive` (web and
  terminal chats) makes the gate wait for an answer; background tasks file the request instead, and
  `Runtime.resolve_approval` re-queues the task. The `Home` project (`kind="home"`, folder `cfg.home_space`) always
  exists and can't be removed or archived.
- **Kestrel compatibility** (`migrate.py`): `KESTREL_*` env vars, the `kestrel.plugins` entry-point group and
  `KESTREL_HOOK_EVENT` must keep working.
