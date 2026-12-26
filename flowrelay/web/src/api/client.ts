import type {
  AnalyticsOverviewResponse,
  AuthResponse,
  BrandItem,
  BrandPayload,
  FeedbackResponse,
  GenericActionResponse,
  JobDetail,
  JobListResponse,
  KeysStatusResponse,
  RedubMode,
  SettingsSummaryResponse,
  UploadJobResponse,
  VoicesCatalogResponse,
} from "./types";

export const CSRF_HEADER_NAME = "X-Requested-With";
export const CSRF_HEADER_VALUE = "FlowRelayStudio";
const MUTATING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;
  readonly retryAfterSec: number | null;
  readonly existingJobId: number | null;

  constructor(
    status: number,
    detail: string,
    options?: { retryAfterSec?: number | null; existingJobId?: number | null }
  ) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.retryAfterSec = options?.retryAfterSec ?? null;
    this.existingJobId = options?.existingJobId ?? null;
  }
}

type UnauthorizedListener = () => void;
let unauthorizedListener: UnauthorizedListener | null = null;

export function setUnauthorizedHandler(handler: UnauthorizedListener | null): void {
  unauthorizedListener = handler;
}

function parseRetryAfter(headerValue: string | null): number | null {
  if (!headerValue) return null;
  const parsed = Number.parseInt(headerValue.trim(), 10);
  if (Number.isFinite(parsed) && parsed > 0) return parsed;
  const asDate = Date.parse(headerValue);
  if (!Number.isNaN(asDate)) {
    const diff = Math.ceil((asDate - Date.now()) / 1000);
    return diff > 0 ? diff : 0;
  }
  return null;
}

function extractErrorFields(
  payload: unknown,
  fallbackText: string
): { detail: string; existingJobId: number | null } {
  if (payload && typeof payload === "object") {
    const rec = payload as Record<string, unknown>;
    const detail =
      typeof rec.detail === "string"
        ? rec.detail
        : typeof rec.message === "string"
          ? rec.message
          : fallbackText;
    const existingJobId =
      typeof rec.existing_job_id === "number" ? rec.existing_job_id : null;
    return { detail, existingJobId };
  }
  return { detail: fallbackText, existingJobId: null };
}

export async function apiRequest<T>(
  path: string,
  init: RequestInit = {},
  options?: { suppressUnauthorizedRedirect?: boolean }
): Promise<T> {
  const method = (init.method ?? "GET").toUpperCase();
  const headers = new Headers(init.headers ?? {});
  if (MUTATING_METHODS.has(method)) {
    headers.set(CSRF_HEADER_NAME, CSRF_HEADER_VALUE);
  }
  if (
    init.body !== undefined &&
    !(init.body instanceof FormData) &&
    !headers.has("Content-Type")
  ) {
    headers.set("Content-Type", "application/json");
  }

  const res = await fetch(path, {
    ...init,
    method,
    headers,
    credentials: "include",
  });

  if (!res.ok) {
    let payload: unknown = null;
    let fallbackText = res.statusText || `HTTP ${res.status}`;
    const ctype = res.headers.get("content-type") ?? "";
    if (ctype.includes("application/json")) {
      try {
        payload = await res.json();
      } catch {
        payload = null;
      }
    } else {
      try {
        const text = await res.text();
        if (text.trim()) fallbackText = text.trim();
      } catch {
        // Keep statusText fallback
      }
    }

    const { detail, existingJobId } = extractErrorFields(payload, fallbackText);
    const retryAfterSec = parseRetryAfter(res.headers.get("Retry-After"));
    const isAuthBootstrap =
      path === "/api/auth/login" || path === "/api/auth/me";
    if (
      res.status === 401 &&
      !isAuthBootstrap &&
      !options?.suppressUnauthorizedRedirect
    ) {
      unauthorizedListener?.();
    }
    throw new ApiError(res.status, detail, { retryAfterSec, existingJobId });
  }

  if (res.status === 204) {
    return undefined as T;
  }
  return (await res.json()) as T;
}

export function uploadReelWithProgress(
  formData: FormData,
  onProgress: (percent: number, loaded: number, total: number) => void
): Promise<UploadJobResponse> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/jobs/upload");
    xhr.withCredentials = true;
    xhr.setRequestHeader(CSRF_HEADER_NAME, CSRF_HEADER_VALUE);

    xhr.upload.addEventListener("progress", (evt) => {
      if (evt.lengthComputable && evt.total > 0) {
        const pct = Math.min(100, Math.round((evt.loaded / evt.total) * 100));
        onProgress(pct, evt.loaded, evt.total);
      }
    });

    xhr.addEventListener("load", () => {
      let payload: unknown = null;
      try {
        payload = xhr.responseText ? JSON.parse(xhr.responseText) : null;
      } catch {
        payload = null;
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        onProgress(100, 1, 1);
        resolve(payload as UploadJobResponse);
        return;
      }
      const { detail, existingJobId } = extractErrorFields(
        payload,
        xhr.statusText || `Upload failed (${xhr.status})`
      );
      const retryAfterSec = parseRetryAfter(xhr.getResponseHeader("Retry-After"));
      if (xhr.status === 401) {
        unauthorizedListener?.();
      }
      reject(
        new ApiError(xhr.status, detail, { retryAfterSec, existingJobId })
      );
    });

    xhr.addEventListener("error", () => {
      reject(new ApiError(0, "Network error during upload. Check your connection."));
    });
    xhr.addEventListener("abort", () => {
      reject(new ApiError(0, "Upload cancelled."));
    });

    xhr.send(formData);
  });
}

