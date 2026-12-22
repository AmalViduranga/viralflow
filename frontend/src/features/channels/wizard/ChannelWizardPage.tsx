import { ArrowLeft, ArrowRight, Check, Loader2, RefreshCw, Save } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router";

import { channelDetailPath, channelEditPath, ROUTES } from "@/app/routes";
import { PageContainer } from "@/components/layout/PageContainer";
import { Alert, Badge, Button, ConfirmDialog, Skeleton } from "@/components/ui";
import { formatChannelMutationError } from "@/features/channels/channelFormatters";
import {
  useChannelDetail,
  useChannelSettings,
  useCreateChannelMutation,
  useNicheCatalog,
  useUpdateChannelMutation,
  useUpdateChannelSettingsMutation,
} from "@/features/channels/useChannels";
import { AudienceStepForm } from "@/features/channels/wizard/AudienceStepForm";
import { ContentStepForm } from "@/features/channels/wizard/ContentStepForm";
import { GeneralStepForm } from "@/features/channels/wizard/GeneralStepForm";
import { VideoStyleStepForm } from "@/features/channels/wizard/VideoStyleStepForm";
import {
  type ActiveWizardStepId,
  type ChannelWizardFormState,
  type FieldErrorMap,
  hydrateWizardStateFromServer,
  IMPLEMENTED_WIZARD_STEPS,
  INITIAL_WIZARD_STATE,
  validateAudienceStep,
  validateContentStep,
  validateGeneralStep,
  validateVideoStyleStep,
} from "@/features/channels/wizard/wizardConfig";
import { useSensitivePwaLock } from "@/hooks/usePwa";
import { cn } from "@/lib/cn";
import { isApiError, isAuthFailureError } from "@/services/apiError";
import { channelsApi as defaultChannelsApi, type ChannelsApiClient } from "@/services/channelsApi";
import type {
  ChannelBrandingConfig,
  ChannelDetail,
  ChannelSettingsSummary,
  UpdateChannelRequest,
  UpdateChannelSettingsRequest,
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

interface WizardWorkspaceProps {
  readonly api: ChannelsApiClient;
  readonly initialChannel: ChannelDetail | null;
  readonly initialSettings: ChannelSettingsSummary | null;
  readonly initialStepIndex: number;
  readonly onDraftCreated: (channelId: string) => void;
  readonly onReloadFromServer: (currentStepIndex: number) => void;
}

function ChannelWizardWorkspace({
  api,
  initialChannel,
  initialSettings,
  initialStepIndex,
  onDraftCreated,
  onReloadFromServer,
}: WizardWorkspaceProps) {
  const navigate = useNavigate();
  const nicheCatalogQuery = useNicheCatalog(api);
  const createMutation = useCreateChannelMutation(api);
  const updateChannelMutation = useUpdateChannelMutation(api);
  const updateSettingsMutation = useUpdateChannelSettingsMutation(api);

  const [activeChannelId, setActiveChannelId] = useState<string | null>(initialChannel?.id ?? null);
  const [channelVersion, setChannelVersion] = useState<number>(initialChannel?.version ?? 1);
  const [settingsVersion, setSettingsVersion] = useState<number>(
    initialSettings?.version ?? initialChannel?.settings?.version ?? 1,
  );
  const [channelStatus, setChannelStatus] = useState<ChannelDetail["status"]>(
    initialChannel?.status ?? "draft",
  );
  const [activatedAt, setActivatedAt] = useState<string | null>(
    initialChannel?.activated_at ?? null,
  );

  const [stepIndex, setStepIndex] = useState(initialStepIndex);
  const [formState, setFormState] = useState<ChannelWizardFormState>(() =>
    initialChannel
      ? hydrateWizardStateFromServer(initialChannel, initialSettings ?? initialChannel.settings)
      : INITIAL_WIZARD_STATE,
  );
  const [slugManuallyEdited, setSlugManuallyEdited] = useState<boolean>(Boolean(initialChannel));
  const [dirtySteps, setDirtySteps] = useState<Record<ActiveWizardStepId, boolean>>({
    general: false,
    audience: false,
    content: false,
    video_style: false,
  });
  const [fieldErrors, setFieldErrors] = useState<FieldErrorMap>({});
  const [saveError, setSaveError] = useState<string | null>(null);
  const [versionConflict, setVersionConflict] = useState(false);
  const [saveNotice, setSaveNotice] = useState<string | null>(null);
  const [pendingNavigationTarget, setPendingNavigationTarget] = useState<
    { type: "exit" } | { type: "step"; index: number } | null
  >(null);

  const savingRef = useRef(false);

  const currentStep = IMPLEMENTED_WIZARD_STEPS[stepIndex]!;
  const isArchived = channelStatus === "archived";
  const slugLocked = channelStatus !== "draft" || activatedAt !== null;
  const isDirty = Object.values(dirtySteps).some(Boolean);
  const isSaving =
    createMutation.isPending || updateChannelMutation.isPending || updateSettingsMutation.isPending;

  // Protect dirty forms and active saves from PWA Service Worker update reloads.
  useSensitivePwaLock(isDirty || isSaving);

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
    }
  }

  async function saveCurrentStep(): Promise<string | null> {
    if (savingRef.current || isArchived) {
      return null;
    }

    setSaveError(null);
    setSaveNotice(null);
    setVersionConflict(false);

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
          // Keep workspace mounted while replacing URL so Back/Next edits the draft cleanly.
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
        return updated.id;
      }

      if (!activeChannelId) {
        setSaveError("Complete and save General settings before configuring later steps.");
        return null;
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
      } else {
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
      }

      const savedSettings = await updateSettingsMutation.mutateAsync({
        channelId: activeChannelId,
        payload: settingsPayload,
      });
      setSettingsVersion(savedSettings.version);
      setDirtySteps((prev) => ({ ...prev, [currentStep.id]: false }));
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
      setStepIndex((prev) => prev + 1);
      setSaveNotice("Changes saved.");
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

  function handleRequestExit() {
    if (isDirty) {
      setPendingNavigationTarget({ type: "exit" });
      return;
    }
    void navigate(activeChannelId ? channelDetailPath(activeChannelId) : ROUTES.CHANNELS);
  }

  function handleStepSelect(targetIndex: number) {
    if (targetIndex === stepIndex || isSaving) return;
    if (!activeChannelId && targetIndex > 0) {
      return;
    }
    if (dirtySteps[currentStep.id]) {
      setPendingNavigationTarget({ type: "step", index: targetIndex });
      return;
    }
    setFieldErrors({});
    setSaveError(null);
    setSaveNotice(null);
    setStepIndex(targetIndex);
  }

  function handleConfirmDiscard() {
    const target = pendingNavigationTarget;
    setPendingNavigationTarget(null);
    if (!target) return;
    if (target.type === "exit") {
      void navigate(activeChannelId ? channelDetailPath(activeChannelId) : ROUTES.CHANNELS);
    } else {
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

  return (
    <PageContainer
      title={pageTitle}
      description="Configure identity, audience localization, editorial content, and short-form video style. Each saved step persists directly to your workspace."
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
        <Alert variant="success" title="Saved">
          {saveNotice}
        </Alert>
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

      {/* Compact mobile step indicator */}
      <div className="flex items-center justify-between rounded-xl border border-border bg-card px-4 py-3 md:hidden">
        <div>
          <p className="text-[11px] font-semibold uppercase tracking-wide text-accent">
            Step {stepIndex + 1} of {IMPLEMENTED_WIZARD_STEPS.length}
          </p>
          <p className="font-display text-sm font-semibold text-foreground">{currentStep.title}</p>
        </div>
        <div className="flex items-center gap-1.5" aria-hidden="true">
          {IMPLEMENTED_WIZARD_STEPS.map((step, idx) => (
            <span
              key={step.id}
              className={cn(
                "h-2 rounded-full transition-all",
                idx === stepIndex
                  ? "w-6 bg-primary"
                  : idx < stepIndex
                    ? "w-2 bg-accent"
                    : "w-2 bg-border",
              )}
            />
          ))}
        </div>
      </div>

      {/* Desktop step navigation (active implemented steps 1-4 only) */}
      <nav aria-label="Channel setup steps" className="hidden md:block">
        <ol className="grid grid-cols-4 gap-3">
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
                    "flex w-full cursor-pointer items-center gap-3 rounded-2xl border p-3.5 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:cursor-not-allowed disabled:opacity-50",
                    isCurrent
                      ? "border-accent/50 bg-accent-surface"
                      : "border-border bg-card hover:bg-surface-secondary/70",
                  )}
                >
                  <span
                    className={cn(
                      "flex h-8 w-8 shrink-0 items-center justify-center rounded-xl text-xs font-bold",
                      isCurrent
                        ? "bg-primary text-primary-foreground"
                        : isComplete
                          ? "bg-[var(--vf-success-bg)] text-[var(--vf-success-fg)]"
                          : "bg-surface-secondary text-foreground-muted",
                    )}
                  >
                    {isComplete ? (
                      <Check className="h-4 w-4" aria-hidden="true" />
                    ) : (
                      step.stepNumber
                    )}
                  </span>
                  <div className="min-w-0">
                    <p className="truncate font-display text-sm font-semibold text-foreground">
                      {step.title}
                    </p>
                    <p className="truncate text-[11px] text-foreground-muted">{step.description}</p>
                  </div>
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
          {!isArchived && (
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

        {!isArchived && (
          <Button
            type="button"
            variant="primary"
            disabled={isSaving}
            onClick={() => void handleNextOrFinish()}
            className="min-h-[44px] sm:min-w-[168px]"
          >
            {isSaving ? (
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
            ) : !isLastStep ? (
              <ArrowRight className="h-4 w-4" aria-hidden="true" />
            ) : (
              <Check className="h-4 w-4" aria-hidden="true" />
            )}
            <span>
              {isSaving
                ? "Saving..."
                : !activeChannelId
                  ? "Create Draft & Continue"
                  : isLastStep
                    ? "Save & Finish"
                    : "Save & Continue"}
            </span>
          </Button>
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
    </PageContainer>
  );
}

export function ChannelWizardPage({ api = defaultChannelsApi }: ChannelWizardPageProps) {
  const { channelId } = useParams<{ channelId: string }>();
  const [createdDraftId, setCreatedDraftId] = useState<string | null>(null);
  const [reloadNonce, setReloadNonce] = useState(0);
  const [resumeStepIndex, setResumeStepIndex] = useState(0);

  const isOwnNewDraft = Boolean(channelId && createdDraftId && channelId === createdDraftId);
  const shouldFetchFromServer = Boolean(channelId) && !isOwnNewDraft;
  const detailQuery = useChannelDetail(shouldFetchFromServer ? channelId : undefined, api);
  const settingsQuery = useChannelSettings(channelId, shouldFetchFromServer, api);

  if (shouldFetchFromServer && (detailQuery.isLoading || settingsQuery.isLoading)) {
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

  const workspaceKey =
    !channelId || isOwnNewDraft ? `new:${reloadNonce}` : `edit:${channelId}:${reloadNonce}`;

  return (
    <ChannelWizardWorkspace
      key={workspaceKey}
      api={api}
      initialChannel={shouldFetchFromServer ? (detailQuery.data ?? null) : null}
      initialSettings={shouldFetchFromServer ? (settingsQuery.data ?? null) : null}
      initialStepIndex={resumeStepIndex}
      onDraftCreated={(id) => {
        setCreatedDraftId(id);
      }}
      onReloadFromServer={(currentIdx) => {
        setResumeStepIndex(currentIdx);
        if (isOwnNewDraft) {
          setCreatedDraftId(null);
          setReloadNonce((n) => n + 1);
          return;
        }
        void Promise.all([detailQuery.refetch(), settingsQuery.refetch()]).then(() => {
          setReloadNonce((n) => n + 1);
        });
      }}
    />
  );
}

export default ChannelWizardPage;
