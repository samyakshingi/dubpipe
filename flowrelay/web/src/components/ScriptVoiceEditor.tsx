import { useEffect, useMemo, useState } from "react";
import {
  Archive,
  Mic,
  RefreshCw,
  Send,
  Sparkles,
  Wand2,
} from "lucide-react";
import { ApiError, api, formatSegmentTime } from "../api/client";
import type {
  JobDetail,
  RedubMode,
  VoicesCatalogResponse,
} from "../api/types";
import { useToast } from "./ToastStack";

export function ScriptVoiceEditor({
  job,
  catalog,
  onMutated,
}: {
  job: JobDetail;
  catalog: VoicesCatalogResponse | null;
  onMutated: () => void;
}) {
  const { pushToast } = useToast();
  const [selectedVoice, setSelectedVoice] = useState(
    job.dub_run?.voice_used ?? ""
  );
  const [drafts, setDrafts] = useState<Record<number, string>>({});
  const [feedbackNote, setFeedbackNote] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setSelectedVoice(job.dub_run?.voice_used ?? "");
    const initial: Record<number, string> = {};
    for (const seg of job.segments) {
      initial[seg.id] = seg.target_text ?? "";
    }
    setDrafts(initial);
  }, [job.job_id, job.dub_run?.voice_used, job.segments]);

  const voiceGroups = useMemo(() => {
    const groups: { provider: string; label: string; names: string[] }[] = [];
    if (!catalog?.voices) return groups;
    for (const [provider, entries] of Object.entries(catalog.voices)) {
      const names = entries
        .map((e) => e.name)
        .filter((n) => n.toLowerCase() !== "alec");
      if (names.length > 0) {
        groups.push({
          provider,
          label: provider.charAt(0).toUpperCase() + provider.slice(1),
          names,
        });
      }
    }
    return groups;
  }, [catalog]);

  const dirtyEdits = useMemo(() => {
    const out: { id: number; text: string }[] = [];
    for (const seg of job.segments) {
      const current = drafts[seg.id] ?? "";
      const original = seg.target_text ?? "";
      if (current.trim() !== original.trim()) {
        out.push({ id: seg.id, text: current.trim() });
      }
    }
    out.sort((a, b) => a.id - b.id);
    return out;
  }, [job.segments, drafts]);

  const disabled = busy || !job.workspace_available;

  const runFeedback = async (note: string, clearBox = false) => {
    setBusy(true);
    try {
      const res = await api.submitFeedback(job.job_id, note);
      pushToast(res.change_summary || "Feedback queued for re-dub.", "success");
      if (clearBox) setFeedbackNote("");
      onMutated();
    } catch (err) {
      const msg =
        err instanceof ApiError
          ? err.detail
          : err instanceof Error
            ? err.message
            : "Failed to queue feedback.";
      pushToast(msg, "error");
    } finally {
      setBusy(false);
    }
  };

  const handleApplyLineEdits = async () => {
    if (dirtyEdits.length === 0) return;
    const directSyntax = dirtyEdits.map((e) => `${e.id}: ${e.text}`).join("\n");
    await runFeedback(directSyntax);
  };

  const handleApplyVoice = async () => {
    if (!selectedVoice) return;
    await runFeedback(`voice: ${selectedVoice}`);
  };

  const handleRedub = async (mode: RedubMode) => {
    setBusy(true);
    try {
      const res = await api.redubJob(
        job.job_id,
        mode,
        mode === "full" ? undefined : selectedVoice || undefined
      );
      pushToast(res.message || `Re-dub queued (${mode}).`, "success");
      onMutated();
    } catch (err) {
      const msg =
        err instanceof ApiError
          ? err.detail
          : err instanceof Error
            ? err.message
            : "Re-dub request failed.";
      pushToast(msg, "error");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-4">
      {!job.workspace_available && (
        <div className="flex items-start gap-2.5 rounded-xl border border-amber-500/30 bg-amber-500/10 p-3 text-xs text-amber-200">
          <Archive className="mt-0.5 h-4 w-4 shrink-0" />
          <div>
            DubPipe workspace has been cleaned up (24h post-publish GC). Segment
            edits and re-dub actions are read-only for this job.
          </div>
        </div>
      )}

      {/* Voice Override Row */}
      <div className="rounded-2xl border border-[#242A36] bg-[#13161C] p-4">
        <div className="flex items-center gap-2 text-xs font-semibold tracking-wide text-zinc-300 uppercase">
          <Mic className="h-3.5 w-3.5 text-indigo-400" />
          Voice Override
        </div>
        <div className="mt-2.5 flex flex-col gap-2 sm:flex-row">
          <select
            aria-label="Narrator voice"
            value={selectedVoice}
            onChange={(e) => setSelectedVoice(e.target.value)}
            disabled={disabled}
            className="min-h-[42px] flex-1 rounded-xl border border-[#242A36] bg-[#1A1F28] px-3 text-sm text-zinc-100 focus:border-indigo-500 focus:outline-none disabled:opacity-50"
          >
            <option value="">Select approved voice...</option>
            {voiceGroups.map((g) => (
              <optgroup key={g.provider} label={g.label}>
                {g.names.map((name) => (
                  <option key={name} value={name}>
                    {name}
                  </option>
                ))}
              </optgroup>
            ))}
          </select>
          <button
            type="button"
            disabled={disabled || !selectedVoice}
            onClick={handleApplyVoice}
            className="min-h-[42px] rounded-xl bg-indigo-600 px-4 text-sm font-semibold text-white transition hover:bg-indigo-500 disabled:opacity-50"
          >
            Apply Voice & Re-dub
          </button>
        </div>
      </div>

      {/* Inline Segment Editor */}
      <div className="rounded-2xl border border-[#242A36] bg-[#13161C] p-4">
        <div className="flex items-center justify-between gap-2">
          <h3 className="text-xs font-semibold tracking-wide text-zinc-300 uppercase">
            Script Segments ({job.segments.length})
          </h3>
          {dirtyEdits.length > 0 && (
            <span className="rounded-full bg-indigo-500/20 px-2.5 py-0.5 tabular-nums text-[11px] font-medium text-indigo-300">
              {dirtyEdits.length} edited
            </span>
          )}
        </div>

        {job.segments.length === 0 ? (
          <p className="mt-3 text-sm text-zinc-500">
            No transcript segments available yet.
          </p>
        ) : (
          <div className="mt-3 space-y-3">
            {job.segments.map((seg) => {
              const isDirty =
                (drafts[seg.id] ?? "").trim() !==
                (seg.target_text ?? "").trim();
              return (
                <div
                  key={seg.id}
                  className={`rounded-xl border p-3 transition ${
                    isDirty
                      ? "border-indigo-500/45 bg-indigo-500/5"
                      : "border-[#242A36] bg-[#0F1217]"
                  }`}
                >
                  <div className="flex flex-wrap items-center gap-2 text-[11px]">
                    <span className="tabular-nums font-semibold text-zinc-200">
                      #{seg.id}
                    </span>
                    <span className="tabular-nums text-zinc-500">
                      {formatSegmentTime(seg.start_ms)} –{" "}
                      {formatSegmentTime(seg.end_ms)}
                    </span>
                    {seg.emotion && (
                      <span className="rounded-md bg-[#1A1F28] px-1.5 py-0.5 text-violet-300">
                        {seg.emotion}
                      </span>
                    )}
                    {seg.manual_override && (
                      <span className="rounded-md border border-cyan-500/30 bg-cyan-500/10 px-1.5 py-0.5 font-medium text-cyan-300">
                        manual
                      </span>
                    )}
                  </div>
                  <p className="mt-1.5 text-xs leading-relaxed text-zinc-500">
                    {seg.source_text}
                  </p>
                  <textarea
                    rows={2}
                    aria-label={`Segment ${seg.id} target text`}
                    disabled={disabled}
                    value={drafts[seg.id] ?? ""}
                    onChange={(e) =>
                      setDrafts((prev) => ({
                        ...prev,
                        [seg.id]: e.target.value,
                      }))
                    }
                    className="mt-2 w-full resize-y rounded-lg border border-[#242A36] bg-[#13161C] px-2.5 py-2 text-sm leading-relaxed text-zinc-100 focus:border-indigo-500 focus:outline-none disabled:opacity-50"
                  />
                </div>
              );
            })}
          </div>
        )}

        {dirtyEdits.length > 0 && (
          <div className="sticky bottom-20 mt-4 flex items-center justify-between gap-3 rounded-xl border border-indigo-500/35 bg-[#161b2e]/95 p-3 shadow-xl backdrop-blur-md lg:bottom-4">
            <span className="text-xs text-indigo-200">
              Direct zero-LLM edit ({dirtyEdits.length} line
              {dirtyEdits.length === 1 ? "" : "s"})
            </span>
            <button
              type="button"
              disabled={disabled}
              onClick={handleApplyLineEdits}
              className="min-h-[40px] rounded-lg bg-indigo-600 px-3.5 text-xs font-semibold text-white transition hover:bg-indigo-500 disabled:opacity-50"
            >
              Apply {dirtyEdits.length} Line Edit
              {dirtyEdits.length === 1 ? "" : "s"} & Re-dub
            </button>
          </div>
        )}
      </div>

      {/* Natural-Language Feedback Box */}
      <div className="rounded-2xl border border-[#242A36] bg-[#13161C] p-4">
        <div className="flex items-center gap-2 text-xs font-semibold tracking-wide text-zinc-300 uppercase">
          <Sparkles className="h-3.5 w-3.5 text-violet-400" />
          Natural-Language Feedback
        </div>
        <textarea
          rows={3}
          disabled={disabled}
          placeholder="e.g., make line 2 darker and shorter, switch voice to Orus"
          value={feedbackNote}
          onChange={(e) => setFeedbackNote(e.target.value)}
          className="mt-2.5 w-full resize-y rounded-xl border border-[#242A36] bg-[#0F1217] px-3 py-2.5 text-sm text-zinc-100 placeholder:text-zinc-500 focus:border-indigo-500 focus:outline-none disabled:opacity-50"
        />
        <div className="mt-2.5 flex justify-end">
          <button
            type="button"
            disabled={disabled || !feedbackNote.trim()}
            onClick={() => runFeedback(feedbackNote.trim(), true)}
            className="inline-flex min-h-[42px] items-center gap-2 rounded-xl bg-violet-600 px-4 text-sm font-semibold text-white transition hover:bg-violet-500 disabled:opacity-50"
          >
            <Send className="h-3.5 w-3.5" />
            Apply AI Feedback & Re-dub
          </button>
        </div>
      </div>

      {/* Re-dub Actions Row */}
      <div className="rounded-2xl border border-[#242A36] bg-[#13161C] p-4">
        <div className="flex items-center gap-2 text-xs font-semibold tracking-wide text-zinc-300 uppercase">
          <Wand2 className="h-3.5 w-3.5 text-cyan-400" />
          Re-dub Actions
        </div>
        <div className="mt-3 grid grid-cols-1 gap-2 sm:grid-cols-3">
          <button
            type="button"
            disabled={disabled}
            onClick={() => handleRedub("gemini")}
            className="inline-flex min-h-[42px] items-center justify-center gap-1.5 rounded-xl border border-[#242A36] bg-[#1A1F28] px-3 text-xs font-medium text-zinc-200 transition hover:bg-zinc-800 disabled:opacity-50"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            Re-roll Gemini TTS
          </button>
          <button
            type="button"
            disabled={disabled}
            onClick={() => handleRedub("speechify")}
            className="inline-flex min-h-[42px] items-center justify-center gap-1.5 rounded-xl border border-[#242A36] bg-[#1A1F28] px-3 text-xs font-medium text-zinc-200 transition hover:bg-zinc-800 disabled:opacity-50"
          >
            <Mic className="h-3.5 w-3.5" />
            Switch to Speechify
          </button>
          <button
            type="button"
            disabled={disabled}
            onClick={() => handleRedub("full")}
            className="inline-flex min-h-[42px] items-center justify-center gap-1.5 rounded-xl border border-[#242A36] bg-[#1A1F28] px-3 text-xs font-medium text-zinc-200 transition hover:bg-zinc-800 disabled:opacity-50"
          >
            <Sparkles className="h-3.5 w-3.5" />
            Full Re-translate + Dub
          </button>
        </div>
      </div>
    </div>
  );
}
