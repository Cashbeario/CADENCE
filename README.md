<p align="center"><img src="web/public/cadence-logo.png" alt="Cadence" width="300"></p>

# Cadence

A local-first personal assistant and long-term partner, with a web app. It runs on your own models (LM Studio,
Ollama or any OpenAI-compatible server) and is built for work that spans days and weeks, not single prompts. It
learns from what it does, learns about you and the machine it lives on, and gets better at the things you
ask of it, coding included.

- **A partnership**: a profile of you (preferences, routines, people, work, aspirations, boundaries) and a model
  of your environment that follow it into every project. It asks when it wants to know more, writes you
  check-ins, and takes thumbs-up/down feedback to heart.
- **Time**: reminders, recurring tasks and scheduled check-ins ("every weekday at 8:30, plan my day").
- **Growth**: a track record of what it can do, built from task outcomes and your feedback. Weak areas
  become ideas to build a skill for them.
- **Earned autonomy**: it acts on anything it can undo, asks before anything outward-facing or irreversible,
  and stops asking about a tool once you've approved it a few times.
- **Projects**: a **Home** space for everyday requests, plus named folders (a codebase, your taxes, a trip),
  each with its own chats, goals, tasks, ideas, documents and browser. Code projects get coding guidance.
- **Long-horizon goals**: a planner breaks objectives into verifiable tasks, runs them, learns from the
  results and keeps going until every success criterion is met.
- **A shared canvas and browser**: the agent writes documents you can edit together, and drives a real
  Chromium you can watch and take over.
- **Reads any file**: PDF, Word, PowerPoint, Excel/CSV, JSON/YAML, notebooks, databases, archives, images
  and code, as text or through the vision model.
- **Extensible from the UI**: skills (with references, scripts and assets), Python plugins, MCP servers and
  hooks, all hot-reloaded.
- **Safe by default**: sandboxed shell (bubblewrap or Docker), loopback-only web server, verify commands
  that outrank the model's opinion.

