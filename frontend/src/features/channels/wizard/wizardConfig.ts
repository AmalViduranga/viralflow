import type {
  AspectRatio,
  AudienceAgeGroup,
  AutomationMode,
  ChannelDestinationResponse,
  ChannelDetail,
  ChannelScheduleResponse,
  ChannelSettingsSummary,
  ContentSafetyLevel,
  ContentStyle,
  ContentTone,
  CustomNicheDefinition,
  FacebookPrivacy,
  HookStyle,
  MusicMood,
  NarrationStyle,
  SubtitleStyle,
  TtsVoiceProfile,
  VisualStyle,
  WatermarkPosition,
  YouTubeCategoryId,
  YouTubePrivacy,
} from "@/types/channels";

/**
 * Full 8-step logical wizard architecture (VF-034A Steps 1-4 + VF-034B Steps 5-8).
 */
export type WizardStepId =
  | "general"
  | "audience"
  | "content"
  | "video_style"
  | "automation"
  | "schedule"
  | "platforms"
  | "review";

export type ActiveWizardStepId = WizardStepId;

export interface WizardStepDefinition {
  readonly id: WizardStepId;
  readonly stepNumber: number;
  readonly title: string;
  readonly shortTitle: string;
  readonly description: string;
  readonly implemented: boolean;
}

export const ALL_WIZARD_STEPS: readonly WizardStepDefinition[] = [
  {
    id: "general",
    stepNumber: 1,
    title: "General",
    shortTitle: "General",
    description: "Channel name, URL slug, description, and brand styling.",
    implemented: true,
  },
  {
    id: "audience",
    stepNumber: 2,
    title: "Audience",
    shortTitle: "Audience",
    description: "Primary language, target markets, timezone, and viewer age group.",
    implemented: true,
  },
  {
    id: "content",
    stepNumber: 3,
    title: "Content",
    shortTitle: "Content",
    description: "Predefined and custom niches, topics, tone, CTA, and safety rules.",
    implemented: true,
  },
  {
    id: "video_style",
    stepNumber: 4,
    title: "Video Style",
    shortTitle: "Video",
    description: "Shorts duration bounds, voice narration, music, subtitles, and visuals.",
    implemented: true,
  },
  {
    id: "automation",
    stepNumber: 5,
    title: "Automation",
    shortTitle: "Automation",
    description: "Operating mode, daily quotas, and review guardrails.",
    implemented: true,
  },
  {
    id: "schedule",
    stepNumber: 6,
    title: "Schedule",
    shortTitle: "Schedule",
    description: "Weekly publishing days, local time slots, and UTC preview.",
    implemented: true,
  },
  {
    id: "platforms",
    stepNumber: 7,
    title: "Platforms",
    shortTitle: "Platforms",
    description: "YouTube Shorts and Facebook Reels destination preferences.",
    implemented: true,
  },
  {
    id: "review",
    stepNumber: 8,
    title: "Review",
    shortTitle: "Review",
    description: "Final configuration summary and activation readiness.",
    implemented: true,
  },
];

export const IMPLEMENTED_WIZARD_STEPS: readonly (WizardStepDefinition & {
  readonly id: ActiveWizardStepId;
})[] = ALL_WIZARD_STEPS.filter(
  (step): step is WizardStepDefinition & { readonly id: ActiveWizardStepId } => step.implemented,
);

export interface GeneralFormState {
  display_name: string;
  slug: string;
  description: string;
  tagline: string;
  accent_color: string;
  watermark_text: string;
  brand_voice_summary: string;
}

export interface AudienceFormState {
  language: string;
  target_regions: string[];
  timezone: string;
  audience_age_group: AudienceAgeGroup;
}

export interface ContentFormState {
  categories: string[];
  custom_niches: CustomNicheDefinition[];
  topic_preferences: string[];
  excluded_topics: string[];
  style: ContentStyle | "";
  tone: ContentTone | "";
  hook_style: HookStyle | "";
  cta_template: string;
  require_originality_check: boolean;
  ai_disclosure_required: boolean;
  content_safety_level: ContentSafetyLevel;
}

