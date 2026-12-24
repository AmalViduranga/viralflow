import type {
  AspectRatio,
  AudienceAgeGroup,
  ContentSafetyLevel,
  ContentStyle,
  ContentTone,
  HookStyle,
  MusicMood,
  NarrationStyle,
  SubtitleStyle,
  TtsVoiceProfile,
  VisualStyle,
  WatermarkPosition,
} from "@/types/channels";

export interface SelectOption<T extends string = string> {
  readonly value: T;
  readonly label: string;
  readonly description?: string;
}

export const LANGUAGE_OPTIONS: readonly SelectOption[] = [
  { value: "en", label: "English (Global)", description: "en" },
  { value: "en-US", label: "English (United States)", description: "en-US" },
  { value: "en-GB", label: "English (United Kingdom)", description: "en-GB" },
  { value: "en-AU", label: "English (Australia)", description: "en-AU" },
  { value: "en-CA", label: "English (Canada)", description: "en-CA" },
  { value: "es", label: "Spanish", description: "es" },
  { value: "es-419", label: "Spanish (Latin America)", description: "es-419" },
  { value: "si", label: "Sinhala", description: "si" },
  { value: "ta", label: "Tamil", description: "ta" },
  { value: "hi", label: "Hindi", description: "hi" },
  { value: "fr", label: "French", description: "fr" },
  { value: "de", label: "German", description: "de" },
  { value: "pt", label: "Portuguese", description: "pt" },
  { value: "pt-BR", label: "Portuguese (Brazil)", description: "pt-BR" },
  { value: "it", label: "Italian", description: "it" },
  { value: "nl", label: "Dutch", description: "nl" },
  { value: "ja", label: "Japanese", description: "ja" },
  { value: "ko", label: "Korean", description: "ko" },
  { value: "ar", label: "Arabic", description: "ar" },
  { value: "id", label: "Indonesian", description: "id" },
  { value: "ms", label: "Malay", description: "ms" },
  { value: "tr", label: "Turkish", description: "tr" },
  { value: "pl", label: "Polish", description: "pl" },
  { value: "vi", label: "Vietnamese", description: "vi" },
  { value: "th", label: "Thai", description: "th" },
  { value: "tl", label: "Tagalog / Filipino", description: "tl" },
  { value: "zh-Hans", label: "Chinese (Simplified)", description: "zh-Hans" },
];

export const REGION_OPTIONS: readonly SelectOption[] = [
  { value: "US", label: "United States" },
  { value: "GB", label: "United Kingdom" },
  { value: "CA", label: "Canada" },
  { value: "AU", label: "Australia" },
  { value: "NZ", label: "New Zealand" },
  { value: "IE", label: "Ireland" },
  { value: "LK", label: "Sri Lanka" },
  { value: "IN", label: "India" },
  { value: "SG", label: "Singapore" },
  { value: "MY", label: "Malaysia" },
  { value: "PH", label: "Philippines" },
  { value: "ID", label: "Indonesia" },
  { value: "AE", label: "United Arab Emirates" },
  { value: "SA", label: "Saudi Arabia" },
  { value: "DE", label: "Germany" },
  { value: "FR", label: "France" },
  { value: "ES", label: "Spain" },
  { value: "IT", label: "Italy" },
  { value: "NL", label: "Netherlands" },
  { value: "SE", label: "Sweden" },
  { value: "NO", label: "Norway" },
  { value: "PL", label: "Poland" },
  { value: "BR", label: "Brazil" },
  { value: "MX", label: "Mexico" },
  { value: "AR", label: "Argentina" },
  { value: "CO", label: "Colombia" },
  { value: "JP", label: "Japan" },
  { value: "KR", label: "South Korea" },
  { value: "ZA", label: "South Africa" },
  { value: "NG", label: "Nigeria" },
  { value: "KE", label: "Kenya" },
];

const FALLBACK_TIMEZONES: readonly string[] = [
  "UTC",
  "America/New_York",
  "America/Chicago",
  "America/Denver",
  "America/Los_Angeles",
  "America/Toronto",
  "America/Sao_Paulo",
  "America/Mexico_City",
  "Europe/London",
  "Europe/Dublin",
  "Europe/Paris",
  "Europe/Berlin",
  "Europe/Madrid",
  "Europe/Amsterdam",
  "Asia/Colombo",
  "Asia/Kolkata",
  "Asia/Dubai",
  "Asia/Singapore",
  "Asia/Manila",
  "Asia/Jakarta",
  "Asia/Tokyo",
  "Asia/Seoul",
  "Australia/Sydney",
  "Pacific/Auckland",
];

let cachedTimezones: readonly string[] | null = null;

export function getAvailableTimezones(): readonly string[] {
  if (cachedTimezones) {
    return cachedTimezones;
  }
  try {
    const intlObj = Intl as typeof Intl & { supportedValuesOf?: (key: string) => string[] };
    if (typeof intlObj.supportedValuesOf === "function") {
      const supported = intlObj.supportedValuesOf("timeZone");
      if (supported.length > 0) {
        const set = new Set<string>(["UTC", ...supported]);
        cachedTimezones = Array.from(set);
        return cachedTimezones;
      }
    }
  } catch {
    // Fall back to curated IANA list in restricted runtimes.
  }
  cachedTimezones = FALLBACK_TIMEZONES;
  return cachedTimezones;
}

export const BRAND_ACCENT_PRESETS: readonly string[] = [
  "#7443EE",
  "#B398FF",
  "#2563EB",
  "#0EA5E9",
  "#10B981",
  "#F59E0B",
  "#EC4899",
  "#EF4444",
];

