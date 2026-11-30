import clsx from "clsx";
import {
  BellRing, Check, CircleHelp, Cpu, HeartHandshake, MessageCircleQuestion, Pencil, Play, Plus, RefreshCw, Shield, ShieldAlert,
  Sparkles, Sprout, Sun, TrendingUp,
} from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { Markdown } from "../components/Messages";
import { act, ago, Busy, ConfirmButton, Empty, PageHeader, Tabs, Toggle } from "../components/ui";
import { api, type Capability, type Fact, type Partner, type Schedule, type Settings, type TrustMode } from "../lib/api";
import { useLive, useStore } from "../lib/store";

type Tab = "today" | "you" | "environment" | "schedule" | "growth" | "trust";

const LEVEL_TONE: Record<Capability["level"], string> = {
  new: "border-line text-muted",
  struggling: "border-bad/40 bg-bad/10 text-bad",
  capable: "border-info/40 bg-info/10 text-info",
  strong: "border-ok/40 bg-ok/10 text-ok",
  expert: "border-violet/40 bg-violet/10 text-violet",
};

const MODES: { id: TrustMode; label: string; help: string }[] = [
  { id: "cautious", label: "Cautious", help: "Asks before running commands, using the browser, and anything outward-facing or irreversible." },
  { id: "balanced", label: "Fairly autonomous", help: "Acts on anything it can undo. Asks before sending, posting, buying, deleting or installing code." },
  { id: "autonomous", label: "Autonomous", help: "Asks only before irreversible actions (payments, deletions, destructive commands, third-party code)." },
];

/** The partnership: what Cadence knows about you and your world, what it has planned, how it is growing, and how much it may do alone. */
export function PartnerView() {
  const { liveTick, project } = useStore();
  const [tab, setTab] = useState<Tab>("today");
  const [data, setData] = useState<Partner | null>(null);
  const load = useCallback(() => api.partner().then(setData).catch(() => undefined), []);
  useEffect(() => void load(), [load, liveTick]);
  useLive(["checkin", "approval"], () => void load());

  const facts = data?.profile ?? [];
  const tentative = facts.filter((f) => f.confidence === "tentative").length;
  const needs = (data?.approvals.length ?? 0) + (data?.questions.length ?? 0);

  return (
    <div className="flex h-full flex-1 flex-col overflow-hidden">
      <PageHeader
        title="Partner"
        subtitle="What Cadence knows about you and your world, what it has planned, how it is growing, and how much it may do on its own."
      />
      <div className="px-6">
        <Tabs<Tab>
          value={tab}
          onChange={setTab}
          tabs={[
            { id: "today", label: <><Sun size={14} /> Today</>, badge: needs },
            { id: "you", label: <><HeartHandshake size={14} /> About you</>, badge: tentative },
            { id: "environment", label: <><Cpu size={14} /> Environment</> },
            { id: "schedule", label: <><BellRing size={14} /> Schedule</>, badge: data?.schedules.filter((s) => s.enabled && s.source !== "system").length },
            { id: "growth", label: <><TrendingUp size={14} /> Growth</> },
            { id: "trust", label: <><Shield size={14} /> Trust</> },
          ]}
        />
      </div>
      <div className="flex-1 overflow-y-auto">
        <div className="mx-auto max-w-4xl space-y-4 px-6 py-5">
          {!data ? <p className="text-sm text-faint">Loading…</p> : (
            <>
              {tab === "today" && <Today data={data} reload={load} />}
              {tab === "you" && <AboutYou data={data} reload={load} />}
              {tab === "environment" && <Environment data={data} reload={load} />}
              {tab === "schedule" && <ScheduleTab data={data} reload={load} project={project} />}
              {tab === "growth" && <Growth caps={data.capabilities} />}
              {tab === "trust" && <Trust data={data} reload={load} />}
            </>
          )}
        </div>
      </div>
    </div>
  );
}

