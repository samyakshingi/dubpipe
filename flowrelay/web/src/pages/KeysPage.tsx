import { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  KeyRound,
  PauseCircle,
  Play,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
} from "lucide-react";
import {
  ApiError,
  api,
  formatCountdown,
  formatIstDateTime,
  secondsUntilIso,
} from "../api/client";
import type { KeysStatusResponse, RotatorCooldownItem } from "../api/types";
import { useEventSubscription } from "../api/useEventStream";
import { ConfirmModal } from "../components/ConfirmModal";
import { StatusBadge } from "../components/StatusBadge";
import { useToast } from "../components/ToastStack";

export function KeysPage() {
  const { pushToast } = useToast();
  const [data, setData] = useState<KeysStatusResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [busy, setBusy] = useState(false);
  const [resetTarget, setResetTarget] = useState<{
    provider?: string;
    label: string;
  } | null>(null);

  const loadKeys = useCallback(async () => {
    try {
      const res = await api.getKeysStatus();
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
    void loadKeys();
  }, [loadKeys]);

  useEffect(() => {
    const t = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(t);
  }, []);

  useEventSubscription(["keys_changed", "job_updated"], () => {
    void loadKeys();
  });

  const cooldownsByKey = useMemo(() => {
    const map = new Map<number, RotatorCooldownItem[]>();
    for (const c of data?.cooldowns ?? []) {
      const arr = map.get(c.key_id) ?? [];
      arr.push(c);
      map.set(c.key_id, arr);
    }
    return map;
  }, [data?.cooldowns]);

  const keysByProvider = useMemo(() => {
    const map = new Map<string, KeysStatusResponse["keys"]>();
    for (const k of data?.keys ?? []) {
      const prov = k.provider.toLowerCase();
      const arr = map.get(prov) ?? [];
      arr.push(k);
      map.set(prov, arr);
    }
    return Array.from(map.entries());
  }, [data?.keys]);

  const handleResume = async (jobId: number) => {
    setBusy(true);
    try {
      const res = await api.resumePausedJob(jobId);
      pushToast(res.message || `Resumed Job #${jobId}.`, "success");
      void loadKeys();
    } catch (err) {
      pushToast(err instanceof ApiError ? err.detail : "Resume failed.", "error");
    } finally {
      setBusy(false);
    }
  };

  const handleConfirmReset = async () => {
    if (!resetTarget) return;
    setBusy(true);
    try {
      const res = await api.resetKeys(
        resetTarget.provider ? { provider: resetTarget.provider } : {}
      );
      pushToast(res.message || "Cooldowns reset.", "success");
      setResetTarget(null);
      void loadKeys();
    } catch (err) {
      pushToast(err instanceof ApiError ? err.detail : "Reset failed.", "error");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-zinc-100">
            Keys & Quota Health
          </h1>
          <p className="text-xs text-zinc-400">
            Masked SHA-256 fingerprints only — secrets never leave the server.
          </p>
        </div>

        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => void loadKeys()}
            className="inline-flex min-h-[38px] items-center gap-1.5 rounded-xl border border-[#242A36] bg-[#13161C] px-3 text-xs font-medium text-zinc-300 transition hover:bg-[#1A1F28]"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            Refresh
          </button>
          <button
            type="button"
            disabled={busy || !data?.keys.length}
            onClick={() => setResetTarget({ label: "ALL providers" })}
            className="inline-flex min-h-[38px] items-center gap-1.5 rounded-xl border border-amber-500/35 bg-amber-500/15 px-3.5 text-xs font-semibold text-amber-200 transition hover:bg-amber-500/25 disabled:opacity-40"
          >
            <RotateCcw className="h-3.5 w-3.5" />
            Reset Cooldowns
          </button>
        </div>
      </div>

      {/* Paused jobs banner */}
      {data && data.paused_jobs.length > 0 && (
        <section className="space-y-2.5 rounded-2xl border border-amber-500/35 bg-amber-500/10 p-4">
          <div className="flex items-center gap-2 text-sm font-semibold text-amber-200">
            <PauseCircle className="h-4.5 w-4.5" />
            {data.paused_jobs.length} Paused Job
            {data.paused_jobs.length === 1 ? "" : "s"} Waiting on API Quota
          </div>
          <div className="space-y-2">
            {data.paused_jobs.map((pj) => {
              const remSec = secondsUntilIso(pj.pause_retry_at, nowMs);
              return (
                <div
                  key={pj.job_id}
                  className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-500/25 bg-[#13161C]/90 px-3.5 py-2.5"
                >
                  <div className="space-y-0.5 text-xs">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="tabular-nums font-semibold text-zinc-100">
                        Job #{pj.job_id}
                      </span>
                      <span className="rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-medium text-amber-200 uppercase">
                        stage: {pj.pause_stage || "dub"}
                      </span>
                    </div>
                    <div className="tabular-nums text-zinc-400">
                      Next retry: {formatIstDateTime(pj.pause_retry_at)}
                      {remSec > 0 ? ` (${formatCountdown(remSec)})` : " (ready)"}
                    </div>
                  </div>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => handleResume(pj.job_id)}
                    className="inline-flex min-h-[38px] items-center gap-1.5 rounded-xl bg-amber-500 px-3.5 text-xs font-semibold text-black transition hover:bg-amber-400 disabled:opacity-50"
                  >
                    <Play className="h-3.5 w-3.5" />
                    Resume Now
                  </button>
                </div>
              );
            })}
          </div>
        </section>
      )}

      {loading ? (
        <div className="h-48 animate-pulse rounded-2xl border border-[#242A36] bg-[#13161C]" />
      ) : !data?.available ? (
        <div className="rounded-2xl border border-dashed border-[#323A4A] bg-[#13161C] p-8 text-center">
          <KeyRound className="mx-auto h-7 w-7 text-zinc-500" />
          <p className="mt-2 text-sm text-zinc-300">
            {data?.note || "Rotator database not initialized yet."}
          </p>
        </div>
      ) : (
        <div className="space-y-5">
          {keysByProvider.map(([provider, providerKeys]) => (
            <section
              key={provider}
              className="rounded-2xl border border-[#242A36] bg-[#13161C] p-4"
            >
              <div className="flex items-center justify-between gap-2 border-b border-[#242A36] pb-3">
                <div className="flex items-center gap-2">
                  <KeyRound className="h-4 w-4 text-indigo-400" />
                  <h2 className="text-sm font-semibold tracking-wide text-zinc-100 uppercase">
                    {provider}
                  </h2>
                  <span className="tabular-nums rounded-full bg-[#1A1F28] px-2 py-0.5 text-[11px] text-zinc-400">
                    {providerKeys.length} key
                    {providerKeys.length === 1 ? "" : "s"}
                  </span>
                </div>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() =>
                    setResetTarget({
                      provider,
                      label: `${provider.toUpperCase()} keys`,
                    })
                  }
                  className="inline-flex items-center gap-1 rounded-lg border border-[#242A36] bg-[#1A1F28] px-2.5 py-1 text-[11px] font-medium text-zinc-300 transition hover:bg-zinc-800"
                >
                  <RotateCcw className="h-3 w-3" />
                  Reset {provider}
                </button>
              </div>

              <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2">
                {providerKeys.map((k) => {
                  const keyCooldowns = cooldownsByKey.get(k.id) ?? [];
                  return (
                    <div
                      key={k.id}
                      className="rounded-xl border border-[#242A36] bg-[#0F1217] p-3.5"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <div className="min-w-0">
                          <div className="truncate text-sm font-semibold text-zinc-100">
                            {k.key_alias}
                          </div>
                          <div className="font-mono text-[11px] text-zinc-500">
                            sha256:{k.fingerprint_masked}
                            {k.quota_group ? ` · grp:${k.quota_group}` : ""}
                          </div>
                        </div>
                        <StatusBadge status={k.status} />
                      </div>

                      {k.last_error_msg && (
                        <div className="mt-2 flex items-start gap-1.5 rounded-lg bg-rose-500/10 px-2 py-1.5 text-[11px] text-rose-300">
                          <AlertTriangle className="mt-0.5 h-3 w-3 shrink-0" />
                          <span className="line-clamp-2">{k.last_error_msg}</span>
                        </div>
                      )}

                      {keyCooldowns.length > 0 && (
                        <div className="mt-3 space-y-1.5 border-t border-[#242A36] pt-2.5">
                          {keyCooldowns.map((cd) => {
                            const targetIso =
                              cd.status === "COOLDOWN"
                                ? cd.cooldown_until
                                : cd.status === "EXHAUSTED"
                                  ? cd.daily_reset_at
                                  : null;
                            const liveRem = targetIso
                              ? secondsUntilIso(targetIso, nowMs)
                              : cd.remaining_sec;
                            return (
                              <div
                                key={cd.id}
                                className="flex flex-wrap items-center justify-between gap-2 text-[11px]"
                              >
                                <div className="flex items-center gap-1.5">
                                  <span className="font-mono text-zinc-300">
                                    {cd.model_name}
                                  </span>
                                  <StatusBadge status={cd.status} />
                                  {cd.circuit_breaker_open && (
                                    <span className="inline-flex items-center gap-0.5 rounded bg-rose-500/20 px-1.5 py-0.5 text-[10px] font-medium text-rose-300">
                                      <ShieldAlert className="h-3 w-3" />
                                      Circuit Open
                                    </span>
                                  )}
                                </div>
                                <div className="tabular-nums text-zinc-500">
                                  {liveRem > 0 ? (
                                    <span className="font-medium text-amber-300">
                                      {formatCountdown(liveRem)}
                                    </span>
                                  ) : (
                                    <span>
                                      {cd.requests_today} req
                                      {cd.consecutive_errors > 0
                                        ? ` · ${cd.consecutive_errors} err`
                                        : ""}
                                    </span>
                                  )}
                                </div>
                              </div>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            </section>
          ))}
        </div>
      )}

      <ConfirmModal
        open={resetTarget !== null}
        title={`Reset cooldowns for ${resetTarget?.label ?? ""}?`}
        description="This runs `dubpipe keys reset` to clear cooldowns, exhausted buckets, and circuit breakers so keys can be leased again."
        confirmLabel="Reset Cooldowns"
        busy={busy}
        onConfirm={handleConfirmReset}
        onCancel={() => setResetTarget(null)}
      />
    </div>
  );
}