export const AUDIENCE_AGE_GROUP_OPTIONS: readonly SelectOption<AudienceAgeGroup>[] = [
  {
    value: "general",
    label: "General audience",
    description: "Broadly appropriate short-form content for everyday viewers.",
  },
  {
    value: "teens_and_adults",
    label: "Teens & adults",
    description: "Fast-paced cultural, comedy, or suspense themes tailored for 13+.",
  },
  {
    value: "adults_18_plus",
    label: "Adults (18+)",
    description: "Mature editorial topics, darker mysteries, or adult humor.",
  },
];

export const CONTENT_STYLE_OPTIONS: readonly SelectOption<ContentStyle>[] = [
  { value: "fast_paced", label: "Fast-paced" },
  { value: "storytelling", label: "Storytelling" },
  { value: "documentary", label: "Documentary" },
  { value: "meme_punchline", label: "Meme punchline" },
  { value: "explainer", label: "Explainer" },
  { value: "commentary", label: "Commentary" },
];

export const CONTENT_TONE_OPTIONS: readonly SelectOption<ContentTone>[] = [
  { value: "humorous", label: "Humorous" },
  { value: "suspenseful", label: "Suspenseful" },
  { value: "informative", label: "Informative" },
  { value: "conversational", label: "Conversational" },
  { value: "dramatic", label: "Dramatic" },
  { value: "energetic", label: "Energetic" },
];

export const HOOK_STYLE_OPTIONS: readonly SelectOption<HookStyle>[] = [
  { value: "curiosity_question", label: "Curiosity question" },
  { value: "bold_statement", label: "Bold statement" },
  { value: "shock_twist", label: "Shock twist" },
  { value: "visual_cold_open", label: "Visual cold open" },
  { value: "listicle_countdown", label: "Listicle / countdown" },
];

export const CONTENT_SAFETY_OPTIONS: readonly SelectOption<ContentSafetyLevel>[] = [
  {
    value: "strict",
    label: "Strict",
    description: "Prioritize brand safety and platform-monetization friendliness.",
  },
  {
    value: "standard",
    label: "Standard",
    description: "Allow edgier comedy or suspense within official platform guidelines.",
  },
];

export const ASPECT_RATIO_OPTIONS: readonly SelectOption<AspectRatio>[] = [
  {
    value: "9:16",
    label: "9:16 Vertical",
    description: "Native portrait framing for YouTube Shorts and Facebook Reels.",
  },
];

export const TTS_VOICE_PROFILE_OPTIONS: readonly SelectOption<TtsVoiceProfile>[] = [
  { value: "energetic_neutral", label: "Energetic neutral" },
  { value: "calm_narrator", label: "Calm narrator" },
  { value: "dramatic_storyteller", label: "Dramatic storyteller" },
  { value: "conversational_warm", label: "Conversational warm" },
  { value: "deadpan_comedy", label: "Deadpan comedy" },
];

export const NARRATION_STYLE_OPTIONS: readonly SelectOption<NarrationStyle>[] = [
  { value: "single_narrator", label: "Single narrator" },
  { value: "fast_cuts", label: "Fast cuts" },
  { value: "dialogue_beats", label: "Dialogue beats" },
];

export const MUSIC_MOOD_OPTIONS: readonly SelectOption<MusicMood>[] = [
  { value: "none", label: "No background music" },
  { value: "upbeat", label: "Upbeat" },
  { value: "suspense", label: "Suspense" },
  { value: "ambient", label: "Ambient" },
  { value: "dramatic", label: "Dramatic" },
  { value: "comedic", label: "Comedic" },
];

export const SUBTITLE_STYLE_OPTIONS: readonly SelectOption<SubtitleStyle>[] = [
  { value: "bold_centered", label: "Bold centered" },
  { value: "minimal_lower", label: "Minimal lower-third" },
  { value: "karaoke_highlight", label: "Karaoke word highlight" },
];

export const VISUAL_STYLE_OPTIONS: readonly SelectOption<VisualStyle>[] = [
  { value: "kinetic_typography", label: "Kinetic typography" },
  { value: "illustrated_cards", label: "Illustrated cards" },
  { value: "hybrid_stock", label: "Hybrid stock & motion" },
  { value: "minimal_motion", label: "Minimal motion" },
];

export const WATERMARK_POSITION_OPTIONS: readonly SelectOption<WatermarkPosition>[] = [
  { value: "top_left", label: "Top left" },
  { value: "top_right", label: "Top right" },
  { value: "bottom_left", label: "Bottom left" },
  { value: "bottom_right", label: "Bottom right" },
];

export function slugifyChannelName(raw: string): string {
  return raw
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/-+/g, "-")
    .replace(/^-|-$/g, "")
    .slice(0, 64);
}

export function normalizeNicheSlugClient(raw: string): string {
  return raw
    .trim()
    .toLowerCase()
    .replace(/[\s-]+/g, "_")
    .replace(/[^a-z0-9_]+/g, "")
    .replace(/_+/g, "_")
    .replace(/^_|_$/g, "")
    .slice(0, 48);
}

export function formatLiveTimezoneClock(timezone: string): string | null {
  try {
    return new Intl.DateTimeFormat("en-US", {
      weekday: "short",
      hour: "2-digit",
      minute: "2-digit",
      timeZone: timezone,
    }).format(new Date());
  } catch {
    return null;
  }
}