// ───────────────────────────────────────────────────────────────── today
function Today({ data, reload }: { data: Partner; reload: () => void }) {
  const [writing, setWriting] = useState(false);
  const latest = data.checkins[0];
  const write = async () => {
    setWriting(true);
    await act(() => api.checkinNow());
    setWriting(false);
    reload();
  };
  useEffect(() => {
    if (latest && !latest.read) void api.readCheckin(latest.id).catch(() => undefined);
  }, [latest]);
  return (
    <>
      {(data.approvals.length > 0) && (
        <div className="card space-y-2 border-warn/40 p-4">
          <div className="flex items-center gap-2 text-sm font-medium"><ShieldAlert size={15} className="text-warn" /> Waiting for your approval</div>
          {data.approvals.map((a) => (
            <div key={a.id} className="flex items-center gap-2 rounded-lg bg-raised px-3 py-2 text-[13px]">
              <span className="chip border-warn/40 text-warn">{a.risk}</span>
              <span className="min-w-0 flex-1 truncate font-mono text-[12px]" title={a.summary}>{a.summary}</span>
              <button className="btn-primary h-7 px-2.5 text-[12px]" onClick={() => void act(() => api.decide(a.id, true), "Approved").then(reload)}>Allow</button>
              <button className="btn-ghost h-7 px-2.5 text-[12px] text-bad" onClick={() => void act(() => api.decide(a.id, false), "Declined").then(reload)}>Decline</button>
            </div>
          ))}
        </div>
      )}
      <Questions data={data} reload={reload} />
      <div className="card p-5">
        <div className="mb-3 flex items-center gap-2">
          <Sun size={16} className="text-brand" />
          <div className="flex-1">
            <div className="text-sm font-medium">Check-in</div>
            <div className="text-xs text-faint">
              {latest ? `written ${ago(latest.created)}` : "None yet."}
              {" · "}{data.schedules.find((s) => s.action === "checkin" && s.source === "system" && s.enabled)?.describe ?? "automatic check-ins are off"}
            </div>
          </div>
          <button className="btn-outline" onClick={write} disabled={writing}><Busy on={writing}><Sparkles size={14} className="text-brand" /></Busy> Write one now</button>
        </div>
        {latest ? <Markdown text={latest.text} /> : (
          <p className="text-sm text-muted">Cadence writes you a short note on a schedule: what got done, what it learned, what is coming up, and what it would like to ask you.</p>
        )}
      </div>
      {data.checkins.length > 1 && (
        <details className="card p-4">
          <summary className="cursor-pointer text-sm text-muted">Earlier check-ins ({data.checkins.length - 1})</summary>
          <div className="mt-3 space-y-4">
            {data.checkins.slice(1).map((c) => (
              <div key={c.id} className="border-t border-line pt-3">
                <div className="mb-1 text-xs text-faint">{new Date(c.created * 1000).toLocaleString()}</div>
                <Markdown text={c.text} />
              </div>
            ))}
          </div>
        </details>
      )}
    </>
  );
}

function Questions({ data, reload }: { data: Partner; reload: () => void }) {
  const [answers, setAnswers] = useState<Record<string, string>>({});
  if (!data.questions.length) return null;
  return (
    <div className="card space-y-3 p-4">
      <div className="flex items-center gap-2 text-sm font-medium">
        <MessageCircleQuestion size={15} className="text-violet" /> Cadence would like to know
      </div>
      {data.questions.map((q) => (
        <form key={q.id} className="space-y-1.5" onSubmit={async (e) => {
          e.preventDefault();
          if (await act(() => api.answerQuestion(q.id, answers[q.id] ?? ""), "Thanks, it'll remember that")) reload();
        }}>
          <div className="text-[13.5px]">{q.text}{q.why && <span className="text-faint"> · {q.why}</span>}</div>
          <div className="flex gap-1.5">
            <input className="input h-8 flex-1 py-0 text-[13px]" placeholder="Your answer" value={answers[q.id] ?? ""}
              onChange={(e) => setAnswers((a) => ({ ...a, [q.id]: e.target.value }))} />
            <button className="btn-primary h-8 px-3 text-[13px]" disabled={!(answers[q.id] ?? "").trim()}>Answer</button>
            <button type="button" className="btn-ghost h-8 px-2 text-[12px] text-faint" onClick={() => void act(() => api.dismissQuestion(q.id)).then(reload)}>Skip</button>
          </div>
        </form>
      ))}
    </div>
  );
}

