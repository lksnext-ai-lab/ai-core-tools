import { screen, waitFor, within } from '@testing-library/react';
import { Route, Routes } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';

import MiddlewareForm from '../../src/components/forms/MiddlewareForm';
import AgentFormPage from '../../src/pages/AgentFormPage';
import { ApiError } from '../../src/services/api';
import { a2aLinkErrorKey, a2aLinkPayload } from '../../src/utils/a2aConnections';
import { apiMock } from './apiMock';
import { renderWithProviders, tr } from './testUtils';

const connection = (over: Record<string, unknown> = {}) => ({
  id: 5,
  name: 'Weather',
  tool_name: 'a2a_weather',
  remote_name: 'Forecaster',
  card_url: 'https://remote.example/card',
  last_verified_at: null,
  last_verification_status: 'ok',
  usable: true,
  unusable_reason: null,
  send_files_enabled: true,
  used_by_count: 0,
  auth_scheme: 'none',
  ...over,
});

const LIST = [
  connection(),
  connection({
    id: 6,
    name: 'Legacy',
    tool_name: 'a2a_legacy',
    usable: false,
    unusable_reason: 'MISSING_CREDENTIALS',
    send_files_enabled: false,
    last_verification_status: null,
  }),
];

function setupAgentForm(linked: number[], role = 'editor', create = false) {
  apiMock.getApp.mockResolvedValue({ app_id: 7, name: 'Demo', user_role: role } as never);
  apiMock.createAgent.mockResolvedValue({} as never);
  apiMock.getAgent.mockResolvedValue({
    agent_id: 3,
    name: 'Helper',
    system_prompt: 'x',
    prompt_template: '{question}',
    type: 'agent',
    service_id: 1,
    temperature: 0.7,
    ai_services: [],
    sandbox_services: [],
    silos: [],
    output_parsers: [],
    tools: [],
    mcp_configs: [],
    skills: [],
    middlewares: [],
    a2a_connection_ids: linked,
  } as never);
  apiMock.getAgentMCPUsage.mockResolvedValue({ mcp_servers: [] } as never);
  apiMock.getAgentMarketplaceProfile.mockRejectedValue(new Error('none'));
  apiMock.getScheduledTasks.mockResolvedValue([] as never);
  apiMock.getA2AConnections.mockResolvedValue(LIST as never);
  apiMock.updateAgentMarketplaceProfile.mockResolvedValue({} as never);
  apiMock.updateAgent.mockResolvedValue({} as never);
  apiMock.getEmbeddingServices.mockResolvedValue([] as never);
  return renderWithProviders(
    <Routes>
      <Route path="/apps/:appId/agents/:agentId" element={<AgentFormPage />} />
    </Routes>,
    { path: create ? '/apps/7/agents/0' : '/apps/7/agents/3' },
  );
}

async function openAdvanced(user: ReturnType<typeof setupAgentForm>['user']) {
  await user.click(await screen.findByRole('tab', { name: tr('agentFormPage.tabs.advanced') }));
}
const save = () => screen.getByRole('button', { name: tr('agentFormPage.saving.saveChanges') });