export interface VideoStyleFormState {
  min_duration_seconds: number;
  target_duration_seconds: number;
  max_duration_seconds: number;
  aspect_ratio: AspectRatio;
  tts_voice_profile: TtsVoiceProfile | "";
  tts_speaking_rate: number;
  narration_style: NarrationStyle | "";
  music_mood: MusicMood;
  music_volume_db: number;
  subtitles_enabled: boolean;
  subtitle_style: SubtitleStyle | "";
  subtitle_highlight_keywords: boolean;
  visual_style: VisualStyle | "";
  watermark_enabled: boolean;
  watermark_position: WatermarkPosition;
}

export interface AutomationFormState {
  automation_mode: AutomationMode;
  auto_generate: boolean;
  auto_publish: boolean;
  require_manual_review: boolean;
  daily_target: number;
  daily_generation_limit: number;
  schedule_optimization_enabled: boolean;
}

export interface ScheduleSlotDraft {
  /** Local stable UI key (never sent to backend). */
  localId: string;
  day_of_week: number;
  slot_time_local: string;
  enabled: boolean;
}

export interface ScheduleFormState {
  slots: ScheduleSlotDraft[];
}

export interface YouTubeDestinationFormState {
  destinationId: string | null;
  version: number;
  status: string | null;
  oauth_connected: boolean;
  last_error_code: string | null;
  enabled: boolean;
  display_name: string;
  external_handle: string;
  daily_publish_limit: number;
  auto_publish: boolean;
  default_privacy: YouTubePrivacy;
  made_for_kids: boolean;
  notify_subscribers: boolean;
  allow_comments: boolean;
  default_category_id: YouTubeCategoryId | "";
}

export interface FacebookDestinationFormState {
  destinationId: string | null;
  version: number;
  status: string | null;
  oauth_connected: boolean;
  last_error_code: string | null;
  enabled: boolean;
  display_name: string;
  external_handle: string;
  daily_publish_limit: number;
  auto_publish: boolean;
  default_privacy: FacebookPrivacy;
  allow_comments: boolean;
  allow_remix: boolean;
  crosspost_to_feed: boolean;
}

export interface ChannelWizardFormState {
  general: GeneralFormState;
  audience: AudienceFormState;
  content: ContentFormState;
  video_style: VideoStyleFormState;
  automation: AutomationFormState;
  schedule: ScheduleFormState;
}

export const INITIAL_WIZARD_STATE: ChannelWizardFormState = {
  general: {
    display_name: "",
    slug: "",
    description: "",
    tagline: "",
    accent_color: "#7443EE",
    watermark_text: "",
    brand_voice_summary: "",
  },
  audience: {
    language: "en",
    target_regions: ["US"],
    timezone: "UTC",
    audience_age_group: "general",
  },
  content: {
    categories: ["comedy_memes"],
    custom_niches: [],
    topic_preferences: [],
    excluded_topics: [],
    style: "fast_paced",
    tone: "humorous",
    hook_style: "curiosity_question",
    cta_template: "",
    require_originality_check: true,
    ai_disclosure_required: true,
    content_safety_level: "strict",
  },
  video_style: {
    min_duration_seconds: 20,
    target_duration_seconds: 35,
    max_duration_seconds: 55,
    aspect_ratio: "9:16",
    tts_voice_profile: "energetic_neutral",
    tts_speaking_rate: 1.0,
    narration_style: "single_narrator",
    music_mood: "upbeat",
    music_volume_db: -18,
    subtitles_enabled: true,
    subtitle_style: "bold_centered",
    subtitle_highlight_keywords: true,
    visual_style: "kinetic_typography",
    watermark_enabled: false,
    watermark_position: "bottom_right",
  },
  automation: {
    automation_mode: "manual",
    auto_generate: false,
    auto_publish: false,
    require_manual_review: true,
    daily_target: 2,
    daily_generation_limit: 3,
    schedule_optimization_enabled: false,
  },
  schedule: {
    slots: [],
  },
};