// ─────────────────────────────────────────────────────────────── about you
function AboutYou({ data, reload }: { data: Partner; reload: () => void }) {
  const sections = Object.keys(data.profile_sections);
  const [section, setSection] = useState(sections[0] ?? "identity");
  const [text, setText] = useState("");
  const bySection = (s: string) => data.profile.filter((f) => f.section === s);
  return (
    <>
      <p className="text-sm text-muted">
        Everything here goes into Cadence's instructions in every project. It learns from your conversations; things it inferred are marked
        <span className="chip mx-1 border-warn/40 text-warn">unconfirmed</span>until you confirm them. Edit or remove anything.
      </p>
      <form className="card flex flex-wrap items-center gap-2 p-3" onSubmit={async (e) => {
        e.preventDefault();
        if (await act(() => api.addFact(text, section))) { setText(""); reload(); }
      }}>
        <select className="input h-9 w-40 py-0" value={section} onChange={(e) => setSection(e.target.value)} title={data.profile_sections[section]}>
          {sections.map((s) => <option key={s} value={s}>{s}</option>)}
        </select>
        <input className="input h-9 min-w-[14rem] flex-1 py-0" placeholder={data.profile_sections[section]} value={text} onChange={(e) => setText(e.target.value)} />
        <button className="btn-primary h-9" disabled={!text.trim()}><Plus size={15} /> Tell Cadence</button>
      </form>
      {data.profile.length === 0 && (
        <Empty icon={<HeartHandshake size={18} />} title="Nothing yet">
          Chat normally and Cadence will pick things up, or try “Get to know me” from a new chat in Home.
        </Empty>
      )}
      {sections.filter((s) => bySection(s).length).map((s) => (
        <div key={s} className="card p-4">
          <div className="mb-2 flex items-baseline gap-2">
            <div className="text-sm font-medium capitalize">{s}</div>
            <div className="text-xs text-faint">{data.profile_sections[s]}</div>
          </div>
          <div className="space-y-1">
            {bySection(s).map((f) => <FactRow key={f.id} fact={f} reload={reload} />)}
          </div>
        </div>
      ))}
    </>
  );
}

function FactRow({ fact, reload }: { fact: Fact; reload: () => void }) {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(fact.text);
  if (editing) {
    return (
      <form className="flex gap-1.5" onSubmit={async (e) => {
        e.preventDefault();
        if (await act(() => api.editFact(fact.id, { text }))) { setEditing(false); reload(); }
      }}>
        <input className="input h-8 flex-1 py-0 text-[13px]" autoFocus value={text} onChange={(e) => setText(e.target.value)} />
        <button className="btn-primary h-8 px-3 text-[13px]">Save</button>
        <button type="button" className="btn-ghost h-8 px-2 text-[13px]" onClick={() => setEditing(false)}>Cancel</button>
      </form>
    );
  }
  return (
    <div className="group flex items-center gap-2 rounded-md px-2 py-1 hover:bg-raised/60">
      <span className="min-w-0 flex-1 text-[13.5px]">{fact.text}</span>
      {fact.confidence === "tentative" && (
        <>
          <span className="chip border-warn/40 text-warn" title={`inferred from ${fact.source}, seen ${fact.evidence}×`}>unconfirmed</span>
          <button className="btn-ghost h-7 px-2 text-[12px] text-ok" title="Yes, that's right" onClick={() => void act(() => api.editFact(fact.id, {})).then(reload)}>
            <Check size={13} /> Confirm
          </button>
        </>
      )}
      <button className="rounded p-1 text-faint opacity-0 hover:text-ink group-hover:opacity-100" title="Edit" onClick={() => setEditing(true)}><Pencil size={13} /></button>
      <ConfirmButton label="Forget" className="opacity-0 group-hover:opacity-100" onConfirm={() => void act(() => api.forgetFact(fact.id)).then(reload)} />
    </div>
  );
}

