import { useEffect, useState } from "react";
import {
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Cpu,
  Mic,
  ShieldAlert,
  Sparkles,
} from "lucide-react";
import type { JobDetail, VideoKind } from "../api/types";

export function VideoPlayerCard({
  job,
  cacheKey,
}: {
  job: JobDetail;
  cacheKey: number;
}) {
  const [kind, setKind] = useState<VideoKind>(
    job.video_available.dubbed
      ? "dubbed"
      : job.video_available.raw
        ? "raw"
        : "preview"
  );
  const [qcOpen, setQcOpen] = useState(false);

  useEffect(() => {
    if (!job.video_available[kind]) {
      const next: VideoKind | undefined = (
        ["dubbed", "raw", "preview"] as const
      ).find((k) => job.video_available[k]);
      if (next) setKind(next);
    }
  }, [job.video_available, kind]);

  const qcWarnings = (job.quality_report?.checks ?? []).filter(
    (c) => c.status !== "pass"
  );
  const hasVideo = job.video_available[kind];
  const modelsEntries = Object.entries(job.dub_run?.models_used ?? {});

  const kindButtons: { id: VideoKind; label: string }[] = [
    { id: "dubbed", label: "Dubbed" },
    { id: "raw", label: "Original" },
    { id: "preview", label: "Proxy" },
  ];

  return (
    <div className="space-y-3">
      <div className="overflow-hidden rounded-2xl border border-[#242A36] bg-[#13161C]">
        <div className="flex items-center justify-between border-b border-[#242A36] px-3 py-2">
          <div className="inline-flex rounded-lg bg-[#0B0D10] p-0.5">
            {kindButtons.map((btn) => {
              const available = Boolean(job.video_available[btn.id]);
              const active = kind === btn.id;
              return (
                <button
                  key={btn.id}
                  type="button"
                  disabled={!available}
                  onClick={() => setKind(btn.id)}
                  className={`rounded-md px-2.5 py-1 text-xs font-medium transition disabled:cursor-not-allowed disabled:opacity-35 ${
                    active
                      ? "bg-[#1A1F28] text-zinc-100 shadow-sm"
                      : "text-zinc-400 hover:text-zinc-200"
                  }`}
                >
                  {btn.label}
                </button>
              );
            })}
          </div>
          <span className="tabular-nums text-[11px] text-zinc-500">
            Job #{job.job_id}
          </span>
        </div>

        <div className="bg-black p-2">
          {hasVideo ? (
            <video
              key={`${job.job_id}-${kind}-${cacheKey}`}
              controls
              playsInline
              preload="metadata"
              src={`/api/jobs/${job.job_id}/video?kind=${kind}&v=${cacheKey}`}
              aria-label={`${kind} video player for Job ${job.job_id}`}
              className="mx-auto aspect-[9/16] max-h-[62vh] w-full rounded-xl bg-black object-contain"
            />
          ) : (
            <div className="flex aspect-[9/16] max-h-[45vh] w-full items-center justify-center rounded-xl bg-[#0F1217] text-sm text-zinc-500">
              Video stream unavailable yet
            </div>
          )}
        </div>
      </div>

      {/* Telemetry & QC Card */}
      <div className="rounded-2xl border border-[#242A36] bg-[#13161C] p-3.5">
        <div className="flex flex-wrap items-center gap-2 text-xs">
          {job.dub_run?.voice_used && (
            <span className="inline-flex items-center gap-1.5 rounded-lg border border-[#242A36] bg-[#1A1F28] px-2.5 py-1 text-zinc-200">
              <Mic className="h-3.5 w-3.5 text-indigo-400" />
              {job.dub_run.voice_used}
            </span>
          )}
          {job.dub_run?.genre_archetype && (
            <span className="inline-flex items-center gap-1.5 rounded-lg border border-[#242A36] bg-[#1A1F28] px-2.5 py-1 text-zinc-300">
              <Sparkles className="h-3.5 w-3.5 text-violet-400" />
              {job.dub_run.genre_archetype}
            </span>
          )}
          {job.dub_run?.qc_passed === true && qcWarnings.length === 0 && (
            <span className="inline-flex items-center gap-1 rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-1 font-medium text-emerald-300">
              <CheckCircle2 className="h-3.5 w-3.5" />
              QC Passed
            </span>
          )}
          {(job.dub_run?.qc_passed === false || qcWarnings.length > 0) && (
            <button
              type="button"
              onClick={() => setQcOpen((o) => !o)}
              className="inline-flex items-center gap-1 rounded-lg border border-amber-500/30 bg-amber-500/10 px-2.5 py-1 font-medium text-amber-300 transition hover:bg-amber-500/20"
            >
              <ShieldAlert className="h-3.5 w-3.5" />
              {qcWarnings.length > 0
                ? `${qcWarnings.length} QC warning(s)`
                : "QC Failed"}
              {qcOpen ? (
                <ChevronUp className="h-3.5 w-3.5" />
              ) : (
                <ChevronDown className="h-3.5 w-3.5" />
              )}
            </button>
          )}
        </div>

        {qcOpen && qcWarnings.length > 0 && (
          <div className="mt-3 space-y-1.5 border-t border-[#242A36] pt-3">
            {qcWarnings.map((chk) => (
              <div
                key={chk.name}
                className={`rounded-lg border px-2.5 py-1.5 text-xs ${
                  chk.status === "fail"
                    ? "border-rose-500/30 bg-rose-500/10 text-rose-200"
                    : "border-amber-500/30 bg-amber-500/10 text-amber-200"
                }`}
              >
                <span className="font-semibold">{chk.name}:</span> {chk.message}
              </div>
            ))}
          </div>
        )}

        {modelsEntries.length > 0 && (
          <div className="mt-3 border-t border-[#242A36] pt-2.5">
            <div className="flex items-center gap-1.5 text-[11px] font-medium text-zinc-500">
              <Cpu className="h-3 w-3" />
              Models Used
            </div>
            <div className="mt-1.5 flex flex-wrap gap-1.5">
              {modelsEntries.map(([stage, model]) => (
                <span
                  key={stage}
                  className="rounded-md bg-[#0F1217] px-2 py-0.5 text-[11px] text-zinc-400"
                >
                  <span className="text-zinc-500">{stage}:</span> {model}
                </span>
              ))}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