export function createInitialYouTubeDraft(channelName = ""): YouTubeDestinationFormState {
  return {
    destinationId: null,
    version: 1,
    status: null,
    oauth_connected: false,
    last_error_code: null,
    enabled: true,
    display_name: channelName ? `${channelName} YouTube Shorts` : "YouTube Shorts",
    external_handle: "",
    daily_publish_limit: 2,
    auto_publish: false,
    default_privacy: "private",
    made_for_kids: false,
    notify_subscribers: true,
    allow_comments: true,
    default_category_id: "24",
  };
}

export function createInitialFacebookDraft(channelName = ""): FacebookDestinationFormState {
  return {
    destinationId: null,
    version: 1,
    status: null,
    oauth_connected: false,
    last_error_code: null,
    enabled: true,
    display_name: channelName ? `${channelName} Facebook Reels` : "Facebook Reels",
    external_handle: "",
    daily_publish_limit: 2,
    auto_publish: false,
    default_privacy: "private",
    allow_comments: true,
    allow_remix: true,
    crosspost_to_feed: false,
  };
}

export function hydrateYouTubeDestination(
  dest: ChannelDestinationResponse | undefined,
  channelName: string,
): YouTubeDestinationFormState {
  if (!dest) {
    return createInitialYouTubeDraft(channelName);
  }
  const cfg = dest.platform_config ?? {};
  return {
    destinationId: dest.id,
    version: dest.version,
    status: dest.status,
    oauth_connected: dest.oauth_connected,
    last_error_code: dest.last_error_code,
    enabled: dest.status !== "disabled",
    display_name: dest.display_name,
    external_handle: dest.external_handle ?? "",
    daily_publish_limit: dest.daily_publish_limit,
    auto_publish: readBool(cfg, "auto_publish", false),
    default_privacy: (readString(cfg, "default_privacy") as YouTubePrivacy) || "private",
    made_for_kids: readBool(cfg, "made_for_kids", false),
    notify_subscribers: readBool(cfg, "notify_subscribers", true),
    allow_comments: readBool(cfg, "allow_comments", true),
    default_category_id: (readString(cfg, "default_category_id") as YouTubeCategoryId | "") || "",
  };
}

export function hydrateFacebookDestination(
  dest: ChannelDestinationResponse | undefined,
  channelName: string,
): FacebookDestinationFormState {
  if (!dest) {
    return createInitialFacebookDraft(channelName);
  }
  const cfg = dest.platform_config ?? {};
  return {
    destinationId: dest.id,
    version: dest.version,
    status: dest.status,
    oauth_connected: dest.oauth_connected,
    last_error_code: dest.last_error_code,
    enabled: dest.status !== "disabled",
    display_name: dest.display_name,
    external_handle: dest.external_handle ?? "",
    daily_publish_limit: dest.daily_publish_limit,
    auto_publish: readBool(cfg, "auto_publish", false),
    default_privacy: (readString(cfg, "default_privacy") as FacebookPrivacy) || "private",
    allow_comments: readBool(cfg, "allow_comments", true),
    allow_remix: readBool(cfg, "allow_remix", true),
    crosspost_to_feed: readBool(cfg, "crosspost_to_feed", false),
  };
}

function readString(obj: Record<string, unknown>, key: string): string {
  const val = obj[key];
  return typeof val === "string" ? val : "";
}

function readBool(obj: Record<string, unknown>, key: string, fallback: boolean): boolean {
  const val = obj[key];
  return typeof val === "boolean" ? val : fallback;
}

function readNumber(obj: Record<string, unknown>, key: string, fallback: number): number {
  const val = obj[key];
  return typeof val === "number" && Number.isFinite(val) ? val : fallback;
}

function readStringArray(obj: Record<string, unknown>, key: string): string[] {
  const val = obj[key];
  if (!Array.isArray(val)) return [];
  return val.filter((item): item is string => typeof item === "string");
}