// ───────────────────────────────────────────────────────────── environment
function Environment({ data, reload }: { data: Partner; reload: () => void }) {
  const env = data.environment;
  const s = env.survey;
  const sections = Object.keys(data.environment_sections);
  const [section, setSection] = useState("places");
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  return (
    <>
      <div className="card p-4">
        <div className="mb-3 flex items-center gap-2">
          <Cpu size={15} className="text-brand" />
          <div className="flex-1 text-sm font-medium">This machine</div>
          <span className="text-xs text-faint">{s.at ? `surveyed ${ago(s.at)}` : "not surveyed"}</span>
          <button className="btn-outline h-8 px-2.5 text-[12px]" disabled={busy} onClick={async () => {
            setBusy(true); await act(() => api.resurvey()); setBusy(false); reload();
          }}><Busy on={busy}><RefreshCw size={13} /></Busy> Look again</button>
        </div>
        {s.os ? (
          <dl className="grid gap-x-6 gap-y-1.5 text-[13px] sm:grid-cols-2">
            <Row k="System" v={`${s.os} · ${s.arch}`} />
            <Row k="Hardware" v={`${s.cpus} CPUs · ${s.memory_gb} GB RAM · ${s.disk_free_gb} GB free`} />
            <Row k="Shell & desktop" v={[s.shell, s.desktop].filter(Boolean).join(" · ") || "—"} />
            <Row k="Time & locale" v={[s.timezone, s.locale].filter(Boolean).join(" · ")} />
            <div className="sm:col-span-2"><Row k="Installed" v={(s.programs ?? []).join(", ") || "—"} /></div>
            <div className="sm:col-span-2"><Row k="Your folders" v={Object.entries(s.user_dirs ?? {}).map(([d, n]) => `~/${d} (${n})`).join(", ") || "—"} /></div>
          </dl>
        ) : <p className="text-sm text-muted">Turned off, or not run yet.</p>}
        <p className="mt-3 text-xs text-faint">Only names and counts are read, never file contents. Turn this off in the Trust tab.</p>
      </div>
      <form className="card flex flex-wrap items-center gap-2 p-3" onSubmit={async (e) => {
        e.preventDefault();
        if (await act(() => api.addEnvNote(text, section))) { setText(""); reload(); }
      }}>
        <select className="input h-9 w-36 py-0" value={section} onChange={(e) => setSection(e.target.value)}>
          {sections.map((x) => <option key={x} value={x}>{x}</option>)}
        </select>
        <input className="input h-9 min-w-[14rem] flex-1 py-0" placeholder={data.environment_sections[section]} value={text} onChange={(e) => setText(e.target.value)} />
        <button className="btn-primary h-9" disabled={!text.trim()}><Plus size={15} /> Add</button>
      </form>
      {sections.map((x) => {
        const notes = env.notes.filter((n) => n.section === x);
        if (!notes.length) return null;
        return (
          <div key={x} className="card p-4">
            <div className="mb-2 flex items-baseline gap-2">
              <div className="text-sm font-medium capitalize">{x}</div>
              <div className="text-xs text-faint">{data.environment_sections[x]}</div>
            </div>
            {notes.map((n) => (
              <div key={n.id} className="group flex items-center gap-2 rounded-md px-2 py-1 hover:bg-raised/60">
                <span className="flex-1 text-[13.5px]">{n.text}</span>
                <span className="text-[11px] text-faint">{n.source}</span>
                <ConfirmButton label="Forget" className="opacity-0 group-hover:opacity-100" onConfirm={() => void act(() => api.forgetEnvNote(n.id)).then(reload)} />
              </div>
            ))}
          </div>
        );
      })}
    </>
  );
}

