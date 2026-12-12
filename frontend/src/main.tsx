import React, { useEffect, useState } from "react";
import ReactDOM from "react-dom/client";
import App, { Login } from "./App";
import { get } from "./api";
import { AfterHours } from "./AfterHours";
import { Lab } from "./Lab";
import "./index.css";

/** The same page serves the trading dashboard and the always-on lab service (Backtest
 * Lab + after-hours view): /api/me says which server answered. */
type Me = { mode?: string; logged_in?: boolean; engine?: boolean };

function Root() {
  const [me, setMe] = useState<Me | null>(null);
  const check = () => { get<Me>("/api/me").then(setMe).catch(() => setMe({})); };
  useEffect(check, []);
  // one address (D120): switch between live and after-hours when the engine starts/stops
  useEffect(() => {
    const t = setInterval(() => {
      get<Me>("/api/me").then((m) => setMe((old) => (old && old.engine === m.engine && old.logged_in === m.logged_in ? old : m))).catch(() => undefined);
    }, 30_000);
    return () => clearInterval(t);
  }, []);
  if (me === null) return <p className="p-6 text-slate-400">Connecting…</p>;
  if (me.mode !== "lab") return <App />;
  if (!me.logged_in) return <Login title="Algo Desk" done={check} />;
  // inside the trading dashboard's Backtest tab (iframe): the Lab alone
  if (new URLSearchParams(location.search).has("embed")) return <div className="mx-auto max-w-7xl p-2 sm:p-4"><Lab /></div>;
  return me.engine ? <App key="live" /> : <AfterHours key="after" />;
}

// installable app (D120): the service worker caches the page shell and picks up a new
// version by itself; when one takes over, the page reloads once
if ("serviceWorker" in navigator && window.isSecureContext) {
  navigator.serviceWorker.register("/sw.js").then((reg) => {
    setInterval(() => reg.update().catch(() => undefined), 30 * 60_000);
  }).catch(() => undefined);
  let reloaded = false;
  navigator.serviceWorker.addEventListener("controllerchange", () => {
    if (!reloaded && navigator.serviceWorker.controller) { reloaded = true; location.reload(); }
  });
}

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <Root />
  </React.StrictMode>,
);
