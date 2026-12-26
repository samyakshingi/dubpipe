import { useEffect, useState, type ReactNode } from "react";
import { NavLink } from "react-router";
import {
  BarChart3,
  Film,
  KeyRound,
  LogOut,
  Settings2,
  Sparkles,
} from "lucide-react";
import { formatIstClock } from "../api/client";
import { useEventStreamStatus } from "../api/useEventStream";

const NAV_ITEMS = [
  { to: "/", label: "Queue", icon: Film, end: true },
  { to: "/keys", label: "Keys", icon: KeyRound, end: false },
  { to: "/analytics", label: "Analytics", icon: BarChart3, end: false },
  { to: "/settings", label: "Settings", icon: Settings2, end: false },
] as const;

export function AppShell({
  children,
  onLogout,
}: {
  children: ReactNode;
  onLogout: () => void;
}) {
  const sseStatus = useEventStreamStatus();
  const [istClock, setIstClock] = useState(() => formatIstClock());

  useEffect(() => {
    const timer = window.setInterval(() => {
      setIstClock(formatIstClock());
    }, 1000);
    return () => window.clearInterval(timer);
  }, []);

  const sseDotCls =
    sseStatus === "live"
      ? "bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.7)]"
      : sseStatus === "reconnecting"
        ? "bg-amber-400 animate-pulse"
        : "bg-zinc-500";
  const sseLabel =
    sseStatus === "live"
      ? "Live"
      : sseStatus === "reconnecting"
        ? "Reconnecting"
        : "Offline";

  return (
    <div className="min-h-screen bg-[#0B0D10] text-zinc-100 lg:flex">
      {/* Desktop slim sidebar */}
      <aside className="hidden lg:fixed lg:inset-y-0 lg:left-0 lg:z-30 lg:flex lg:w-56 lg:flex-col lg:border-r lg:border-[#242A36] lg:bg-[#101318]">
        <div className="flex h-16 items-center gap-2.5 border-b border-[#242A36] px-4">
          <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-indigo-600/20 text-indigo-400 ring-1 ring-indigo-500/30">
            <Sparkles className="h-4 w-4" />
          </div>
          <div className="min-w-0">
            <div className="truncate text-sm font-semibold tracking-tight text-zinc-100">
              FlowRelay
            </div>
            <div className="text-[10px] font-medium tracking-wider text-zinc-500 uppercase">
              DubPipe Studio
            </div>
          </div>
        </div>

        <nav className="flex-1 space-y-1 p-3" aria-label="Main navigation">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            return (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.end}
                className={({ isActive }) =>
                  `flex min-h-[40px] items-center gap-2.5 rounded-xl px-3 text-sm font-medium transition ${
                    isActive
                      ? "bg-indigo-600/15 text-indigo-300 ring-1 ring-indigo-500/25"
                      : "text-zinc-400 hover:bg-[#1A1F28] hover:text-zinc-100"
                  }`
                }
              >
                <Icon className="h-4 w-4 shrink-0" />
                <span>{item.label}</span>
              </NavLink>
            );
          })}
        </nav>

        <div className="space-y-3 border-t border-[#242A36] p-3.5">
          <div className="flex items-center justify-between rounded-lg bg-[#13161C] px-2.5 py-2 text-xs">
            <span className="flex items-center gap-2 text-zinc-300">
              <span className={`h-2 w-2 rounded-full ${sseDotCls}`} />
              {sseLabel}
            </span>
            <span className="tabular-nums text-[11px] text-zinc-400">
              {istClock.replace(" IST", "")}
            </span>
          </div>
          <button
            type="button"
            onClick={onLogout}
            className="flex w-full items-center gap-2 rounded-xl px-3 py-2 text-xs font-medium text-zinc-400 transition hover:bg-[#1A1F28] hover:text-zinc-100"
          >
            <LogOut className="h-3.5 w-3.5" />
            Sign Out
          </button>
        </div>
      </aside>

      {/* Mobile top bar */}
      <header className="sticky top-0 z-30 flex h-13 items-center justify-between border-b border-[#242A36] bg-[#101318]/95 px-4 backdrop-blur-md lg:hidden">
        <div className="flex items-center gap-2">
          <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-indigo-600/20 text-indigo-400 ring-1 ring-indigo-500/30">
            <Sparkles className="h-3.5 w-3.5" />
          </div>
          <span className="text-sm font-semibold tracking-tight">
            FlowRelay Studio
          </span>
        </div>
        <div className="flex items-center gap-3 text-[11px]">
          <span className="tabular-nums text-zinc-400">{istClock}</span>
          <span
            className="inline-flex items-center gap-1.5 rounded-full border border-[#242A36] bg-[#13161C] px-2 py-0.5 text-zinc-300"
            title={`Realtime stream: ${sseLabel}`}
          >
            <span className={`h-1.5 w-1.5 rounded-full ${sseDotCls}`} />
            <span className="hidden sm:inline">{sseLabel}</span>
          </span>
        </div>
      </header>

      {/* Main content area */}
      <main className="flex-1 pb-24 lg:ml-56 lg:pb-8">
        <div className="mx-auto w-full max-w-7xl px-3.5 py-4 sm:px-5 lg:px-8 lg:py-6">
          {children}
        </div>
      </main>

      {/* Mobile bottom nav */}
      <nav
        aria-label="Mobile navigation"
        className="safe-bottom fixed inset-x-0 bottom-0 z-30 flex items-center justify-around border-t border-[#242A36] bg-[#101318]/95 pt-1.5 backdrop-blur-md lg:hidden"
      >
        {NAV_ITEMS.map((item) => {
          const Icon = item.icon;
          return (
            <NavLink
              key={item.to}
              to={item.to}
              end={item.end}
              className={({ isActive }) =>
                `flex min-h-[44px] min-w-[64px] flex-col items-center justify-center gap-0.5 rounded-xl px-2 text-[11px] font-medium transition ${
                  isActive ? "text-indigo-400" : "text-zinc-500"
                }`
              }
            >
              <Icon className="h-5 w-5" />
              <span>{item.label}</span>
            </NavLink>
          );
        })}
      </nav>
    </div>
  );
}
