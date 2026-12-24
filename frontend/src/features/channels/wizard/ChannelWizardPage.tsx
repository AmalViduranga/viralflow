import {
  ArrowLeft,
  ArrowRight,
  Check,
  CheckCircle2,
  Loader2,
  RefreshCw,
  Rocket,
  Save,
  X,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router";

import { channelDetailPath, channelEditPath, ROUTES } from "@/app/routes";
import { PageContainer } from "@/components/layout/PageContainer";
import { Alert, Badge, Button, ConfirmDialog, Skeleton } from "@/components/ui";
import { formatChannelMutationError } from "@/features/channels/channelFormatters";
import { ChannelLifecycleDialog } from "@/features/channels/ChannelLifecycleDialog";
import {
  useChannelDestinations,
  useChannelDetail,
  useChannelLifecycleMutation,
  useChannelSchedulePreview,
  useChannelSettings,
  useCreateChannelMutation,
  useCreateDestinationMutation,
  useDisconnectDestinationMutation,
  useNicheCatalog,
  useReplaceChannelScheduleMutation,
  useUpdateChannelMutation,
  useUpdateChannelSettingsMutation,
  useUpdateDestinationMutation,
} from "@/features/channels/useChannels";
import { AudienceStepForm } from "@/features/channels/wizard/AudienceStepForm";
import { AutomationStepForm } from "@/features/channels/wizard/AutomationStepForm";
import { ContentStepForm } from "@/features/channels/wizard/ContentStepForm";
import { GeneralStepForm } from "@/features/channels/wizard/GeneralStepForm";
import {
  type PlatformCardRuntimeState,
  PlatformsStepForm,
} from "@/features/channels/wizard/PlatformsStepForm";
import { ReviewStepForm } from "@/features/channels/wizard/ReviewStepForm";
import { ScheduleStepForm } from "@/features/channels/wizard/ScheduleStepForm";
import { VideoStyleStepForm } from "@/features/channels/wizard/VideoStyleStepForm";
import {
  type ActiveWizardStepId,
  type ChannelWizardFormState,
  createInitialFacebookDraft,
  createInitialYouTubeDraft,
  type FacebookDestinationFormState,
  type FieldErrorMap,
  hydrateFacebookDestination,
  hydrateWizardStateFromServer,
  hydrateYouTubeDestination,
  IMPLEMENTED_WIZARD_STEPS,
  INITIAL_WIZARD_STATE,
  validateAudienceStep,
  validateAutomationStep,
  validateContentStep,
  validateDestinationForm,
  validateGeneralStep,
  validateScheduleStep,
  validateVideoStyleStep,
  type YouTubeDestinationFormState,
} from "@/features/channels/wizard/wizardConfig";
import { useActiveChannel } from "@/hooks/useActiveChannel";
import { useSensitivePwaLock } from "@/hooks/usePwa";
import { cn } from "@/lib/cn";
import { isApiError, isAuthFailureError } from "@/services/apiError";
import { channelsApi as defaultChannelsApi, type ChannelsApiClient } from "@/services/channelsApi";
import type {
  ChannelBrandingConfig,
  ChannelDestinationResponse,
  ChannelDetail,
  ChannelScheduleResponse,
  ChannelSettingsSummary,
  ExecutionReadiness,
  FacebookPlatformConfig,
  SupportedPlatform,
  UpdateChannelDestinationRequest,
  UpdateChannelRequest,
  UpdateChannelSettingsRequest,
  YouTubePlatformConfig,
} from "@/types/channels";

export interface ChannelWizardPageProps {
  readonly api?: ChannelsApiClient;
}

function buildBrandingPayload(state: ChannelWizardFormState["general"]): ChannelBrandingConfig {
  const branding: ChannelBrandingConfig = {};
  if (state.tagline.trim()) branding.tagline = state.tagline.trim();
  if (state.accent_color.trim()) branding.accent_color = state.accent_color.trim().toUpperCase();
  if (state.watermark_text.trim()) branding.watermark_text = state.watermark_text.trim();
  if (state.brand_voice_summary.trim()) {
    branding.brand_voice_summary = state.brand_voice_summary.trim();
  }
  return branding;
}

function cloneWizardState(state: ChannelWizardFormState): ChannelWizardFormState {
  return {
    general: { ...state.general },
    audience: { ...state.audience, target_regions: [...state.audience.target_regions] },
    content: {
      ...state.content,
      categories: [...state.content.categories],
      custom_niches: state.content.custom_niches.map((n) => ({ ...n })),
      topic_preferences: [...state.content.topic_preferences],
      excluded_topics: [...state.content.excluded_topics],
    },
    video_style: { ...state.video_style },
    automation: { ...state.automation },
    schedule: { slots: state.schedule.slots.map((s) => ({ ...s })) },
  };
}

function pickActivePlatformDestination(
  items: readonly ChannelDestinationResponse[],
  platform: SupportedPlatform,
): ChannelDestinationResponse | undefined {
  return items.find(
    (d) => d.platform === platform && d.status !== "disconnected" && d.status !== "revoked",
  );
}

interface WizardWorkspaceProps {
  readonly api: ChannelsApiClient;
  readonly initialChannel: ChannelDetail | null;
  readonly initialSettings: ChannelSettingsSummary | null;
  readonly initialSchedule: ChannelScheduleResponse | null;
  readonly initialDestinations: readonly ChannelDestinationResponse[];
  readonly initialReadiness: ExecutionReadiness | null;
  readonly initialStepIndex: number;
  readonly onDraftCreated: (channelId: string) => void;
  readonly onReloadFromServer: (currentStepIndex: number) => void;
}

function ChannelWizardWorkspace({
  api,
  initialChannel,
  initialSettings,
  initialSchedule,
  initialDestinations,
  initialReadiness,
  initialStepIndex,
  onDraftCreated,
  onReloadFromServer,
}: WizardWorkspaceProps) {
  const navigate = useNavigate();
  const { registerUnsavedGuard } = useActiveChannel();
  const nicheCatalogQuery = useNicheCatalog(api);
  const createMutation = useCreateChannelMutation(api);
  const updateChannelMutation = useUpdateChannelMutation(api);
  const updateSettingsMutation = useUpdateChannelSettingsMutation(api);
  const replaceScheduleMutation = useReplaceChannelScheduleMutation(api);
  const createDestinationMutation = useCreateDestinationMutation(api);
  const updateDestinationMutation = useUpdateDestinationMutation(api);
  const disconnectDestinationMutation = useDisconnectDestinationMutation(api);
  const lifecycleMutation = useChannelLifecycleMutation(api);

  const [activeChannelId, setActiveChannelId] = useState<string | null>(initialChannel?.id ?? null);
  const [channelVersion, setChannelVersion] = useState<number>(initialChannel?.version ?? 1);
  const [settingsVersion, setSettingsVersion] = useState<number>(
    initialSchedule?.version ?? initialSettings?.version ?? initialChannel?.settings?.version ?? 1,
  );
  const [channelStatus, setChannelStatus] = useState<ChannelDetail["status"]>(
    initialChannel?.status ?? "draft",
  );
  const [activatedAt, setActivatedAt] = useState<string | null>(
    initialChannel?.activated_at ?? null,
  );

  // Live schedule and destinations queries when a draft is created during this session
  // or when we reach Steps 6-8 so readiness & previews stay accurate.
  const liveScheduleQuery = useChannelSchedulePreview(
    activeChannelId ?? undefined,
    Boolean(activeChannelId) && !initialSchedule,
    api,
  );
  const liveDestinationsQuery = useChannelDestinations(
    activeChannelId ?? undefined,
    Boolean(activeChannelId) && initialDestinations.length === 0,
    api,
  );

  const [serverSchedule, setServerSchedule] = useState<ChannelScheduleResponse | null>(
    initialSchedule,
  );
  const [serverReadiness, setServerReadiness] = useState<ExecutionReadiness | null>(
    initialReadiness ?? initialSchedule?.execution_readiness ?? null,
  );
  const [serverDestinations, setServerDestinations] = useState<ChannelDestinationResponse[]>([
    ...initialDestinations,
  ]);

  const initialHydrated = useMemo(
    () =>
      initialChannel
        ? hydrateWizardStateFromServer(
            initialChannel,
            initialSettings ?? initialChannel.settings,
            initialSchedule,
          )
        : INITIAL_WIZARD_STATE,
    [initialChannel, initialSchedule, initialSettings],
  );

  const [stepIndex, setStepIndex] = useState(initialStepIndex);
  const [formState, setFormState] = useState<ChannelWizardFormState>(() =>
    cloneWizardState(initialHydrated),
  );
  const savedSnapshotRef = useRef<ChannelWizardFormState>(cloneWizardState(initialHydrated));

  const [slugManuallyEdited, setSlugManuallyEdited] = useState<boolean>(Boolean(initialChannel));
  const [dirtySteps, setDirtySteps] = useState<Record<ActiveWizardStepId, boolean>>({
    general: false,
    audience: false,
    content: false,
    video_style: false,
    automation: false,
    schedule: false,
    platforms: false,
    review: false,
  });

  // Independent platform destination state (Step 7)
  const initialYtDest = pickActivePlatformDestination(initialDestinations, "youtube");
  const initialFbDest = pickActivePlatformDestination(initialDestinations, "facebook");

  const [ytDraft, setYtDraft] = useState<YouTubeDestinationFormState>(() =>
    hydrateYouTubeDestination(initialYtDest, initialHydrated.general.display_name),
  );
  const [fbDraft, setFbDraft] = useState<FacebookDestinationFormState>(() =>
    hydrateFacebookDestination(initialFbDest, initialHydrated.general.display_name),
  );
  const [ytConfigured, setYtConfigured] = useState<boolean>(Boolean(initialYtDest));
  const [fbConfigured, setFbConfigured] = useState<boolean>(Boolean(initialFbDest));
  const [ytDirty, setYtDirty] = useState<boolean>(false);
  const [fbDirty, setFbDirty] = useState<boolean>(false);
  const [ytSaving, setYtSaving] = useState<boolean>(false);
  const [fbSaving, setFbSaving] = useState<boolean>(false);
  const [ytError, setYtError] = useState<string | null>(null);
  const [fbError, setFbError] = useState<string | null>(null);
  const [ytConflict, setYtConflict] = useState<boolean>(false);
  const [fbConflict, setFbConflict] = useState<boolean>(false);
  const [ytNotice, setYtNotice] = useState<string | null>(null);
  const [fbNotice, setFbNotice] = useState<string | null>(null);
  const [ytFieldErrors, setYtFieldErrors] = useState<FieldErrorMap>({});
  const [fbFieldErrors, setFbFieldErrors] = useState<FieldErrorMap>({});

  const [fieldErrors, setFieldErrors] = useState<FieldErrorMap>({});
  const [saveError, setSaveError] = useState<string | null>(null);
  const [versionConflict, setVersionConflict] = useState(false);
  const [saveNotice, setSaveNotice] = useState<string | null>(null);
  const [activateDialogOpen, setActivateDialogOpen] = useState(false);
  const [pendingNavigationTarget, setPendingNavigationTarget] = useState<
    { type: "exit" } | { type: "step"; index: number } | null
  >(null);

  const savingRef = useRef(false);
  const readinessReqIdRef = useRef(0);

  // Derive live schedule, readiness, and destinations cleanly without setState in useEffect.
  const effectiveServerSchedule = serverSchedule ?? liveScheduleQuery.data ?? null;
  const effectiveServerReadiness =
    serverReadiness ?? liveScheduleQuery.data?.execution_readiness ?? null;
  const effectiveServerDestinations = useMemo(
    () =>
      serverDestinations.length > 0
        ? serverDestinations
        : (liveDestinationsQuery.data?.items ?? []),
    [liveDestinationsQuery.data?.items, serverDestinations],
  );

  const currentStep = IMPLEMENTED_WIZARD_STEPS[stepIndex]!;
  const isArchived = channelStatus === "archived";
  const slugLocked = channelStatus !== "draft" || activatedAt !== null;
  const isPlatformsDirty = ytDirty || fbDirty;
  const isDirty = Object.values(dirtySteps).some(Boolean) || isPlatformsDirty;
  const isSaving =
    createMutation.isPending ||
    updateChannelMutation.isPending ||
    updateSettingsMutation.isPending ||
    replaceScheduleMutation.isPending ||
    ytSaving ||
    fbSaving ||
    disconnectDestinationMutation.isPending ||
    lifecycleMutation.isPending;

  // Protect dirty forms and active saves from PWA Service Worker update reloads.
  useSensitivePwaLock(isDirty || isSaving);

  // Register unsaved-changes guard so global ChannelSelector cannot silently discard wizard edits.
  const isDirtyRef = useRef(isDirty);
  useEffect(() => {
    isDirtyRef.current = isDirty;
  }, [isDirty]);

  useEffect(() => {
    return registerUnsavedGuard(() => isDirtyRef.current);
  }, [registerUnsavedGuard]);

  useEffect(() => {
    if (!isDirty) return;
    function handleBeforeUnload(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = "";
    }
    window.addEventListener("beforeunload", handleBeforeUnload);
    return () => {
      window.removeEventListener("beforeunload", handleBeforeUnload);
    };
  }, [isDirty]);

  const nicheCatalog = nicheCatalogQuery.data?.niches ?? [
    { slug: "comedy_memes", label: "Comedy & Memes", description: "", predefined: true },
    { slug: "mystery_horror", label: "Mystery & Horror", description: "", predefined: true },
    { slug: "trending_topics", label: "Trending Topics", description: "", predefined: true },
  ];
  const maxChannelNiches = nicheCatalogQuery.data?.max_channel_niches ?? 10;
  const maxCustomNiches = nicheCatalogQuery.data?.max_custom_niches ?? 5;

  const historicalDisconnected = useMemo(
    () =>
      effectiveServerDestinations.filter(
        (d) => d.status === "disconnected" || d.status === "revoked",
      ),
    [effectiveServerDestinations],
  );

  function validateStep(stepId: ActiveWizardStepId): FieldErrorMap {
    switch (stepId) {
      case "general":
        return validateGeneralStep(formState.general, slugLocked);
      case "audience":
        return validateAudienceStep(formState.audience);
      case "content":
        return validateContentStep(formState.content);
      case "video_style":
        return validateVideoStyleStep(formState.video_style);
      case "automation":
        return validateAutomationStep(formState.automation);
      case "schedule":
        return validateScheduleStep(formState.schedule);
      case "platforms":
      case "review":
        return {};
    }
  }

  function upsertServerDestination(saved: ChannelDestinationResponse) {
    setServerDestinations((prev) => {
      const idx = prev.findIndex((item) => item.id === saved.id);
      if (idx >= 0) {
        const next = [...prev];
        next[idx] = saved;
        return next;
      }
      return [...prev, saved];
    });
  }

  async function refreshScheduleAndReadiness(channelId: string) {
    const reqId = ++readinessReqIdRef.current;
    try {
      const fresh = await api.getChannelSchedule(channelId);
      if (reqId !== readinessReqIdRef.current) return;
      setServerSchedule(fresh);
      setServerReadiness(fresh.execution_readiness);
      setSettingsVersion((prev) => Math.max(prev, fresh.version));
    } catch {
      // Non-fatal background readiness refresh; explicit mutations already succeeded.
    }
  }

  async function saveSinglePlatform(platform: SupportedPlatform): Promise<boolean> {
    if (!activeChannelId || isArchived) return false;

    if (platform === "youtube") {
      const errs = validateDestinationForm(
        ytDraft.display_name,
        ytDraft.external_handle,
        ytDraft.daily_publish_limit,
      );
      if (Object.keys(errs).length > 0) {
        setYtFieldErrors(errs);
        return false;
      }
      setYtFieldErrors({});
      setYtError(null);
      setYtNotice(null);
      setYtConflict(false);
      setYtSaving(true);

      const ytConfig: YouTubePlatformConfig = {
        schema_version: 1,
        auto_publish: ytDraft.auto_publish,
        daily_publish_limit: ytDraft.daily_publish_limit,
        default_privacy: ytDraft.default_privacy,
        made_for_kids: ytDraft.made_for_kids,
        notify_subscribers: ytDraft.notify_subscribers,
        allow_comments: ytDraft.allow_comments,
        ...(ytDraft.default_category_id
          ? { default_category_id: ytDraft.default_category_id }
          : {}),
      };

      try {
        let saved: ChannelDestinationResponse;
        if (!ytDraft.destinationId) {
          saved = await createDestinationMutation.mutateAsync({
            channelId: activeChannelId,
            payload: {
              platform: "youtube",
              display_name: ytDraft.display_name.trim(),
              external_handle: ytDraft.external_handle.trim() || null,
              daily_publish_limit: ytDraft.daily_publish_limit,
              platform_config: ytConfig,
            },
          });
        } else {
          const patchPayload: UpdateChannelDestinationRequest = {
            version: ytDraft.version,
            display_name: ytDraft.display_name.trim(),
            external_handle: ytDraft.external_handle.trim() || null,
            daily_publish_limit: ytDraft.daily_publish_limit,
            platform_config: ytConfig,
          };
          if (!ytDraft.enabled && ytDraft.status !== "disabled") {
            patchPayload.status = "disabled";
          } else if (ytDraft.enabled && ytDraft.status === "disabled") {
            patchPayload.status = ytDraft.oauth_connected ? "active" : "pending";
          }
          saved = await updateDestinationMutation.mutateAsync({
            channelId: activeChannelId,
            destinationId: ytDraft.destinationId,
            payload: patchPayload,
          });
        }
        upsertServerDestination(saved);
        setYtDraft(hydrateYouTubeDestination(saved, formState.general.display_name));
        setYtConfigured(true);
        setYtDirty(false);
        setYtNotice("YouTube Shorts preferences saved.");
        void refreshScheduleAndReadiness(activeChannelId);
        return true;
      } catch (error) {
        if (isApiError(error) && isAuthFailureError(error)) {
          return false;
        }
        if (isApiError(error) && error.status === 409 && error.code === "version_conflict") {
          setYtConflict(true);
          setYtError(
            "YouTube Shorts was modified in another session. Your edits are preserved—reload destinations to resolve.",
          );
          return false;
        }
        setYtError(formatChannelMutationError(error));
        return false;
      } finally {
        setYtSaving(false);
      }
    }

    // Facebook Reels
    const errs = validateDestinationForm(
      fbDraft.display_name,
      fbDraft.external_handle,
      fbDraft.daily_publish_limit,
    );
    if (Object.keys(errs).length > 0) {
      setFbFieldErrors(errs);
      return false;
    }
    setFbFieldErrors({});
    setFbError(null);
    setFbNotice(null);
    setFbConflict(false);
    setFbSaving(true);

    const fbConfig: FacebookPlatformConfig = {
      schema_version: 1,
      auto_publish: fbDraft.auto_publish,
      daily_publish_limit: fbDraft.daily_publish_limit,
      default_privacy: fbDraft.default_privacy,
      allow_comments: fbDraft.allow_comments,
      allow_remix: fbDraft.allow_remix,
      crosspost_to_feed: fbDraft.crosspost_to_feed,
    };

    try {
      let saved: ChannelDestinationResponse;
      if (!fbDraft.destinationId) {
        saved = await createDestinationMutation.mutateAsync({
          channelId: activeChannelId,
          payload: {
            platform: "facebook",
            display_name: fbDraft.display_name.trim(),
            external_handle: fbDraft.external_handle.trim() || null,
            daily_publish_limit: fbDraft.daily_publish_limit,
            platform_config: fbConfig,
          },
        });
      } else {
        const patchPayload: UpdateChannelDestinationRequest = {
          version: fbDraft.version,
          display_name: fbDraft.display_name.trim(),
          external_handle: fbDraft.external_handle.trim() || null,
          daily_publish_limit: fbDraft.daily_publish_limit,
          platform_config: fbConfig,
        };
        if (!fbDraft.enabled && fbDraft.status !== "disabled") {
          patchPayload.status = "disabled";
        } else if (fbDraft.enabled && fbDraft.status === "disabled") {
          patchPayload.status = fbDraft.oauth_connected ? "active" : "pending";
        }
        saved = await updateDestinationMutation.mutateAsync({
          channelId: activeChannelId,
          destinationId: fbDraft.destinationId,
          payload: patchPayload,
        });
      }
      upsertServerDestination(saved);
      setFbDraft(hydrateFacebookDestination(saved, formState.general.display_name));
      setFbConfigured(true);
      setFbDirty(false);
      setFbNotice("Facebook Reels preferences saved.");
      void refreshScheduleAndReadiness(activeChannelId);
      return true;
    } catch (error) {
      if (isApiError(error) && isAuthFailureError(error)) {
        return false;
      }
      if (isApiError(error) && error.status === 409 && error.code === "version_conflict") {
        setFbConflict(true);
        setFbError(
          "Facebook Reels was modified in another session. Your edits are preserved—reload destinations to resolve.",
        );
        return false;
      }
      setFbError(formatChannelMutationError(error));
      return false;
    } finally {
      setFbSaving(false);
    }
  }

  async function handleDisconnectPlatform(platform: SupportedPlatform, reason?: string) {
    if (!activeChannelId || isArchived) return;
    const draft = platform === "youtube" ? ytDraft : fbDraft;
    if (!draft.destinationId) return;

    if (platform === "youtube") {
      setYtError(null);
      setYtNotice(null);
      setYtSaving(true);
    } else {
      setFbError(null);
      setFbNotice(null);
      setFbSaving(true);
    }

    try {
      const disconnected = await disconnectDestinationMutation.mutateAsync({
        channelId: activeChannelId,
        destinationId: draft.destinationId,
        payload: { version: draft.version, reason },
      });
      upsertServerDestination(disconnected);
      if (platform === "youtube") {
        setYtDraft(createInitialYouTubeDraft(formState.general.display_name));
        setYtConfigured(false);
        setYtDirty(false);
        setYtNotice("YouTube Shorts disconnected locally. Historical record preserved.");
      } else {
        setFbDraft(createInitialFacebookDraft(formState.general.display_name));
        setFbConfigured(false);
        setFbDirty(false);
        setFbNotice("Facebook Reels disconnected locally. Historical record preserved.");
      }
      void refreshScheduleAndReadiness(activeChannelId);
    } catch (error) {
      if (isApiError(error) && isAuthFailureError(error)) {
        return;
      }
      const message = formatChannelMutationError(error);
      if (platform === "youtube") {
        setYtError(message);
      } else {
        setFbError(message);
      }
    } finally {
      if (platform === "youtube") {
        setYtSaving(false);
      } else {
        setFbSaving(false);
      }
    }
  }

  async function saveCurrentStep(): Promise<string | null> {
    if (savingRef.current || isArchived) {
      return null;
    }

    setSaveError(null);
    setSaveNotice(null);
    setVersionConflict(false);

    if (currentStep.id === "review") {
      return activeChannelId;
    }

    if (currentStep.id === "platforms") {
      if (!activeChannelId) {
        setSaveError("Complete and save General settings before configuring platforms.");
        return null;
      }
      savingRef.current = true;
      try {
        const shouldSaveYt = ytConfigured && (ytDirty || !ytDraft.destinationId);
        const shouldSaveFb = fbConfigured && (fbDirty || !fbDraft.destinationId);
        let allOk = true;
        // Save each configured dirty platform independently so partial success is retained.
        if (shouldSaveYt) {
          const ok = await saveSinglePlatform("youtube");
          if (!ok) allOk = false;
        }
        if (shouldSaveFb) {
          const ok = await saveSinglePlatform("facebook");
          if (!ok) allOk = false;
        }
        return allOk ? activeChannelId : null;
      } finally {
        savingRef.current = false;
      }
    }

    const validationErrors = validateStep(currentStep.id);
    if (Object.keys(validationErrors).length > 0) {
      setFieldErrors(validationErrors);
      return null;
    }
    setFieldErrors({});

    // Skip network write if step is clean and channel already exists.
    if (activeChannelId && !dirtySteps[currentStep.id]) {
      return activeChannelId;
    }

    savingRef.current = true;
    try {
      if (currentStep.id === "general") {
        const branding = buildBrandingPayload(formState.general);
        const description = formState.general.description.trim() || null;

        if (!activeChannelId) {
          const created = await createMutation.mutateAsync({
            display_name: formState.general.display_name.trim(),
            slug: formState.general.slug.trim().toLowerCase(),
            description,
            branding_config: Object.keys(branding).length > 0 ? branding : undefined,
          });
          setActiveChannelId(created.id);
          setChannelVersion(created.version);
          if (created.settings) {
            setSettingsVersion(created.settings.version);
          }
          setChannelStatus(created.status);
          setActivatedAt(created.activated_at);
          setSlugManuallyEdited(true);
          setDirtySteps((prev) => ({ ...prev, general: false }));
          savedSnapshotRef.current.general = { ...formState.general };
          // Seed friendly default destination labels with the brand name.
          setYtDraft((prev) =>
            prev.destinationId ? prev : createInitialYouTubeDraft(created.display_name),
          );
          setFbDraft((prev) =>
            prev.destinationId ? prev : createInitialFacebookDraft(created.display_name),
          );
          onDraftCreated(created.id);
          void navigate(channelEditPath(created.id), { replace: true });
          return created.id;
        }

        const updatePayload: UpdateChannelRequest = {
          version: channelVersion,
          display_name: formState.general.display_name.trim(),
          description,
          branding_config: branding,
        };
        if (!slugLocked) {
          updatePayload.slug = formState.general.slug.trim().toLowerCase();
        }
        const updated = await updateChannelMutation.mutateAsync({
          channelId: activeChannelId,
          payload: updatePayload,
        });
        setChannelVersion(updated.version);
        setChannelStatus(updated.status);
        setActivatedAt(updated.activated_at);
        setDirtySteps((prev) => ({ ...prev, general: false }));
        savedSnapshotRef.current.general = { ...formState.general };
        return updated.id;
      }

      if (!activeChannelId) {
        setSaveError("Complete and save General settings before configuring later steps.");
        return null;
      }

      if (currentStep.id === "schedule") {
        const savedSchedule = await replaceScheduleMutation.mutateAsync({
          channelId: activeChannelId,
          payload: {
            version: settingsVersion,
            slots: formState.schedule.slots.map((slot) => ({
              day_of_week: slot.day_of_week,
              slot_time_local: slot.slot_time_local,
              enabled: slot.enabled,
            })),
          },
        });
        const nextSlots = savedSchedule.slots.map((slot) => ({
          localId: slot.id,
          day_of_week: slot.day_of_week,
          slot_time_local: slot.slot_time_local,
          enabled: slot.enabled,
        }));
        setSettingsVersion(savedSchedule.version);
        setServerSchedule(savedSchedule);
        setServerReadiness(savedSchedule.execution_readiness);
        setFormState((prev) => ({ ...prev, schedule: { slots: nextSlots } }));
        savedSnapshotRef.current.schedule = { slots: nextSlots.map((s) => ({ ...s })) };
        setDirtySteps((prev) => ({ ...prev, schedule: false }));
        return activeChannelId;
      }

      let settingsPayload: UpdateChannelSettingsRequest;
      if (currentStep.id === "audience") {
        settingsPayload = {
          version: settingsVersion,
          language: formState.audience.language.trim(),
          target_regions: [...formState.audience.target_regions],
          timezone: formState.audience.timezone.trim(),
          content_preferences: {
            schema_version: 1,
            audience_age_group: formState.audience.audience_age_group,
          },
        };
      } else if (currentStep.id === "content") {
        settingsPayload = {
          version: settingsVersion,
          categories: [...formState.content.categories],
          custom_niches: formState.content.custom_niches.map((item) =>
            item.description ? { ...item } : { slug: item.slug, label: item.label },
          ),
          content_preferences: {
            schema_version: 1,
            style: formState.content.style || null,
            tone: formState.content.tone || null,
            topic_preferences: [...formState.content.topic_preferences],
            excluded_topics: [...formState.content.excluded_topics],
            hook_style: formState.content.hook_style || null,
            cta_template: formState.content.cta_template.trim() || null,
            require_originality_check: formState.content.require_originality_check,
            ai_disclosure_required: formState.content.ai_disclosure_required,
            content_safety_level: formState.content.content_safety_level,
          },
        };
      } else if (currentStep.id === "video_style") {
        settingsPayload = {
          version: settingsVersion,
          min_duration_seconds: formState.video_style.min_duration_seconds,
          target_duration_seconds: formState.video_style.target_duration_seconds,
          max_duration_seconds: formState.video_style.max_duration_seconds,
          media_preferences: {
            schema_version: 1,
            aspect_ratio: formState.video_style.aspect_ratio,
            tts_voice_profile: formState.video_style.tts_voice_profile || null,
            tts_speaking_rate: formState.video_style.tts_speaking_rate,
            narration_style: formState.video_style.narration_style || null,
            music_mood: formState.video_style.music_mood,
            music_volume_db: formState.video_style.music_volume_db,
            subtitles_enabled: formState.video_style.subtitles_enabled,
            subtitle_style: formState.video_style.subtitles_enabled
              ? formState.video_style.subtitle_style || null
              : null,
            subtitle_highlight_keywords: formState.video_style.subtitles_enabled
              ? formState.video_style.subtitle_highlight_keywords
              : false,
            visual_style: formState.video_style.visual_style || null,
            watermark_enabled: formState.video_style.watermark_enabled,
            watermark_position: formState.video_style.watermark_enabled
              ? formState.video_style.watermark_position
              : null,
          },
        };
      } else {
        settingsPayload = {
          version: settingsVersion,
          automation_mode: formState.automation.automation_mode,
          auto_generate: formState.automation.auto_generate,
          auto_publish: formState.automation.auto_publish,
          require_manual_review: formState.automation.require_manual_review,
          daily_target: formState.automation.daily_target,
          daily_generation_limit: formState.automation.daily_generation_limit,
          schedule_optimization_enabled: formState.automation.schedule_optimization_enabled,
        };
      }

      const savedSettings = await updateSettingsMutation.mutateAsync({
        channelId: activeChannelId,
        payload: settingsPayload,
      });
      setSettingsVersion(savedSettings.version);
      setServerReadiness(savedSettings.execution_readiness);
      setDirtySteps((prev) => ({ ...prev, [currentStep.id]: false }));
      if (currentStep.id === "audience" || currentStep.id === "automation") {
        void refreshScheduleAndReadiness(activeChannelId);
      }
      if (currentStep.id === "audience") {
        savedSnapshotRef.current.audience = {
          ...formState.audience,
          target_regions: [...formState.audience.target_regions],
        };
      } else if (currentStep.id === "content") {
        savedSnapshotRef.current.content = {
          ...formState.content,
          categories: [...formState.content.categories],
          custom_niches: formState.content.custom_niches.map((n) => ({ ...n })),
          topic_preferences: [...formState.content.topic_preferences],
          excluded_topics: [...formState.content.excluded_topics],
        };
      } else if (currentStep.id === "video_style") {
        savedSnapshotRef.current.video_style = { ...formState.video_style };
      } else if (currentStep.id === "automation") {
        savedSnapshotRef.current.automation = { ...formState.automation };
      }
      return activeChannelId;
    } catch (error) {
      if (isApiError(error) && isAuthFailureError(error)) {
        return null;
      }
      if (isApiError(error) && error.status === 409 && error.code === "slug_already_exists") {
        setFieldErrors({ slug: "This channel slug is already in use. Choose a different slug." });
        return null;
      }
      if (isApiError(error) && error.status === 409 && error.code === "version_conflict") {
        setVersionConflict(true);
        setSaveError(
          "This channel was modified in another session. Your local edits are preserved—reload the latest server version to resolve the conflict.",
        );
        return null;
      }
      setSaveError(formatChannelMutationError(error));
      return null;
    } finally {
      savingRef.current = false;
    }
  }

  async function handleNextOrFinish() {
    const savedId = await saveCurrentStep();
    if (!savedId) return;

    if (stepIndex < IMPLEMENTED_WIZARD_STEPS.length - 1) {
      const nextIdx = stepIndex + 1;
      setStepIndex(nextIdx);
      setSaveNotice("Changes saved.");
      if (nextIdx === IMPLEMENTED_WIZARD_STEPS.length - 1) {
        void refreshScheduleAndReadiness(savedId);
      }
    } else {
      void navigate(channelDetailPath(savedId));
    }
  }

  async function handleSaveAndExit() {
    if (!activeChannelId && !dirtySteps.general && formState.general.display_name.trim() === "") {
      void navigate(ROUTES.CHANNELS);
      return;
    }
    const savedId = await saveCurrentStep();
    if (!savedId) return;
    void navigate(channelDetailPath(savedId));
  }

  async function handleConfirmActivate(reason?: string) {
    if (!activeChannelId || channelStatus !== "draft" || isArchived) return;
    setSaveError(null);
    setVersionConflict(false);
    try {
      const activated = await lifecycleMutation.mutateAsync({
        channelId: activeChannelId,
        action: "activate",
        version: channelVersion,
        reason,
      });
      setChannelVersion(activated.version);
      setChannelStatus(activated.status);
      setActivatedAt(activated.activated_at);
      setActivateDialogOpen(false);
      void navigate(channelDetailPath(activated.id));
    } catch (error) {
      setActivateDialogOpen(false);
      if (isApiError(error) && isAuthFailureError(error)) {
        return;
      }
      if (isApiError(error) && error.status === 409 && error.code === "version_conflict") {
        setVersionConflict(true);
        setSaveError(
          "This channel was updated in another session before activation. Reload the latest version and try again.",
        );
        return;
      }
      setSaveError(formatChannelMutationError(error));
    }
  }

  function handleRequestExit() {
    if (isDirty) {
      setPendingNavigationTarget({ type: "exit" });
      return;
    }
    void navigate(activeChannelId ? channelDetailPath(activeChannelId) : ROUTES.CHANNELS);
  }

  function isCurrentStepDirty(): boolean {
    if (currentStep.id === "platforms") {
      return isPlatformsDirty;
    }
    return dirtySteps[currentStep.id];
  }

  function handleStepSelect(targetIndex: number) {
    if (targetIndex === stepIndex || isSaving) return;
    if (!activeChannelId && targetIndex > 0) {
      return;
    }
    if (isCurrentStepDirty()) {
      setPendingNavigationTarget({ type: "step", index: targetIndex });
      return;
    }
    setFieldErrors({});
    setSaveError(null);
    setSaveNotice(null);
    setStepIndex(targetIndex);
    if (targetIndex === IMPLEMENTED_WIZARD_STEPS.length - 1 && activeChannelId) {
      void refreshScheduleAndReadiness(activeChannelId);
    }
  }

  function revertCurrentStepToSavedSnapshot() {
    const snap = savedSnapshotRef.current;
    if (currentStep.id === "platforms") {
      const yt = pickActivePlatformDestination(effectiveServerDestinations, "youtube");
      const fb = pickActivePlatformDestination(effectiveServerDestinations, "facebook");
      setYtDraft(hydrateYouTubeDestination(yt, formState.general.display_name));
      setFbDraft(hydrateFacebookDestination(fb, formState.general.display_name));
      setYtConfigured(Boolean(yt));
      setFbConfigured(Boolean(fb));
      setYtDirty(false);
      setFbDirty(false);
      setYtError(null);
      setFbError(null);
      setYtFieldErrors({});
      setFbFieldErrors({});
      return;
    }
    if (currentStep.id !== "review") {
      const stepKey = currentStep.id;
      setFormState((prev) => ({
        ...prev,
        [stepKey]: cloneWizardState(snap)[stepKey],
      }));
      setDirtySteps((prev) => ({ ...prev, [stepKey]: false }));
    }
  }

  function handleConfirmDiscard() {
    const target = pendingNavigationTarget;
    setPendingNavigationTarget(null);
    if (!target) return;
    if (target.type === "exit") {
      void navigate(activeChannelId ? channelDetailPath(activeChannelId) : ROUTES.CHANNELS);
    } else {
      revertCurrentStepToSavedSnapshot();
      setFieldErrors({});
      setSaveError(null);
      setSaveNotice(null);
      setStepIndex(target.index);
    }
  }

  const pageTitle = initialChannel
    ? `Edit ${formState.general.display_name || "channel"}`
    : "Create channel";
  const isLastStep = stepIndex === IMPLEMENTED_WIZARD_STEPS.length - 1;

  const ytRuntimeState: PlatformCardRuntimeState = {
    configured: ytConfigured,
    dirty: ytDirty,
    saving: ytSaving,
    error: ytError,
    versionConflict: ytConflict,
    notice: ytNotice,
    fieldErrors: ytFieldErrors,
  };
  const fbRuntimeState: PlatformCardRuntimeState = {
    configured: fbConfigured,
    dirty: fbDirty,
    saving: fbSaving,
    error: fbError,
    versionConflict: fbConflict,
    notice: fbNotice,
    fieldErrors: fbFieldErrors,
  };

  return (
    <PageContainer
      title={pageTitle}
      description="Configure brand identity, localization, editorial content, video style, automation, weekly schedule, and publishing platforms."
      actions={
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant={channelStatus === "archived" ? "error" : "accent"}>
            {activeChannelId ? `Status: ${channelStatus}` : "New draft"}
          </Badge>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            disabled={isSaving}
            onClick={handleRequestExit}
            className="min-h-[44px]"
          >
            <ArrowLeft className="h-4 w-4" aria-hidden="true" />
            <span>Back</span>
          </Button>
        </div>
      }
    >
      {isArchived && (
        <Alert variant="warning" title="Archived channels cannot be edited">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <span>Reactivate this channel from its detail page before modifying settings.</span>
            {activeChannelId && (
              <Link
                to={channelDetailPath(activeChannelId)}
                className="inline-flex min-h-[40px] items-center rounded-lg border border-border bg-card px-3 text-xs font-medium text-foreground hover:bg-surface-secondary"
              >
                Open channel details
              </Link>
            )}
          </div>
        </Alert>
      )}

      {saveNotice && !saveError && (
        <div
          role="status"
          aria-live="polite"
          className="flex items-center justify-between gap-2 rounded-xl border border-[var(--vf-success-border)] bg-[var(--vf-success-bg)] px-3.5 py-2 text-xs font-medium text-[var(--vf-success-fg)]"
        >
          <span className="flex items-center gap-2">
            <CheckCircle2 className="h-4 w-4 shrink-0" aria-hidden="true" />
            <span>{saveNotice}</span>
          </span>
          <button
            type="button"
            aria-label="Dismiss saved notice"
            onClick={() => setSaveNotice(null)}
            className="inline-flex h-6 w-6 shrink-0 cursor-pointer items-center justify-center rounded-md hover:bg-black/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}

      {saveError && (
        <Alert
          variant="error"
          title={versionConflict ? "Version conflict detected" : "Save failed"}
        >
          <div className="flex flex-wrap items-center justify-between gap-3">
            <span>{saveError}</span>
            {versionConflict && (
              <Button
                type="button"
                variant="secondary"
                size="sm"
                onClick={() => onReloadFromServer(stepIndex)}
                className="min-h-[40px]"
              >
                <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                <span>Reload latest from server</span>
              </Button>
            )}
          </div>
        </Alert>
      )}

      {/* Compact mobile 8-step indicator */}
      <div className="flex items-center justify-between gap-3 rounded-xl border border-border bg-card px-4 py-3 md:hidden">
        <div className="min-w-0">
          <p className="text-[11px] font-semibold uppercase tracking-wide text-accent">
            Step {stepIndex + 1} of {IMPLEMENTED_WIZARD_STEPS.length}
          </p>
          <p className="truncate font-display text-sm font-semibold text-foreground">
            {currentStep.title}
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-1" aria-hidden="true">
          {IMPLEMENTED_WIZARD_STEPS.map((step, idx) => (
            <span
              key={step.id}
              className={cn(
                "h-2 rounded-full transition-all",
                idx === stepIndex
                  ? "w-5 bg-primary"
                  : idx < stepIndex
                    ? "w-2 bg-accent"
                    : "w-1.5 bg-border",
              )}
            />
          ))}
        </div>
      </div>

      {/* Desktop 8-step navigation */}
      <nav aria-label="Channel setup steps" className="hidden md:block">
        <ol className="grid grid-cols-4 gap-2 xl:grid-cols-8">
          {IMPLEMENTED_WIZARD_STEPS.map((step, idx) => {
            const isCurrent = idx === stepIndex;
            const isComplete = Boolean(activeChannelId) && idx < stepIndex;
            const locked = !activeChannelId && idx > 0;
            return (
              <li key={step.id}>
                <button
                  type="button"
                  disabled={locked || isSaving}
                  aria-current={isCurrent ? "step" : undefined}
                  onClick={() => handleStepSelect(idx)}
                  className={cn(
                    "flex w-full cursor-pointer items-center gap-2 rounded-xl border px-2.5 py-2.5 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:cursor-not-allowed disabled:opacity-50",
                    isCurrent
                      ? "border-accent/55 bg-accent-surface"
                      : "border-border bg-card hover:bg-surface-secondary/70",
                  )}
                >
                  <span
                    className={cn(
                      "flex h-6 w-6 shrink-0 items-center justify-center rounded-lg text-[11px] font-bold",
                      isCurrent
                        ? "bg-primary text-primary-foreground"
                        : isComplete
                          ? "bg-[var(--vf-success-bg)] text-[var(--vf-success-fg)]"
                          : "bg-surface-secondary text-foreground-muted",
                    )}
                  >
                    {isComplete ? (
                      <Check className="h-3.5 w-3.5" aria-hidden="true" />
                    ) : (
                      step.stepNumber
                    )}
                  </span>
                  <span className="min-w-0 truncate font-display text-xs font-semibold text-foreground">
                    {step.shortTitle}
                  </span>
                </button>
              </li>
            );
          })}
        </ol>
      </nav>

      {/* Active step form */}
      {currentStep.id === "general" && (
        <GeneralStepForm
          value={formState.general}
          errors={fieldErrors}
          slugLocked={slugLocked}
          slugManuallyEdited={slugManuallyEdited}
          isCreateMode={!activeChannelId}
          disabled={isSaving || isArchived}
          onChange={(next, opts) => {
            if (opts?.manualSlug) setSlugManuallyEdited(true);
            setFormState((prev) => ({ ...prev, general: next }));
            setDirtySteps((prev) => ({ ...prev, general: true }));
            setFieldErrors({});
          }}
        />
      )}

      {currentStep.id === "audience" && (
        <AudienceStepForm
          value={formState.audience}
          errors={fieldErrors}
          disabled={isSaving || isArchived}
          onChange={(next) => {
            setFormState((prev) => ({ ...prev, audience: next }));
            setDirtySteps((prev) => ({ ...prev, audience: true }));
            setFieldErrors({});
          }}
        />
      )}

      {currentStep.id === "content" && (
        <ContentStepForm
          value={formState.content}
          errors={fieldErrors}
          nicheCatalog={nicheCatalog}
          maxChannelNiches={maxChannelNiches}
          maxCustomNiches={maxCustomNiches}
          disabled={isSaving || isArchived}
          onChange={(next) => {
            setFormState((prev) => ({ ...prev, content: next }));
            setDirtySteps((prev) => ({ ...prev, content: true }));
            setFieldErrors({});
          }}
        />
      )}

      {currentStep.id === "video_style" && (
        <VideoStyleStepForm
          value={formState.video_style}
          errors={fieldErrors}
          disabled={isSaving || isArchived}
          onChange={(next) => {
            setFormState((prev) => ({ ...prev, video_style: next }));
            setDirtySteps((prev) => ({ ...prev, video_style: true }));
            setFieldErrors({});
          }}
        />
      )}

      {currentStep.id === "automation" && (
        <AutomationStepForm
          value={formState.automation}
          errors={fieldErrors}
          disabled={isSaving || isArchived}
          onChange={(next) => {
            setFormState((prev) => ({ ...prev, automation: next }));
            setDirtySteps((prev) => ({ ...prev, automation: true }));
            setFieldErrors({});
          }}
        />
      )}

      {currentStep.id === "schedule" && (
        <ScheduleStepForm
          value={formState.schedule}
          timezone={formState.audience.timezone}
          serverSchedule={effectiveServerSchedule}
          isDirty={dirtySteps.schedule}
          errors={fieldErrors}
          disabled={isSaving || isArchived}
          onChange={(next) => {
            setFormState((prev) => ({ ...prev, schedule: next }));
            setDirtySteps((prev) => ({ ...prev, schedule: true }));
            setFieldErrors({});
          }}
        />
      )}

      {currentStep.id === "platforms" && (
        <PlatformsStepForm
          youtube={ytDraft}
          facebook={fbDraft}
          youtubeState={ytRuntimeState}
          facebookState={fbRuntimeState}
          historicalDisconnected={historicalDisconnected}
          disabled={isArchived}
          onChangeYouTube={(next) => {
            setYtDraft(next);
            setYtDirty(true);
            setYtError(null);
            setYtNotice(null);
            setYtFieldErrors({});
          }}
          onChangeFacebook={(next) => {
            setFbDraft(next);
            setFbDirty(true);
            setFbError(null);
            setFbNotice(null);
            setFbFieldErrors({});
          }}
          onStartConfigure={(platform) => {
            if (platform === "youtube") {
              setYtDraft(createInitialYouTubeDraft(formState.general.display_name));
              setYtConfigured(true);
              setYtDirty(true);
              setYtError(null);
              setYtNotice(null);
            } else {
              setFbDraft(createInitialFacebookDraft(formState.general.display_name));
              setFbConfigured(true);
              setFbDirty(true);
              setFbError(null);
              setFbNotice(null);
            }
          }}
          onSavePlatform={(platform) => void saveSinglePlatform(platform)}
          onDisconnectPlatform={(platform, reason) =>
            void handleDisconnectPlatform(platform, reason)
          }
          onReloadDestinations={() => onReloadFromServer(stepIndex)}
        />
      )}

      {currentStep.id === "review" && (
        <ReviewStepForm
          formState={formState}
          channelStatus={channelStatus}
          scheduleResponse={effectiveServerSchedule}
          destinations={effectiveServerDestinations}
          readiness={effectiveServerReadiness}
          nicheCatalog={nicheCatalog}
          disabled={isArchived || isSaving}
          onEditStep={(idx) => handleStepSelect(idx)}
          onRequestActivate={() => setActivateDialogOpen(true)}
        />
      )}

      {/* Footer navigation & save actions */}
      <div className="flex flex-col-reverse gap-2.5 rounded-2xl border border-border bg-card p-4 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex flex-col gap-2 sm:flex-row">
          {stepIndex > 0 && (
            <Button
              type="button"
              variant="secondary"
              disabled={isSaving}
              onClick={() => handleStepSelect(stepIndex - 1)}
              className="min-h-[44px]"
            >
              <ArrowLeft className="h-4 w-4" aria-hidden="true" />
              <span>Previous</span>
            </Button>
          )}
          {!isArchived && !isLastStep && (
            <Button
              type="button"
              variant="outline"
              disabled={isSaving}
              onClick={() => void handleSaveAndExit()}
              className="min-h-[44px]"
            >
              <Save className="h-4 w-4" aria-hidden="true" />
              <span>Save &amp; Exit</span>
            </Button>
          )}
        </div>

        {!isArchived && !isLastStep && (
          <Button
            type="button"
            variant="primary"
            disabled={isSaving}
            onClick={() => void handleNextOrFinish()}
            className="min-h-[44px] sm:min-w-[168px]"
          >
            {isSaving ? (
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
            ) : (
              <ArrowRight className="h-4 w-4" aria-hidden="true" />
            )}
            <span>
              {isSaving
                ? "Saving..."
                : !activeChannelId
                  ? "Create Draft & Continue"
                  : "Save & Continue"}
            </span>
          </Button>
        )}

        {!isArchived && isLastStep && activeChannelId && (
          <div className="flex flex-col gap-2 sm:flex-row">
            {channelStatus === "draft" ? (
              <>
                <Button
                  type="button"
                  variant="secondary"
                  disabled={isSaving}
                  onClick={() => void navigate(channelDetailPath(activeChannelId))}
                  className="min-h-[44px]"
                >
                  <Save className="h-4 w-4" aria-hidden="true" />
                  <span>Save as Draft</span>
                </Button>
                <Button
                  type="button"
                  variant="primary"
                  disabled={isSaving}
                  onClick={() => setActivateDialogOpen(true)}
                  className="min-h-[44px]"
                >
                  <Rocket className="h-4 w-4" aria-hidden="true" />
                  <span>Activate Channel</span>
                </Button>
              </>
            ) : (
              <Button
                type="button"
                variant="primary"
                disabled={isSaving}
                onClick={() => void navigate(channelDetailPath(activeChannelId))}
                className="min-h-[44px]"
              >
                <Check className="h-4 w-4" aria-hidden="true" />
                <span>Finish Setup</span>
              </Button>
            )}
          </div>
        )}
      </div>

      <ConfirmDialog
        open={Boolean(pendingNavigationTarget)}
        title="Discard unsaved changes?"
        description="You have unsaved edits on this step. Leaving now will discard changes made since your last save."
        confirmLabel="Discard changes"
        variant="warning"
        onCancel={() => setPendingNavigationTarget(null)}
        onConfirm={handleConfirmDiscard}
      />

      <ChannelLifecycleDialog
        pending={
          activateDialogOpen && activeChannelId
            ? {
                channelId: activeChannelId,
                channelName: formState.general.display_name || "this channel",
                version: channelVersion,
                action: "activate",
              }
            : null
        }
        isBusy={lifecycleMutation.isPending}
        onCancel={() => setActivateDialogOpen(false)}
        onConfirm={(reason) => void handleConfirmActivate(reason)}
      />
    </PageContainer>
  );
}

export function ChannelWizardPage({ api = defaultChannelsApi }: ChannelWizardPageProps) {
  const { channelId } = useParams<{ channelId: string }>();
  const { key: locationKey } = useLocation();
  const [createdDraftState, setCreatedDraftState] = useState<{
    id: string;
    newRouteKey: string;
  } | null>(null);
  const [reloadNonce, setReloadNonce] = useState(0);
  const [resumeTarget, setResumeTarget] = useState<{
    channelId: string | undefined;
    stepIndex: number;
  }>({ channelId: undefined, stepIndex: 0 });

  const isOwnNewDraft = Boolean(
    channelId && createdDraftState && channelId === createdDraftState.id,
  );
  const shouldFetchFromServer = Boolean(channelId) && !isOwnNewDraft;
  const detailQuery = useChannelDetail(shouldFetchFromServer ? channelId : undefined, api);
  const settingsQuery = useChannelSettings(channelId, shouldFetchFromServer, api);
  const scheduleQuery = useChannelSchedulePreview(channelId, shouldFetchFromServer, api);
  const destinationsQuery = useChannelDestinations(channelId, shouldFetchFromServer, api);

  if (
    shouldFetchFromServer &&
    (detailQuery.isLoading ||
      settingsQuery.isLoading ||
      scheduleQuery.isLoading ||
      destinationsQuery.isLoading)
  ) {
    return (
      <PageContainer
        title="Loading channel setup"
        description="Retrieving saved channel configuration from the server."
      >
        <div className="space-y-4" aria-busy="true">
          <Skeleton className="h-16 w-full rounded-2xl" />
          <Skeleton className="h-64 w-full rounded-2xl" />
        </div>
      </PageContainer>
    );
  }

  const loadError = detailQuery.isError
    ? detailQuery.error
    : settingsQuery.isError
      ? settingsQuery.error
      : scheduleQuery.isError
        ? scheduleQuery.error
        : destinationsQuery.isError
          ? destinationsQuery.error
          : null;

  if (shouldFetchFromServer && loadError && !isAuthFailureError(loadError)) {
    return (
      <PageContainer title="Channel unavailable" description="Return to your channels directory.">
        <Alert variant="error" title="Could not load channel for editing">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <span>{formatChannelMutationError(loadError)}</span>
            <Link
              to={ROUTES.CHANNELS}
              className="inline-flex min-h-[40px] items-center rounded-lg border border-border bg-card px-3 text-xs font-medium text-foreground"
            >
              Back to Channels
            </Link>
          </div>
        </Alert>
      </PageContainer>
    );
  }

  // Keep workspace mounted seamlessly during `/channels/new` -> `/channels/:id/edit` replace,
  // while forcing a fresh clean workspace if navigating to `/channels/new` again later.
  const workspaceKey = isOwnNewDraft
    ? `new:${createdDraftState!.newRouteKey}:${reloadNonce}`
    : !channelId
      ? `new:${locationKey}:${reloadNonce}`
      : `edit:${channelId}:${reloadNonce}`;
  const effectiveInitialStepIndex =
    resumeTarget.channelId === channelId ? resumeTarget.stepIndex : 0;

  return (
    <ChannelWizardWorkspace
      key={workspaceKey}
      api={api}
      initialChannel={shouldFetchFromServer ? (detailQuery.data ?? null) : null}
      initialSettings={shouldFetchFromServer ? (settingsQuery.data ?? null) : null}
      initialSchedule={shouldFetchFromServer ? (scheduleQuery.data ?? null) : null}
      initialDestinations={shouldFetchFromServer ? (destinationsQuery.data?.items ?? []) : []}
      initialReadiness={
        shouldFetchFromServer
          ? (settingsQuery.data?.execution_readiness ??
            scheduleQuery.data?.execution_readiness ??
            null)
          : null
      }
      initialStepIndex={effectiveInitialStepIndex}
      onDraftCreated={(id) => {
        setCreatedDraftState({ id, newRouteKey: locationKey });
      }}
      onReloadFromServer={(currentIdx) => {
        setResumeTarget({ channelId, stepIndex: currentIdx });
        if (isOwnNewDraft) {
          setCreatedDraftState(null);
          setReloadNonce((n) => n + 1);
          return;
        }
        void Promise.all([
          detailQuery.refetch(),
          settingsQuery.refetch(),
          scheduleQuery.refetch(),
          destinationsQuery.refetch(),
        ]).then(() => {
          setReloadNonce((n) => n + 1);
        });
      }}
    />
  );
}

export default ChannelWizardPage;