function Row({ k, v }: { k: string; v: string }) {
  return (
    <div className="flex gap-2">
      <dt className="w-28 shrink-0 text-faint">{k}</dt>
      <dd className="min-w-0 text-ink">{v}</dd>
    </div>
  );
}

// ──────────────────────────────────────────────────────────────── schedule
function ScheduleTab({ data, reload, project }: { data: Partner; reload: () => void; project: string }) {
  const [title, setTitle] = useState("");
  const [when, setWhen] = useState("");
  const [action, setAction] = useState<Schedule["action"]>("reminder");
  const [prompt, setPrompt] = useState("");
  return (
    <>
      <form className="card space-y-2 p-4" onSubmit={async (e) => {
        e.preventDefault();
        const r = await act(() => api.addSchedule({ title, when, action, prompt, project }), "Scheduled");
        if (r) { setTitle(""); setWhen(""); setPrompt(""); reload(); }
      }}>
        <div className="flex flex-wrap gap-2">
          <select className="input h-9 w-32 py-0" value={action} onChange={(e) => setAction(e.target.value as Schedule["action"])}>
            <option value="reminder">Remind me</option>
            <option value="task">Do a task</option>
            <option value="checkin">Check in</option>
          </select>
          <input className="input h-9 min-w-[12rem] flex-1 py-0" placeholder={action === "task" ? "e.g. Tidy my Downloads folder" : "e.g. Call the dentist"}
            value={title} onChange={(e) => setTitle(e.target.value)} />
          <input className="input h-9 w-48 py-0 font-mono text-[13px]" placeholder="daily 08:30" value={when} onChange={(e) => setWhen(e.target.value)} />
          <button className="btn-primary h-9" disabled={!title.trim() || !when.trim()}><Plus size={15} /> Add</button>
        </div>
        {action === "task" && (
          <textarea className="input min-h-[60px] text-[13px]" placeholder="What should it do each time? (defaults to the title; runs in the current project)" value={prompt} onChange={(e) => setPrompt(e.target.value)} />
        )}
        <p className="text-[12px] text-faint">
          When: <span className="font-mono">in 20m · tomorrow 08:00 · 2026-12-01 09:00 · every 2h · daily 08:30 · weekdays 09:00 · mon,fri 18:00 · monthly 1 09:00</span>.
          You can also just ask in chat (“remind me every Friday at 5 to send the invoice”).
        </p>
      </form>
      {data.schedules.length === 0 ? <Empty icon={<BellRing size={18} />} title="Nothing scheduled" /> : (
        <div className="card divide-y divide-line">
          {data.schedules.map((s) => (
            <div key={s.id} className={clsx("flex items-center gap-3 px-4 py-2.5", !s.enabled && "opacity-50")}>
              <Toggle on={s.enabled} label="enabled" onChange={(v) => void act(() => api.editSchedule(s.id, { enabled: v })).then(reload)} />
              <div className="min-w-0 flex-1">
                <div className="truncate text-[13.5px]">
                  <span className="chip mr-1.5 border-line text-muted">{s.action}</span>{s.title}
                  {s.source !== "user" && <span className="ml-1.5 text-[11px] text-faint">by {s.source === "system" ? "Cadence" : "the agent"}</span>}
                </div>
                <div className="text-xs text-faint">{s.describe} · {s.enabled ? `next ${s.next}` : "off"}{s.runs ? ` · ran ${s.runs}×` : ""}{s.prompt ? ` · ${s.prompt.slice(0, 80)}` : ""}</div>
              </div>
              <button className="btn-ghost h-7 px-2 text-[12px]" title="Run it now" onClick={() => void act(() => api.runSchedule(s.id), "Done").then(reload)}><Play size={13} /></button>
              {s.source !== "system" && <ConfirmButton onConfirm={() => void act(() => api.deleteSchedule(s.id)).then(reload)} />}
            </div>
          ))}
        </div>
      )}
    </>
  );
}