export function hydrateWizardStateFromServer(
  channel: ChannelDetail,
  settings: ChannelSettingsSummary | null,
  schedule?: ChannelScheduleResponse | null,
): ChannelWizardFormState {
  const cp = settings?.content_preferences ?? {};
  const mp = settings?.media_preferences ?? {};

  return {
    general: {
      display_name: channel.display_name,
      slug: channel.slug,
      description: channel.description ?? "",
      tagline: channel.branding_config.tagline ?? "",
      accent_color: channel.branding_config.accent_color ?? "",
      watermark_text: channel.branding_config.watermark_text ?? "",
      brand_voice_summary: channel.branding_config.brand_voice_summary ?? "",
    },
    audience: {
      language: settings?.language ?? "en",
      target_regions: settings?.target_regions?.length ? [...settings.target_regions] : ["US"],
      timezone: settings?.timezone ?? "UTC",
      audience_age_group: (readString(cp, "audience_age_group") as AudienceAgeGroup) || "general",
    },
    content: {
      categories: settings?.categories?.length ? [...settings.categories] : ["comedy_memes"],
      custom_niches: settings?.custom_niches ? settings.custom_niches.map((n) => ({ ...n })) : [],
      topic_preferences: readStringArray(cp, "topic_preferences"),
      excluded_topics: readStringArray(cp, "excluded_topics"),
      style: (readString(cp, "style") as ContentStyle | "") || "",
      tone: (readString(cp, "tone") as ContentTone | "") || "",
      hook_style: (readString(cp, "hook_style") as HookStyle | "") || "",
      cta_template: readString(cp, "cta_template"),
      require_originality_check: readBool(cp, "require_originality_check", true),
      ai_disclosure_required: readBool(cp, "ai_disclosure_required", true),
      content_safety_level:
        (readString(cp, "content_safety_level") as ContentSafetyLevel) || "strict",
    },
    video_style: {
      min_duration_seconds: settings?.min_duration_seconds ?? 20,
      target_duration_seconds: settings?.target_duration_seconds ?? 35,
      max_duration_seconds: settings?.max_duration_seconds ?? 55,
      aspect_ratio: (readString(mp, "aspect_ratio") as AspectRatio) || "9:16",
      tts_voice_profile: (readString(mp, "tts_voice_profile") as TtsVoiceProfile | "") || "",
      tts_speaking_rate: readNumber(mp, "tts_speaking_rate", 1.0),
      narration_style: (readString(mp, "narration_style") as NarrationStyle | "") || "",
      music_mood: (readString(mp, "music_mood") as MusicMood) || "none",
      music_volume_db: readNumber(mp, "music_volume_db", -18),
      subtitles_enabled: readBool(mp, "subtitles_enabled", true),
      subtitle_style: (readString(mp, "subtitle_style") as SubtitleStyle | "") || "",
      subtitle_highlight_keywords: readBool(mp, "subtitle_highlight_keywords", true),
      visual_style: (readString(mp, "visual_style") as VisualStyle | "") || "",
      watermark_enabled: readBool(mp, "watermark_enabled", false),
      watermark_position:
        (readString(mp, "watermark_position") as WatermarkPosition) || "bottom_right",
    },
    automation: {
      automation_mode: settings?.automation_mode ?? "manual",
      auto_generate: settings?.auto_generate ?? false,
      auto_publish: settings?.auto_publish ?? false,
      require_manual_review: settings?.require_manual_review ?? true,
      daily_target: settings?.daily_target ?? 2,
      daily_generation_limit: settings?.daily_generation_limit ?? 3,
      schedule_optimization_enabled: settings?.schedule_optimization_enabled ?? false,
    },
    schedule: {
      slots: (schedule?.slots ?? []).map((slot) => ({
        localId: slot.id,
        day_of_week: slot.day_of_week,
        slot_time_local: slot.slot_time_local,
        enabled: slot.enabled,
      })),
    },
  };
}

const SLUG_REGEX = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const HEX_REGEX = /^#[0-9A-Fa-f]{6}$/;
const BCP47_REGEX = /^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$/;
const ISO_REGION_REGEX = /^[A-Z]{2}$/;
// eslint-disable-next-line no-control-regex
const CONTROL_CHAR_REGEX = /[\x00-\x1f\x7f]/;

export type FieldErrorMap = Record<string, string>;

