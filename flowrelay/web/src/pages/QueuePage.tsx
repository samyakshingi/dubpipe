import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate } from "react-router";
import {
  CheckCircle2,
  Cpu,
  Instagram,
  Mic,
  Play,
  RefreshCw,
  Search,
  ShieldAlert,
  Upload,
  Youtube,
} from "lucide-react";
import { ApiError, api, formatIstDateTime } from "../api/client";
import type {
  BrandItem,
  JobListResponse,
  JobStatus,
  JobSummary,
  VoicesCatalogResponse,
} from "../api/types";
import { useEventSubscription } from "../api/useEventStream";
import { StatusBadge } from "../components/StatusBadge";
import { useToast } from "../components/ToastStack";
import { UploadModal } from "../components/UploadModal";

const FILTER_CHIPS: { key: "" | JobStatus; label: string }[] = [
  { key: "", label: "All" },
  { key: "IN_REVIEW", label: "In Review" },
  { key: "DUBBING", label: "Dubbing" },
  { key: "QUEUED", label: "Queued" },
  { key: "DUB_PAUSED_NO_KEYS", label: "Paused" },
  { key: "APPROVED", label: "Approved" },
  { key: "PUBLISHED", label: "Published" },
  { key: "FAILED_DUB", label: "Failed Dub" },
  { key: "FAILED_PUBLISH", label: "Failed Publish" },
];

