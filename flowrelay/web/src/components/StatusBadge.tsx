import type { JobStatus } from "../api/types";

const JOB_STYLE_MAP: Record<JobStatus, { label: string; cls: string }> = {
  QUEUED: {
    label: "Queued",
    cls: "bg-sky-500/15 text-sky-300 border-sky-500/30",
  },
  DUBBING: {
    label: "Dubbing",
    cls: "bg-indigo-500/15 text-indigo-300 border-indigo-500/30 animate-pulse",
  },
  DUB_PAUSED_NO_KEYS: {
    label: "Paused · Quota",
    cls: "bg-amber-500/15 text-amber-300 border-amber-500/30",
  },
  FAILED_DUB: {
    label: "Dub Failed",
    cls: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  },
  IN_REVIEW: {
    label: "In Review",
    cls: "bg-violet-500/15 text-violet-300 border-violet-500/30",
  },
  REGENERATE_REQUESTED: {
    label: "Re-dubbing",
    cls: "bg-indigo-500/15 text-indigo-300 border-indigo-500/30 animate-pulse",
  },
  APPROVED: {
    label: "Queued to Post",
    cls: "bg-cyan-500/15 text-cyan-300 border-cyan-500/30",
  },
  PUBLISHING_NOW: {
    label: "Publishing",
    cls: "bg-sky-500/15 text-sky-300 border-sky-500/30 animate-pulse",
  },
  PUBLISHED: {
    label: "Published",
    cls: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
  },
  FAILED_PUBLISH: {
    label: "Publish Failed",
    cls: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  },
  EXPIRED: {
    label: "Expired",
    cls: "bg-zinc-700/40 text-zinc-400 border-zinc-600/40",
  },
  DECLINED: {
    label: "Declined",
    cls: "bg-zinc-800 text-zinc-400 border-zinc-700",
  },
};

const GENERIC_STYLE_MAP: Record<string, string> = {
  ACTIVE: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
  PUBLISHED: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
  OK: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
  SUCCESS: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
  PENDING: "bg-sky-500/15 text-sky-300 border-sky-500/30",
  COOLDOWN: "bg-amber-500/15 text-amber-300 border-amber-500/30",
  EXHAUSTED: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  INVALID: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  BILLING_EXHAUSTED: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  FAILED: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  DISABLED: "bg-zinc-800 text-zinc-400 border-zinc-700",
  SKIPPED: "bg-zinc-800 text-zinc-400 border-zinc-700",
  NONE: "bg-zinc-800 text-zinc-400 border-zinc-700",
};

export function StatusBadge({
  status,
  className = "",
}: {
  status: JobStatus | string;
  className?: string;
}) {
  const jobMeta = JOB_STYLE_MAP[status as JobStatus];
  if (jobMeta) {
    return (
      <span
        className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-[11px] font-medium tracking-tight whitespace-nowrap ${jobMeta.cls} ${className}`}
      >
        {jobMeta.label}
      </span>
    );
  }
  const upper = status.toUpperCase();
  const cls =
    GENERIC_STYLE_MAP[upper] ??
    "bg-zinc-800 text-zinc-300 border-zinc-700";
  return (
    <span
      className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium tracking-tight whitespace-nowrap ${cls} ${className}`}
    >
      {status}
    </span>
  );
}
