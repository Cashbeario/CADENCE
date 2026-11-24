import clsx from "clsx";
import { ChevronUp, ShieldAlert, ShieldCheck } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { api, type Approval } from "../lib/api";
import { socket } from "../lib/socket";
import { useLive } from "../lib/store";
import { act } from "./ui";

const RISK_TONE: Record<string, string> = {
  outbound: "border-warn/40 bg-warn/10 text-warn",
  irreversible: "border-bad/40 bg-bad/10 text-bad",
  shell: "border-info/40 bg-info/10 text-info",
  web: "border-info/40 bg-info/10 text-info",
};

/** Requests to act outside what Cadence may do on its own. A chat that asked waits on the answer;
 *  background work carries on and its task is re-queued once approved. Shown over every view. */
export function Approvals({ hidden, onOpenAll }: { hidden?: boolean; onOpenAll?: () => void }) {
  const [items, setItems] = useState<Approval[]>([]);
  const [open, setOpen] = useState<string | null>(null);
  const [later, setLater] = useState<Set<string>>(new Set()); // collapsed into the pill until something new arrives
  const load = useCallback(() => api.approvals().then(setItems).catch(() => undefined), []);
  useEffect(() => void load(), [load]);
  useEffect(() => socket.onState((up) => up && void load()), [load]);
  useLive(["approval"], () => void load());

  const decide = async (a: Approval, approved: boolean, always = false) => {
    const r = await act(() => api.decide(a.id, approved, always),
      approved ? (always ? `${a.tool} is now allowed without asking` : "Approved") : always ? `${a.tool} is now blocked` : "Declined");
    if (r) setItems((xs) => xs.filter((x) => x.id !== a.id));
  };

  const shown = items.filter((a) => !later.has(a.id));
  if (!items.length || hidden) return null;
  if (!shown.length) {
    return (
      <button onClick={() => setLater(new Set())}
        className="card fixed bottom-4 left-4 z-50 flex items-center gap-2 border-warn/40 px-3 py-2 text-[13px] shadow-lg animate-rise">
        <ShieldAlert size={14} className="text-warn" /> {items.length} waiting for your approval <ChevronUp size={14} className="text-faint" />
      </button>
    );
  }
  return (
    <div className="pointer-events-none fixed right-4 top-4 z-50 flex w-[25rem] max-w-[calc(100vw-2rem)] flex-col gap-2">
      {shown.slice(-3).map((a) => (
        <div key={a.id} className="pointer-events-auto card animate-rise space-y-2 border-warn/40 p-3.5 shadow-xl">
          <div className="flex items-start gap-2">
            <ShieldAlert size={16} className="mt-0.5 shrink-0 text-warn" />
            <div className="min-w-0 flex-1">
              <div className="text-sm font-medium">Cadence wants to use <span className="font-mono">{a.tool}</span></div>
              <div className="mt-0.5 text-xs text-muted">
                {a.reason || "This acts outside what it may do on its own."}
                {a.task ? " · background task: it will resume once you approve" : ""}
              </div>
            </div>
            <span className={clsx("chip shrink-0", RISK_TONE[a.risk] ?? "border-line text-muted")}>{a.risk}</span>
          </div>
          <button className="w-full text-left" onClick={() => setOpen(open === a.id ? null : a.id)}>
            <pre className={clsx("overflow-hidden whitespace-pre-wrap break-all rounded-md bg-raised px-2 py-1.5 font-mono text-[11.5px] text-muted",
              open !== a.id && "max-h-16")}>{JSON.stringify(a.arguments, null, 2)}</pre>
          </button>
          <div className="flex flex-wrap items-center gap-1.5">
            <button className="btn-primary h-8 px-3 text-[13px]" onClick={() => void decide(a, true)}><ShieldCheck size={14} /> Allow once</button>
            {a.risk !== "irreversible" && (
              <button className="btn-outline h-8 px-3 text-[13px]" onClick={() => void decide(a, true, true)} title="Don't ask again for this tool">Always allow</button>
            )}
            <button className="btn-ghost ml-auto h-8 px-2.5 text-[13px] text-faint" title="Hide for now; it keeps waiting"
              onClick={() => setLater((s) => new Set([...s, a.id]))}>Later</button>
            <button className="btn-ghost h-8 px-3 text-[13px] text-bad" onClick={() => void decide(a, false)}>Decline</button>
          </div>
        </div>
      ))}
      {shown.length > 3 && (
        <button className="pointer-events-auto card px-3 py-2 text-left text-xs text-muted" onClick={onOpenAll}>+{shown.length - 3} more waiting. Open Partner.</button>
      )}
    </div>
  );
}
