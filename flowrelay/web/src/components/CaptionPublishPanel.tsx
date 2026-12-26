import { useEffect, useState } from "react";
import {
  CalendarClock,
  Check,
  Clock,
  Copy,
  ExternalLink,
  Instagram,
  RefreshCw,
  Save,
  Trash2,
  Youtube,
  Zap,
} from "lucide-react";
import {
  ApiError,
  api,
  formatIstDateTime,
  utf8ByteLength,
} from "../api/client";
import type { JobDetail } from "../api/types";
import { ConfirmModal } from "./ConfirmModal";
import { StatusBadge } from "./StatusBadge";
import { useToast } from "./ToastStack";

function TargetSwitch({
  label,
  checked,
  overridden,
  disabled,
  icon,
  onToggle,
}: {
  label: string;
  checked: boolean;
  overridden: boolean;
  disabled: boolean;
  icon: React.ReactNode;
  onToggle: (next: boolean) => void;
}) {
  return (
    <div className="flex items-center justify-between gap-3 rounded-xl border border-[#242A36] bg-[#0F1217] px-3.5 py-2.5">
      <div className="flex items-center gap-2.5">
        {icon}
        <div>
          <div className="text-sm font-medium text-zinc-100">{label}</div>
          <div className="text-[11px] text-zinc-500">
            {overridden ? "Overridden for this post" : "Brand default"}
          </div>
        </div>
      </div>
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        aria-label={`Publish to ${label}`}
        disabled={disabled}
        onClick={() => onToggle(!checked)}
        className={`relative h-6 w-11 rounded-full transition disabled:opacity-50 ${
          checked ? "bg-indigo-600" : "bg-zinc-700"
        }`}
      >
        <span
          className={`absolute top-0.5 left-0.5 h-5 w-5 rounded-full bg-white transition-transform ${
            checked ? "translate-x-5" : "translate-x-0"
          }`}
        />
      </button>
    </div>
  );
}