describe('agent form: remote agents (A2A) section', () => {
  it('shows status, file indicator and the unusable reason', async () => {
    const { user } = setupAgentForm([5]);
    await openAdvanced(user);
    expect(await screen.findByRole('checkbox', { name: 'Weather' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Legacy' })).not.toBeChecked();
    expect(screen.getByText(tr('agentFormPage.advanced.a2aCanReceiveFiles'))).toBeInTheDocument();
    expect(screen.getByText(tr('agentFormPage.advanced.a2aNoFiles'))).toBeInTheDocument();
    expect(screen.getByText(tr('a2aConnectionsPage.unusableReasons.MISSING_CREDENTIALS'))).toBeInTheDocument();
    expect(screen.getByRole('button', { name: tr('agentFormPage.advanced.manageA2a') })).toBeInTheDocument();
  });

  it('sends the ids only when the selection changed', async () => {
    const { user } = setupAgentForm([5]);
    await openAdvanced(user);
    await screen.findByRole('checkbox', { name: 'Weather' });
    await user.click(save());
    await waitFor(() => expect(apiMock.updateAgent).toHaveBeenCalledTimes(1));
    expect(apiMock.updateAgent.mock.calls[0][2]).not.toHaveProperty('a2a_connection_ids');
  });

  it('sends the new selection after a change', async () => {
    const { user } = setupAgentForm([5]);
    await openAdvanced(user);
    await user.click(await screen.findByRole('checkbox', { name: 'Legacy' }));
    await user.click(save());
    await waitFor(() => expect(apiMock.updateAgent).toHaveBeenCalledTimes(1));
    expect(apiMock.updateAgent.mock.calls[0][2]).toMatchObject({ a2a_connection_ids: [5, 6] });
  });

  it('drops stale linked ids so a changed selection never re-sends them', async () => {
    const { user } = setupAgentForm([5, 99]);
    await openAdvanced(user);
    await user.click(await screen.findByRole('checkbox', { name: 'Legacy' }));
    await user.click(save());
    await waitFor(() => expect(apiMock.updateAgent).toHaveBeenCalledTimes(1));
    expect(apiMock.updateAgent.mock.calls[0][2]).toMatchObject({ a2a_connection_ids: [5, 6] });
  });

  it('does not count a stale id as changed or selected', async () => {
    const { user } = setupAgentForm([5, 99]);
    await openAdvanced(user);
    await screen.findByRole('checkbox', { name: 'Weather' });
    expect(screen.getByText(tr('agentFormPage.advanced.a2aSelected', { count: 1 }))).toBeInTheDocument();
    await user.click(save());
    await waitFor(() => expect(apiMock.updateAgent).toHaveBeenCalledTimes(1));
    expect(apiMock.updateAgent.mock.calls[0][2]).not.toHaveProperty('a2a_connection_ids');
  });

  it.each([
    [400, 'A2A_CONNECTION_NOT_FOUND'],
    [409, 'A2A_LINK_CONFLICT'],
  ])('shows the typed message for %s %s inside the error banner', async (status, code) => {
    const { user } = setupAgentForm([5]);
    apiMock.updateAgent.mockRejectedValue(new ApiError('x', status, undefined, code));
    await openAdvanced(user);
    await user.click(await screen.findByRole('checkbox', { name: 'Legacy' }));
    await user.click(save());
    const banner = await screen.findByRole('alert');
    expect(within(banner).getByText(tr(`a2aErrors.${code}`))).toBeInTheDocument();
  });

  it('is read-only for a viewer and sends no ids', async () => {
    const { user } = setupAgentForm([5], 'viewer');
    await openAdvanced(user);
    expect(await screen.findByRole('checkbox', { name: 'Weather' })).toBeDisabled();
    expect(screen.getByRole('checkbox', { name: 'Legacy' })).toBeDisabled();
    await user.click(save());
    await waitFor(() => expect(apiMock.updateAgent).toHaveBeenCalledTimes(1));
    expect(apiMock.updateAgent.mock.calls[0][2]).not.toHaveProperty('a2a_connection_ids');
  });

  it('shows only the alert and a manage button when the connections fail to load', async () => {
    const { user } = setupAgentForm([5]);
    apiMock.getA2AConnections.mockRejectedValue(new Error('boom'));
    await openAdvanced(user);
    expect(await screen.findByText(tr('agentFormPage.advanced.a2aLoadFailed'))).toBeInTheDocument();
    expect(screen.queryByText(tr('agentFormPage.advanced.noA2a'))).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: tr('agentFormPage.advanced.manageA2a') })).toBeInTheDocument();
  });

  it('creates an agent with and without a selection', async () => {
    const { user } = setupAgentForm([], 'editor', true);
    await openAdvanced(user);
    await screen.findByRole('checkbox', { name: 'Weather' });
    await user.click(screen.getByRole('button', { name: tr('agentFormPage.saving.create') }));
    await waitFor(() => expect(apiMock.createAgent).toHaveBeenCalledTimes(1));
    expect(apiMock.createAgent.mock.calls[0][2]).not.toHaveProperty('a2a_connection_ids');
  });

  it('creates an agent sending the selected connections', async () => {
    const { user } = setupAgentForm([], 'editor', true);
    await openAdvanced(user);
    await user.click(await screen.findByRole('checkbox', { name: 'Weather' }));
    await user.click(screen.getByRole('button', { name: tr('agentFormPage.saving.create') }));
    await waitFor(() => expect(apiMock.createAgent).toHaveBeenCalledTimes(1));
    expect(apiMock.createAgent.mock.calls[0][2]).toMatchObject({ a2a_connection_ids: [5] });
  });
});

