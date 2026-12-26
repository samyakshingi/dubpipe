export type JobStatus =
  | "QUEUED"
  | "DUBBING"
  | "DUB_PAUSED_NO_KEYS"
  | "FAILED_DUB"
  | "IN_REVIEW"
  | "REGENERATE_REQUESTED"
  | "APPROVED"
  | "PUBLISHING_NOW"
  | "PUBLISHED"
  | "FAILED_PUBLISH"
  | "EXPIRED"
  | "DECLINED";

export type MediaType = "REEL" | "SINGLE_IMAGE" | "CAROUSEL";
export type ReviewStatus = "PENDING" | "APPROVED" | "REJECTED" | "MODIFIED";
export type PlatformName = "instagram" | "youtube";
export type PublicationStatus = "PENDING" | "PUBLISHED" | "FAILED" | "SKIPPED" | "NONE";
export type VideoKind = "dubbed" | "raw" | "preview";
export type RedubMode = "gemini" | "speechify" | "full";
export type SseStatus = "live" | "reconnecting" | "offline";

export const DUB_CONFIG_OPTIONS = [
  { value: "configs/expressive_gemini.yaml", label: "Expressive Gemini (default)" },
  { value: "configs/compare_speechify.yaml", label: "Speechify (simba-3.5)" },
  { value: "configs/compare_gemini.yaml", label: "Compare Gemini" },
  { value: "configs/default.yaml", label: "Local Indic Parler (offline)" },
] as const;

export const LANG_OPTIONS = [
  { value: "hi", label: "Hindi / Hinglish (hi)" },
  { value: "mr", label: "Marathi (mr)" },
  { value: "ta", label: "Tamil (ta)" },
] as const;

export const STYLE_OPTIONS = [
  { value: "light_hinglish", label: "Light Hinglish" },
  { value: "conversational", label: "Conversational" },
  { value: "pure_native", label: "Pure Native" },
] as const;

export interface AuthResponse {
  authenticated: boolean;
  expires_at: string | null;
  ist_now: string | null;
}

export interface GenericActionResponse<T = Record<string, unknown>> {
  ok: boolean;
  message: string | null;
  data: T;
}

export interface DubRunSummary {
  dub_run_id: number;
  dubpipe_job_id: string | null;
  target_lang: string | null;
  voice_used: string | null;
  genre_archetype: string | null;
  qc_passed: boolean | null;
  pause_stage: string | null;
  pause_retry_at: string | null;
}

export interface DubRunDetail extends DubRunSummary {
  dub_config: string | null;
  staged_media_filename: string | null;
  qc_summary: unknown;
  models_used: Record<string, string> | null;
  fallback_used: boolean;
  error_log: string | null;
}

export interface PublicationSummary {
  platform: string;
  status: string;
  external_post_id: string | null;
  external_permalink: string | null;
  retry_count: number;
  published_at: string | null;
}

export interface JobSummary {
  job_id: number;
  brand_id: number | null;
  source_platform: string | null;
  status: JobStatus;
  retry_count: number;
  error_log: string | null;
  ai_virality_score: number | null;
  ai_confidence_score: number | null;
  created_at: string | null;
  updated_at: string | null;
  headline: string | null;
  media_type: MediaType | null;
  target_publish_time: string | null;
  publish_instagram: boolean;
  publish_youtube: boolean;
  dub_run: DubRunSummary | null;
  publications: PublicationSummary[];
}

export interface QueueSnapshot {
  inflight_job_ids: number[];
  queued_count: number;
  max_concurrent: number;
}

export interface JobListResponse {
  items: JobSummary[];
  total: number;
  limit: number;
  offset: number;
  status_counts: Partial<Record<JobStatus, number>>;
  queue: QueueSnapshot;
}

export interface UploadJobResponse {
  job_id: number;
  dubpipe_job_id: string;
  status: JobStatus;
}

export interface PostDetail {
  post_id: number;
  headline: string | null;
  caption: string | null;
  hashtags: string[];
  media_type: MediaType;
  review_status: ReviewStatus;
  approved_at: string | null;
  target_publish_time: string | null;
  external_post_id: string | null;
  external_permalink: string | null;
  publish_instagram_override: boolean | null;
  publish_youtube_override: boolean | null;
  publish_instagram: boolean;
  publish_youtube: boolean;
}

export interface InspectSegment {
  id: number;
  start_ms: number;
  end_ms: number;
  source_text: string;
  target_text: string | null;
  emotion?: string | null;
  tts_status?: string | null;
  manual_override?: boolean;
}

export interface QualityCheckItem {
  name: string;
  severity: "error" | "warning";
  passed: boolean;
  status: "pass" | "warn" | "fail";
  measured?: unknown;
  threshold?: string | null;
  message: string;
}

export interface QualityReport {
  job_id: string;
  overall_passed: boolean;
  checks: QualityCheckItem[];
  summary: string;
}