export function CaptionPublishPanel({
  job,
  onMutated,
}: {
  job: JobDetail;
  onMutated: () => void;
}) {
  const { pushToast } = useToast();
  const [headline, setHeadline] = useState(job.post?.headline ?? "");
  const [caption, setCaption] = useState(job.post?.caption ?? "");
  const [hashtagsRaw, setHashtagsRaw] = useState(
    (job.post?.hashtags ?? []).join(" ")
  );
  const [igOn, setIgOn] = useState(
    job.post?.publish_instagram ?? job.publish_instagram
  );
  const [ytOn, setYtOn] = useState(
    job.post?.publish_youtube ?? job.publish_youtube
  );
  const [delayOpen, setDelayOpen] = useState(false);
  const [customIst, setCustomIst] = useState("");
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState(false);
  const [confirmMode, setConfirmMode] = useState<"post-now" | "decline" | null>(
    null
  );

  useEffect(() => {
    setHeadline(job.post?.headline ?? "");
    setCaption(job.post?.caption ?? "");
    setHashtagsRaw((job.post?.hashtags ?? []).join(" "));
    setIgOn(job.post?.publish_instagram ?? job.publish_instagram);
    setYtOn(job.post?.publish_youtube ?? job.publish_youtube);
  }, [
    job.job_id,
    job.post?.headline,
    job.post?.caption,
    job.post?.hashtags,
    job.post?.publish_instagram,
    job.post?.publish_youtube,
    job.publish_instagram,
    job.publish_youtube,
  ]);

  const parsedTags = hashtagsRaw
    .split(/[\s,]+/)
    .map((t) => t.trim())
    .filter(Boolean)
    .map((t) => (t.startsWith("#") ? t : `#${t}`));

  const igChars = caption.length;
  const ytBytes = utf8ByteLength(caption);

  const activeTargetsLabel =
    [igOn ? "Instagram Reels" : null, ytOn ? "YouTube Shorts" : null]
      .filter(Boolean)
      .join(" + ") || "No targets selected";

  const handleSaveCaption = async () => {
    setBusy(true);
    try {
      await api.updateCaption(job.job_id, {
        headline,
        caption,
        hashtags: parsedTags,
        publish_instagram: igOn,
        publish_youtube: ytOn,
      });
      pushToast("Caption and platform targets saved.", "success");
      onMutated();
    } catch (err) {
      pushToast(
        err instanceof ApiError ? err.detail : "Failed to save caption.",
        "error"
      );
    } finally {
      setBusy(false);
    }
  };

  const handleToggleTarget = async (
    platform: "instagram" | "youtube",
    nextVal: boolean
  ) => {
    if (platform === "instagram") setIgOn(nextVal);
    else setYtOn(nextVal);
    setBusy(true);
    try {
      await api.updateCaption(
        job.job_id,
        platform === "instagram"
          ? { publish_instagram: nextVal }
          : { publish_youtube: nextVal }
      );
      pushToast(
        `${platform === "instagram" ? "Instagram Reels" : "YouTube Shorts"} ${
          nextVal ? "enabled" : "disabled"
        } for this post.`,
        "info"
      );
      onMutated();
    } catch (err) {
      // Revert optimistic switch on failure
      if (platform === "instagram") setIgOn(!nextVal);
      else setYtOn(!nextVal);
      pushToast(
        err instanceof ApiError ? err.detail : "Failed to update target.",
        "error"
      );
    } finally {
      setBusy(false);
    }
  };

  const handleCopy = async () => {
    const fullText = [caption.trim(), parsedTags.join(" ")]
      .filter(Boolean)
      .join("\n\n");
    try {
      await navigator.clipboard.writeText(fullText);
      setCopied(true);
      pushToast("Full caption copied to clipboard.", "success");
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      pushToast("Clipboard blocked — copy text manually.", "error");
    }
  };

  const handleApprove = async () => {
    setBusy(true);
    try {
      const res = await api.approveJob(job.job_id, {
        publish_instagram: igOn,
        publish_youtube: ytOn,
      });
      pushToast(res.message || "Added to 2h rolling queue.", "success");
      onMutated();
    } catch (err) {
      pushToast(
        err instanceof ApiError ? err.detail : "Approve failed.",
        "error"
      );
    } finally {
      setBusy(false);
    }
  };

  const handlePostNow = async () => {
    setBusy(true);
    try {
      const res = await api.postNow(job.job_id);
      pushToast(res.message || "Publishing now...", "success");
      setConfirmMode(null);
      onMutated();
    } catch (err) {
      pushToast(
        err instanceof ApiError ? err.detail : "Post Now failed.",
        "error"
      );
    } finally {
      setBusy(false);
    }
  };

  const handleDelay = async (hours?: number) => {
    setBusy(true);
    try {
      const payload = hours
        ? { hours }
        : { target_publish_time_ist: `${customIst}:00+05:30` };
      const res = await api.delayJob(job.job_id, payload);
      pushToast(res.message || "Post delayed.", "success");
      setDelayOpen(false);
      onMutated();
    } catch (err) {
      pushToast(
        err instanceof ApiError ? err.detail : "Delay failed.",
        "error"
      );
    } finally {
      setBusy(false);
    }
  };

  const handleDecline = async () => {
    setBusy(true);
    try {
      const res = await api.declineJob(job.job_id);
      pushToast(res.message || "Job declined.", "info");
      setConfirmMode(null);
      onMutated();
    } catch (err) {
      pushToast(
        err instanceof ApiError ? err.detail : "Decline failed.",
        "error"
      );
    } finally {
      setBusy(false);
    }
  };

  const handleRetryPublish = async () => {
    setBusy(true);
    try {
      const res = await api.retryJob(job.job_id);
      pushToast(res.message || "Retry started.", "success");
      onMutated();
    } catch (err) {
      pushToast(
        err instanceof ApiError ? err.detail : "Retry failed.",
        "error"
      );
    } finally {
      setBusy(false);
    }
  };

  const canApprove = job.status === "IN_REVIEW";
  const canPostNow =
    (job.status === "IN_REVIEW" || job.status === "APPROVED") &&
    (igOn || ytOn);
  const canDecline = job.status !== "DECLINED" && job.status !== "PUBLISHED";
  const hasFailedPub =
    job.status === "FAILED_PUBLISH" ||
    job.publications.some((p) => p.status === "FAILED");

  return (
    <div className="space-y-4">
      {/* Caption Editor */}
      <div className="rounded-2xl border border-[#242A36] bg-[#13161C] p-4">
        <div className="flex items-center justify-between gap-2">
          <h3 className="text-xs font-semibold tracking-wide text-zinc-300 uppercase">
            Caption & Hashtags
          </h3>
          <button
            type="button"
            onClick={handleCopy}
            className="inline-flex items-center gap-1.5 rounded-lg border border-[#242A36] bg-[#1A1F28] px-2.5 py-1 text-xs font-medium text-zinc-200 transition hover:bg-zinc-800"
          >
            {copied ? (
              <Check className="h-3.5 w-3.5 text-emerald-400" />
            ) : (
              <Copy className="h-3.5 w-3.5" />
            )}
            {copied ? "Copied" : "Copy Full Caption"}
          </button>
        </div>

        <label className="mt-3 block">
          <span className="text-[11px] font-medium text-zinc-400">
            Headline (YT Shorts Title)
          </span>
          <input
            type="text"
            value={headline}
            onChange={(e) => setHeadline(e.target.value)}
            maxLength={300}
            className="mt-1 w-full rounded-xl border border-[#242A36] bg-[#0F1217] px-3 py-2 text-sm text-zinc-100 focus:border-indigo-500 focus:outline-none"
          />
        </label>

        <label className="mt-3 block">
          <div className="flex items-center justify-between text-[11px]">
            <span className="font-medium text-zinc-400">Caption</span>
            <span className="tabular-nums text-zinc-500">
              <span className={igChars > 2200 ? "text-amber-400" : ""}>
                {igChars.toLocaleString()} / 2,200 IG
              </span>
              {" · "}
              <span className={ytBytes > 5000 ? "text-rose-400" : ""}>
                {ytBytes.toLocaleString()} / 5,000 B YT
              </span>
            </span>
          </div>
          <textarea
            rows={5}
            value={caption}
            onChange={(e) => setCaption(e.target.value)}
            className="mt-1 w-full resize-y rounded-xl border border-[#242A36] bg-[#0F1217] px-3 py-2.5 text-sm leading-relaxed text-zinc-100 focus:border-indigo-500 focus:outline-none"
          />
        </label>

        <label className="mt-3 block">
          <span className="text-[11px] font-medium text-zinc-400">
            Hashtags (space or comma separated)
          </span>
          <input
            type="text"
            value={hashtagsRaw}
            onChange={(e) => setHashtagsRaw(e.target.value)}
            placeholder="#shorts #hindireels #facts"
            className="mt-1 w-full rounded-xl border border-[#242A36] bg-[#0F1217] px-3 py-2 text-sm text-zinc-100 focus:border-indigo-500 focus:outline-none"
          />
        </label>

        {parsedTags.length > 0 && (
          <div className="mt-2 flex flex-wrap gap-1.5">
            {parsedTags.slice(0, 20).map((tag, idx) => (
              <span
                key={`${tag}-${idx}`}
                className="rounded-md bg-[#1A1F28] px-2 py-0.5 text-[11px] text-indigo-300"
              >
                {tag}
              </span>
            ))}
          </div>
        )}

        <div className="mt-3 flex justify-end">
          <button
            type="button"
            disabled={busy}
            onClick={handleSaveCaption}
            className="inline-flex min-h-[40px] items-center gap-1.5 rounded-xl border border-[#242A36] bg-[#1A1F28] px-3.5 text-xs font-semibold text-zinc-100 transition hover:bg-zinc-800 disabled:opacity-50"
          >
            <Save className="h-3.5 w-3.5" />
            Save Caption
          </button>
        </div>
      </div>

      {/* Platform Target Switches */}
      <div className="rounded-2xl border border-[#242A36] bg-[#13161C] p-4">
        <h3 className="text-xs font-semibold tracking-wide text-zinc-300 uppercase">
          Publish Targets
        </h3>
        <div className="mt-3 grid grid-cols-1 gap-2.5 sm:grid-cols-2">
          <TargetSwitch
            label="Instagram Reels"
            checked={igOn}
            overridden={job.post?.publish_instagram_override !== null && job.post?.publish_instagram_override !== undefined}
            disabled={busy}
            icon={<Instagram className="h-4 w-4 text-pink-400" />}
            onToggle={(next) => handleToggleTarget("instagram", next)}
          />
          <TargetSwitch
            label="YouTube Shorts"
            checked={ytOn}
            overridden={job.post?.publish_youtube_override !== null && job.post?.publish_youtube_override !== undefined}
            disabled={busy}
            icon={<Youtube className="h-4 w-4 text-red-400" />}
            onToggle={(next) => handleToggleTarget("youtube", next)}
          />
        </div>
      </div>

      {/* Action Footer */}
      <div className="rounded-2xl border border-[#242A36] bg-[#13161C] p-4">
        {job.target_publish_time && (
          <div className="mb-3 flex items-center gap-2 rounded-lg bg-[#0F1217] px-3 py-2 text-xs text-zinc-300">
            <Clock className="h-3.5 w-3.5 text-cyan-400" />
            <span>Scheduled / delayed until:</span>
            <span className="tabular-nums font-medium text-zinc-100">
              {formatIstDateTime(job.target_publish_time)}
            </span>
          </div>
        )}

        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          <button
            type="button"
            disabled={busy || !canApprove || (!igOn && !ytOn)}
            onClick={handleApprove}
            className="col-span-2 inline-flex min-h-[44px] items-center justify-center gap-1.5 rounded-xl bg-emerald-600 px-3 text-sm font-semibold text-white transition hover:bg-emerald-500 disabled:opacity-40 sm:col-span-1"
          >
            <Check className="h-4 w-4" />
            Add to Queue
          </button>

          <button
            type="button"
            disabled={busy || !canPostNow}
            onClick={() => setConfirmMode("post-now")}
            className="inline-flex min-h-[44px] items-center justify-center gap-1.5 rounded-xl bg-indigo-600 px-3 text-sm font-semibold text-white transition hover:bg-indigo-500 disabled:opacity-40"
          >
            <Zap className="h-4 w-4" />
            Post Now
          </button>

          <button
            type="button"
            disabled={busy}
            onClick={() => setDelayOpen((o) => !o)}
            className="inline-flex min-h-[44px] items-center justify-center gap-1.5 rounded-xl border border-[#242A36] bg-[#1A1F28] px-3 text-sm font-medium text-zinc-200 transition hover:bg-zinc-800 disabled:opacity-40"
          >
            <CalendarClock className="h-4 w-4" />
            Delay
          </button>

          <button
            type="button"
            disabled={busy || !canDecline}
            onClick={() => setConfirmMode("decline")}
            className="inline-flex min-h-[44px] items-center justify-center gap-1.5 rounded-xl border border-rose-500/30 bg-rose-500/10 px-3 text-sm font-medium text-rose-300 transition hover:bg-rose-500/20 disabled:opacity-40"
          >
            <Trash2 className="h-4 w-4" />
            Decline
          </button>
        </div>

        {delayOpen && (
          <div className="mt-3 flex flex-col gap-2 rounded-xl border border-[#242A36] bg-[#0F1217] p-3 sm:flex-row sm:items-center">
            <button
              type="button"
              disabled={busy}
              onClick={() => handleDelay(2)}
              className="min-h-[40px] rounded-lg bg-[#1A1F28] px-3 text-xs font-semibold text-zinc-100 ring-1 ring-[#323A4A] transition hover:bg-zinc-800"
            >
              Quick +2h
            </button>
            <input
              type="datetime-local"
              aria-label="Custom IST publish time"
              value={customIst}
              onChange={(e) => setCustomIst(e.target.value)}
              className="min-h-[40px] flex-1 rounded-lg border border-[#242A36] bg-[#13161C] px-2.5 text-xs text-zinc-100"
            />
            <button
              type="button"
              disabled={busy || !customIst}
              onClick={() => handleDelay()}
              className="min-h-[40px] rounded-lg bg-indigo-600 px-3 text-xs font-semibold text-white transition hover:bg-indigo-500 disabled:opacity-40"
            >
              Schedule IST
            </button>
          </div>
        )}
      </div>

      {/* Publication Status List */}
      <div className="rounded-2xl border border-[#242A36] bg-[#13161C] p-4">
        <div className="flex items-center justify-between">
          <h3 className="text-xs font-semibold tracking-wide text-zinc-300 uppercase">
            Publication Status
          </h3>
          {hasFailedPub && (
            <button
              type="button"
              disabled={busy}
              onClick={handleRetryPublish}
              className="inline-flex items-center gap-1.5 rounded-lg bg-rose-600/20 px-2.5 py-1 text-xs font-semibold text-rose-300 ring-1 ring-rose-500/35 transition hover:bg-rose-600/30 disabled:opacity-50"
            >
              <RefreshCw className="h-3 w-3" />
              Retry Failed Platform
            </button>
          )}
        </div>

        <div className="mt-3 space-y-2">
          {job.publications.length === 0 ? (
            <p className="text-xs text-zinc-500">
              Not published yet. Approved reels respect the 2-hour rolling
              cooldown between publishes.
            </p>
          ) : (
            job.publications.map((pub) => (
              <div
                key={pub.platform}
                className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[#242A36] bg-[#0F1217] px-3 py-2.5 text-xs"
              >
                <div className="flex items-center gap-2">
                  {pub.platform === "instagram" ? (
                    <Instagram className="h-4 w-4 text-pink-400" />
                  ) : (
                    <Youtube className="h-4 w-4 text-red-400" />
                  )}
                  <span className="font-medium text-zinc-100 capitalize">
                    {pub.platform === "instagram"
                      ? "Instagram Reels"
                      : "YouTube Shorts"}
                  </span>
                  <StatusBadge status={pub.status} />
                </div>
                <div className="flex items-center gap-3">
                  {pub.published_at && (
                    <span className="tabular-nums text-zinc-500">
                      {formatIstDateTime(pub.published_at)}
                    </span>
                  )}
                  {pub.external_permalink && (
                    <a
                      href={pub.external_permalink}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex items-center gap-1 font-medium text-indigo-300 hover:text-indigo-200"
                    >
                      Open
                      <ExternalLink className="h-3 w-3" />
                    </a>
                  )}
                </div>
              </div>
            ))
          )}
        </div>
      </div>

      <ConfirmModal
        open={confirmMode === "post-now"}
        title={`Publish Job #${job.job_id} right now?`}
        description={`This bypasses the 2-hour rolling queue cooldown and publishes immediately to: ${activeTargetsLabel}.`}
        confirmLabel="Publish Now"
        busy={busy}
        onConfirm={handlePostNow}
        onCancel={() => setConfirmMode(null)}
      />

      <ConfirmModal
        open={confirmMode === "decline"}
        title={`Decline Job #${job.job_id}?`}
        description="This marks the reel as DECLINED and removes staged media files from the local server."
        confirmLabel="Decline & Archive"
        tone="danger"
        busy={busy}
        onConfirm={handleDecline}
        onCancel={() => setConfirmMode(null)}
      />
    </div>
  );
}