> Formerly **Kestrel**. See [Migrating from Kestrel](#migrating-from-kestrel).

## Requirements

| | |
|---|---|
| Python | 3.11+ |
| A model server | [LM Studio](https://lmstudio.ai) (default `http://127.0.0.1:1234`), Ollama, llama.cpp, vLLM… |
| Optional | Qdrant for vector memory (`deploy/docker-compose.yml`), `bubblewrap` or Docker for the sandbox, Chrome/Chromium for the shared browser, LibreOffice for legacy `.doc/.ppt/.ods`, `poppler-utils` to render document pages for the vision model |

Default model roles (change them any time in **Settings → Models**, which lists what your servers actually have):

| Role | Default | Does |
|---|---|---|
| **big** | `ornith-1.5-9b` | planning, coding, tool use, reflection, ideas |
| **small** | `liquid/lfm2-1.2b` | context compaction, project names, lesson distillation |
| **vision** | the big model | images, document pages, `browser_look` |
| **embed** | `text-embedding-nomic-embed-text-v1.5` | semantic memory |

## Quick start

```bash
pip install -e ".[browser]"         # [dev] adds the test tools
cadence doctor                      # checks models, memory, sandbox, plugins, MCP
cadence web --open                  # the web app at http://127.0.0.1:8765 (also runs the daemon)
```

Run it in the background and stop it:

```bash
setsid nohup cadence web > ~/.cadence/logs/web.log 2>&1 &
pkill -f "bin/[c]adence web"
```

To run `cadence` from any folder, link it onto your PATH: `ln -sf "$PWD/.venv/bin/cadence" ~/.local/bin/cadence`.

The folder you run it from becomes the project you work in. `cadence web` opens the web app on that folder's
project (registering it if it is new). If Cadence is already running, it adds the folder to the running server
and opens the browser on it, instead of failing on the busy port. Running it from `~` or `/` opens Home. Use
`-w <folder>` to pick a different folder, or switch projects in the web app at any time.

The web app is the main interface. A terminal UI is there too: `cadence` (chat), `cadence daemon`,
`cadence run "add tests for parser.py" --verify "pytest -q"`.

## The web app

- **Partner**: the relationship in one place.
  - **Today**: the latest check-in, approvals waiting for you, and questions Cadence would like to ask.
  - **About you**: everything it knows about you, by section. Facts it inferred are marked *unconfirmed*
    until you confirm them; edit or forget anything.
  - **Environment**: a survey of this machine (OS, hardware, installed programs, folder names and counts,
    never file contents) and notes about places, services, accounts and devices.
  - **Schedule**: reminders, recurring tasks and check-ins; toggle, run now, delete.
  - **Growth**: each ability with its level (new, struggling, capable, strong, expert) and recent outcomes.
  - **Trust**: autonomy mode, per-tool rules, check-in time, the environment survey and the Home folder.
- **Approvals**: when the agent wants to send, post, buy, delete or install something, a card asks you.
  A chat waits for your answer; background work files the request, and the task resumes once you approve.
- **Projects**: switch from the top of the sidebar. A project is a folder: the agent's file tools, shell and
  sandbox are confined to it. Leave the name empty and the small model names it from the folder's files.
  Edit a project's description and standing instructions for the agent; **archive** projects you are done
  with (hidden, no background work, nothing deleted) and restore them any time.
- **Chat**: streaming replies, tool cards, thinking, steering (anything you send while it works redirects it),
  `Esc` to stop, and attachments of any file type. A resizable dock beside the chat holds:
  - **Plan**: the agent's task list, context meter and session health.
  - **Canvas**: documents the agent writes (plans, reports, specs, HTML mockups). Edit them yourself; the
    agent re-reads your edits before revising. Version history; save as a project file.
  - **Browser**: one real Chromium per project, streamed live. Your clicks, typing and scrolling go to the page,
    so you can log in or solve a captcha and hand back. Logins persist per project.
- **Files**: explorer and editor. Spreadsheets and CSV show as tables, PDFs in the browser's viewer, Word,
  PowerPoint and notebooks as formatted text, with audio/video players and a **Look** bar that asks the vision
  model about an image or page. Files the agent writes are marked and refresh live; saving over an agent edit
  asks first.
- **Goals**: long-horizon objectives with a vision and success criteria. The planner assesses progress (0-100%),
  queues the next 1-3 tasks, re-plans after each, asks you when it is stuck, and marks the goal achieved when
  every criterion is met. Journal, pause/resume, and notes that steer the planner.
- **Tasks**: concrete, verifiable work (act → verify → reflect → retry), from you, from ideas or from the
  planner. Edit, delete, steer, stop, retry, open the transcript.
- **Ideas**: an inbox the daemon fills on its heartbeat (or **Brainstorm** on demand). Edit, dismiss, delete, or
  promote to a task or a goal. Nothing runs until promoted, unless `auto_approve_ideas` is on.
  Idea cycles alternate. One turn is a whole-life brainstorm, filed under **Home**. It uses your profile, goals
  across every project, what's coming up, what you've been doing lately and Cadence's capability record. It
  suggests things like plans, research, routines, preparation for events and reminders, not code chores. The
  other turn brainstorms one project: code projects get feature, bug, test and docs ideas, and other folders get
  organising, research and chore ideas. **Brainstorm** in Home gives the whole-life kind.
- **Memory**: semantic search; add and forget memories.
- **Extensions**: skills (see [Skills](#skills)), Python plugins (reloaded on save), MCP servers (or paste a
  Claude Desktop `mcpServers` block) and hooks (with a Test button). Create, edit, enable/disable and delete
  each; changes reach chats that are already running.
- **Settings**: model roles from a live scan of your servers, per-model parameters, agent and daemon limits,
  sandbox, memory, browser, projects and system status. Applied immediately and kept across restarts; theme
  and active project follow you between browsers.

## The partnership

Everything here is kept in `~/.cadence/state/` and is global: it follows you into every project.

| | What | Where it comes from |
|---|---|---|
| Profile | identity, preferences, routines, people, interests, work, aspirations, communication, boundaries | you (Partner view, `cadence profile add`), the agent (`profile_note`), reflection after each turn (unconfirmed until you confirm) |
| Questions | things it would like to know about you | `ask_later`, reflection; answered in Partner → Today or `cadence profile answer` |
| Environment | the machine survey, plus notes on places, tools, services, accounts, devices, habits | start-up and daily survey (`learn_environment`), `env_note`, reflection |
| Schedules | reminders, recurring tasks, check-ins | you, or the agent (`schedule_add`) when you ask it to remember or repeat something |
| Check-ins | a short note: done, learned, coming up, needs you, questions, suggestions | the `checkin` schedule (default `daily 08:30`), or **Write one now** |
| Track record | per-area attempts, successes, failures, feedback, level | every finished task (areas from the tools used, skills loaded and the reflection's labels) and 👍/👎 on replies |

The profile, environment, upcoming schedules, track record, open questions and pending approvals all go into
every agent's system prompt (lowest-priority sections are trimmed first when the context window is small).

`when` for schedules: `in 20m`, `tomorrow 08:00`, `2026-12-01 09:00`, `every 2h`, `daily 08:30`, `weekdays 09:00`,
`weekends 10:00`, `mon,wed,fri 18:00`, `weekly sun 10:00`, `monthly 1 09:00`. Reminders and check-ins also go to
Telegram/WhatsApp when a channel is configured.

### Trust

Each tool call is classed as `read`, `local`, `shell`, `web`, `outbound` (acts for you outside this machine: sending,
posting, invites, `git push`, uploads) or `irreversible` (payments, deletions, `rm -r`, `sudo`, installing third-party
code). The mode decides which classes ask first:

| Mode | Asks before |
|---|---|
| `cautious` | shell, web, outbound, irreversible |
| `balanced` (default) | outbound, irreversible |
| `autonomous` | irreversible |

After `earn_after` (default 3) approvals in a row, an outbound tool stops asking; irreversible ones never earn
their way out. Set any tool to `auto`, `ask` or `deny` in Partner → Trust, or by choosing **Always allow** on an
approval card. MCP tools are classed by name (`send_*`, `post_*` → outbound; `delete_*`, `pay_*` → irreversible;
`get_*`, `search_*` → read; anything else external → outbound). The terminal chat asks inline.

## Reading any file

Attach any file in chat, or let the agent find it in the project. Attachments are saved to
`.cadence/attachments/` in the project and their contents go into your message.

| Kind | Formats | Becomes |
|---|---|---|
| Documents | pdf (per page), docx, pptx, odt/odp, rtf, epub, ipynb; doc/ppt via LibreOffice | text with headings, lists, tables and speaker notes |
| Data | xlsx/xlsm, xls, ods, csv/tsv, json/jsonl/jsonld, yaml | tables with column statistics, or a structure outline |
| Code & text | anything UTF-8 (py, ts/tsx, js/jsx, css, html, xml, md, toml, sql, logs…) | line-numbered source the agent can edit |
| Containers | sqlite, zip/tar/gz | schema, row counts and samples; file listings |
| Media | images (any format), audio, video | dimensions and metadata; images and pages go to the vision model |
| Anything else | | file type, printable strings and a hex preview |

The agent's tools: `read_file` (with `pages=`, `sheet=` and `structured=true`), and `view_image` for any image
or any page of a PDF or Office document, for charts, layouts and scanned pages.

## Skills

A skill is a folder, following the [Agent Skills](https://agentskills.io) layout:

```
pdf-forms/
├── SKILL.md        frontmatter (name, description; optional license, compatibility, allowed-tools, metadata) + instructions
├── references/     docs the agent reads only when a step needs them
├── scripts/        code the agent runs instead of rewriting it
└── assets/         templates, images and fonts used in outputs
```

Only each skill's name and description sit in the prompt. When a task matches, the agent calls `load_skill`,
which returns the instructions plus an index of the bundled files, then uses:

| Tool | For |
|---|---|
| `read_skill_file(skill, path)` | references and other docs (PDFs and Office files are converted to text) |
| `run_skill_script(skill, script, args)` | scripts, run in the sandbox with the project as working directory, the skill folder mounted read-only and `$SKILL_DIR` set; the interpreter comes from the extension (`.py .sh .js .ts .rb …`) |
| `use_skill_asset(skill, path, dest)` | copying a template or asset into the project to use or edit |

Skills live in `~/.cadence/skills/` (all projects) or `<project>/.cadence/skills/` (one project). Install them
from **Extensions → Skills**:
- **Upload** a `.zip` / `.skill` archive or a whole folder (drag and drop works).
- **Import** from a GitHub folder (`https://github.com/anthropics/skills/tree/main/skills/pdf`) or repository,
  an https link to a `.zip` or raw `SKILL.md`, or a local folder / `.zip` / `SKILL.md`.

Every folder containing a `SKILL.md` is installed with its references, scripts and assets. Archives are checked
before anything is written: paths that escape the folder, symlinks, `__MACOSX` junk and oversized bundles are
rejected, and frontmatter is validated. Each skill opens in a file manager to browse, edit, add, upload and delete
files, and downloads as a `.zip` to share.

## The agent extends itself

Like Claude Code, Cadence can install and write its own skills and plugins, in two scopes:

| Scope | Skills | Plugins | Applies to |
|---|---|---|---|
| `project` (default) | `<project>/.cadence/skills/` | `<project>/.cadence/plugins/` | that project only (plugin tools and hooks are not visible to other projects) |
| `global` | `~/.cadence/skills/` | `~/.cadence/plugins/` | every project |

Tools the agent has for its own skills and Python plugins: `create_skill`, `update_skill`, `delete_skill`, `install_skill` (GitHub folder, `.zip`/`.skill`
URL, or a project path), `write_plugin`, `read_plugin`, `install_plugin` (`.py` URL, GitHub repo/folder, `.zip`, or a
project path; optional pip `requirements`), `remove_plugin` and `list_extensions`. Changes apply immediately:
skills are rescanned and plugins hot-reloaded, so a new tool can be used on the agent's very next step.

Plugins are Python and run with the agent's privileges. The agent is told to install third-party code only when you
ask or approve the source. Turn the feature off with `self_extend: false`, or stop loading project plugins with
`project_plugins: false` (both in `config.yaml`; also settable in `settings.json`).

## The .agents folders

Cadence can also read the [.agents protocol](https://dotagentsprotocol.com) folders as extra context, so setup
you keep there for other tools works here too. This is optional and off by default. Choose it under
**Partner → Check-ins and learning → .agents folders as context**, or set `dotagents` in the config:

- `off`: neither layer is read (the default).
- `project`: `<project>/.agents/` in each project.
- `global`: `~/.agents/`, which applies everywhere.
- `both`: both layers; the project's wins a clash.

A layer is only read when its folder exists. Cadence reads these folders and never writes to them. A global
folder full of skills makes every prompt longer, since each skill's name and description go into it.

| File | Becomes |
| --- | --- |
| `agents.md`, `system-prompt.md` | part of the system prompt (global first, then the project's) |
| `skills/<id>/skill.md` (or `SKILL.md`) | a skill; `id`, or the folder name, is its name, and `enabled: false` hides it |
| `mcp.json` (`mcpServers`) | MCP servers (stdio only); a server with the same name in Cadence's settings wins |
| `agents/<id>/agent.md` | a named subagent for `spawn_subagent` (the body is its system prompt) |
| `tasks/<id>/task.md` | a recurring schedule that queues the body as a task (`intervalMinutes`, `runOnStartup`, `enabled`) |
| `memories/*.md` | a memory (`title`, `content` and the body; `kind: procedural` for a how-to; `tags`, `importance`) |

The folders are re-read at start-up and on every daemon heartbeat. Editing a task or memory file updates the
schedule or memory, and deleting or disabling the file removes it. Turning a layer off removes the schedules and
memories it added. `models.json`, `layouts/` and plugin bundles are not read. Set `agents_home` (or
`CADENCE_AGENTS_HOME`) to use a different global folder.

## Marketplaces and Claude Code-style plugins

Cadence reads the same plugin and marketplace formats as Claude Code, so existing plugins work.

```bash
cadence plugin marketplace-add anthropics/claude-code     # owner/repo, git URL, folder, or marketplace.json URL
cadence plugin marketplace-list
cadence plugin install commit-commands                    # or name@marketplace; --global for every project
cadence plugin install owner/repo                         # straight from a repo, .zip/.plugin URL or folder, no marketplace
cadence plugin list | enable | disable | uninstall | update <name>
```

The agent can do all of this itself (`marketplace_add`, `marketplace_list`, `install_marketplace_plugin`,
`manage_marketplace_plugin`, `marketplace_update`, `marketplace_remove`, `run_command`), in `project` or `global` scope.

| Plugin component | How it is used |
|---|---|
| `.claude-plugin/plugin.json` | name, version, description and custom component paths (kept inside the plugin folder) |
| `skills/` | added to the skill search path |
| `commands/*.md` | slash commands: type `/plugin:command args` in the web chat, CLI or Telegram/WhatsApp (`$ARGUMENTS`, `$1`…; `!`shell`` snippets run in the sandbox first) |
| `agents/*.md` | subagents: `spawn_subagent` with `agent=<name>`; the `tools:` list restricts what they can use |
| `hooks/hooks.json` | `PreToolUse`, `PostToolUse`, `UserPromptSubmit`, `SessionStart`, `Stop` (matchers like `Write\|Edit` and tool names are mapped; scripts get Claude-style JSON on stdin and `${CLAUDE_PLUGIN_ROOT}`) |
| `.mcp.json` | stdio MCP servers, started and stopped with the plugin |

Marketplace entries can use a relative path, `github`, `url` and `git-subdir` sources, and may define a plugin inline
(`strict: false`). Not supported (shown as warnings): http/sse MCP servers, output styles, LSP servers, other hook events
and `npm` sources. Slash commands that only ran in Claude Code's own UI (like `/plugin`) don't exist.
State: `~/.cadence/marketplaces.json`, `cc-plugins.json` (global) and `<project>/.cadence/cc-plugins.json`.
Plugin hooks, scripts and MCP servers run code, so install only plugins you trust.

## Command line

```bash
cadence profile | profile add "preferences: short answers" | profile confirm|forget <id>
cadence profile questions | profile answer <id> "..."
cadence schedule | schedule add "Send the invoice" --when "monthly 1 09:00" [--do task --prompt "..."] | schedule remove <id>
cadence checkin [--now]                      # the latest check-in, or write one now
cadence approvals | approvals approve|deny <id> [--always]
cadence growth                               # the track record
cadence goals add "Ship v1 of the billing API" --success "POST /v1/invoices works" --success "docs/api.md exists"
cadence goals | goals show <id> | goals pause|resume|archive <id>
cadence tasks add "fix the flaky auth test" --verify "pytest -q tests/test_auth.py"
cadence ideas | ideas add "..." | ideas promote <id> | ideas dismiss <id>
cadence memory search "how do we deploy"     # also: stats | add | reindex
cadence inspect tools                        # also: skills | mcp | plugins | hooks
```

In terminal chat: `/task`, `/goal`, `/goals`, `/tasks`, `/ideas`, `/approve <id>`, `/image <path>`,
`/memory <query>`, `/me`, `/schedule`, `/growth`, `/help` for the rest.

## Configuration

Settings are layered, later wins:

1. built-in defaults
2. `~/.cadence/config.yaml` (start from `examples/config.yaml`)
3. `<project>/.cadence/config.yaml`
4. `~/.cadence/settings.json`, written by the web app (same keys as `config.yaml`)
5. environment variables: `LMSTUDIO_URL`, `CADENCE_BIG_MODEL`, `CADENCE_SMALL_MODEL`, `CADENCE_BIG_URL`,
   `CADENCE_SMALL_URL`, `CADENCE_SANDBOX`, `CADENCE_MEMORY_BACKEND`, `CADENCE_HOME`

Secrets in config files can be written as `$ENV_NAME` and are read from the environment.

| Path | Holds |
|---|---|
| `~/.cadence/config.yaml`, `settings.json` | your configuration |
| `~/.cadence/state/` | projects, goals, tasks, ideas, canvas, chat sessions, memory, browser profiles |
| `~/.cadence/skills/`, `~/.cadence/plugins/` | skills and plugins for all projects |
| `<project>/.cadence/` | that project's skills, plugins, config and chat attachments (add it to the project's `.gitignore`) |
| `~/.cadence/home/` | the Home space's folder (`home_dir` to move it) |

Partnership settings (`config.yaml` or Partner → Trust):

```yaml
trust: {mode: balanced, earn_after: 3, tools: {mcp__gmail__send_message: ask}}
checkin: {enabled: true, when: "daily 08:30"}
learn_environment: true
home_dir: ""          # empty = ~/.cadence/home
```

## Migrating from Kestrel

The first time Cadence starts it migrates an existing Kestrel install, once:

- `~/.kestrel` moves to `~/.cadence`, and a symlink is left at the old path.
- Each project's `.kestrel/` folder becomes `.cadence/`.
- Plugin imports change from `kestrel` to `cadence`, and the original files are kept as `*.kestrel-bak`.
- `.kestrel` paths in `config.yaml`, `settings.json` and chat transcripts are updated.
- An existing Qdrant collection (`kestrel_memory`) keeps being used, so memory is not re-embedded.
- `KESTREL_*` environment variables, the `kestrel.plugins` entry-point group and `KESTREL_HOOK_EVENT` in hooks
  still work.

It never overwrites an existing `~/.cadence` that holds data. A record of what it did is saved to
`~/.cadence/state/migrated-from-kestrel.json`.

## Security

- The web server binds to loopback. Requests must carry a loopback `Host` header (blocks DNS rebinding) and
  a same-site `Origin` (blocks other websites driving the agent). Binding elsewhere (`--host 0.0.0.0`)
  requires a token, generated and printed for you.
- Project files are served with `Content-Security-Policy: sandbox`, so an HTML file the agent wrote cannot
  call the API with your session.
- `bash` and verify commands run in the configured sandbox. `bwrap` gives a read-only host, a writable
  project, a private `/tmp`, a hidden `$HOME` and optional network cut-off; `docker` runs a throwaway
  container as your uid.
- The shared browser runs outside the sandbox, with network access. Turn its tools off in Settings if you
  don't want that.
- Plugins, hooks and project config run with your privileges: only use ones you trust.
- Messaging channels (Telegram, WhatsApp) require an allowlist of chats or numbers.

## Architecture

```
cli.py / ui.py · web/ (server, work, extensions, files) ──► runtime.py ──► agent.py ──► llm.py (big/small/vision)
                                                              │            │
   projects.py ─► per-project scope: tools.py · sandbox.py · hooks.py · skills.py · canvas.py · browser.py
                                                              │            └─ context.py (compaction, small model)
   mcp_host.py · plugins.py · ccplugins.py (global tools) ──┘
autonomy.py (daemon) ──► tasks.py (act → verify → reflect) ◄── goals.py (planner) · ideas.py (inbox)
       └─ heartbeat ──► ideas.py (whole-life / project) · dream.py (memory) · partner.py (growth ideas)
memory.py (hybrid vector search) · reflect.py · documents.py (any file → text) · vision.py · store.py · migrate.py
partner.py (prompt context, tools, check-ins) ─ profile.py · environment.py · schedule.py · growth.py · trust.py
channels/ (Telegram, WhatsApp) ──► agents
```

### Workflows and the hooks they fire

Hook events (`hooks.py`, native plugins' `@api.on`, Claude Code-style `hooks.json`) are shown in `[brackets]`.

```
Agent turn (chat, task step, channel message)
  [session_start] first turn ─► [user_prompt] (adds context or blocks) ─► model call
     ├─ tool call: [pre_tool] ─► trust gate (approval) ─► tool runs ─► [post_tool]
     ├─ context at 70% ─► compaction (truncate → distil → summarise, small model)
     └─ final reply ─► [stop] ─► reflection pass (small model) ─► memories, profile, env notes, ideas ─► [reflection]

Task                                              Goal
  pending ─► act (agent turn) ─► verify command     active ─► planner (big model) ─► [goal_planned]
     ▲          ─► reflect: done | retry | blocked     ├─ queues 1-3 tasks ─► Task ─► results ─► re-plan
     │      retry ◄──────────┘  (up to the limit)      ├─ needs_user ─► goal paused, question for you
     │      model error ─► wait 1, 2, 4… min,          └─ achieved ─► [goal_achieved]
     └───── blocked after 5 in a row
  finished ─► credit/blame recalled memories ─► episode ─► [task_done]

Daemon
  every tick:  due schedules (reminder | task | check-in) ─► start pending tasks ─► plan goals
  heartbeat (idle, 24h / reflection_cycles):
     ideas (whole-life on Home ⇄ one project, alternating)
       ─► dream: consolidate critiques ─► prune misleading ─► replay new episodes ─► skill ideas
       ─► environment survey, growth ideas ─► [heartbeat]
```

- **Self-improvement** (`memory.py`, `dream.py`): recall gives each memory kind its own slots (how-tos, facts,
  past episodes). The memories an agent saw are credited when its task succeeds and blamed when it fails, and
  that track record nudges future ranking. When the daemon is idle on its heartbeat, it *dreams*: it
  consolidates task critiques, retires memories with a misleading record, and replays new episodes with the
  small model to add insights and to merge, correct or retire what it already knew. It also proposes skills
  from lessons that keep helping (as ideas). Retired memories are kept in `memory.retired.jsonl`. Run
  `cadence memory dream` to dream now, and `cadence memory dreams` to see the journal (also under Memory → Dream now).
- **Agent loop** (`agent.py`): streaming tool use, steering, interrupts that keep context valid, subagents,
  a per-turn step limit. The runtime gives every agent `context` (the partner sections of its prompt) and a
  `gate` (the trust check before each tool call, after `pre_tool` hooks).
- **Partnership** (`partner.py`, `profile.py`, `environment.py`, `schedule.py`, `growth.py`, `trust.py`): see
  [The partnership](#the-partnership). The daemon fires due schedules on every tick (even while paused) and,
  on its heartbeat, refreshes the environment survey and turns struggling areas into growth ideas. Finished
  tasks update the track record before the reflection pass, which also files profile facts, environment notes
  and questions.
- **Compaction** (`context.py`): at 70% of the context window the small model runs three escalating stages:
  truncate old tool output, distill large outputs, fold the oldest turns into a rolling summary. Tool
  call/result pairs are never split, and a deterministic summary takes over if the small model is down.
- **Tasks** (`tasks.py`): after each attempt an optional verify command runs, and its exit code outranks the
  model's verdict. Lessons go to procedural memory, outcomes to episodic memory.
- **Goals** (`goals.py`): the planner reads the goal, its journal, finished tasks, lessons and the project
  tree. It assesses progress, queues tasks, asks the user (which pauses the goal) or declares the goal
  achieved. A per-goal daily budget (`goal_daily_tasks`) caps model spend.
- **Daemon** (`autonomy.py`): fires due schedules, runs pending tasks in parallel, plans active goals one at a time, and on its
  heartbeat (`24h / reflection_cycles`, when idle) fills the idea inbox (alternating whole-life and project
  brainstorms) and dreams. It skips archived projects and re-queues tasks interrupted by a crash. A task whose
  model keeps failing waits longer between runs (1, 2, 4… up to 30 minutes) and is marked blocked after 5
  errors in a row.
- **Projects and tools** (`projects.py`, `runtime.py`): tool registries are layered (agent → project → global)
  and child registries read their parent live, so MCP servers and plugins added at runtime reach agents
  that are already running.
- **Memory** (`memory.py`): JSONL is the source of truth; vectors are indexed lazily into a local sidecar or
  Qdrant. Retrieval blends cosine similarity (above a `min_similarity` floor) with keyword overlap and
  recency, and falls back to keywords if the embedder is down.
- **Skills** (`skills.py`): progressive disclosure: name + description in the prompt, `load_skill` for the
  instructions and resource index, then `read_skill_file` / `run_skill_script` / `use_skill_asset` on demand.
  Scripts get a per-call read-only mount of their skill folder, so they work even though the sandbox hides
  `$HOME`. `AGENTS.md` and `SOUL.md` in a project are read too, as are the `.agents` folders (`dotagents.py`).
- **Hooks** (`hooks.py`): `session_start`, `user_prompt`, `pre_tool`, `post_tool`, `stop`, `task_done`,
  `goal_achieved`. Same protocol as Claude Code: JSON on stdin; exit 0 adds stdout as context; exit 2
  blocks, with stderr as the reason.
- **Plugins** (`plugins.py`): modules with `register(api)` in a plugins folder, or `cadence.plugins` entry
  points, using `@api.tool(...)` and `@api.on(event, matcher)`. See `examples/plugins/`.
- **Channels** (`channels/`): each chat gets a persistent agent session; messages sent during a turn steer
  it; photos go to the vision model. Telegram uses long polling; WhatsApp uses the Meta Cloud API webhook
  (HMAC-verified) behind a tunnel.

## Development

```bash
pip install -e ".[dev]"
pytest -q                       # 165 tests
cd web && npm install && npm run dev     # hot-reloading UI against a running `cadence web`
cd web && npm run build                  # writes the production UI to src/cadence/web/static/
```

> **Running tests in this sandbox.** The workspace is the only location that persists between shells, and nothing outside it (including `$HOME`, `/tmp`, and on-PATH dirs) survives across calls — so bare `pytest` isn't available here. Use the bundled venv instead:
>
> ```bash
> .venv/bin/python -m pytest tests/test_ideas.py -q
> ```

The tests cover the agent loop, compaction, tasks, goals and the planner, ideas, projects and archiving, the
daemon, MCP (including hot add/remove), vector memory (local and Qdrant), hooks, plugins (live reload),
skills, settings, the sandbox, Telegram, WhatsApp, the web API and WebSocket, files, canvas, any-file
extraction, skill installing and skill tools (including scripts inside bwrap), the Kestrel migration, the
shared browser (in real Chrome), and the partnership layer (profile, environment, schedules, check-ins, growth,
trust and approvals). Tests never touch your real
`~/.cadence`.

## Limits

- Trust classification of MCP tools is by name; a server with unusual tool names may be classed too strictly
  (it asks) or, for names that look like reads, too loosely. Set per-tool rules for anything that matters.
- Messaging channels get reminders and check-ins, but not approval requests: approve in the web app or with
  `cadence approvals`. Background work keeps going meanwhile and resumes the task once you approve.
- `bash` is unsandboxed unless `sandbox.mode` is set; file tools are always confined to the project.
- The `bwrap` sandbox hides `$HOME`, so tools installed there (pyenv, nvm, cargo) need `ro_binds`.
- Snap-packaged Docker cannot mount projects under `/tmp`; use a project under `$HOME`, or `bwrap`.
- Plugins load once globally, so `api.workspace` is the launch folder, not the active project.
- Changing the memory backend or embedding model takes effect after a restart (the app tells you).
- Scanned PDFs have no text layer: the agent is told to read those pages with `view_image`.
- WhatsApp needs a Meta Business app, a phone number id and a public HTTPS URL (e.g. `cloudflared`).
