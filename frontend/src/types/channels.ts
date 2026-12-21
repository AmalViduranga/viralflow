/**
 * Exact TypeScript contracts matching backend `/api/v1/channels` DTOs
 * (`backend/app/channels/schemas.py` & `docs/api/channels-api.md`).
 */

export type ChannelStatus = "draft" | "active" | "paused" | "archived";

export type AutomationMode = "manual" | "semi_auto" | "full_auto";

export type ChannelLifecycleAction = "activate" | "pause" | "resume" | "archive" | "reactivate";

export type ScheduleSlotSource = "manual" | "analytics_suggested";

export type DstAdjustment = "none" | "spring_forward_shifted" | "fall_back_first_occurrence";

export interface ChannelBrandingConfig {
  tagline?: string;
  accent_color?: string;
  watermark_text?: string;
  brand_voice_summary?: string;
}

export interface CustomNicheDefinition {
  slug: string;
  label: string;
  description?: string;
}

export interface DestinationSummary {
  total: number;
  active: number;
  pending: number;
  platforms: string[];
}

export interface ChannelDestinationBrief {
  id: string;
  platform: string;
  display_name: string;
  external_handle: string | null;
  status: string;
  oauth_connected: boolean;
  daily_publish_limit: number;
  version: number;
}

export interface ChannelSettingsSummary {
  language: string;
  target_regions: string[];
  timezone: string;
  categories: string[];
  custom_niches: CustomNicheDefinition[];
  daily_target: number;
  daily_generation_limit: number;
  retention_hours: number;
  min_duration_seconds: number;
  target_duration_seconds: number;
  max_duration_seconds: number;
  automation_mode: AutomationMode;
  auto_generate: boolean;
  auto_publish: boolean;
  require_manual_review: boolean;
  schedule_optimization_enabled: boolean;
  content_preferences: Record<string, unknown>;
  media_preferences: Record<string, unknown>;
  version: number;
  created_at: string;
  updated_at: string;
}

export interface ChannelListItem {
  id: string;
  slug: string;
  display_name: string;
  description: string | null;
  status: ChannelStatus;
  version: number;
  categories: string[];
  language: string;
  target_regions: string[];
  timezone: string;
  daily_target: number;
  automation_mode: AutomationMode;
  auto_publish: boolean;
  destination_summary: DestinationSummary;
  activated_at: string | null;
  paused_at: string | null;
  archived_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface PaginationMeta {
  total: number;
  limit: number;
  offset: number;
}

export interface ChannelStatusCounts {
  draft: number;
  active: number;
  paused: number;
  archived: number;
}

export interface ChannelListResponse {
  items: ChannelListItem[];
  pagination: PaginationMeta;
  counts_by_status: ChannelStatusCounts;
}

export interface ChannelDetail {
  id: string;
  slug: string;
  display_name: string;
  description: string | null;
  status: ChannelStatus;
  branding_config: ChannelBrandingConfig;
  version: number;
  activated_at: string | null;
  paused_at: string | null;
  archived_at: string | null;
  created_at: string;
  updated_at: string;
  settings: ChannelSettingsSummary | null;
  destinations: ChannelDestinationBrief[];
}

export interface ExecutionReadiness {
  channel_active: boolean;
  automation_configured: boolean;
  auto_publish_configured: boolean;
  active_schedule_slots: number;
  configured_destinations: number;
  pending_authorization_destinations: number;
  connected_destinations: number;
  publishing_eligible_destinations: number;
  oauth_integrations_available: boolean;
  worker_pipeline_operational: boolean;
  can_auto_generate_now: boolean;
  can_auto_publish_now: boolean;
  blocking_reasons: string[];
}

export interface ScheduleSlot {
  id: string;
  day_of_week: number;
  slot_time_local: string;
  enabled: boolean;
  source: ScheduleSlotSource;
  created_at: string;
  updated_at: string;
}

export interface ScheduledSlotPreview {
  day_of_week: number;
  slot_time_local: string;
  scheduled_utc: string;
  local_resolved_iso: string;
  dst_adjustment: DstAdjustment;
}

export interface ChannelScheduleResponse {
  channel_id: string;
  timezone: string;
  daily_target: number;
  daily_generation_limit: number;
  quota_timezone_boundary: string;
  schedule_optimization_enabled: boolean;
  version: number;
  slots: ScheduleSlot[];
  next_scheduled_utc: string[];
  next_scheduled_previews: ScheduledSlotPreview[];
  execution_readiness: ExecutionReadiness;
  updated_at: string;
}

export interface NicheMetadataItem {
  slug: string;
  label: string;
  description: string;
  predefined: boolean;
}

export interface NicheCatalogResponse {
  niches: NicheMetadataItem[];
  custom_niches_supported: boolean;
  max_channel_niches: number;
  max_custom_niches: number;
}

export interface ChannelListParams {
  status?: ChannelStatus | null;
  include_archived?: boolean;
  niche?: string | null;
  search?: string | null;
  limit?: number;
  offset?: number;
}

export interface ChannelLifecycleActionRequest {
  version: number;
  reason?: string;
}
