import { useCallback, useEffect, useMemo, useState } from "react";
import {
  CheckCircle2,
  LogOut,
  Pencil,
  Plus,
  RefreshCw,
  Server,
  X,
  XCircle,
} from "lucide-react";
import { ApiError, api, formatIstDateTime } from "../api/client";
import {
  DUB_CONFIG_OPTIONS,
  LANG_OPTIONS,
  STYLE_OPTIONS,
  type BrandItem,
  type BrandPayload,
  type SettingsSummaryResponse,
  type VoicesCatalogResponse,
} from "../api/types";
import { useToast } from "../components/ToastStack";

const EMPTY_BRAND: BrandPayload = {
  brand_name: "",
  tone_prompt: "",
  is_active: true,
  dub_enabled: true,
  dub_config_path: "configs/expressive_gemini.yaml",
  dub_target_lang: "hi",
  dub_style: "light_hinglish",
  dub_voice: "auto",
  publish_instagram: true,
  publish_youtube: true,
};

function HealthPill({ label, ok }: { label: string; ok: boolean | null }) {
  return (
    <div className="flex items-center justify-between rounded-xl border border-[#242A36] bg-[#0F1217] px-3 py-2.5 text-xs">
      <span className="text-zinc-400">{label}</span>
      {ok === null ? (
        <span className="text-zinc-500">Not checked</span>
      ) : ok ? (
        <span className="inline-flex items-center gap-1 font-medium text-emerald-300">
          <CheckCircle2 className="h-3.5 w-3.5" />
          Ready
        </span>
      ) : (
        <span className="inline-flex items-center gap-1 font-medium text-rose-300">
          <XCircle className="h-3.5 w-3.5" />
          Off / Missing
        </span>
      )}
    </div>
  );
}