export interface JobDetail extends Omit<JobSummary, "dub_run"> {
  post: PostDetail | null;
  dub_run: DubRunDetail | null;
  workspace_available: boolean;
  segments: InspectSegment[];
  quality_report: QualityReport | null;
  video_available: Record<VideoKind, boolean>;
}

export interface FeedbackResponse {
  ok: boolean;
  change_summary: string;
  queued: boolean;
}

export interface RotatorKeyItem {
  id: number;
  provider: string;
  key_alias: string;
  fingerprint_masked: string;
  quota_group: string | null;
  status: string;
  last_error_code: number | string | null;
  last_error_msg: string | null;
  updated_at: string | null;
}

export interface RotatorCooldownItem {
  id: number;
  key_id: number;
  key_alias: string;
  provider: string;
  model_name: string;
  status: string;
  requests_today: number;
  tokens_today: number;
  consecutive_errors: number;
  circuit_breaker_open: boolean;
  last_used_at: string | null;
  cooldown_until: string | null;
  daily_reset_at: string | null;
  remaining_sec: number;
  updated_at: string | null;
}

export interface RotatorLeaseItem {
  lease_id: string;
  key_id: number;
  key_alias: string;
  worker_id: string;
  model_name: string;
  acquired_at: string | null;
  expires_at: string | null;
  remaining_sec: number;
}

export interface RotatorUsageLog {
  id: number;
  key_alias: string | null;
  job_id: string | null;
  provider: string;
  model_name: string;
  outcome: string;
  http_status: number | null;
  latency_ms: number | null;
  tokens_used: number;
  error_detail: string | null;
  created_at: string | null;
}

export interface PausedJobItem {
  job_id: number;
  dubpipe_job_id: string | null;
  pause_stage: string | null;
  pause_retry_at: string | null;
  error_log: string | null;
}

export interface KeysStatusResponse {
  available: boolean;
  note?: string;
  keys: RotatorKeyItem[];
  cooldowns: RotatorCooldownItem[];
  active_leases: RotatorLeaseItem[];
  recent_logs: RotatorUsageLog[];
  paused_jobs: PausedJobItem[];
}

export interface BrandItem {
  brand_id: number;
  brand_name: string;
  tone_prompt: string | null;
  is_active: boolean;
  dub_enabled: boolean;
  dub_config_path: string;
  dub_target_lang: string;
  dub_style: string;
  dub_voice: string;
  publish_instagram: boolean;
  publish_youtube: boolean;
  job_count: number;
}

export interface BrandPayload {
  brand_name: string;
  tone_prompt?: string | null;
  is_active: boolean;
  dub_enabled: boolean;
  dub_config_path: string;
  dub_target_lang: string;
  dub_style: string;
  dub_voice: string;
  publish_instagram: boolean;
  publish_youtube: boolean;
}

export interface VoiceCatalogEntry {
  name: string;
  provider: string;
  gender?: string;
  accent?: string;
  f0_hz?: number;
  centroid_hz?: number;
  tone?: string;
  best_genres?: string[];
  pacing?: string;
}

export interface VoicesCatalogResponse {
  version: string | number | null;
  voices: Record<string, VoiceCatalogEntry[]>;
  genre_defaults: Record<string, unknown>;
}

export interface SettingsSummaryResponse {
  ist_now: string;
  ig_configured: boolean;
  yt_enabled: boolean;
  yt_configured: boolean;
  active_publishers: string[];
  tunnel_configured: boolean;
  tunnel_reachable: boolean | null;
  meta_graph_api_version: string;
  dubpipe_default_lang: string;
  dubpipe_default_style: string;
  dubpipe_max_concurrent_jobs: number;
  cooldown_minutes: number;
  studio_ui_port: number;
  studio_ui_max_upload_mb: number;
  auth_configured: boolean;
}

export interface AnalyticsBucket {
  posts: number;
  views: number;
  reach: number;
  likes: number;
  comments: number;
  shares: number;
  saves: number;
}

export interface AnalyticsPlatformPost {
  status: string;
  external_post_id: string | null;
  permalink: string | null;
  published_at: string | null;
  views: number;
  reach: number;
  likes: number;
  comments: number;
  shares: number;
  saves: number;
}

export interface AnalyticsPostRow {
  post_id: number;
  job_id: number;
  headline: string | null;
  status: JobStatus;
  voice_used: string | null;
  genre_archetype: string | null;
  platforms: Partial<Record<PlatformName, AnalyticsPlatformPost>>;
}

export interface AnalyticsOverviewResponse {
  totals: {
    instagram: AnalyticsBucket;
    youtube: AnalyticsBucket;
  };
  combined: AnalyticsBucket;
  recent_posts: AnalyticsPostRow[];
}

export interface SseEventEnvelope {
  ts: string;
  job_id?: number;
  status?: string;
  event?: string;
  [key: string]: unknown;
}