// ────────────────────────────────────────────────────────────────── growth
function Growth({ caps }: { caps: Capability[] }) {
  if (!caps.length) {
    return (
      <Empty icon={<Sprout size={18} />} title="No track record yet">
        Every finished task counts toward the abilities it used, and your thumbs up or down on replies counts double. Areas that keep failing become ideas for building a skill.
      </Empty>
    );
  }
  return (
    <>
      <p className="text-sm text-muted">
        What Cadence has been doing and how well, from task outcomes and your feedback. It sees this too: it leans on its strengths and slows down where it struggles.
      </p>
      <div className="card divide-y divide-line">
        {caps.map((c) => (
          <div key={c.id} className="flex items-center gap-3 px-4 py-2.5">
            <div className="w-44 min-w-0 truncate text-[13.5px] font-medium" title={c.area}>{c.area}</div>
            <span className={clsx("chip w-20 justify-center", LEVEL_TONE[c.level])}>{c.level}</span>
            <div className="relative h-1.5 flex-1 overflow-hidden rounded-full bg-raised" title={`smoothed success ${Math.round(c.score * 100)}%`}>
              <div className={clsx("absolute inset-y-0 left-0 rounded-full", c.score >= 0.8 ? "bg-ok" : c.score >= 0.5 ? "bg-info" : "bg-bad")} style={{ width: `${c.score * 100}%` }} />
            </div>
            <div className="w-36 text-right text-xs text-faint">
              {c.successes}/{c.attempts} done{c.praise || c.complaints ? ` · 👍${c.praise} 👎${c.complaints}` : ""}
            </div>
            <div className="flex w-24 justify-end gap-0.5" title="latest outcomes">
              {c.history.slice(-10).map((h, i) => (
                <span key={i} title={`${h.outcome}: ${h.title}`}
                  className={clsx("h-3 w-1.5 rounded-sm", h.outcome === "done" || h.outcome === "praised" ? "bg-ok/70" : "bg-bad/70")} />
              ))}
            </div>
          </div>
        ))}
      </div>
    </>
  );
}