export const api = {
  authMe: () =>
    apiRequest<AuthResponse>("/api/auth/me", {}, { suppressUnauthorizedRedirect: true }),
  login: (password: string) =>
    apiRequest<AuthResponse>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ password }),
    }),
  logout: () =>
    apiRequest<AuthResponse>("/api/auth/logout", {
      method: "POST",
    }),

  listJobs: (params?: {
    status?: string;
    brand_id?: number;
    search?: string;
    limit?: number;
    offset?: number;
  }) => {
    const qs = new URLSearchParams();
    if (params?.status) qs.set("status", params.status);
    if (params?.brand_id !== undefined) qs.set("brand_id", String(params.brand_id));
    if (params?.search) qs.set("search", params.search);
    if (params?.limit !== undefined) qs.set("limit", String(params.limit));
    if (params?.offset !== undefined) qs.set("offset", String(params.offset));
    const qstr = qs.toString();
    return apiRequest<JobListResponse>(`/api/jobs${qstr ? `?${qstr}` : ""}`);
  },
  getJob: (jobId: number) => apiRequest<JobDetail>(`/api/jobs/${jobId}`),
  submitFeedback: (jobId: number, note: string) =>
    apiRequest<FeedbackResponse>(`/api/jobs/${jobId}/feedback`, {
      method: "POST",
      body: JSON.stringify({ note }),
    }),
  redubJob: (jobId: number, mode: RedubMode, voice?: string) =>
    apiRequest<GenericActionResponse>(`/api/jobs/${jobId}/redub`, {
      method: "POST",
      body: JSON.stringify({ mode, ...(voice ? { voice } : {}) }),
    }),
  updateCaption: (
    jobId: number,
    payload: {
      headline?: string;
      caption?: string;
      hashtags?: string[];
      publish_instagram?: boolean;
      publish_youtube?: boolean;
    }
  ) =>
    apiRequest<GenericActionResponse>(`/api/jobs/${jobId}/caption`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  approveJob: (
    jobId: number,
    payload?: { publish_instagram?: boolean; publish_youtube?: boolean }
  ) =>
    apiRequest<GenericActionResponse<{ job_id: number; cooldown_remaining_sec: number }>>(
      `/api/jobs/${jobId}/approve`,
      {
        method: "POST",
        body: JSON.stringify(payload ?? {}),
      }
    ),
  postNow: (jobId: number) =>
    apiRequest<GenericActionResponse>(`/api/jobs/${jobId}/post-now`, {
      method: "POST",
    }),
  delayJob: (
    jobId: number,
    payload: { hours?: number; target_publish_time_ist?: string }
  ) =>
    apiRequest<GenericActionResponse>(`/api/jobs/${jobId}/delay`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  declineJob: (jobId: number) =>
    apiRequest<GenericActionResponse>(`/api/jobs/${jobId}/decline`, {
      method: "POST",
    }),
  retryJob: (jobId: number) =>
    apiRequest<GenericActionResponse>(`/api/jobs/${jobId}/retry`, {
      method: "POST",
    }),

  getKeysStatus: () => apiRequest<KeysStatusResponse>("/api/keys/status"),
  resetKeys: (payload: { provider?: string; model?: string; alias_or_id?: string }) =>
    apiRequest<GenericActionResponse>("/api/keys/reset", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  resumePausedJob: (jobId: number) =>
    apiRequest<GenericActionResponse>(`/api/keys/resume/${jobId}`, {
      method: "POST",
    }),

  listBrands: () => apiRequest<{ items: BrandItem[] }>("/api/brands"),
  createBrand: (payload: BrandPayload) =>
    apiRequest<BrandItem>("/api/brands", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateBrand: (brandId: number, payload: Partial<BrandPayload>) =>
    apiRequest<BrandItem>(`/api/brands/${brandId}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  getVoicesCatalog: () => apiRequest<VoicesCatalogResponse>("/api/presets/voices"),
  getSettingsSummary: (checkTunnel = false) =>
    apiRequest<SettingsSummaryResponse>(
      `/api/settings/summary?check_tunnel=${checkTunnel ? "true" : "false"}`
    ),

  getAnalyticsOverview: () =>
    apiRequest<AnalyticsOverviewResponse>("/api/analytics/overview"),
  refreshAnalytics: () =>
    apiRequest<GenericActionResponse>("/api/analytics/refresh", {
      method: "POST",
    }),
};

// Shared pure formatting utilities
export function formatIstDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  return new Intl.DateTimeFormat("en-IN", {
    timeZone: "Asia/Kolkata",
    day: "2-digit",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  })
    .format(dt)
    .replace(",", "")
    .concat(" IST");
}

export function formatIstClock(now: Date = new Date()): string {
  return (
    new Intl.DateTimeFormat("en-IN", {
      timeZone: "Asia/Kolkata",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).format(now) + " IST"
  );
}

export function formatCountdown(totalSec: number): string {
  const safe = Math.max(0, Math.floor(totalSec));
  const hrs = Math.floor(safe / 3600);
  const mins = Math.floor((safe % 3600) / 60);
  const secs = safe % 60;
  const pad = (n: number) => String(n).padStart(2, "0");
  if (hrs > 0) return `${pad(hrs)}:${pad(mins)}:${pad(secs)}`;
  return `${pad(mins)}:${pad(secs)}`;
}

export function formatSegmentTime(ms: number): string {
  const totalSec = Math.max(0, Math.floor(ms / 1000));
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function utf8ByteLength(text: string): number {
  return new TextEncoder().encode(text).length;
}

export function secondsUntilIso(iso: string | null | undefined, nowMs: number): number {
  if (!iso) return 0;
  const ts = Date.parse(iso);
  if (Number.isNaN(ts)) return 0;
  return Math.max(0, Math.ceil((ts - nowMs) / 1000));
}

export function formatCompactNumber(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
  return String(n);
}
