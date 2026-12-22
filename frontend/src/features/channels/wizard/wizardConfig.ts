import type {
  AspectRatio,
  AudienceAgeGroup,
  ChannelDetail,
  ChannelSettingsSummary,
  ContentSafetyLevel,
  ContentStyle,
  ContentTone,
  CustomNicheDefinition,
  HookStyle,
  MusicMood,
  NarrationStyle,
  SubtitleStyle,
  TtsVoiceProfile,
  VisualStyle,
  WatermarkPosition,
} from "@/types/channels";

/**
 * Full 8-step logical wizard architecture.
 * Steps 1-4 are implemented in VF-034A; steps 5-8 are registered cleanly for VF-034B
 * without rendering broken or inactive navigation links.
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

export type ActiveWizardStepId = "general" | "audience" | "content" | "video_style";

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
    description: "Generation limits, review guardrails, and operating mode.",
    implemented: false,
  },
  {
    id: "schedule",
    stepNumber: 6,
    title: "Schedule",
    shortTitle: "Schedule",
    description: "Weekly publishing days, local time slots, and UTC preview.",
    implemented: false,
  },
  {
    id: "platforms",
    stepNumber: 7,
    title: "Platforms",
    shortTitle: "Platforms",
    description: "YouTube Shorts and Facebook Reels destination preferences.",
    implemented: false,
  },
  {
    id: "review",
    stepNumber: 8,
    title: "Review",
    shortTitle: "Review",
    description: "Final configuration summary and activation readiness.",
    implemented: false,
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

export interface ChannelWizardFormState {
  general: GeneralFormState;
  audience: AudienceFormState;
  content: ContentFormState;
  video_style: VideoStyleFormState;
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
};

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
