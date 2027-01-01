import { useState, useEffect, useCallback } from 'react';
import { StepperContainer } from '../ui/Stepper';
import type { StepDefinition, StepStatus } from '../ui/Stepper';
import type {
  AgentImportPreview,
  ConflictMode,
  ImportResponse,
} from '../../types/import';
import { apiService } from '../../services/api';
import type { ServiceOptionLike } from '../../utils/serviceLifecycle';
import AgentStepUpload from './steps/AgentStepUpload';
import AgentStepDeps from './steps/AgentStepDeps';
import AgentStepConflicts from './steps/AgentStepConflicts';
import AgentStepReview from './steps/AgentStepReview';
import AgentStepResult from './steps/AgentStepResult';
import Modal from '../ui/Modal';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';
import { siloSelectionPayload } from '../../utils/agentImportSilos';

interface Props {
  appId: number;
  isOpen: boolean;
  onClose: () => void;
  /** `keepOpen`: the result has warnings to read, so the dialog must stay. */
  onImportComplete: (keepOpen: boolean) => void;
}

function AgentImportStepper({
  appId,
  isOpen,
  onClose,
  onImportComplete,
}: Readonly<Props>) {
  const { t } = useTranslation('common');
  const navigate = useNavigate();

  const steps: StepDefinition[] = [
    { id: 'upload', label: t('importModal.agentSteps.upload') },
    { id: 'deps', label: t('importModal.agentSteps.dependencies') },
    {
      id: 'conflicts',
      label: t('importModal.agentSteps.conflicts'),
      optional: true,
    },
    { id: 'review', label: t('importModal.agentSteps.review') },
    { id: 'result', label: t('importModal.agentSteps.result') },
  ];

  // Step state
  const [currentStep, setCurrentStep] = useState(0);
  const [stepStatuses, setStepStatuses] = useState<
    Record<string, StepStatus>
  >({});

  // Step 1: Upload
  const [file, setFile] = useState<File | null>(null);
  const [preview, setPreview] =
    useState<AgentImportPreview | null>(null);
  const [isValidating, setIsValidating] = useState(false);
  const [validationError, setValidationError] = useState<
    string | null
  >(null);

  // Step 2: Dependencies
  const [useExistingAIService, setUseExistingAIService] =
    useState(false);
  const [selectedAIServiceId, setSelectedAIServiceId] =
    useState<number | null>(null);
  const [availableAIServices, setAvailableAIServices] = useState<
    ServiceOptionLike[]
  >([]);
  const [importBundledSilo, setImportBundledSilo] = useState(true);
  const [siloSelection, setSiloSelection] = useState<Record<number, number>>({});
  const [appSilos, setAppSilos] = useState<Array<{ silo_id: number; name: string }>>([]);
  const [appSilosFailed, setAppSilosFailed] = useState(false);
  const [importBundledOutputParser, setImportBundledOutputParser] =
    useState(true);
  const [importBundledMCPConfigs, setImportBundledMCPConfigs] =
    useState(true);
  const [importBundledA2AConnections, setImportBundledA2AConnections] =
    useState(true);
  const [importBundledAgentTools, setImportBundledAgentTools] =
    useState(true);

  // Step 3: Conflicts
  const [conflictMode, setConflictMode] =
    useState<ConflictMode>('fail');
  const [newName, setNewName] = useState('');

  // Step 5: Result
  const [importResult, setImportResult] =
    useState<ImportResponse | null>(null);
  const [isImporting, setIsImporting] = useState(false);
  const [importError, setImportError] = useState<string | null>(
    null
  );

  // Load available AI services on open
  useEffect(() => {
    if (!isOpen) return;

    const loadAIServices = async () => {
      try {
        const services = await apiService.getAIServices(appId);
        if (Array.isArray(services)) {
          setAvailableAIServices(
            services as ServiceOptionLike[]
          );
        }
      } catch {
        // Non-critical - user can still import bundled
      }
    };

    void loadAIServices();
  }, [isOpen, appId]);

  // The silos of the App are offered for the silos of the file that are missing.
  const hasFileSilos = !!preview && preview.silos.length > 0;
  useEffect(() => {
    if (!isOpen || !hasFileSilos) return;
    setAppSilosFailed(false);
    apiService
      .getSilos(appId)
      .then((silos) => setAppSilos(silos ?? []))
      .catch(() => setAppSilosFailed(true));
  }, [isOpen, appId, hasFileSilos]);

  const handleSiloSelection = useCallback((index: number, siloId: number | null) => {
    setSiloSelection((previous) => {
      const next = { ...previous };
      if (siloId === null) delete next[index];
      else next[index] = siloId;
      return next;
    });
  }, []);

  const handleFileSelect = useCallback(
    async (selectedFile: File) => {
      setFile(selectedFile);
      setPreview(null);
      // Every choice was made about the previous file.
      setUseExistingAIService(false);
      setSelectedAIServiceId(null);
      setImportBundledSilo(true);
      setSiloSelection({});
      setImportBundledOutputParser(true);
      setImportBundledMCPConfigs(true);
      setImportBundledA2AConnections(true);
      setImportBundledAgentTools(true);
      setConflictMode('fail');
      setNewName('');
      setImportResult(null);
      setImportError(null);
      setStepStatuses({});
      setValidationError(null);
      setIsValidating(true);

      try {
        const result = await apiService.previewAgentImport(
          appId,
          selectedFile
        );
        setPreview(result);

        // Pre-fill conflict name if there's a conflict
        if (result.agent.has_conflict) {
          setNewName(
            `${result.agent.component_name} (imported)`
          );
        }

        // If no bundled AI service, force "use existing"
        if (!result.ai_service) {
          setUseExistingAIService(true);
        }
      } catch (err: unknown) {
        setValidationError(
          err instanceof Error
            ? err.message
            : t('importModal.agentUpload.validationFailed')
        );
      } finally {
        setIsValidating(false);
      }
    },
    [appId, t]
  );

  const isNextDisabled = (): boolean => {
    switch (currentStep) {
      case 0: // Upload
        return !preview || isValidating;
      case 1: // Dependencies
        if (useExistingAIService && !selectedAIServiceId) {
          return true;
        }
        if (
          !preview?.ai_service &&
          !selectedAIServiceId
        ) {
          return true;
        }
        return false;
      case 2: // Conflicts
        if (
          conflictMode === 'rename' &&
          !newName.trim()
        ) {
          return true;
        }
        return false;
      case 3: // Review (confirm button)
        return false;
      default:
        return false;
    }
  };

  const handleNext = async () => {
    if (currentStep === 2 && !preview?.agent.has_conflict) {
      // Auto-skip conflicts step
      setStepStatuses((prev) => ({
        ...prev,
        conflicts: 'skipped',
      }));
      setCurrentStep(3);
      return;
    }

    if (currentStep === 3) {
      // Confirm Import -> execute
      await executeImport();
      return;
    }

    setCurrentStep((prev) => prev + 1);
  };

  const handleBack = () => {
    if (currentStep === 3 && !preview?.agent.has_conflict) {
      // Skip back over auto-skipped conflicts step
      setCurrentStep(1);
      return;
    }
    setCurrentStep((prev) => Math.max(0, prev - 1));
  };

  const executeImport = async () => {
    if (!file) return;

    setCurrentStep(4);
    setIsImporting(true);
    setImportError(null);
    setImportResult(null);

    try {
      const result = await apiService.importAgentWithOptions(
        appId,
        file,
        {
          conflictMode,
          newName:
            conflictMode === 'rename' ? newName : undefined,
          selectedAIServiceId:
            useExistingAIService
              ? selectedAIServiceId ?? undefined
              : undefined,
          importBundledSilo,
          importBundledOutputParser,
          importBundledMCPConfigs,
          importBundledA2AConnections,
          importBundledAgentTools,
          siloSelection: siloSelectionPayload(preview?.silos ?? [], importBundledSilo, siloSelection),
        }
      );
      setImportResult(result);
      if (result.success) {
        setStepStatuses((prev) => ({
          ...prev,
          result: 'completed',
        }));
        onImportComplete((result.summary?.warnings?.length ?? 0) > 0);
      } else {
        setStepStatuses((prev) => ({
          ...prev,
          result: 'error',
        }));
      }
    } catch (err: unknown) {
      setImportError(
        err instanceof Error
          ? err.message
          : t('importModal.errors.importFailed')
      );
      setStepStatuses((prev) => ({
        ...prev,
        result: 'error',
      }));
    } finally {
      setIsImporting(false);
    }
  };

  const handleRetry = () => {
    setImportResult(null);
    setImportError(null);
    setStepStatuses((prev) => {
      const next = { ...prev };
      delete next.result;
      return next;
    });
    setCurrentStep(3); // Go back to review step
  };

  const handleViewAgent = () => {
    onClose();
    const agentId = importResult?.summary?.component_id;
    if (agentId) navigate(`/apps/${appId}/agents/${agentId}`);
  };

  const handleStepClick = (stepIndex: number) => {
    if (stepIndex < currentStep && currentStep < 4) {
      setCurrentStep(stepIndex);
    }
  };

  if (!isOpen) return null;

  const isFinalStep = currentStep === 4;

  return (
    <Modal
      isOpen={isOpen}
      onClose={onClose}
      title={t('importModal.title', {
        component: t('importModal.agentUpload.components.agent'),
      })}
      size="medium"
    >
      <StepperContainer
        steps={steps}
        currentStep={currentStep}
        stepStatuses={stepStatuses}
        onStepClick={handleStepClick}
        onNext={handleNext}
        onBack={handleBack}
        onCancel={onClose}
        nextDisabled={isNextDisabled()}
        isSubmitting={isImporting}
        showBack={!isFinalStep}
        showNext={!isFinalStep}
        nextLabel={
          currentStep === 3
            ? t('importModal.actions.confirmImport')
            : t('importModal.actions.next')
        }
        backLabel={t('importModal.actions.back')}
        cancelLabel={
          isFinalStep
            ? t('importModal.actions.close')
            : t('importModal.actions.cancel')
        }
        submittingLabel={t('importModal.agentResult.importing')}
      >
        {currentStep === 0 && (
          <AgentStepUpload
            file={file}
            onFileSelect={handleFileSelect}
            preview={preview}
            isValidating={isValidating}
            validationError={validationError}
          />
        )}
        {currentStep === 1 && preview && (
          <AgentStepDeps
            preview={preview}
            useExistingAIService={useExistingAIService}
            onUseExistingAIServiceChange={
              setUseExistingAIService
            }
            selectedAIServiceId={selectedAIServiceId}
            onSelectedAIServiceIdChange={
              setSelectedAIServiceId
            }
            availableAIServices={availableAIServices}
            siloChoices={{
              importBundled: importBundledSilo,
              onImportBundledChange: setImportBundledSilo,
              selection: siloSelection,
              onSelectionChange: handleSiloSelection,
              appSilos,
              appSilosFailed,
            }}
            importBundledOutputParser={
              importBundledOutputParser
            }
            onImportBundledOutputParserChange={
              setImportBundledOutputParser
            }
            importBundledMCPConfigs={
              importBundledMCPConfigs
            }
            onImportBundledMCPConfigsChange={
              setImportBundledMCPConfigs
            }
            importBundledA2AConnections={
              importBundledA2AConnections
            }
            onImportBundledA2AConnectionsChange={
              setImportBundledA2AConnections
            }
            importBundledAgentTools={
              importBundledAgentTools
            }
            onImportBundledAgentToolsChange={
              setImportBundledAgentTools
            }
          />
        )}
        {currentStep === 2 && preview && (
          <AgentStepConflicts
            preview={preview}
            conflictMode={conflictMode}
            onConflictModeChange={setConflictMode}
            newName={newName}
            onNewNameChange={setNewName}
          />
        )}
        {currentStep === 3 && preview && (
          <AgentStepReview
            preview={preview}
            conflictMode={conflictMode}
            newName={newName}
            useExistingAIService={useExistingAIService}
            selectedAIServiceId={selectedAIServiceId}
            availableAIServices={availableAIServices}
            importBundledSilo={importBundledSilo}
            siloSelection={siloSelection}
            appSilos={appSilos}
            importBundledOutputParser={
              importBundledOutputParser
            }
            importBundledMCPConfigs={
              importBundledMCPConfigs
            }
            importBundledA2AConnections={
              importBundledA2AConnections
            }
            importBundledAgentTools={
              importBundledAgentTools
            }
          />
        )}
        {currentStep === 4 && (
          <AgentStepResult
            result={importResult}
            isImporting={isImporting}
            importError={importError}
            onClose={onClose}
            onViewAgent={handleViewAgent}
            onRetry={handleRetry}
          />
        )}
      </StepperContainer>
    </Modal>
  );
}

export default AgentImportStepper;