// ─────────────────────────────────────────────────────────────────── trust
function Trust({ data, reload }: { data: Partner; reload: () => void }) {
  const [settings, setSettings] = useState<Settings | null>(null);
  useEffect(() => void api.settings().then(setSettings).catch(() => undefined), []);
  const patch = async (p: Record<string, unknown>) => {
    const s = await act(() => api.patchSettings(p), "Saved");
    if (s) { setSettings(s); reload(); }
  };
  const t = data.trust;
  const tools = Array.from(new Set([...Object.keys(t.tools), ...Object.keys(t.ledger)])).sort();
  const [when, setWhen] = useState("");
  useEffect(() => setWhen(settings?.checkin.when ?? ""), [settings]);
  return (
    <>
      <div className="card space-y-3 p-4">
        <div className="text-sm font-medium">How much may Cadence do on its own?</div>
        <div className="grid gap-2 sm:grid-cols-3">
          {MODES.map((m) => (
            <button key={m.id} onClick={() => void patch({ trust: { mode: m.id } })}
              className={clsx("rounded-xl border p-3 text-left transition", t.mode === m.id ? "border-brand/60 bg-brand/10" : "border-line hover:border-faint")}>
              <div className={clsx("text-sm font-medium", t.mode === m.id && "text-brand")}>{m.label}</div>
              <div className="mt-1 text-xs text-muted">{m.help}</div>
            </button>
          ))}
        </div>
        <div className="flex items-center gap-2 text-[13px] text-muted">
          Outward-facing tools stop asking after
          <input type="number" min={1} className="input h-8 w-16 py-0" defaultValue={t.earn_after}
            onBlur={(e) => Number(e.target.value) !== t.earn_after && void patch({ trust: { earn_after: Number(e.target.value) } })} />
          approvals in a row. Irreversible actions always ask.
        </div>
      </div>
      <div className="card p-4">
        <div className="mb-2 text-sm font-medium">Per-tool rules</div>
        {tools.length === 0 ? <p className="text-sm text-muted">None yet. Tools show up here once Cadence has asked about them.</p> : (
          <div className="divide-y divide-line">
            {tools.map((name) => {
              const rec = t.ledger[name];
              const rule = t.tools[name] ?? "";
              return (
                <div key={name} className="flex items-center gap-3 py-2">
                  <span className="min-w-0 flex-1 truncate font-mono text-[12.5px]">{name}</span>
                  {t.earned.includes(name) && !rule && <span className="chip border-ok/40 text-ok">earned</span>}
                  {rec && <span className="text-xs text-faint">✓{rec.approved} ✗{rec.denied}</span>}
                  <select className="input h-8 w-28 py-0 text-[12.5px]" value={rule}
                    onChange={(e) => void patch({ trust: { tools: { ...t.tools, [name]: e.target.value || undefined } } })}>
                    <option value="">default</option>
                    <option value="auto">always allow</option>
                    <option value="ask">always ask</option>
                    <option value="deny">never</option>
                  </select>
                </div>
              );
            })}
          </div>
        )}
      </div>
      {settings && (
        <div className="card space-y-3 p-4">
          <div className="text-sm font-medium">Check-ins and learning</div>
          <div className="flex flex-wrap items-center gap-3 text-[13px]">
            <Toggle on={settings.checkin.enabled} label="check-ins" onChange={(v) => void patch({ checkin: { enabled: v } })} />
            <span className="text-muted">Write me a check-in</span>
            <input className="input h-8 w-44 py-0 font-mono text-[13px]" value={when} onChange={(e) => setWhen(e.target.value)}
              onBlur={() => when !== settings.checkin.when && void patch({ checkin: { when } })} />
            <span className="text-xs text-faint">sent to the web app and your messaging channels</span>
          </div>
          <div className="flex items-center gap-3 text-[13px]">
            <Toggle on={settings.partner.learn_environment} label="environment survey" onChange={(v) => void patch({ partner: { learn_environment: v } })} />
            <span className="text-muted">Look around this machine daily (programs, folder names, OS; never file contents)</span>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-[13px]">
            <span className="text-muted">.agents folders as context</span>
            <select className="input h-8 w-auto py-0 text-[13px]" value={settings.partner.dotagents}
              onChange={(e) => void patch({ partner: { dotagents: e.target.value } })}>
              <option value="off">off</option>
              <option value="project">project (&lt;project&gt;/.agents)</option>
              <option value="global">global ({settings.partner.agents_dir})</option>
              <option value="both">both (project wins)</option>
            </select>
            <span className="text-xs text-faint">
              instructions, skills, MCP servers, subagents, repeat tasks and memories, read when the folder exists
              {settings.partner.dotagents !== "off" && settings.partner.dotagents !== "project" && !settings.partner.agents_dir_exists
                ? ` (${settings.partner.agents_dir} not found)` : ""}
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-[13px]">
            <span className="text-muted">Home folder</span>
            <input className="input h-8 min-w-[16rem] flex-1 py-0 font-mono text-[12.5px]" defaultValue={settings.partner.home_dir}
              placeholder={settings.partner.home_space}
              onBlur={(e) => e.target.value !== settings.partner.home_dir && void patch({ partner: { home_dir: e.target.value } })} />
          </div>
        </div>
      )}
      <p className="flex items-center gap-1.5 text-xs text-faint"><CircleHelp size={12} /> Tell Cadence about boundaries in chat too (“never email my boss without asking”). They are kept under About you → boundaries.</p>
    </>
  );
}