export function validateGeneralStep(state: GeneralFormState, slugLocked: boolean): FieldErrorMap {
  const errors: FieldErrorMap = {};
  const trimmedName = state.display_name.trim();
  if (trimmedName.length < 3 || trimmedName.length > 100) {
    errors.display_name = "Display name must be between 3 and 100 characters.";
  } else if (CONTROL_CHAR_REGEX.test(trimmedName)) {
    errors.display_name = "Display name must not contain control characters.";
  }

  if (!slugLocked) {
    const trimmedSlug = state.slug.trim().toLowerCase();
    if (trimmedSlug.length < 3 || trimmedSlug.length > 64) {
      errors.slug = "Slug must be between 3 and 64 characters.";
    } else if (!SLUG_REGEX.test(trimmedSlug)) {
      errors.slug = "Use lowercase letters, numbers, and single hyphens only.";
    }
  }

  if (state.description.trim().length > 500) {
    errors.description = "Description must be at most 500 characters.";
  }
  if (state.tagline.trim().length > 120) {
    errors.tagline = "Tagline must be at most 120 characters.";
  }
  if (state.accent_color.trim() !== "" && !HEX_REGEX.test(state.accent_color.trim())) {
    errors.accent_color = "Accent color must be a valid #RRGGBB hex value.";
  }
  if (state.watermark_text.trim().length > 40) {
    errors.watermark_text = "Watermark text must be at most 40 characters.";
  }
  if (state.brand_voice_summary.trim().length > 280) {
    errors.brand_voice_summary = "Brand voice summary must be at most 280 characters.";
  }
  return errors;
}

export function validateAudienceStep(state: AudienceFormState): FieldErrorMap {
  const errors: FieldErrorMap = {};
  if (!BCP47_REGEX.test(state.language.trim())) {
    errors.language = "Select or enter a valid BCP-47 language tag (e.g. en, en-US, si).";
  }
  if (state.target_regions.length === 0) {
    errors.target_regions = "Select at least one target country or region.";
  } else if (state.target_regions.length > 20) {
    errors.target_regions = "Select at most 20 target regions.";
  } else if (state.target_regions.some((r) => !ISO_REGION_REGEX.test(r))) {
    errors.target_regions = "All target regions must be 2-letter ISO country codes.";
  }
  if (state.timezone.trim() === "") {
    errors.timezone = "Select a valid IANA timezone.";
  }
  return errors;
}

export function validateContentStep(state: ContentFormState): FieldErrorMap {
  const errors: FieldErrorMap = {};
  if (state.categories.length === 0) {
    errors.categories = "Select at least one predefined or custom niche.";
  } else if (state.categories.length > 10) {
    errors.categories = "Select at most 10 niches per channel.";
  }
  if (state.custom_niches.length > 5) {
    errors.custom_niches = "At most 5 custom niches are allowed per channel.";
  }
  const overlap = state.topic_preferences.filter((topic) => state.excluded_topics.includes(topic));
  if (overlap.length > 0) {
    errors.topics = `Topics cannot appear in both focus and excluded lists (${overlap.join(", ")}).`;
  }
  if (state.cta_template.trim().length > 140) {
    errors.cta_template = "Call-to-action template must be at most 140 characters.";
  } else if (CONTROL_CHAR_REGEX.test(state.cta_template)) {
    errors.cta_template = "Call-to-action template must not contain control characters.";
  }
  return errors;
}

export function validateVideoStyleStep(state: VideoStyleFormState): FieldErrorMap {
  const errors: FieldErrorMap = {};
  const {
    min_duration_seconds: minS,
    target_duration_seconds: targetS,
    max_duration_seconds: maxS,
  } = state;
  if (minS < 15 || maxS > 60 || minS > targetS || targetS > maxS) {
    errors.duration =
      "Duration bounds must satisfy 15s <= minimum <= target <= maximum <= 60s for Shorts and Reels.";
  }
  if (state.tts_speaking_rate < 0.75 || state.tts_speaking_rate > 1.35) {
    errors.tts_speaking_rate = "Speaking rate must be between 0.75x and 1.35x.";
  }
  if (state.music_mood !== "none" && (state.music_volume_db < -30 || state.music_volume_db > -10)) {
    errors.music_volume_db = "Background music volume must be between -30 dB and -10 dB.";
  }
  return errors;
}