export function SettingsPage({ onLogout }: { onLogout: () => void }) {
  const { pushToast } = useToast();
  const [brands, setBrands] = useState<BrandItem[]>([]);
  const [catalog, setCatalog] = useState<VoicesCatalogResponse | null>(null);
  const [summary, setSummary] = useState<SettingsSummaryResponse | null>(null);
  const [editingId, setEditingId] = useState<number | "new" | null>(null);
  const [form, setForm] = useState<BrandPayload>(EMPTY_BRAND);
  const [busy, setBusy] = useState(false);

  const loadAll = useCallback(async (checkTunnel = false) => {
    try {
      const [bRes, vRes, sRes] = await Promise.all([
        api.listBrands(),
        api.getVoicesCatalog(),
        api.getSettingsSummary(checkTunnel),
      ]);
      setBrands(bRes.items);
      setCatalog(vRes);
      setSummary(sRes);
    } catch (err) {
      if (err instanceof ApiError && err.status !== 401) {
        pushToast(err.detail, "error");
      }
    }
  }, [pushToast]);

  useEffect(() => {
    void loadAll(false);
  }, [loadAll]);

  const voiceGroups = useMemo(() => {
    const out: { label: string; names: string[] }[] = [];
    if (!catalog?.voices) return out;
    for (const [provider, entries] of Object.entries(catalog.voices)) {
      const names = entries
        .map((e) => e.name)
        .filter((n) => n.toLowerCase() !== "alec");
      if (names.length > 0) {
        out.push({
          label: provider.charAt(0).toUpperCase() + provider.slice(1),
          names,
        });
      }
    }
    return out;
  }, [catalog]);

  const openNew = () => {
    setEditingId("new");
    setForm(EMPTY_BRAND);
  };

  const openEdit = (brand: BrandItem) => {
    setEditingId(brand.brand_id);
    setForm({
      brand_name: brand.brand_name,
      tone_prompt: brand.tone_prompt ?? "",
      is_active: brand.is_active,
      dub_enabled: brand.dub_enabled,
      dub_config_path: brand.dub_config_path,
      dub_target_lang: brand.dub_target_lang,
      dub_style: brand.dub_style,
      dub_voice: brand.dub_voice,
      publish_instagram: brand.publish_instagram,
      publish_youtube: brand.publish_youtube,
    });
  };

  const handleSaveBrand = async (evt: React.FormEvent) => {
    evt.preventDefault();
    if (!form.brand_name.trim()) return;
    setBusy(true);
    try {
      if (editingId === "new") {
        await api.createBrand({
          ...form,
          brand_name: form.brand_name.trim(),
        });
        pushToast("Brand created.", "success");
      } else if (typeof editingId === "number") {
        await api.updateBrand(editingId, {
          ...form,
          brand_name: form.brand_name.trim(),
        });
        pushToast("Brand updated.", "success");
      }
      setEditingId(null);
      void loadAll(false);
    } catch (err) {
      pushToast(
        err instanceof ApiError ? err.detail : "Failed to save brand.",
        "error"
      );
    } finally {
      setBusy(false);
    }
  };

  const hasCustomConfig =
    form.dub_config_path &&
    !DUB_CONFIG_OPTIONS.some((o) => o.value === form.dub_config_path);

  return (
    <div className="space-y-5">
      <div>
        <h1 className="text-xl font-semibold tracking-tight text-zinc-100">
          Presets & Settings
        </h1>
        <p className="text-xs text-zinc-400">
          Brand dubbing presets and non-secret runtime health
        </p>
      </div>

      {/* Brands section */}
      <section className="rounded-2xl border border-[#242A36] bg-[#13161C] p-4">
        <div className="flex items-center justify-between gap-2">
          <h2 className="text-sm font-semibold text-zinc-100">
            Brands & Dubbing Presets
          </h2>
          <button
            type="button"
            onClick={openNew}
            className="inline-flex min-h-[36px] items-center gap-1.5 rounded-xl bg-indigo-600 px-3 text-xs font-semibold text-white transition hover:bg-indigo-500"
          >
            <Plus className="h-3.5 w-3.5" />
            New Brand
          </button>
        </div>

        <div className="mt-3 space-y-2.5">
          {brands.length === 0 ? (
            <p className="text-xs text-zinc-500">No brands configured yet.</p>
          ) : (
            brands.map((brand) => (
              <div
                key={brand.brand_id}
                className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[#242A36] bg-[#0F1217] p-3.5"
              >
                <div className="min-w-0 space-y-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-semibold text-zinc-100">
                      {brand.brand_name}
                    </span>
                    {!brand.is_active && (
                      <span className="rounded bg-zinc-800 px-1.5 py-0.5 text-[10px] text-zinc-400">
                        Inactive
                      </span>
                    )}
                    <span className="rounded bg-[#1A1F28] px-1.5 py-0.5 text-[10px] text-zinc-300 uppercase">
                      {brand.dub_target_lang}
                    </span>
                    <span className="rounded bg-[#1A1F28] px-1.5 py-0.5 text-[10px] text-indigo-300">
                      voice: {brand.dub_voice}
                    </span>
                  </div>
                  <div className="text-[11px] text-zinc-500">
                    {brand.dub_config_path} · {brand.dub_style} · IG:{" "}
                    {brand.publish_instagram ? "ON" : "OFF"} · YT:{" "}
                    {brand.publish_youtube ? "ON" : "OFF"} · {brand.job_count}{" "}
                    job(s)
                  </div>
                </div>
                <button
                  type="button"
                  onClick={() => openEdit(brand)}
                  className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-[#242A36] bg-[#1A1F28] px-3 text-xs font-medium text-zinc-200 transition hover:bg-zinc-800"
                >
                  <Pencil className="h-3.5 w-3.5" />
                  Edit
                </button>
              </div>
            ))
          )}
        </div>

        {/* Inline brand form */}
        {editingId !== null && (
          <form
            onSubmit={handleSaveBrand}
            className="mt-4 space-y-3 rounded-xl border border-indigo-500/35 bg-[#0F1217] p-4"
          >
            <div className="flex items-center justify-between">
              <h3 className="text-xs font-semibold tracking-wide text-indigo-300 uppercase">
                {editingId === "new" ? "Create Brand" : "Edit Brand"}
              </h3>
              <button
                type="button"
                aria-label="Close brand editor"
                onClick={() => setEditingId(null)}
                className="rounded p-1 text-zinc-500 hover:text-zinc-200"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <label className="block">
                <span className="text-[11px] text-zinc-400">Brand Name</span>
                <input
                  type="text"
                  required
                  value={form.brand_name}
                  onChange={(e) =>
                    setForm((f) => ({ ...f, brand_name: e.target.value }))
                  }
                  className="mt-1 w-full rounded-lg border border-[#242A36] bg-[#13161C] px-3 py-2 text-sm text-zinc-100"
                />
              </label>

              <label className="block">
                <span className="text-[11px] text-zinc-400">Dub Config</span>
                <select
                  value={form.dub_config_path}
                  onChange={(e) =>
                    setForm((f) => ({ ...f, dub_config_path: e.target.value }))
                  }
                  className="mt-1 w-full rounded-lg border border-[#242A36] bg-[#13161C] px-3 py-2 text-sm text-zinc-100"
                >
                  {hasCustomConfig && (
                    <option value={form.dub_config_path}>
                      {form.dub_config_path}
                    </option>
                  )}
                  {DUB_CONFIG_OPTIONS.map((o) => (
                    <option key={o.value} value={o.value}>
                      {o.label}
                    </option>
                  ))}
                </select>
              </label>

              <label className="block">
                <span className="text-[11px] text-zinc-400">Language</span>
                <select
                  value={form.dub_target_lang}
                  onChange={(e) =>
                    setForm((f) => ({ ...f, dub_target_lang: e.target.value }))
                  }
                  className="mt-1 w-full rounded-lg border border-[#242A36] bg-[#13161C] px-3 py-2 text-sm text-zinc-100"
                >
                  {LANG_OPTIONS.map((o) => (
                    <option key={o.value} value={o.value}>
                      {o.label}
                    </option>
                  ))}
                </select>
              </label>

              <label className="block">
                <span className="text-[11px] text-zinc-400">Style</span>
                <select
                  value={form.dub_style}
                  onChange={(e) =>
                    setForm((f) => ({ ...f, dub_style: e.target.value }))
                  }
                  className="mt-1 w-full rounded-lg border border-[#242A36] bg-[#13161C] px-3 py-2 text-sm text-zinc-100"
                >
                  {STYLE_OPTIONS.map((o) => (
                    <option key={o.value} value={o.value}>
                      {o.label}
                    </option>
                  ))}
                </select>
              </label>

              <label className="block sm:col-span-2">
                <span className="text-[11px] text-zinc-400">Default Voice</span>
                <select
                  value={form.dub_voice}
                  onChange={(e) =>
                    setForm((f) => ({ ...f, dub_voice: e.target.value }))
                  }
                  className="mt-1 w-full rounded-lg border border-[#242A36] bg-[#13161C] px-3 py-2 text-sm text-zinc-100"
                >
                  <option value="auto">Auto (LLM-cast)</option>
                  {voiceGroups.map((g) => (
                    <optgroup key={g.label} label={g.label}>
                      {g.names.map((name) => (
                        <option key={name} value={name}>
                          {name}
                        </option>
                      ))}
                    </optgroup>
                  ))}
                </select>
              </label>
            </div>

            <label className="block">
              <span className="text-[11px] text-zinc-400">Tone Prompt</span>
              <textarea
                rows={2}
                value={form.tone_prompt ?? ""}
                onChange={(e) =>
                  setForm((f) => ({ ...f, tone_prompt: e.target.value }))
                }
                className="mt-1 w-full rounded-lg border border-[#242A36] bg-[#13161C] px-3 py-2 text-sm text-zinc-100"
              />
            </label>

            <div className="flex flex-wrap gap-4 text-xs text-zinc-300">
              <label className="inline-flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={form.is_active}
                  onChange={(e) =>
                    setForm((f) => ({ ...f, is_active: e.target.checked }))
                  }
                />
                Active
              </label>
              <label className="inline-flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={form.dub_enabled}
                  onChange={(e) =>
                    setForm((f) => ({ ...f, dub_enabled: e.target.checked }))
                  }
                />
                Auto-Dub
              </label>
              <label className="inline-flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={form.publish_instagram}
                  onChange={(e) =>
                    setForm((f) => ({
                      ...f,
                      publish_instagram: e.target.checked,
                    }))
                  }
                />
                Instagram Reels
              </label>
              <label className="inline-flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={form.publish_youtube}
                  onChange={(e) =>
                    setForm((f) => ({
                      ...f,
                      publish_youtube: e.target.checked,
                    }))
                  }
                />
                YouTube Shorts
              </label>
            </div>

            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setEditingId(null)}
                className="min-h-[38px] rounded-xl border border-[#242A36] bg-[#1A1F28] px-3.5 text-xs font-medium text-zinc-300"
              >
                Cancel
              </button>
              <button
                type="submit"
                disabled={busy}
                className="min-h-[38px] rounded-xl bg-indigo-600 px-4 text-xs font-semibold text-white hover:bg-indigo-500 disabled:opacity-50"
              >
                {busy ? "Saving..." : "Save Brand"}
              </button>
            </div>
          </form>
        )}
      </section>

      {/* System Health Card */}
      <section className="rounded-2xl border border-[#242A36] bg-[#13161C] p-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Server className="h-4 w-4 text-indigo-400" />
            <h2 className="text-sm font-semibold text-zinc-100">
              System Health (Read-Only)
            </h2>
          </div>
          <button
            type="button"
            onClick={() => void loadAll(true)}
            className="inline-flex items-center gap-1 rounded-lg border border-[#242A36] bg-[#1A1F28] px-2.5 py-1 text-[11px] font-medium text-zinc-300 hover:bg-zinc-800"
          >
            <RefreshCw className="h-3 w-3" />
            Check Tunnel
          </button>
        </div>

        {summary && (
          <div className="mt-3 grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3">
            <HealthPill label="Studio Auth" ok={summary.auth_configured} />
            <HealthPill label="Instagram Reels" ok={summary.ig_configured} />
            <HealthPill
              label="YouTube Shorts"
              ok={summary.yt_enabled && summary.yt_configured}
            />
            <HealthPill
              label="Tunnel Configured"
              ok={summary.tunnel_configured}
            />
            <HealthPill
              label="Tunnel Reachable"
              ok={summary.tunnel_reachable}
            />
            <div className="flex items-center justify-between rounded-xl border border-[#242A36] bg-[#0F1217] px-3 py-2.5 text-xs">
              <span className="text-zinc-400">Server IST</span>
              <span className="tabular-nums text-zinc-200">
                {formatIstDateTime(summary.ist_now)}
              </span>
            </div>
            <div className="flex items-center justify-between rounded-xl border border-[#242A36] bg-[#0F1217] px-3 py-2.5 text-xs">
              <span className="text-zinc-400">Publish Cooldown</span>
              <span className="tabular-nums text-zinc-200">
                {summary.cooldown_minutes} min (24/7)
              </span>
            </div>
            <div className="flex items-center justify-between rounded-xl border border-[#242A36] bg-[#0F1217] px-3 py-2.5 text-xs">
              <span className="text-zinc-400">GPU Concurrency</span>
              <span className="tabular-nums text-zinc-200">
                max {summary.dubpipe_max_concurrent_jobs}
              </span>
            </div>
            <div className="flex items-center justify-between rounded-xl border border-[#242A36] bg-[#0F1217] px-3 py-2.5 text-xs">
              <span className="text-zinc-400">Max Upload</span>
              <span className="tabular-nums text-zinc-200">
                {summary.studio_ui_max_upload_mb} MB
              </span>
            </div>
          </div>
        )}

        <div className="mt-4 flex justify-end border-t border-[#242A36] pt-4">
          <button
            type="button"
            onClick={onLogout}
            className="inline-flex min-h-[40px] items-center gap-2 rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 text-xs font-semibold text-rose-300 transition hover:bg-rose-500/20"
          >
            <LogOut className="h-3.5 w-3.5" />
            Sign Out
          </button>
        </div>
      </section>
    </div>
  );
}
