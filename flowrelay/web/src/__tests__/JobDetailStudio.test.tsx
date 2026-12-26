import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router";
import { describe, expect, it, vi } from "vitest";
import { ToastProvider } from "../components/ToastStack";
import { JobDetailPage } from "../pages/JobDetailPage";

function jsonResp(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const SAMPLE_JOB = {
  job_id: 7,
  brand_id: 1,
  source_platform: "telegram",
  status: "IN_REVIEW",
  retry_count: 0,
  error_log: null,
  ai_virality_score: 8.5,
  ai_confidence_score: 0.9,
  created_at: "2026-12-25T10:00:00Z",
  updated_at: "2026-12-25T10:05:00Z",
  headline: "Train Mystery",
  media_type: "REEL",
  target_publish_time: null,
  publish_instagram: true,
  publish_youtube: true,
  dub_run: {
    dub_run_id: 1,
    dubpipe_job_id: "fr_7_hi",
    dub_config: "configs/expressive_gemini.yaml",
    target_lang: "hi",
    voice_used: "Orus",
    genre_archetype: "mystery",
    staged_media_filename: "job7.mp4",
    qc_passed: true,
    qc_summary: null,
    models_used: { translate: "gemini-3.5-flash" },
    fallback_used: false,
    pause_stage: null,
    pause_retry_at: null,
    error_log: null,
  },
  publications: [],
  post: {
    post_id: 7,
    headline: "Train Mystery",
    caption: "A creepy midnight train call.",
    hashtags: ["#shorts", "#horror"],
    media_type: "REEL",
    review_status: "PENDING",
    approved_at: null,
    target_publish_time: null,
    external_post_id: null,
    external_permalink: null,
    publish_instagram_override: null,
    publish_youtube_override: null,
    publish_instagram: true,
    publish_youtube: true,
  },
  workspace_available: true,
  segments: [
    {
      id: 1,
      start_ms: 0,
      end_ms: 2500,
      source_text: "The phone rang at midnight.",
      target_text: "Raat barah baje phone baja.",
      emotion: "tense",
      manual_override: false,
    },
    {
      id: 2,
      start_ms: 2500,
      end_ms: 5000,
      source_text: "Nobody was on the line.",
      target_text: "Line par koi nahi tha.",
      emotion: "whisper",
      manual_override: false,
    },
    {
      id: 3,
      start_ms: 5000,
      end_ms: 7500,
      source_text: "Then it whispered my name.",
      target_text: "Phir usne mera naam liya.",
      emotion: "fear",
      manual_override: false,
    },
  ],
  quality_report: {
    job_id: "fr_7_hi",
    overall_passed: true,
    checks: [],
    summary: "12/12 passed",
  },
  video_available: { dubbed: true, raw: true, preview: false },
};

const SAMPLE_CATALOG = {
  version: 1,
  voices: {
    gemini: [{ name: "Orus", provider: "gemini" }, { name: "Fenrir", provider: "gemini" }],
    speechify: [
      { name: "aamir", provider: "speechify" },
      { name: "alec", provider: "speechify" },
    ],
  },
  genre_defaults: {},
};

function renderJobDetail() {
  return render(
    <MemoryRouter initialEntries={["/jobs/7"]}>
      <ToastProvider>
        <Routes>
          <Route path="/jobs/:jobId" element={<JobDetailPage />} />
        </Routes>
      </ToastProvider>
    </MemoryRouter>
  );
}

describe("JobDetailStudio", () => {
  it("excludes alec from voice picker and serializes direct edits 1 & 3 verbatim", async () => {
    const user = userEvent.setup();
    const calls: { url: string; method: string; body: unknown }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method ?? "GET";
        const body = init?.body ? JSON.parse(String(init.body)) : undefined;
        calls.push({ url, method, body });
        if (url === "/api/jobs/7") return jsonResp(SAMPLE_JOB);
        if (url === "/api/presets/voices") return jsonResp(SAMPLE_CATALOG);
        if (url === "/api/jobs/7/feedback") {
          return jsonResp({ ok: true, change_summary: "Edited 2 lines", queued: true });
        }
        return jsonResp({}, 404);
      })
    );

    renderJobDetail();
    expect(
      await screen.findByLabelText("dubbed video player for Job 7")
    ).toBeInTheDocument();

    const voiceSelect = screen.getByLabelText("Narrator voice");
    const optionTexts = Array.from(voiceSelect.querySelectorAll("option")).map((o) =>
      o.textContent?.toLowerCase()
    );
    expect(optionTexts).toContain("orus");
    expect(optionTexts).toContain("aamir");
    expect(optionTexts).not.toContain("alec");

    const seg1 = screen.getByLabelText("Segment 1 target text");
    const seg3 = screen.getByLabelText("Segment 3 target text");
    await user.clear(seg1);
    await user.type(seg1, "Raat ke 12 baje call aayi.");
    await user.clear(seg3);
    await user.type(seg3, "Aur usne dheere se mera naam liya.");

    await user.click(
      screen.getByRole("button", { name: /Apply 2 Line Edits & Re-dub/i })
    );

    await waitFor(() => {
      const fb = calls.find((c) => c.url === "/api/jobs/7/feedback");
      expect(fb).toBeDefined();
      expect(fb?.method).toBe("POST");
      expect(fb?.body).toEqual({
        note: "1: Raat ke 12 baje call aayi.\n3: Aur usne dheere se mera naam liya.",
      });
    });
  });

  it("toggles IG/YT switches via PATCH and requires confirm modal for Post Now", async () => {
    const user = userEvent.setup();
    const calls: { url: string; method: string; body: unknown }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method ?? "GET";
        const body = init?.body ? JSON.parse(String(init.body)) : undefined;
        calls.push({ url, method, body });
        if (url === "/api/jobs/7") return jsonResp(SAMPLE_JOB);
        if (url === "/api/presets/voices") return jsonResp(SAMPLE_CATALOG);
        if (url === "/api/jobs/7/caption") return jsonResp({ ok: true, message: "Saved", data: {} });
        if (url === "/api/jobs/7/post-now") return jsonResp({ ok: true, message: "Publishing", data: {} }, 202);
        return jsonResp({}, 404);
      })
    );

    renderJobDetail();
    await screen.findByLabelText("dubbed video player for Job 7");
    await user.click(screen.getByRole("button", { name: /Caption & Publish/i }));

    await user.click(screen.getByRole("switch", { name: /Publish to YouTube Shorts/i }));
    await waitFor(() => {
      const patch = calls.find((c) => c.url === "/api/jobs/7/caption");
      expect(patch?.method).toBe("PATCH");
      expect(patch?.body).toEqual({ publish_youtube: false });
    });

    await user.click(screen.getByRole("button", { name: "Post Now" }));
    expect(calls.some((c) => c.url === "/api/jobs/7/post-now")).toBe(false);
    expect(await screen.findByRole("dialog")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Publish Now" }));
    await waitFor(() => {
      expect(calls.some((c) => c.url === "/api/jobs/7/post-now")).toBe(true);
    });
  });
});
