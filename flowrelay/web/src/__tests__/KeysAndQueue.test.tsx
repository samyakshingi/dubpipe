import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { describe, expect, it, vi } from "vitest";
import { EventStreamProvider } from "../api/useEventStream";
import { ToastProvider } from "../components/ToastStack";
import { KeysPage } from "../pages/KeysPage";
import { QueuePage } from "../pages/QueuePage";
import { MockEventSource } from "./setup";

function jsonResp(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("QueuePage and KeysPage", () => {
  it("renders status chips, GPU badge, and refreshes queue on SSE job_updated", async () => {
    let listCalls = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.startsWith("/api/jobs")) {
          listCalls += 1;
          return jsonResp({
            items: [
              {
                job_id: 11,
                brand_id: 1,
                source_platform: "telegram",
                status: "IN_REVIEW",
                retry_count: 0,
                error_log: null,
                ai_virality_score: null,
                ai_confidence_score: null,
                created_at: "2026-12-25T10:00:00Z",
                updated_at: "2026-12-25T10:00:00Z",
                headline: "Space Fact Reel",
                media_type: "REEL",
                target_publish_time: null,
                publish_instagram: true,
                publish_youtube: true,
                dub_run: {
                  dub_run_id: 1,
                  dubpipe_job_id: "fr_11_hi",
                  target_lang: "hi",
                  voice_used: "Orus",
                  genre_archetype: "explainer",
                  qc_passed: true,
                  pause_stage: null,
                  pause_retry_at: null,
                },
                publications: [],
              },
            ],
            total: 1,
            limit: 50,
            offset: 0,
            status_counts: { IN_REVIEW: 1 },
            queue: { inflight_job_ids: [12], queued_count: 1, max_concurrent: 1 },
          });
        }
        if (url === "/api/brands") return jsonResp({ items: [] });
        if (url === "/api/presets/voices") {
          return jsonResp({ version: 1, voices: {}, genre_defaults: {} });
        }
        return jsonResp({}, 404);
      })
    );

    render(
      <MemoryRouter>
        <ToastProvider>
          <EventStreamProvider enabled>
            <QueuePage />
          </EventStreamProvider>
        </ToastProvider>
      </MemoryRouter>
    );

    expect(await screen.findByText("Space Fact Reel")).toBeInTheDocument();
    expect(screen.getByText("GPU Active: Job #12")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /In Review/i })).toBeInTheDocument();
    const initialCalls = listCalls;

    const es = MockEventSource.instances[0];
    expect(es).toBeDefined();
    await act(async () => {
      es.dispatchMockEvent("job_updated", { job_id: 11, status: "APPROVED" });
      await new Promise((r) => setTimeout(r, 320));
    });

    await waitFor(() => {
      expect(listCalls).toBeGreaterThan(initialCalls);
    });
  });

  it("resumes paused jobs and requires confirm modal before resetting keys", async () => {
    const user = userEvent.setup();
    const calls: { url: string; method: string }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        calls.push({ url, method: init?.method ?? "GET" });
        if (url === "/api/keys/status") {
          return jsonResp({
            available: true,
            keys: [
              {
                id: 1,
                provider: "gemini",
                key_alias: "GEMINI_API_KEY_1",
                fingerprint_masked: "abc1234567...",
                quota_group: null,
                status: "ACTIVE",
                last_error_code: null,
                last_error_msg: null,
                updated_at: "2026-12-25T10:00:00Z",
              },
            ],
            cooldowns: [
              {
                id: 10,
                key_id: 1,
                key_alias: "GEMINI_API_KEY_1",
                provider: "gemini",
                model_name: "gemini-3.5-flash",
                status: "COOLDOWN",
                requests_today: 5,
                tokens_today: 1200,
                consecutive_errors: 3,
                circuit_breaker_open: true,
                last_used_at: null,
                cooldown_until: new Date(Date.now() + 120_000).toISOString(),
                daily_reset_at: null,
                remaining_sec: 120,
                updated_at: null,
              },
            ],
            active_leases: [],
            recent_logs: [],
            paused_jobs: [
              {
                job_id: 9,
                dubpipe_job_id: "fr_9_hi",
                pause_stage: "caption",
                pause_retry_at: new Date(Date.now() + 600_000).toISOString(),
                error_log: null,
              },
            ],
          });
        }
        if (url === "/api/keys/resume/9") {
          return jsonResp({ ok: true, message: "Resumed Job #9", data: {} });
        }
        if (url === "/api/keys/reset") {
          return jsonResp({ ok: true, message: "Reset 1 key(s).", data: {} });
        }
        return jsonResp({}, 404);
      })
    );

    render(
      <MemoryRouter>
        <ToastProvider>
          <EventStreamProvider enabled>
            <KeysPage />
          </EventStreamProvider>
        </ToastProvider>
      </MemoryRouter>
    );

    expect(await screen.findByText("GEMINI_API_KEY_1")).toBeInTheDocument();
    expect(screen.getByText("Circuit Open")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Resume Now" }));
    await waitFor(() => {
      expect(calls.some((c) => c.url === "/api/keys/resume/9" && c.method === "POST")).toBe(true);
    });

    await user.click(screen.getByRole("button", { name: "Reset Cooldowns" }));
    expect(calls.some((c) => c.url === "/api/keys/reset")).toBe(false);
    expect(await screen.findByRole("dialog")).toBeInTheDocument();

    const confirmBtns = screen.getAllByRole("button", { name: "Reset Cooldowns" });
    await user.click(confirmBtns[confirmBtns.length - 1]);
    await waitFor(() => {
      expect(calls.some((c) => c.url === "/api/keys/reset" && c.method === "POST")).toBe(true);
    });
  });
});
