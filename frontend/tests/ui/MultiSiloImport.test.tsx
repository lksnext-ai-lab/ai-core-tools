import { renderHook, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { I18nextProvider } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import AgentImportStepper from '../../src/components/import/AgentImportStepper';
import AppImportStepper from '../../src/components/import/AppImportStepper';
import ExportWarningsAlert from '../../src/components/ExportWarningsAlert';
import AgentStepResult from '../../src/components/import/steps/AgentStepResult';
import AppStepResult from '../../src/components/import/steps/AppStepResult';
import AppsPage from '../../src/pages/AppsPage';
import { useSiloSearch } from '../../src/hooks/useSiloSearch';
import i18n from '../../src/i18n';
import { readExportWarnings } from '../../src/utils/exportWarnings';
import { apiMock } from './apiMock';
import { renderWithProviders, tr } from './testUtils';

vi.mock('../../src/contexts/UserContext', () => ({ useUser: () => ({ user: { is_editor: true } }) }));

const component = (componentType: string, name: string, over: Record<string, unknown> = {}) => ({
  component_type: componentType,
  component_name: name,
  bundled: true,
  has_conflict: false,
  existing_id: null,
  warnings: [],
  needs_api_key: false,
  provider: null,
  ...over,
});

const AGENT_PREVIEW = {
  valid: true,
  export_version: '2',
  agent: component('agent', 'Helper'),
  ai_service: component('ai_service', 'Model'),
  silos: [
    {
      index: 0,
      name: 'Handbook',
      bundled: true,
      resolved_id: null,
      can_get_files: true,
      dependencies: [component('embedding_service', 'Embedder', { warnings: ['API key needed'] })],
    },
    { index: 1, name: 'Wiki', bundled: false, resolved_id: 41, can_get_files: null, dependencies: [] },
    { index: 2, name: 'Legal', bundled: false, resolved_id: null, can_get_files: null, dependencies: [] },
  ],
  output_parser: null,
  mcp_configs: [],
  a2a_connections: [],
  agent_tools: [],
  dependencies: [],
  global_warnings: [],
  requires_ai_service_selection: false,
};

const exportFile = () => new File(['{}'], 'agent.json', { type: 'application/json' });
const next = () => screen.getByRole('button', { name: tr('importModal.actions.next') });
const confirm = () => screen.getByRole('button', { name: tr('importModal.actions.confirmImport') });
const replacement = () =>
  screen.getByRole('combobox', {
    name: tr('importModal.agentDependencies.replaceSilo', { name: 'Legal' }),
  });

async function openDependencies({
  preview = AGENT_PREVIEW as unknown,
  silos = [{ silo_id: 40, name: 'Local docs' }],
} = {}) {
  apiMock.getAIServices.mockResolvedValue([] as never);
  apiMock.previewAgentImport.mockResolvedValue(preview as never);
  apiMock.getSilos.mockResolvedValue(silos as never);
  apiMock.importAgentWithOptions.mockResolvedValue({
    success: true,
    message: 'Imported',
    summary: {
      component_type: 'agent',
      component_id: 12,
      component_name: 'Helper',
      mode: 'fail',
      created: true,
      warnings: ['Silo "Legal" was not attached'],
    },
  } as never);
  const onImportComplete = vi.fn();
  const view = renderWithProviders(
    <AgentImportStepper appId={7} isOpen onClose={() => {}} onImportComplete={onImportComplete} />,
  );
  await view.user.upload(
    screen.getByLabelText(tr('importModal.agentUpload.selectExportFile')),
    exportFile(),
  );
  await waitFor(() => expect(next()).toBeEnabled());
  await view.user.click(next());
  return { ...view, onImportComplete };
}

type User = Awaited<ReturnType<typeof openDependencies>>['user'];

/** From the dependencies step to the review step (the conflicts step has nothing to ask). */
async function goToReview(user: User) {
  await user.click(next());
  await user.click(next());
  await screen.findByRole('button', { name: tr('importModal.actions.confirmImport') });
}

describe('agent import wizard with several silos', () => {
  it('shows every silo of the file with its state and offers silos for the missing one only', async () => {
    await openDependencies();

    for (const [name, state] of [['Handbook', 'bundled'], ['Wiki', 'found'], ['Legal', 'missing']]) {
      const item = screen.getByText(name, { selector: 'span' }).closest('li') as HTMLElement;
      expect(
        within(item).getByText(tr(`importModal.agentDependencies.siloState.${state}`)),
      ).toBeInTheDocument();
    }
    expect(screen.getByText('API key needed')).toBeInTheDocument();
    expect(await screen.findByRole('option', { name: 'Local docs' })).toBeInTheDocument();
    expect(screen.getAllByRole('combobox')).toHaveLength(1);
  });

  it('sends the silo chosen for the unresolved one', async () => {
    const { user, onImportComplete } = await openDependencies();
    await screen.findByRole('option', { name: 'Local docs' });

    await user.selectOptions(replacement(), '40');
    await goToReview(user);
    expect(screen.queryByText(tr('importModal.agentReview.skippedSilos', { names: 'Legal' }))).toBeNull();
    await user.click(confirm());

    await waitFor(() => expect(apiMock.importAgentWithOptions).toHaveBeenCalledTimes(1));
    expect(apiMock.importAgentWithOptions.mock.calls[0][2]).toMatchObject({
      importBundledSilo: true,
      siloSelection: [{ index: 2, siloId: 40 }],
    });
    // The result has warnings to read: the dialog is told to stay.
    await waitFor(() => expect(onImportComplete).toHaveBeenCalledWith(true));
  });

  it('warns before importing that an unresolved silo will be left out', async () => {
    const { user } = await openDependencies();
    await goToReview(user);

    expect(
      screen.getByText(tr('importModal.agentReview.skippedSilos', { names: 'Legal' })),
    ).toBeInTheDocument();
    await user.click(confirm());

    await waitFor(() => expect(apiMock.importAgentWithOptions).toHaveBeenCalledTimes(1));
    expect(apiMock.importAgentWithOptions.mock.calls[0][2]).toMatchObject({ siloSelection: [] });
  });

  it('treats a bundled silo as found or missing when the bundle is not imported', async () => {
    const { user } = await openDependencies();

    await user.click(
      screen.getByRole('checkbox', { name: tr('importModal.agentDependencies.importBundledSilos') }),
    );

    expect(
      screen.getByRole('combobox', {
        name: tr('importModal.agentDependencies.replaceSilo', { name: 'Handbook' }),
      }),
    ).toBeInTheDocument();
    expect(screen.queryByText('API key needed')).not.toBeInTheDocument();
  });
});

const checkbox = (key: string) => screen.getByRole('checkbox', { name: tr(key) });
const back = () => screen.getByRole('button', { name: tr('importModal.actions.back') });

describe('agent import wizard: choices and focus', () => {
  it('does not send a silo chosen for one that is no longer missing', async () => {
    const { user } = await openDependencies();
    await screen.findByRole('option', { name: 'Local docs' });
    await user.click(checkbox('importModal.agentDependencies.importBundledSilos'));
    await user.selectOptions(
      screen.getByRole('combobox', {
        name: tr('importModal.agentDependencies.replaceSilo', { name: 'Handbook' }),
      }),
      '40',
    );
    await user.click(checkbox('importModal.agentDependencies.importBundledSilos'));
    await goToReview(user);
    await user.click(confirm());

    await waitFor(() => expect(apiMock.importAgentWithOptions).toHaveBeenCalledTimes(1));
    expect(apiMock.importAgentWithOptions.mock.calls[0][2]).toMatchObject({
      importBundledSilo: true,
      siloSelection: [],
    });
  });

  it('starts over with the choices when another file is picked', async () => {
    const { user } = await openDependencies();
    await screen.findByRole('option', { name: 'Local docs' });
    await user.selectOptions(replacement(), '40');
    await user.click(checkbox('importModal.agentDependencies.importBundledSilos'));
    await user.click(
      screen.getByRole('radio', { name: tr('importModal.agentDependencies.useExistingAIService') }),
    );

    await user.click(back());
    await user.upload(
      screen.getByLabelText(tr('importModal.agentUpload.selectExportFile')),
      new File(['{"a": 1}'], 'other.json', { type: 'application/json' }),
    );
    await waitFor(() => expect(next()).toBeEnabled());
    await user.click(next());

    expect(checkbox('importModal.agentDependencies.importBundledSilos')).toBeChecked();
    expect(replacement()).toHaveValue('');
    await goToReview(user);
    await user.click(confirm());

    await waitFor(() => expect(apiMock.importAgentWithOptions).toHaveBeenCalledTimes(1));
    expect(apiMock.importAgentWithOptions.mock.calls[0][2]).toMatchObject({
      importBundledSilo: true,
      selectedAIServiceId: undefined,
      siloSelection: [],
    });
  });

  it('tells apart silos that share a name', async () => {
    const { user } = await openDependencies({
      preview: {
        ...AGENT_PREVIEW,
        silos: [2, 3].map((index) => ({
          index: index - 2,
          name: 'Legal',
          bundled: false,
          resolved_id: null,
          can_get_files: null,
          dependencies: [],
        })),
      },
      silos: [
        { silo_id: 40, name: 'Local docs' },
        { silo_id: 41, name: 'Local docs' },
      ],
    });

    expect(await screen.findAllByRole('option', { name: 'Local docs (#41)' })).toHaveLength(2);
    await user.selectOptions(
      screen.getByRole('combobox', {
        name: tr('importModal.agentDependencies.replaceSilo', { name: 'Legal (#2)' }),
      }),
      '41',
    );
    await goToReview(user);

    expect(
      screen.getByText(tr('importModal.agentReview.skippedSilos', { names: 'Legal (#1)' })),
    ).toBeInTheDocument();
    expect(
      screen.getByText(tr('importModal.agentReview.actions.useExisting', { name: 'Local docs (#41)' })),
    ).toBeInTheDocument();
  });

  it('names the completed steps and marks the current one', async () => {
    await openDependencies();

    const completed = screen.getByRole('button', {
      name: tr('stepper.completed', { number: 1, label: tr('importModal.agentSteps.upload') }),
    });
    expect(completed).not.toHaveAttribute('aria-current');
    expect(screen.getByRole('button', { name: '2' })).toHaveAttribute('aria-current', 'step');
  });

  it('shows the warning about "save files" in the result', () => {
    const warning = "'Save files' was turned off for silo 'Legal' of agent 'Helper'.";
    const result = {
      success: true,
      message: 'Imported',
      summary: { component_type: 'agent', component_id: 4, component_name: 'Helper', mode: 'fail', created: true,
        warnings: [warning], next_steps: [] },
    };
    renderWithProviders(
      <AgentStepResult
        result={result as never}
        isImporting={false}
        importError={null}
        onClose={() => {}}
        onViewAgent={() => {}}
        onRetry={() => {}}
      />,
    );

    expect(screen.getByText(warning)).toBeVisible();
  });

  it('moves the focus to the title of the result', async () => {
    const { user } = await openDependencies();
    await goToReview(user);
    await user.click(confirm());

    await waitFor(() =>
      expect(screen.getByRole('heading', { name: tr('importModal.result.success') })).toHaveFocus(),
    );
  });
});

describe('full App import result', () => {
  const summary = {
    app_name: 'Demo',
    app_id: 9,
    total_components: 1,
    components_imported: {},
    components_skipped: {},
    total_warnings: ['Silo left out'],
    total_errors: [],
    duration_seconds: 2,
  };
  const props = { isImporting: false, onClose: () => {}, onOpenApp: () => {}, onRetry: () => {} };

  it.each([
    ['success', { success: true, message: 'ok', summary }, null, 'importModal.result.success'],
    ['failure', { success: false, message: 'no' }, null, 'importModal.errors.importFailed'],
    ['request error', null, 'Network error', 'importModal.errors.importFailed'],
  ])('moves the focus to the title on %s', (_case, result, importError, title) => {
    renderWithProviders(<AppStepResult {...props} result={result} importError={importError} />);

    expect(screen.getByRole('heading', { name: tr(title) })).toHaveFocus();
  });

  it('shows all the warnings without a height limit', () => {
    renderWithProviders(
      <AppStepResult {...props} result={{ success: true, message: 'ok', summary }} importError={null} />,
    );

    expect(screen.getByText('Silo left out').closest('ul')?.className).not.toMatch(/max-h|overflow/);
  });
});

describe('dismissing the export warnings', () => {
  it('moves the focus to a button that stays', async () => {
    apiMock.getApps.mockResolvedValue([
      { app_id: 1, name: 'Demo', role: 'owner', collaborator_count: 0, agent_count: 0 },
    ] as never);
    apiMock.exportFullApp.mockResolvedValue({ text: async () => '{"warnings": ["Silo left out"]}' } as never);
    URL.createObjectURL = () => 'blob:export';
    URL.revokeObjectURL = () => {};
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    const { user } = renderWithProviders(<AppsPage />);
    await user.click(
      await screen.findByRole('button', { name: tr('appsPage.actions.menuForApp', { name: 'Demo' }) }),
    );
    await user.click(screen.getByText(tr('appsPage.actions.exportApp')));
    await screen.findByText('Silo left out');

    const warnings = screen.getByText('Silo left out').closest('[role="alert"]') as HTMLElement;
    await user.click(within(warnings).getByRole('button', { name: tr('dismiss') }));

    expect(screen.queryByText('Silo left out')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: `+ ${tr('appsPage.newApp')}` })).toHaveFocus();
  });
});

