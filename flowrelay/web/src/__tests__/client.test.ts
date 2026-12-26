import { describe, expect, it, vi } from "vitest";
import {
  ApiError,
  CSRF_HEADER_NAME,
  CSRF_HEADER_VALUE,
  apiRequest,
  setUnauthorizedHandler,
  uploadReelWithProgress,
} from "../api/client";

describe("API client", () => {
  it("sends credentials: include and X-Requested-With on mutating requests", async () => {
    const fetchMock = vi.fn().mockImplementation(
      async () =>
        new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
    );
    vi.stubGlobal("fetch", fetchMock);

    await apiRequest("/api/jobs/1/caption", {
      method: "PATCH",
      body: JSON.stringify({ headline: "Test" }),
    });
    await apiRequest("/api/jobs/1/approve", {
      method: "POST",
      body: JSON.stringify({}),
    });

    for (const [, init] of fetchMock.mock.calls) {
      expect(init.credentials).toBe("include");
      const headers = init.headers as Headers;
      expect(headers.get(CSRF_HEADER_NAME)).toBe(CSRF_HEADER_VALUE);
      expect(headers.get("Content-Type")).toBe("application/json");
    }
  });

  it("triggers unauthorized callback on 401 outside auth bootstrap", async () => {
    const onUnauth = vi.fn();
    setUnauthorizedHandler(onUnauth);
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify({ detail: "Expired" }), {
          status: 401,
          headers: { "Content-Type": "application/json" },
        })
      )
    );

    await expect(apiRequest("/api/jobs")).rejects.toBeInstanceOf(ApiError);
    expect(onUnauth).toHaveBeenCalledTimes(1);

    onUnauth.mockClear();
    await expect(apiRequest("/api/auth/me")).rejects.toBeInstanceOf(ApiError);
    expect(onUnauth).not.toHaveBeenCalled();
    setUnauthorizedHandler(null);
  });

  it("parses Retry-After on 429 and existing_job_id on 409", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: "Too many attempts." }), {
          status: 429,
          headers: {
            "Content-Type": "application/json",
            "Retry-After": "125",
          },
        })
      )
    );
    try {
      await apiRequest("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ password: "bad" }),
      });
      throw new Error("Expected ApiError");
    } catch (err) {
      expect(err).toBeInstanceOf(ApiError);
      const apiErr = err as ApiError;
      expect(apiErr.status).toBe(429);
      expect(apiErr.retryAfterSec).toBe(125);
    }

    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValueOnce(
        new Response(
          JSON.stringify({ detail: "Duplicate reel", existing_job_id: 42 }),
          { status: 409, headers: { "Content-Type": "application/json" } }
        )
      )
    );
    try {
      await apiRequest("/api/jobs/upload", { method: "POST" });
      throw new Error("Expected ApiError");
    } catch (err) {
      const apiErr = err as ApiError;
      expect(apiErr.status).toBe(409);
      expect(apiErr.existingJobId).toBe(42);
    }
  });

  it("uploads with XMLHttpRequest, sets CSRF header, and reports progress", async () => {
    const uploadListeners = new Map<string, (e: unknown) => void>();
    const xhrListeners = new Map<string, () => void>();
    const setHeader = vi.fn();

    class FakeXHR {
      status = 201;
      statusText = "Created";
      responseText = JSON.stringify({
        job_id: 99,
        dubpipe_job_id: "fr_99_hi",
        status: "QUEUED",
      });
      withCredentials = false;
      upload = {
        addEventListener: (name: string, fn: (e: unknown) => void) => {
          uploadListeners.set(name, fn);
        },
      };
      open = vi.fn();
      setRequestHeader = setHeader;
      getResponseHeader = () => null;
      addEventListener = (name: string, fn: () => void) => {
        xhrListeners.set(name, fn);
      };
      send = () => {
        uploadListeners.get("progress")?.({
          lengthComputable: true,
          loaded: 50,
          total: 100,
        });
        xhrListeners.get("load")?.();
      };
    }

    vi.stubGlobal("XMLHttpRequest", FakeXHR);
    const seen: number[] = [];
    const fd = new FormData();
    fd.append("file", new Blob(["abc"], { type: "video/mp4" }), "reel.mp4");

    const res = await uploadReelWithProgress(fd, (pct) => seen.push(pct));
    expect(res.job_id).toBe(99);
    expect(setHeader).toHaveBeenCalledWith(CSRF_HEADER_NAME, CSRF_HEADER_VALUE);
    expect(seen).toContain(50);
    expect(seen[seen.length - 1]).toBe(100);
  });
});