export function validateAutomationStep(state: AutomationFormState): FieldErrorMap {
  const errors: FieldErrorMap = {};

  if (state.automation_mode === "manual") {
    if (state.auto_generate || state.auto_publish) {
      errors.automation_combination =
        "Manual mode cannot enable automatic generation or automatic publishing.";
    }
  } else if (state.automation_mode === "semi_auto") {
    if (state.auto_publish) {
      errors.automation_combination =
        "Semi-Automatic mode cannot enable automatic publishing. Switch to Fully Automatic for auto-publish.";
    } else if (!state.require_manual_review) {
      errors.automation_combination =
        "Semi-Automatic mode requires manual approval before publishing.";
    }
  } else if (state.automation_mode === "full_auto") {
    if (state.auto_publish && !state.auto_generate) {
      errors.automation_combination =
        "Automatic publishing requires automatic generation to be enabled.";
    } else if (state.auto_publish && state.require_manual_review) {
      errors.automation_combination =
        "Automatic publishing cannot be enabled while manual approval is required.";
    }
  }

  if (!Number.isInteger(state.daily_target) || state.daily_target < 1 || state.daily_target > 10) {
    errors.daily_target = "Daily video target must be between 1 and 10.";
  }
  if (
    !Number.isInteger(state.daily_generation_limit) ||
    state.daily_generation_limit < state.daily_target ||
    state.daily_generation_limit > 15
  ) {
    errors.daily_generation_limit = `Daily generation limit must be between daily target (${state.daily_target}) and 15.`;
  }

  return errors;
}

const HHMM_REGEX = /^([01]\d|2[0-3]):([0-5]\d)$/;

export function validateScheduleStep(state: ScheduleFormState): FieldErrorMap {
  const errors: FieldErrorMap = {};
  if (state.slots.length > 70) {
    errors.slots = "Weekly schedules may contain at most 70 slots across all days.";
    return errors;
  }

  const perDayCounts = new Map<number, number>();
  const seenKeys = new Set<string>();
  for (const slot of state.slots) {
    if (!Number.isInteger(slot.day_of_week) || slot.day_of_week < 0 || slot.day_of_week > 6) {
      errors.slots = "Each slot must belong to a valid weekday (Monday through Sunday).";
      return errors;
    }
    if (!HHMM_REGEX.test(slot.slot_time_local)) {
      errors.slots = "All publishing slot times must use valid 24-hour HH:MM format (00:00–23:59).";
      return errors;
    }
    const dayCount = (perDayCounts.get(slot.day_of_week) ?? 0) + 1;
    if (dayCount > 10) {
      errors.slots = "Each weekday may contain at most 10 publishing slots.";
      return errors;
    }
    perDayCounts.set(slot.day_of_week, dayCount);

    const key = `${slot.day_of_week}:${slot.slot_time_local}`;
    if (seenKeys.has(key)) {
      errors.slots = `Duplicate publishing slot detected at ${slot.slot_time_local}. Remove duplicate times before saving.`;
      return errors;
    }
    seenKeys.add(key);
  }
  return errors;
}

export function validateDestinationForm(
  displayName: string,
  externalHandle: string,
  dailyLimit: number,
): FieldErrorMap {
  const errors: FieldErrorMap = {};
  const trimmedName = displayName.trim();
  if (trimmedName.length < 2 || trimmedName.length > 100) {
    errors.display_name = "Destination display name must be between 2 and 100 characters.";
  } else if (CONTROL_CHAR_REGEX.test(trimmedName)) {
    errors.display_name = "Destination display name must not contain control characters.";
  }
  if (externalHandle.trim().length > 100) {
    errors.external_handle = "Handle must be at most 100 characters.";
  } else if (CONTROL_CHAR_REGEX.test(externalHandle)) {
    errors.external_handle = "Handle must not contain control characters.";
  }
  if (!Number.isInteger(dailyLimit) || dailyLimit < 1 || dailyLimit > 10) {
    errors.daily_publish_limit = "Daily publishing limit must be between 1 and 10.";
  }
  return errors;
}
