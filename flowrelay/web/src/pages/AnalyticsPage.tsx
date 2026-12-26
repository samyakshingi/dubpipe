import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router";
import {
  ExternalLink,
  Instagram,
  RefreshCw,
  Youtube,
} from "lucide-react";
import {
  ApiError,
  api,
  formatCompactNumber,
  formatCountdown,
  formatIstDateTime,
} from "../api/client";
import type { AnalyticsOverviewResponse } from "../api/types";
import { useEventSubscription } from "../api/useEventStream";
import { StatusBadge } from "../components/StatusBadge";
import { useToast } from "../components/ToastStack";

function KpiCard({
  label,
  value,
  sub,
  icon,
}: {
  label: string;
  value: string;
  sub: string;
  icon: React.ReactNode;
}) {
  return (
    <div className="rounded-2xl border border-[#242A36] bg-[#13161C] p-4">
      <div className="flex items-center justify-between text-xs text-zinc-400">
        <span>{label}</span>
        {icon}
      </div>
      <div className="mt-2 tabular-nums text-2xl font-semibold tracking-tight text-zinc-100">
        {value}
      </div>
      <div className="mt-1 tabular-nums text-[11px] text-zinc-500">{sub}</div>
    </div>
  );
}

export function AnalyticsPage() {
  const { pushToast } = useToast();
  const [data, setData] = useState<AnalyticsOverviewResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);

  const loadAnalytics = useCallback(async () => {
    try {
      const res = await api.getAnalyticsOverview();
      setData(res);
    } catch (err) {
      if (err instanceof ApiError && err.status !== 401) {
        pushToast(err.detail, "error");
      }
    } finally {
      setLoading(false);
    }
  }, [pushToast]);

  useEffect(() => {
    void loadAnalytics();
  }, [loadAnalytics]);

  useEventSubscription(["analytics_updated", "publish_completed"], () => {
    void loadAnalytics();
  });

  const handleRefresh = async () => {
    setRefreshing(true);
    try {
      const res = await api.refreshAnalytics();
      pushToast(res.message || "Analytics refresh queued.", "success");
    } catch (err) {
      if (err instanceof ApiError && err.status === 429) {
        const wait = err.retryAfterSec
          ? ` Retry in ${formatCountdown(err.retryAfterSec)}.`
          : "";
        pushToast(`${err.detail}${wait}`, "info");
      } else {
        pushToast(
          err instanceof ApiError ? err.detail : "Refresh failed.",
          "error"
        );
      }
    } finally {
      setRefreshing(false);
    }
  };

  const ig = data?.totals.instagram;
  const yt = data?.totals.youtube;
  const igEng = ig ? ig.likes + ig.comments + ig.shares + ig.saves : 0;
  const ytEng = yt ? yt.likes + yt.comments + yt.shares + yt.saves : 0;

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-zinc-100">
            Analytics
          </h1>
          <p className="text-xs text-zinc-400">
            Side-by-side Instagram Reels & YouTube Shorts performance
          </p>
        </div>

        <button
          type="button"
          disabled={refreshing}
          onClick={handleRefresh}
          className="inline-flex min-h-[38px] items-center gap-1.5 rounded-xl bg-indigo-600 px-3.5 text-xs font-semibold text-white transition hover:bg-indigo-500 disabled:opacity-50"
        >
          <RefreshCw
            className={`h-3.5 w-3.5 ${refreshing ? "animate-spin" : ""}`}
          />
          Refresh Analytics
        </button>
      </div>

      {/* KPI cards */}
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <KpiCard
          label="IG Reach / Views"
          value={formatCompactNumber(ig?.reach || ig?.views || 0)}
          sub={`${ig?.posts ?? 0} tracked post(s)`}
          icon={<Instagram className="h-4 w-4 text-pink-400" />}
        />
        <KpiCard
          label="IG Engagement"
          value={formatCompactNumber(igEng)}
          sub={`${ig?.likes ?? 0}L · ${ig?.comments ?? 0}C · ${ig?.saves ?? 0}S`}
          icon={<Instagram className="h-4 w-4 text-pink-400/70" />}
        />
        <KpiCard
          label="YT Shorts Views"
          value={formatCompactNumber(yt?.views ?? 0)}
          sub={`${yt?.posts ?? 0} tracked short(s)`}
          icon={<Youtube className="h-4 w-4 text-red-400" />}
        />
        <KpiCard
          label="YT Engagement"
          value={formatCompactNumber(ytEng)}
          sub={`${yt?.likes ?? 0}L · ${yt?.comments ?? 0}C`}
          icon={<Youtube className="h-4 w-4 text-red-400/70" />}
        />
      </div>

      {/* Table / cards */}
      {loading ? (
        <div className="h-64 animate-pulse rounded-2xl border border-[#242A36] bg-[#13161C]" />
      ) : !data || data.recent_posts.length === 0 ? (
        <div className="rounded-2xl border border-dashed border-[#323A4A] bg-[#13161C] p-10 text-center text-sm text-zinc-400">
          No published posts yet.
        </div>
      ) : (
        <>
          {/* Desktop table */}
          <div className="hidden overflow-x-auto rounded-2xl border border-[#242A36] bg-[#13161C] md:block">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-[#242A36] text-[11px] font-medium text-zinc-400 uppercase">
                <tr>
                  <th className="px-4 py-3">Post / Job</th>
                  <th className="px-3 py-3">Voice / Genre</th>
                  <th className="px-3 py-3">Published (IST)</th>
                  <th className="px-3 py-3">Instagram Reels</th>
                  <th className="px-4 py-3">YouTube Shorts</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[#242A36]">
                {data.recent_posts.map((row) => {
                  const igP = row.platforms.instagram;
                  const ytP = row.platforms.youtube;
                  const pubIso = igP?.published_at || ytP?.published_at;
                  return (
                    <tr key={row.post_id} className="hover:bg-[#1A1F28]/60">
                      <td className="px-4 py-3">
                        <Link
                          to={`/jobs/${row.job_id}`}
                          className="font-medium text-zinc-100 hover:text-indigo-300"
                        >
                          {row.headline || `Job #${row.job_id}`}
                        </Link>
                        <div className="mt-1 flex items-center gap-2">
                          <span className="tabular-nums text-[11px] text-zinc-500">
                            #{row.job_id}
                          </span>
                          <StatusBadge status={row.status} />
                        </div>
                      </td>
                      <td className="px-3 py-3 text-zinc-400">
                        <div>{row.voice_used || "—"}</div>
                        <div className="text-[11px] text-zinc-500">
                          {row.genre_archetype || "—"}
                        </div>
                      </td>
                      <td className="tabular-nums px-3 py-3 text-zinc-400">
                        {formatIstDateTime(pubIso)}
                      </td>
                      <td className="tabular-nums px-3 py-3">
                        {igP ? (
                          <div className="space-y-0.5">
                            <div className="text-zinc-200">
                              {formatCompactNumber(igP.reach || igP.views)} reach ·{" "}
                              {formatCompactNumber(igP.likes)} L ·{" "}
                              {formatCompactNumber(igP.comments)} C
                            </div>
                            {igP.permalink && (
                              <a
                                href={igP.permalink}
                                target="_blank"
                                rel="noreferrer"
                                className="inline-flex items-center gap-1 text-[11px] text-pink-400 hover:underline"
                              >
                                View Reel <ExternalLink className="h-3 w-3" />
                              </a>
                            )}
                          </div>
                        ) : (
                          <span className="text-zinc-600">—</span>
                        )}
                      </td>
                      <td className="tabular-nums px-4 py-3">
                        {ytP ? (
                          <div className="space-y-0.5">
                            <div className="text-zinc-200">
                              {formatCompactNumber(ytP.views)} views ·{" "}
                              {formatCompactNumber(ytP.likes)} L ·{" "}
                              {formatCompactNumber(ytP.comments)} C
                            </div>
                            {ytP.permalink && (
                              <a
                                href={ytP.permalink}
                                target="_blank"
                                rel="noreferrer"
                                className="inline-flex items-center gap-1 text-[11px] text-red-400 hover:underline"
                              >
                                View Short <ExternalLink className="h-3 w-3" />
                              </a>
                            )}
                          </div>
                        ) : (
                          <span className="text-zinc-600">—</span>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>

          {/* Mobile cards */}
          <div className="space-y-2.5 md:hidden">
            {data.recent_posts.map((row) => {
              const igP = row.platforms.instagram;
              const ytP = row.platforms.youtube;
              return (
                <div
                  key={row.post_id}
                  className="space-y-2.5 rounded-2xl border border-[#242A36] bg-[#13161C] p-3.5 text-xs"
                >
                  <div className="flex items-start justify-between gap-2">
                    <Link
                      to={`/jobs/${row.job_id}`}
                      className="font-medium text-zinc-100"
                    >
                      {row.headline || `Job #${row.job_id}`}
                    </Link>
                    <StatusBadge status={row.status} />
                  </div>
                  <div className="text-[11px] text-zinc-500">
                    {row.voice_used || "—"} · {row.genre_archetype || "—"}
                  </div>
                  <div className="grid grid-cols-2 gap-2">
                    <div className="rounded-lg bg-[#0F1217] p-2">
                      <div className="flex items-center justify-between text-pink-400">
                        <Instagram className="h-3.5 w-3.5" />
                        {igP?.permalink && (
                          <a
                            href={igP.permalink}
                            target="_blank"
                            rel="noreferrer"
                            aria-label="Open Instagram Reel"
                          >
                            <ExternalLink className="h-3 w-3" />
                          </a>
                        )}
                      </div>
                      <div className="mt-1 tabular-nums text-zinc-200">
                        {igP
                          ? `${formatCompactNumber(igP.reach || igP.views)} reach`
                          : "—"}
                      </div>
                    </div>
                    <div className="rounded-lg bg-[#0F1217] p-2">
                      <div className="flex items-center justify-between text-red-400">
                        <Youtube className="h-3.5 w-3.5" />
                        {ytP?.permalink && (
                          <a
                            href={ytP.permalink}
                            target="_blank"
                            rel="noreferrer"
                            aria-label="Open YouTube Short"
                          >
                            <ExternalLink className="h-3 w-3" />
                          </a>
                        )}
                      </div>
                      <div className="mt-1 tabular-nums text-zinc-200">
                        {ytP ? `${formatCompactNumber(ytP.views)} views` : "—"}
                      </div>
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        </>
      )}
    </div>
  );
}
