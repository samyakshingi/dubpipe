import { useEffect, useMemo, useRef, useState, type DragEvent } from "react";
import { Link } from "react-router";
import { AlertCircle, Film, Upload, X } from "lucide-react";
import {
  ApiError,
  formatBytes,
  uploadReelWithProgress,
} from "../api/client";
import {
  DUB_CONFIG_OPTIONS,
  LANG_OPTIONS,
  STYLE_OPTIONS,
  type BrandItem,
  type UploadJobResponse,
  type VoicesCatalogResponse,
} from "../api/types";

export interface UploadModalProps {
  open: boolean;
  brands: BrandItem[];
  catalog: VoicesCatalogResponse | null;
  onClose: () => void;
  onUploaded: (res: UploadJobResponse) => void;
}

export function UploadModal({
  open,
  brands,
  catalog,
  onClose,
  onUploaded,
}: UploadModalProps) {
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [file, setFile] = useState<File | null>(null);
  const [dragActive, setDragActive] = useState(false);
  const [brandId, setBrandId] = useState<string>("");
  const [targetLang, setTargetLang] = useState("hi");
  const [style, setStyle] = useState("light_hinglish");
  const [voice, setVoice] = useState("auto");
  const [configName, setConfigName] = useState("configs/expressive_gemini.yaml");
  const [uploading, setUploading] = useState(false);
  const [progress, setProgress] = useState(0);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [duplicateJobId, setDuplicateJobId] = useState<number | null>(null);

  useEffect(() => {
    if (!open) return;
    const defaultBrand = brands.find((b) => b.is_active) ?? brands[0];
    if (defaultBrand) {
      setBrandId(String(defaultBrand.brand_id));
      setTargetLang(defaultBrand.dub_target_lang || "hi");
      setStyle(defaultBrand.dub_style || "light_hinglish");
      setVoice(defaultBrand.dub_voice || "auto");
      setConfigName(
        defaultBrand.dub_config_path || "configs/expressive_gemini.yaml"
      );
    }
    setFile(null);
    setProgress(0);
    setErrorMsg(null);
    setDuplicateJobId(null);
    setUploading(false);
  }, [open, brands]);

  const voiceGroups = useMemo(() => {
    const out: { label: string; items: string[] }[] = [];
    if (!catalog?.voices) return out;
    for (const [provider, entries] of Object.entries(catalog.voices)) {
      const names = entries
        .map((e) => e.name)
        .filter((n) => n.toLowerCase() !== "alec");
      if (names.length > 0) {
        out.push({
          label: provider.charAt(0).toUpperCase() + provider.slice(1),
          items: names,
        });
      }
    }
    return out;
  }, [catalog]);

  if (!open) return null;

  const handleDrop = (evt: DragEvent<HTMLDivElement>) => {
    evt.preventDefault();
    setDragActive(false);
    const dropped = evt.dataTransfer.files?.[0];
    if (dropped) {
      setFile(dropped);
      setErrorMsg(null);
      setDuplicateJobId(null);
    }
  };

  const handleBrandChange = (val: string) => {
    setBrandId(val);
    const found = brands.find((b) => String(b.brand_id) === val);
    if (found) {
      setTargetLang(found.dub_target_lang || "hi");
      setStyle(found.dub_style || "light_hinglish");
      setVoice(found.dub_voice || "auto");
      setConfigName(found.dub_config_path || "configs/expressive_gemini.yaml");
    }
  };

  const handleSubmit = async (evt: React.FormEvent) => {
    evt.preventDefault();
    if (!file) {
      setErrorMsg("Choose a video file to upload.");
      return;
    }
    setUploading(true);
    setProgress(0);
    setErrorMsg(null);
    setDuplicateJobId(null);

    const formData = new FormData();
    formData.append("file", file);
    if (brandId) formData.append("brand_id", brandId);
    if (targetLang) formData.append("target_lang", targetLang);
    if (style) formData.append("style", style);
    if (voice) formData.append("voice", voice);
    if (configName) formData.append("config_name", configName);

    try {
      const res = await uploadReelWithProgress(formData, (pct) => {
        setProgress(pct);
      });
      onUploaded(res);
      onClose();
    } catch (err) {
      if (err instanceof ApiError) {
        setErrorMsg(err.detail);
        if (err.status === 409 && err.existingJobId !== null) {
          setDuplicateJobId(err.existingJobId);
        }
      } else {
        setErrorMsg(err instanceof Error ? err.message : "Upload failed.");
      }
    } finally {
      setUploading(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-center bg-black/75 p-0 backdrop-blur-xs sm:items-center sm:p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="upload-modal-title"
      onClick={() => {
        if (!uploading) onClose();
      }}
    >
      <form
        onSubmit={handleSubmit}
        onClick={(evt) => evt.stopPropagation()}
        className="w-full max-w-lg rounded-t-2xl border border-[#242A36] bg-[#13161C] p-5 shadow-2xl sm:rounded-2xl"
      >
        <div className="flex items-center justify-between">
          <div>
            <h2
              id="upload-modal-title"
              className="text-base font-semibold text-zinc-100"
            >
              Upload Reel
            </h2>
            <p className="text-xs text-zinc-400">
              Deduplicated automatically via SHA-256 + video pHash.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            disabled={uploading}
            aria-label="Close upload modal"
            className="rounded-lg p-1.5 text-zinc-500 transition hover:bg-zinc-800 hover:text-zinc-200 disabled:opacity-50"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Dropzone */}
        <div
          onDragOver={(evt) => {
            evt.preventDefault();
            setDragActive(true);
          }}
          onDragLeave={() => setDragActive(false)}
          onDrop={handleDrop}
          onClick={() => fileInputRef.current?.click()}
          className={`mt-4 flex cursor-pointer flex-col items-center justify-center rounded-xl border-2 border-dashed px-4 py-6 text-center transition ${
            dragActive
              ? "border-indigo-400 bg-indigo-500/10"
              : file
                ? "border-emerald-500/40 bg-emerald-500/5"
                : "border-[#323A4A] bg-[#0F1217] hover:border-zinc-500"
          }`}
        >
          <input
            ref={fileInputRef}
            type="file"
            accept="video/mp4,video/quicktime,video/x-matroska,video/webm,.mp4,.mov,.mkv,.webm"
            className="hidden"
            onChange={(evt) => {
              const selected = evt.target.files?.[0] ?? null;
              setFile(selected);
              setErrorMsg(null);
              setDuplicateJobId(null);
            }}
          />
          {file ? (
            <>
              <Film className="h-7 w-7 text-emerald-400" />
              <p className="mt-2 max-w-full truncate text-sm font-medium text-zinc-100">
                {file.name}
              </p>
              <p className="mt-0.5 tabular-nums text-xs text-zinc-400">
                {formatBytes(file.size)} · Tap to change
              </p>
            </>
          ) : (
            <>
              <Upload className="h-7 w-7 text-zinc-400" />
              <p className="mt-2 text-sm font-medium text-zinc-200">
                Drop MP4/MOV/MKV/WebM or tap to pick
              </p>
              <p className="mt-0.5 text-xs text-zinc-500">
                Vertical 9:16 reels work best for IG Reels & YT Shorts
              </p>
            </>
          )}
        </div>

        {/* Presets */}
        <div className="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2">
          <label className="block">
            <span className="text-[11px] font-medium text-zinc-400">Brand</span>
            <select
              value={brandId}
              onChange={(e) => handleBrandChange(e.target.value)}
              disabled={uploading}
              className="mt-1 w-full rounded-xl border border-[#242A36] bg-[#1A1F28] px-3 py-2 text-sm text-zinc-100 focus:border-indigo-500 focus:outline-none"
            >
              {brands.length === 0 && <option value="">Default</option>}
              {brands.map((b) => (
                <option key={b.brand_id} value={String(b.brand_id)}>
                  {b.brand_name}
                </option>
              ))}
            </select>
          </label>

          <label className="block">
            <span className="text-[11px] font-medium text-zinc-400">
              Language
            </span>
            <select
              value={targetLang}
              onChange={(e) => setTargetLang(e.target.value)}
              disabled={uploading}
              className="mt-1 w-full rounded-xl border border-[#242A36] bg-[#1A1F28] px-3 py-2 text-sm text-zinc-100 focus:border-indigo-500 focus:outline-none"
            >
              {LANG_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </label>

          <label className="block">
            <span className="text-[11px] font-medium text-zinc-400">Style</span>
            <select
              value={style}
              onChange={(e) => setStyle(e.target.value)}
              disabled={uploading}
              className="mt-1 w-full rounded-xl border border-[#242A36] bg-[#1A1F28] px-3 py-2 text-sm text-zinc-100 focus:border-indigo-500 focus:outline-none"
            >
              {STYLE_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </label>

          <label className="block">
            <span className="text-[11px] font-medium text-zinc-400">Voice</span>
            <select
              value={voice}
              onChange={(e) => setVoice(e.target.value)}
              disabled={uploading}
              className="mt-1 w-full rounded-xl border border-[#242A36] bg-[#1A1F28] px-3 py-2 text-sm text-zinc-100 focus:border-indigo-500 focus:outline-none"
            >
              <option value="auto">Auto (LLM-cast)</option>
              {voiceGroups.map((group) => (
                <optgroup key={group.label} label={group.label}>
                  {group.items.map((name) => (
                    <option key={name} value={name}>
                      {name}
                    </option>
                  ))}
                </optgroup>
              ))}
            </select>
          </label>
        </div>

        <label className="mt-3 block">
          <span className="text-[11px] font-medium text-zinc-400">
            Pipeline Config
          </span>
          <select
            value={configName}
            onChange={(e) => setConfigName(e.target.value)}
            disabled={uploading}
            className="mt-1 w-full rounded-xl border border-[#242A36] bg-[#1A1F28] px-3 py-2 text-sm text-zinc-100 focus:border-indigo-500 focus:outline-none"
          >
            {DUB_CONFIG_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </label>

        {uploading && (
          <div className="mt-4">
            <div className="flex items-center justify-between text-xs text-zinc-300">
              <span>Uploading reel...</span>
              <span className="tabular-nums font-medium">{progress}%</span>
            </div>
            <div className="mt-1.5 h-2 overflow-hidden rounded-full bg-[#1A1F28]">
              <div
                className="h-full rounded-full bg-indigo-500 transition-[width] duration-150"
                style={{ width: `${progress}%` }}
              />
            </div>
          </div>
        )}

        {errorMsg && (
          <div className="mt-4 flex items-start gap-2 rounded-xl border border-rose-500/30 bg-rose-500/10 px-3 py-2.5 text-xs text-rose-200">
            <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
            <div className="flex-1">
              <span>{errorMsg}</span>
              {duplicateJobId !== null && (
                <Link
                  to={`/jobs/${duplicateJobId}`}
                  onClick={onClose}
                  className="ml-2 font-semibold text-indigo-300 underline hover:text-indigo-200"
                >
                  Duplicate of Job #{duplicateJobId} — Open Job
                </Link>
              )}
            </div>
          </div>
        )}

        <div className="mt-5 flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
          <button
            type="button"
            onClick={onClose}
            disabled={uploading}
            className="min-h-[44px] rounded-xl border border-[#242A36] bg-[#1A1F28] px-4 text-sm font-medium text-zinc-200 transition hover:bg-zinc-800 disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            type="submit"
            disabled={uploading || !file}
            className="min-h-[44px] rounded-xl bg-indigo-600 px-5 text-sm font-semibold text-white transition hover:bg-indigo-500 disabled:opacity-50"
          >
            {uploading ? `Uploading ${progress}%` : "Upload & Queue Dub"}
          </button>
        </div>
      </form>
    </div>
  );
}
