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

export type ContentStyle =
  "fast_paced" | "storytelling" | "documentary" | "meme_punchline" | "explainer" | "commentary";

export type ContentTone =
  "humorous" | "suspenseful" | "informative" | "conversational" | "dramatic" | "energetic";

export type HookStyle =
  | "curiosity_question"
  | "bold_statement"
  | "shock_twist"
  | "visual_cold_open"
  | "listicle_countdown";

export type AudienceAgeGroup = "general" | "teens_and_adults" | "adults_18_plus";

export type ContentSafetyLevel = "strict" | "standard";

export type AspectRatio = "9:16";

export type TtsVoiceProfile =
  | "energetic_neutral"
  | "calm_narrator"
  | "dramatic_storyteller"
  | "conversational_warm"
  | "deadpan_comedy";

export type NarrationStyle = "single_narrator" | "fast_cuts" | "dialogue_beats";

export type MusicMood = "none" | "upbeat" | "suspense" | "ambient" | "dramatic" | "comedic";

export type SubtitleStyle = "bold_centered" | "minimal_lower" | "karaoke_highlight";

export type VisualStyle =
  "kinetic_typography" | "illustrated_cards" | "hybrid_stock" | "minimal_motion";

export type WatermarkPosition = "top_left" | "top_right" | "bottom_left" | "bottom_right";

export interface ContentPreferencesPatch {
  schema_version?: 1;
  style?: ContentStyle | null;
  tone?: ContentTone | null;
  topic_preferences?: string[];
  excluded_topics?: string[];
  hook_style?: HookStyle | null;
  cta_template?: string | null;
  audience_age_group?: AudienceAgeGroup | null;
  require_originality_check?: boolean;
  ai_disclosure_required?: boolean;
  content_safety_level?: ContentSafetyLevel;
}

export interface MediaPreferencesPatch {
  schema_version?: 1;
  aspect_ratio?: AspectRatio;
  tts_voice_profile?: TtsVoiceProfile | null;
  tts_speaking_rate?: number;
  narration_style?: NarrationStyle | null;
  music_mood?: MusicMood;
  music_volume_db?: number;
  subtitles_enabled?: boolean;
  subtitle_style?: SubtitleStyle | null;
  subtitle_highlight_keywords?: boolean;
  visual_style?: VisualStyle | null;
  watermark_enabled?: boolean;
  watermark_position?: WatermarkPosition | null;
}

export interface CreateChannelRequest {
  display_name: string;
  slug: string;
  description?: string | null;
  categories?: string[];
  custom_niches?: CustomNicheDefinition[];
  language?: string;
  target_regions?: string[];
  timezone?: string;
  branding_config?: ChannelBrandingConfig | null;
}

export interface UpdateChannelRequest {
  version: number;
  display_name?: string;
  slug?: string;
  description?: string | null;
  branding_config?: ChannelBrandingConfig | null;
}

export interface UpdateChannelSettingsRequest {
  version: number;
  language?: string;
  target_regions?: string[];
  timezone?: string;
  categories?: string[];
  custom_niches?: CustomNicheDefinition[];
  min_duration_seconds?: number;
  target_duration_seconds?: number;
  max_duration_seconds?: number;
  content_preferences?: ContentPreferencesPatch;
  media_preferences?: MediaPreferencesPatch;
  automation_mode?: AutomationMode;
  auto_generate?: boolean;
  auto_publish?: boolean;
  require_manual_review?: boolean;
  daily_target?: number;
  daily_generation_limit?: number;
  schedule_optimization_enabled?: boolean;
}

export interface ChannelSettingsResponse extends ChannelSettingsSummary {
  channel_id: string;
  execution_readiness: ExecutionReadiness;
}

export interface ScheduleSlotInput {
  day_of_week: number;
  slot_time_local: string;
  enabled: boolean;
}

export interface ReplaceChannelScheduleRequest {
  version: number;
  slots: ScheduleSlotInput[];
  schedule_optimization_enabled?: boolean;
}

export type SupportedPlatform = "youtube" | "facebook";

export type YouTubePrivacy = "private" | "unlisted" | "public";
export type FacebookPrivacy = "private" | "public";
export type YouTubeCategoryId = "22" | "23" | "24" | "27" | "28";

export interface YouTubePlatformConfig {
  schema_version?: 1;
  auto_publish?: boolean;
  daily_publish_limit?: number;
  default_privacy?: YouTubePrivacy;
  made_for_kids?: boolean;
  notify_subscribers?: boolean;
  allow_comments?: boolean;
  default_category_id?: YouTubeCategoryId | null;
}

export interface FacebookPlatformConfig {
  schema_version?: 1;
  auto_publish?: boolean;
  daily_publish_limit?: number;
  default_privacy?: FacebookPrivacy;
  allow_comments?: boolean;
  allow_remix?: boolean;
  crosspost_to_feed?: boolean;
}

export type PlatformConfigInput = YouTubePlatformConfig | FacebookPlatformConfig;

export interface ChannelDestinationResponse {
  id: string;
  channel_id: string;
  platform: string;
  platform_label: string;
  display_name: string;
  external_handle: string | null;
  external_account_id: string | null;
  status: string;
  oauth_connected: boolean;
  publishing_eligible: boolean;
  can_publish_now: boolean;
  daily_publish_limit: number;
  token_expires_at: string | null;
  last_verified_at: string | null;
  last_error_code: string | null;
  platform_config: Record<string, unknown>;
  version: number;
  created_at: string;
  updated_at: string;
}

export interface ChannelDestinationListResponse {
  items: ChannelDestinationResponse[];
  total: number;
}

export interface DestinationDisconnectResponse extends ChannelDestinationResponse {
  provider_disconnect_performed: boolean;
  disconnect_scope: "local_configuration_only";
}

export interface CreateChannelDestinationRequest {
  platform: SupportedPlatform;
  display_name: string;
  external_handle?: string | null;
  daily_publish_limit?: number;
  platform_config?: PlatformConfigInput;
}

export interface UpdateChannelDestinationRequest {
  version: number;
  display_name?: string;
  external_handle?: string | null;
  daily_publish_limit?: number;
  status?: "pending" | "disabled" | "active";
  platform_config?: PlatformConfigInput;
}

export interface DisconnectChannelDestinationRequest {
  version: number;
  reason?: string;
}