const APP_PREVIEW = {
  valid: true,
  export_version: '2',
  app_name: 'Demo',
  ai_services: [],
  embedding_services: [],
  output_parsers: [],
  mcp_configs: [],
  a2a_connections: [],
  silos: [],
  repositories: [],
  domains: [],
  agents: [component('agent', 'Helper')],
  dependencies: [],
  component_counts: {},
  global_warnings: [],
};

describe('full App import: partial result', () => {
  it('shows what failed and offers to open the App, without a plain retry', async () => {
    apiMock.previewAppImport.mockResolvedValue(APP_PREVIEW as never);
    apiMock.importAppWithOptions.mockResolvedValue({
      success: false,
      message: 'App created; 1 component failed',
      summary: {
        app_name: 'Demo',
        app_id: 9,
        total_components: 1,
        components_imported: { agent: 1 },
        components_skipped: {},
        total_warnings: [],
        total_errors: ['Agent "Helper": silo "Legal" not found'],
        duration_seconds: 2,
      },
    } as never);
    const onImportComplete = vi.fn();
    const { user } = renderWithProviders(
      <AppImportStepper isOpen onClose={() => {}} onImportComplete={onImportComplete} />,
    );
    await user.upload(
      screen.getByLabelText(tr('importModal.appUpload.selectExportFile')),
      exportFile(),
    );
    await waitFor(() => expect(next()).toBeEnabled());
    // Config, components, API keys (skipped) and conflicts (skipped), up to the review step.
    while (screen.queryByRole('button', { name: tr('importModal.actions.next') })) {
      await user.click(next());
    }
    await user.click(confirm());

    expect(await screen.findByText(tr('importModal.appResult.partialTitle'))).toBeInTheDocument();
    expect(screen.getByText('Agent "Helper": silo "Legal" not found')).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: tr('importModal.appResult.openAppDashboard') }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: tr('importModal.agentResult.tryAgain') }),
    ).not.toBeInTheDocument();
    expect(onImportComplete).toHaveBeenCalledWith({ hasErrors: true, keepOpen: true });
  });
});

