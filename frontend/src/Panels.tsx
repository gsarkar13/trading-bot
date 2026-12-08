import { useState } from "react";
import { post } from "./api";
import type { Status } from "./types";

export function SemiTasks({ s, onError }: { s: Status; onError: (m: string) => void }) {
  const [price, setPrice] = useState<Record<string, string>>({});
  if (s.semi_tasks.length === 0) return null;
  const act = (p: Promise<unknown>) => p.catch((e: Error) => onError(e.message));
  return (
    <div className="card space-y-2">
      <h2 className="text-sm font-semibold text-amber-300">SEMI order tasks</h2>
      {s.semi_tasks.map((t) => (
        <div key={t.uid} className="rounded border border-amber-800 p-2 text-xs">
          <pre className="whitespace-pre-wrap">{t.message}</pre>
          <div className="mt-1 flex flex-wrap items-center gap-1">
            <input className="inp w-24" placeholder="price" value={price[t.uid] ?? ""} onChange={(e) => setPrice({ ...price, [t.uid]: e.target.value })} />
            {t.status === "SENT" && (
              <>
                <button className="btn" onClick={() => act(post(`/api/semi/${t.uid}/placed`, { price: price[t.uid] }))}>Placed at ₹</button>
                <button className="btn" onClick={() => act(post(`/api/semi/${t.uid}/skip`))}>Skipped</button>
              </>
            )}
            {t.status === "CONFIRMED" && (
              <button className="btn" onClick={() => act(post(`/api/semi/${t.uid}/stop-placed`))}>Stop placed</button>
            )}
            {(t.status === "CONFIRMED" || t.status === "STOP_SEEN") && (
              <button className="btn" onClick={() => act(post(`/api/semi/${t.uid}/exited`, { price: price[t.uid] }))}>Exited at ₹</button>
            )}
          </div>
        </div>
      ))}
    </div>
  );
}