describe('a2a link helpers', () => {
  it('omits an unchanged selection whatever the order', () => {
    expect(a2aLinkPayload([1, 2], [2, 1])).toEqual({});
    expect(a2aLinkPayload([1], [])).toEqual({ a2a_connection_ids: [] });
    expect(a2aLinkPayload([], [4])).toEqual({ a2a_connection_ids: [4] });
  });

  it('maps the typed link errors only', () => {
    expect(a2aLinkErrorKey(new ApiError('x', 409, undefined, 'A2A_LINK_CONFLICT'))).toBe('a2aErrors.A2A_LINK_CONFLICT');
    expect(a2aLinkErrorKey(new ApiError('x', 500))).toBeNull();
    expect(a2aLinkErrorKey(new Error('x'))).toBeNull();
  });
});

describe('human-in-the-loop tool options', () => {
  const middleware = {
    middleware_id: 1,
    name: 'Approvals',
    description: '',
    middleware_type: 'human_in_the_loop',
    config: { interrupt_on: {} },
  };

  function renderHitl() {
    apiMock.getAgents.mockResolvedValue([{ agent_id: 1, name: 'Sub', is_tool: true }] as never);
    apiMock.getMCPConfigs.mockResolvedValue([]);
    return renderWithProviders(
      <MiddlewareForm appId={7} middleware={middleware as never} onSubmit={async () => {}} onCancel={() => {}} />,
    );
  }

  it('lists the A2A tool names next to the agent tools', async () => {
    apiMock.getA2AConnections.mockResolvedValue(LIST as never);
    renderHitl();
    expect(await screen.findByText('a2a_weather')).toBeInTheDocument();
    expect(screen.getByText('a2a_legacy')).toBeInTheDocument();
    expect(screen.getAllByText('Sub').length).toBeGreaterThan(0);
  });

  it('keeps the other options when the A2A list fails to load', async () => {
    apiMock.getA2AConnections.mockRejectedValue(new Error('boom'));
    renderHitl();
    expect((await screen.findAllByText('Sub')).length).toBeGreaterThan(0);
    expect(await screen.findByText(tr('middlewareForm.approval.noA2a'))).toBeInTheDocument();
  });

  it('offers the tool that saves files to a repository and saves its approval rule', async () => {
    apiMock.getA2AConnections.mockResolvedValue([] as never);
    const onSubmit = vi.fn(async () => {});
    apiMock.getAgents.mockResolvedValue([] as never);
    apiMock.getMCPConfigs.mockResolvedValue([]);
    const { user } = renderWithProviders(
      <MiddlewareForm appId={7} middleware={middleware as never} onSubmit={onSubmit} onCancel={() => {}} />,
    );
    const option = () =>
      screen.getByRole('checkbox', {
        name: `${tr('agentFormPage.knowledge.saveFiles')} save_file_to_repository`,
      });

    await user.click(option());

    // Listed once: the selected tool is not repeated among those typed by name.
    expect(option()).toBeChecked();
    expect(screen.queryByRole('checkbox', { name: 'save_file_to_repository' })).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: tr('formActions.update') }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    expect(onSubmit).toHaveBeenCalledWith(
      expect.objectContaining({
        config: expect.objectContaining({
          interrupt_on: { save_file_to_repository: { allowed_decisions: ['approve', 'reject'] } },
        }),
      }),
    );
  });

  it('shows the tool identifier in the secondary text colour', async () => {
    apiMock.getA2AConnections.mockResolvedValue([] as never);
    renderHitl();

    expect(await screen.findByText('save_file_to_repository')).toHaveClass('text-fg-secondary');
  });
});