export function QueuePage() {
  const navigate = useNavigate();
  const { pushToast } = useToast();
  const [statusFilter, setStatusFilter] = useState<"" | JobStatus>("");
  const [searchInput, setSearchInput] = useState("");
  const [debouncedSearch, setDebouncedSearch] = useState("");
  const [data, setData] = useState<JobListResponse | null>(null);
  const [brands, setBrands] = useState<BrandItem[]>([]);
  const [catalog, setCatalog] = useState<VoicesCatalogResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [uploadOpen, setUploadOpen] = useState(false);
  const [actionBusyId, setActionBusyId] = useState<number | null>(null);

  useEffect(() => {
    const t = window.setTimeout(() => {
      setDebouncedSearch(searchInput.trim());
    }, 250);
    return () => window.clearTimeout(t);
  }, [searchInput]);

  const fetchJobs = useCallback(async () => {
    try {
      const res = await api.listJobs({
        status: statusFilter || undefined,
        search: debouncedSearch || undefined,
        limit: 50,
      });
      setData(res);
    } catch (err) {
      if (err instanceof ApiError && err.status !== 401) {
        pushToast(err.detail, "error");
      }
    } finally {
      setLoading(false);
    }
  }, [statusFilter, debouncedSearch, pushToast]);

  useEffect(() => {
    void fetchJobs();
  }, [fetchJobs]);

  useEffect(() => {
    Promise.all([api.listBrands(), api.getVoicesCatalog()])
      .then(([bRes, vRes]) => {
        setBrands(bRes.items);
        setCatalog(vRes);
      })
      .catch(() => {
        // Non-fatal; upload modal still works with defaults
      });
  }, []);

  useEventSubscription(
    ["job_updated", "queue_changed", "publish_completed"],
    () => {
      void fetchJobs();
    }
  );

  const totalCount = data
    ? Object.values(data.status_counts).reduce((acc, v) => acc + (v ?? 0), 0)
    : 0;

  const inflight = data?.queue.inflight_job_ids ?? [];
  const gpuLabel =
    inflight.length > 0
      ? `GPU Active: Job #${inflight[0]}${inflight.length > 1 ? ` (+${inflight.length - 1})` : ""}`
      : "GPU Idle";

  const handleQuickRetry = async (job: JobSummary) => {
    setActionBusyId(job.job_id);
    try {
      const res =
        job.status === "DUB_PAUSED_NO_KEYS"
          ? await api.resumePausedJob(job.job_id)
          : await api.retryJob(job.job_id);
      pushToast(res.message || `Action queued for Job #${job.job_id}.`, "success");
      void fetchJobs();
    } catch (err) {
      pushToast(err instanceof ApiError ? err.detail : "Action failed.", "error");
    } finally {
      setActionBusyId(null);
    }
  };

  return (
    <div className="space-y-4">
      {/* Header row */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-zinc-100">
            Pipeline Queue
          </h1>
          <p className="text-xs text-zinc-400">
            {totalCount} total job{totalCount === 1 ? "" : "s"} · 24/7 rolling 2h
            publish cooldown
          </p>
        </div>

        <div className="flex items-center gap-2">
          <span
            className={`inline-flex min-h-[38px] items-center gap-1.5 rounded-xl border px-3 text-xs font-medium ${
              inflight.length > 0
                ? "border-indigo-500/35 bg-indigo-500/15 text-indigo-200"
                : "border-[#242A36] bg-[#13161C] text-zinc-400"
            }`}
          >
            <Cpu className="h-3.5 w-3.5" />
            {gpuLabel}
          </span>

          <button
            type="button"
            onClick={() => setUploadOpen(true)}
            className="inline-flex min-h-[38px] items-center gap-1.5 rounded-xl bg-indigo-600 px-3.5 text-sm font-semibold text-white transition hover:bg-indigo-500"
          >
            <Upload className="h-4 w-4" />
            <span>+ Upload Reel</span>
          </button>
        </div>
      </div>

      {/* Filter chips */}
      <div className="no-scrollbar flex items-center gap-2 overflow-x-auto pb-1">
        {FILTER_CHIPS.map((chip) => {
          const active = statusFilter === chip.key;
          const count =
            chip.key === ""
              ? totalCount
              : (data?.status_counts[chip.key] ?? 0);
          return (
            <button
              key={chip.key || "ALL"}
              type="button"
              onClick={() => setStatusFilter(chip.key)}
              className={`inline-flex min-h-[36px] shrink-0 items-center gap-1.5 rounded-full border px-3 text-xs font-medium transition ${
                active
                  ? "border-indigo-500/45 bg-indigo-600/20 text-indigo-200"
                  : "border-[#242A36] bg-[#13161C] text-zinc-400 hover:bg-[#1A1F28] hover:text-zinc-200"
              }`}
            >
              <span>{chip.label}</span>
              <span className="tabular-nums rounded-full bg-black/30 px-1.5 py-0.2 text-[10px]">
                {count}
              </span>
            </button>
          );
        })}
      </div>

      {/* Search input */}
      <div className="relative">
        <Search className="pointer-events-none absolute top-1/2 left-3.5 h-4 w-4 -translate-y-1/2 text-zinc-500" />
        <input
          type="search"
          value={searchInput}
          onChange={(e) => setSearchInput(e.target.value)}
          placeholder="Search headline or caption..."
          aria-label="Search jobs"
          className="min-h-[42px] w-full rounded-xl border border-[#242A36] bg-[#13161C] pr-3 pl-10 text-sm text-zinc-100 placeholder:text-zinc-500 focus:border-indigo-500 focus:outline-none"
        />
      </div>

      {/* Job cards */}
      {loading ? (
        <div className="space-y-2.5">
          {[1, 2, 3].map((n) => (
            <div
              key={n}
              className="h-24 animate-pulse rounded-2xl border border-[#242A36] bg-[#13161C]"
            />
          ))}
        </div>
      ) : !data || data.items.length === 0 ? (
        <div className="rounded-2xl border border-dashed border-[#323A4A] bg-[#13161C] px-6 py-12 text-center">
          <p className="text-sm font-medium text-zinc-300">No jobs found</p>
          <p className="mt-1 text-xs text-zinc-500">
            Drop a reel in Telegram or click Upload Reel to start dubbing.
          </p>
        </div>
      ) : (
        <div className="space-y-2.5">
          {data.items.map((job) => {
            const igPub = job.publications.find((p) => p.platform === "instagram");
            const ytPub = job.publications.find((p) => p.platform === "youtube");
            const isRetryable =
              job.status === "FAILED_DUB" ||
              job.status === "FAILED_PUBLISH" ||
              job.status === "DUB_PAUSED_NO_KEYS";

            return (
              <div
                key={job.job_id}
                className="flex flex-col gap-3 rounded-2xl border border-[#242A36] bg-[#13161C] p-4 transition hover:border-[#323A4A] sm:flex-row sm:items-center sm:justify-between"
              >
                <div className="min-w-0 flex-1 space-y-1.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <Link
                      to={`/jobs/${job.job_id}`}
                      className="tabular-nums text-xs font-semibold text-indigo-300 hover:text-indigo-200"
                    >
                      #{job.job_id}
                    </Link>
                    <StatusBadge status={job.status} />
                    {job.dub_run?.target_lang && (
                      <span className="rounded-md bg-[#1A1F28] px-1.5 py-0.5 text-[10px] font-medium text-zinc-300 uppercase">
                        {job.dub_run.target_lang}
                      </span>
                    )}
                    {job.dub_run?.voice_used && (
                      <span className="inline-flex items-center gap-1 rounded-md bg-[#1A1F28] px-1.5 py-0.5 text-[11px] text-zinc-300">
                        <Mic className="h-3 w-3 text-indigo-400" />
                        {job.dub_run.voice_used}
                      </span>
                    )}
                    {job.dub_run?.qc_passed === true && (
                      <span className="inline-flex items-center gap-1 text-[11px] text-emerald-400">
                        <CheckCircle2 className="h-3.5 w-3.5" />
                        QC Pass
                      </span>
                    )}
                    {job.dub_run?.qc_passed === false && (
                      <span className="inline-flex items-center gap-1 text-[11px] text-amber-400">
                        <ShieldAlert className="h-3.5 w-3.5" />
                        QC Warn
                      </span>
                    )}
                  </div>

                  <Link
                    to={`/jobs/${job.job_id}`}
                    className="block truncate text-sm font-medium text-zinc-100 hover:text-white"
                  >
                    {job.headline || `Reel Job #${job.job_id} (${job.source_platform || "ingest"})`}
                  </Link>

                  <div className="flex flex-wrap items-center gap-3 text-[11px] text-zinc-500">
                    <span className="tabular-nums">
                      {formatIstDateTime(job.updated_at || job.created_at)}
                    </span>
                    <span className="inline-flex items-center gap-1">
                      <Instagram
                        className={`h-3.5 w-3.5 ${
                          igPub?.status === "PUBLISHED"
                            ? "text-emerald-400"
                            : igPub?.status === "FAILED"
                              ? "text-rose-400"
                              : job.publish_instagram
                                ? "text-pink-400/70"
                                : "text-zinc-700"
                        }`}
                      />
                      <Youtube
                        className={`h-3.5 w-3.5 ${
                          ytPub?.status === "PUBLISHED"
                            ? "text-emerald-400"
                            : ytPub?.status === "FAILED"
                              ? "text-rose-400"
                              : job.publish_youtube
                                ? "text-red-400/70"
                                : "text-zinc-700"
                        }`}
                      />
                    </span>
                    {job.error_log && (
                      <span className="max-w-md truncate text-rose-400/90">
                        {job.error_log}
                      </span>
                    )}
                  </div>
                </div>

                <div className="flex shrink-0 items-center gap-2">
                  {isRetryable && (
                    <button
                      type="button"
                      disabled={actionBusyId === job.job_id}
                      onClick={() => handleQuickRetry(job)}
                      className="inline-flex min-h-[38px] items-center gap-1.5 rounded-xl border border-amber-500/35 bg-amber-500/15 px-3 text-xs font-semibold text-amber-200 transition hover:bg-amber-500/25 disabled:opacity-50"
                    >
                      {job.status === "DUB_PAUSED_NO_KEYS" ? (
                        <Play className="h-3.5 w-3.5" />
                      ) : (
                        <RefreshCw className="h-3.5 w-3.5" />
                      )}
                      {job.status === "DUB_PAUSED_NO_KEYS" ? "Resume" : "Retry"}
                    </button>
                  )}

                  <Link
                    to={`/jobs/${job.job_id}`}
                    className={`inline-flex min-h-[38px] items-center justify-center rounded-xl px-3.5 text-xs font-semibold transition ${
                      job.status === "IN_REVIEW"
                        ? "bg-indigo-600 text-white hover:bg-indigo-500"
                        : "border border-[#242A36] bg-[#1A1F28] text-zinc-200 hover:bg-zinc-800"
                    }`}
                  >
                    {job.status === "IN_REVIEW" ? "Open Studio" : "Inspect"}
                  </Link>
                </div>
              </div>
            );
          })}
        </div>
      )}

      <UploadModal
        open={uploadOpen}
        brands={brands}
        catalog={catalog}
        onClose={() => setUploadOpen(false)}
        onUploaded={(res) => {
          pushToast(`Job #${res.job_id} queued for dubbing.`, "success");
          void fetchJobs();
          navigate(`/jobs/${res.job_id}`);
        }}
      />
    </div>
  );
}
