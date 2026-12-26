import { useCallback, useEffect, useState } from "react";
import { Link, useParams } from "react-router";
import { ArrowLeft, FileText, Languages, RefreshCw } from "lucide-react";
import { ApiError, api } from "../api/client";
import type { JobDetail, VoicesCatalogResponse } from "../api/types";
import { useEventSubscription } from "../api/useEventStream";
import { CaptionPublishPanel } from "../components/CaptionPublishPanel";
import { ScriptVoiceEditor } from "../components/ScriptVoiceEditor";
import { StatusBadge } from "../components/StatusBadge";
import { useToast } from "../components/ToastStack";
import { VideoPlayerCard } from "../components/VideoPlayerCard";

export function JobDetailPage() {
  const { jobId: rawId } = useParams();
  const jobId = Number.parseInt(rawId ?? "", 10);
  const { pushToast } = useToast();

  const [job, setJob] = useState<JobDetail | null>(null);
  const [catalog, setCatalog] = useState<VoicesCatalogResponse | null>(null);
  const [activeTab, setActiveTab] = useState<"script" | "caption">("script");
  const [loading, setLoading] = useState(true);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [cacheKey, setCacheKey] = useState(1);

  const loadJob = useCallback(async () => {
    if (!Number.isFinite(jobId) || jobId <= 0) {
      setErrorMsg("Invalid job ID.");
      setLoading(false);
      return;
    }
    try {
      const detail = await api.getJob(jobId);
      setJob(detail);
      setErrorMsg(null);
    } catch (err) {
      setErrorMsg(
        err instanceof ApiError ? err.detail : "Failed to load job detail."
      );
    } finally {
      setLoading(false);
    }
  }, [jobId]);

  useEffect(() => {
    setLoading(true);
    void loadJob();
  }, [loadJob]);

  useEffect(() => {
    api
      .getVoicesCatalog()
      .then(setCatalog)
      .catch(() => {
        // Non-fatal fallback
      });
  }, []);

  useEventSubscription(["job_updated", "publish_completed"], (_evt, payload) => {
    if (payload.job_id !== undefined && payload.job_id !== jobId) return;
    setCacheKey((k) => k + 1);
    void loadJob();
  });

  if (loading) {
    return (
      <div className="space-y-4">
        <div className="h-8 w-40 animate-pulse rounded-lg bg-[#13161C]" />
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
          <div className="h-96 animate-pulse rounded-2xl bg-[#13161C] lg:col-span-5" />
          <div className="h-96 animate-pulse rounded-2xl bg-[#13161C] lg:col-span-7" />
        </div>
      </div>
    );
  }

  if (errorMsg || !job) {
    return (
      <div className="rounded-2xl border border-rose-500/30 bg-rose-500/10 p-6 text-center">
        <p className="text-sm font-medium text-rose-200">
          {errorMsg || "Job not found."}
        </p>
        <Link
          to="/"
          className="mt-4 inline-flex items-center gap-1.5 rounded-xl bg-[#1A1F28] px-4 py-2 text-xs font-semibold text-zinc-100 hover:bg-zinc-800"
        >
          <ArrowLeft className="h-3.5 w-3.5" />
          Back to Queue
        </Link>
      </div>
    );
  }

  return (
    <div className="space-y-4">
      {/* Top breadcrumb + status */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-3">
          <Link
            to="/"
            className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-xl border border-[#242A36] bg-[#13161C] text-zinc-300 transition hover:bg-[#1A1F28] hover:text-white"
            aria-label="Back to Queue"
          >
            <ArrowLeft className="h-4 w-4" />
          </Link>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="truncate text-base font-semibold tracking-tight text-zinc-100 sm:text-lg">
                {job.headline || `Reel Job #${job.job_id}`}
              </h1>
              <StatusBadge status={job.status} />
            </div>
            <p className="tabular-nums text-[11px] text-zinc-500">
              Job #{job.job_id}
              {job.dub_run?.dubpipe_job_id
                ? ` · ${job.dub_run.dubpipe_job_id}`
                : ""}
            </p>
          </div>
        </div>

        <button
          type="button"
          onClick={() => {
            setCacheKey((k) => k + 1);
            void loadJob();
            pushToast("Refreshed job detail.", "info");
          }}
          className="inline-flex min-h-[36px] items-center gap-1.5 rounded-xl border border-[#242A36] bg-[#13161C] px-3 text-xs font-medium text-zinc-300 transition hover:bg-[#1A1F28] hover:text-zinc-100"
        >
          <RefreshCw className="h-3.5 w-3.5" />
          Refresh
        </button>
      </div>

      {/* Responsive split */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-12 lg:items-start">
        <div className="lg:sticky lg:top-6 lg:col-span-5">
          <VideoPlayerCard job={job} cacheKey={cacheKey} />
        </div>

        <div className="space-y-4 lg:col-span-7">
          {/* Tab switcher */}
          <div className="sticky top-13 z-20 flex gap-1 rounded-xl border border-[#242A36] bg-[#101318]/95 p-1 backdrop-blur-md lg:top-0">
            <button
              type="button"
              onClick={() => setActiveTab("script")}
              className={`flex min-h-[40px] flex-1 items-center justify-center gap-1.5 rounded-lg text-xs font-semibold transition sm:text-sm ${
                activeTab === "script"
                  ? "bg-indigo-600 text-white"
                  : "text-zinc-400 hover:text-zinc-100"
              }`}
            >
              <Languages className="h-4 w-4" />
              Script & Voice
            </button>
            <button
              type="button"
              onClick={() => setActiveTab("caption")}
              className={`flex min-h-[40px] flex-1 items-center justify-center gap-1.5 rounded-lg text-xs font-semibold transition sm:text-sm ${
                activeTab === "caption"
                  ? "bg-indigo-600 text-white"
                  : "text-zinc-400 hover:text-zinc-100"
              }`}
            >
              <FileText className="h-4 w-4" />
              Caption & Publish
            </button>
          </div>

          {activeTab === "script" ? (
            <ScriptVoiceEditor
              job={job}
              catalog={catalog}
              onMutated={() => {
                setCacheKey((k) => k + 1);
                void loadJob();
              }}
            />
          ) : (
            <CaptionPublishPanel
              job={job}
              onMutated={() => {
                void loadJob();
              }}
            />
          )}
        </div>
      </div>
    </div>
  );
}
