import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter, NavLink, Route, Routes } from "react-router-dom";
import { Activity, Code2, Cpu, MessageSquare, Network, SlidersHorizontal } from "lucide-react";
import Chat from "./pages/Chat";
import Office from "./pages/Office";
import Tune from "./pages/Tune";
import Monitor from "./pages/Monitor";
import Settings from "./pages/Settings";
import "./index.css";

const NAV = [
  { to: "/", label: "Chat", icon: MessageSquare },
  { to: "/office", label: "Office", icon: Network },
  { to: "/tune", label: "Tune", icon: Cpu },
  { to: "/monitor", label: "Monitor", icon: Activity },
  { to: "/settings", label: "Settings", icon: SlidersHorizontal },
];

function Shell() {
  return (
    <div className="flex h-dvh flex-col">
      <header className="flex items-center gap-4 border-b border-line bg-panel px-4 py-2.5">
        <div className="flex items-center gap-2 font-semibold">
          <span className="grid h-7 w-7 place-items-center rounded-md bg-accent text-xs font-bold text-white">C</span>
          CoreLM
        </div>
        <nav className="flex gap-1 overflow-x-auto">
          {NAV.map(({ to, label, icon: Icon }) => (
            <NavLink
              key={to}
              to={to}
              end
              className={({ isActive }) =>
                `flex items-center gap-1.5 rounded-md px-3 py-1.5 text-sm ${isActive ? "bg-accent/10 text-accent" : "text-mute hover:text-ink"}`
              }
            >
              <Icon size={15} /> <span className="hidden sm:inline">{label}</span>
            </NavLink>
          ))}
        </nav>
        <a
          href="https://github.com/Purush0tham/CoreLM"
          target="_blank"
          rel="noreferrer"
          title="CoreLM by M J Purushotham Gowda, AGPL-3.0"
          className="ml-auto flex shrink-0 items-center gap-1.5 text-sm text-mute hover:text-ink"
        >
          <Code2 size={15} /> <span className="sr-only sm:not-sr-only">Source code</span>
        </a>
      </header>
      <main className="min-h-0 flex-1 overflow-y-auto">
        <Routes>
          <Route path="/" element={<Chat />} />
          <Route path="/office" element={<Office />} />
          <Route path="/tune" element={<Tune />} />
          <Route path="/monitor" element={<Monitor />} />
          <Route path="/settings" element={<Settings />} />
        </Routes>
      </main>
    </div>
  );
}

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <BrowserRouter>
      <Shell />
    </BrowserRouter>
  </React.StrictMode>,
);