describe('export warnings', () => {
  const blobWith = (text: string) => ({ text: async () => text }) as unknown as Blob;

  it('reads the warnings stored inside the downloaded file', async () => {
    await expect(readExportWarnings(blobWith('{"warnings": ["Silo left out", 4]}'))).resolves.toEqual([
      'Silo left out',
    ]);
    await expect(readExportWarnings(blobWith('{}'))).resolves.toEqual([]);
    await expect(readExportWarnings(blobWith('not json'))).resolves.toEqual([]);
  });

  it('lists them, and shows nothing when there are none', () => {
    const view = renderWithProviders(<ExportWarningsAlert warnings={[]} onDismiss={() => {}} />);
    expect(screen.queryByText(tr('exportWarnings.title'))).not.toBeInTheDocument();

    view.unmount();
    renderWithProviders(<ExportWarningsAlert warnings={['Silo left out']} onDismiss={() => {}} />);
    expect(screen.getByText(tr('exportWarnings.title'))).toBeInTheDocument();
    expect(screen.getByText('Silo left out')).toBeInTheDocument();
  });
});

describe('silo playground: agents using the silo', () => {
  it('finds them in the silo ids of the agent list', async () => {
    apiMock.getSilo.mockResolvedValue({ silo_id: 5, name: 'Docs', docs_count: 0 } as never);
    apiMock.getAgents.mockResolvedValue([
      { agent_id: 1, name: 'Uses it', silo_ids: [4, 5] },
      { agent_id: 2, name: 'Does not', silo_ids: [4] },
      { agent_id: 3, name: 'No silos' },
    ] as never);

    const { result } = renderHook(() => useSiloSearch('7', '5'), {
      wrapper: ({ children }) => (
        <I18nextProvider i18n={i18n}>
          <MemoryRouter>{children}</MemoryRouter>
        </I18nextProvider>
      ),
    });

    await waitFor(() => expect(result.current.appAgentsForSilo.map((a) => a.agent_id)).toEqual([1]));
  });
});

