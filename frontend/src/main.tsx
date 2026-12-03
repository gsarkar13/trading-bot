import React, { useEffect, useState } from "react";
import ReactDOM from "react-dom/client";
import App, { Login } from "./App";
import { get } from "./api";
import { Lab } from "./Lab";
import "./index.css";

/** The same page serves the trading dashboard and the always-on Backtest Lab: /api/me
 * says which server answered. */
function Root() {
  const [me, setMe] = useState<{ mode?: string; logged_in?: boolean } | null>(null);
  const check = () => { get<{ mode?: string; logged_in?: boolean }>("/api/me").then(setMe).catch(() => setMe({})); };
  useEffect(check, []);
  if (me === null) return <p className="p-6 text-slate-400">Connecting…</p>;
  if (me.mode !== "lab") return <App />;
  if (!me.logged_in) return <Login title="Backtest Lab" done={check} />;
  return <div className="mx-auto max-w-7xl p-2 sm:p-4"><Lab /></div>;
}

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <Root />
  </React.StrictMode>,
);