describe('multi-silo API parameters', () => {
  type ActualApi = typeof import('../../src/services/api');
  const realApi = () => vi.importActual<ActualApi>('../../src/services/api');
  const mockFetch = () =>
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }),
    );
  const requestedUrl = (fetchMock: ReturnType<typeof mockFetch>) =>
    new URL(String(fetchMock.mock.calls[0][0]), 'http://localhost');

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('repeats silo_ids when asking for the chat filter fields', async () => {
    const { apiService } = await realApi();
    const fetchMock = mockFetch();

    await apiService.getAvailableChatFilterFields(7, 3, [9], [1, 2]);

    const url = requestedUrl(fetchMock);
    expect(url.searchParams.getAll('silo_ids')).toEqual(['1', '2']);
    expect(url.searchParams.getAll('tool_ids')).toEqual(['9']);
  });

  it('repeats silo_selection as "index:silo id" when importing an agent', async () => {
    const { apiService } = await realApi();
    const fetchMock = mockFetch();

    await apiService.importAgentWithOptions(7, exportFile(), {
      conflictMode: 'fail',
      siloSelection: [
        { index: 0, siloId: 40 },
        { index: 2, siloId: 41 },
      ],
    });

    expect(requestedUrl(fetchMock).searchParams.getAll('silo_selection')).toEqual(['0:40', '2:41']);
  });
});
