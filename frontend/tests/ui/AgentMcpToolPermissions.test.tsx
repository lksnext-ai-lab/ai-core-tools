import { screen, waitFor, within } from '@testing-library/react';
import { Route, Routes } from 'react-router-dom';
import { describe, expect, it } from 'vitest';
import { DEFAULT_PROMPT_TEMPLATE } from '../../src/constants/agentConstants';
import AgentFormPage from '../../src/pages/AgentFormPage';
import type { Agent, AgentMcpToolPolicy, McpToolCatalog } from '../../src/services/api';
import { apiError, apiMock } from './apiMock';
import { deferred, renderWithProviders, tr } from './testUtils';

const policyText = (key: string, options?: Record<string, unknown>) =>
  tr(`agentFormPage.advanced.mcpPolicy.${key}`, options);

const legacyTool = { server: 'offline', tool: 'old-tool' };
const searchTool = { server: 'primary', tool: 'Search.Raw' };
const mirroredTool = { server: 'mirror', tool: searchTool.tool };

function catalog(status: McpToolCatalog['status'], ...servers: McpToolCatalog['servers']): McpToolCatalog {
  return { config_id: 30, status, servers };
}

function completeServer(ref: typeof searchTool): McpToolCatalog['servers'][number] {
  return { server: ref.server, source: 'live', status: 'complete', tools: [{ name: ref.tool, description: '' }] };
}

async function openForm(agentId: number, policies?: AgentMcpToolPolicy[], ids = policies?.map(policy => policy.config_id) ?? []) {
  const agent: Agent = {
    agent_id: agentId,
    name: 'Research agent',
    system_prompt: '',
    prompt_template: DEFAULT_PROMPT_TEMPLATE,
    type: 'agent',
    is_tool: false,
    has_memory: false,
    enable_code_interpreter: false,
    memory_max_messages: 20,
    memory_max_tokens: 4000,
    memory_summarize_threshold: 20,
    temperature: 0,
    created_at: '',
    last_used_date: null,
    request_count: 0,
    service_id: 1,
    ai_services: [{ service_id: 1, name: 'Test model' }],
    sandbox_services: [],
    silos: [],
    output_parsers: [],
    tools: [],
    skills: [],
    mcp_configs: [{ config_id: 30, name: 'Research' }, { config_id: 31, name: 'Tickets' }],
    mcp_config_ids: ids,
    mcp_tool_policies: policies,
  };
  apiMock.getApp.mockResolvedValue({ user_role: 'editor' } as never);
  apiMock.getEmbeddingServices.mockResolvedValue([] as never);
  apiMock.getScheduledTasks.mockResolvedValue([] as never);
  apiMock.getAgent.mockResolvedValue(agent as never);
  apiMock.getAgentMCPUsage.mockResolvedValue(null as never);
  apiMock.getAgentMarketplaceProfile.mockRejectedValue(apiError(404) as never);
  apiMock.updateAgentMarketplaceProfile.mockResolvedValue({
    display_name: null,
    short_description: null,
    long_description: null,
    category: null,
    tags: null,
    icon_url: null,
    cover_image_url: null,
    conversation_starters: [],
  } as never);
  apiMock.createAgent.mockResolvedValue(agent as never);
  apiMock.updateAgent.mockResolvedValue(agent as never);

  const { user, navigations, unmount } = renderWithProviders(
    <Routes>
      <Route path="/apps/:appId/agents/:agentId" element={<AgentFormPage />} />
      <Route path="/apps/:appId/agents" element={null} />
    </Routes>,
    { path: `/apps/7/agents/${agentId}` },
  );
  await user.click(await screen.findByRole('tab', { name: tr('agentFormPage.tabs.advanced') }));
  const save = async () => {
    await user.click(screen.getByRole('button', {
      name: tr(agentId ? 'agentFormPage.saving.saveChanges' : 'agentFormPage.saving.create'),
    }));
    await waitFor(() => expect(navigations.at(-1)?.pathname).toBe('/apps/7/agents'));
  };
  return { user, save, unmount };
}

const mode = (name = 'Research') => screen.getByRole('combobox', { name: policyText('label', { name }) });
const catalogAction = (action: 'load' | 'reload' | 'retry') => screen.getByRole('button', { name: policyText(action) });
const link = (name: string) => screen.getByRole('checkbox', { name });

/** Clicks save while an MCP link grants no tools; callers assert that nothing was sent. */
async function submitInvalid(user: { click: (element: Element) => Promise<void> }, label: string) {
  await user.click(screen.getByRole('button', { name: label }));
}

async function catalogTool(ref: typeof searchTool) {
  const group = await screen.findByRole('group', { name: ref.server });
  return within(group).getByRole('checkbox', { name: ref.tool });
}

describe('MCP tool permissions in Advanced', () => {
  it('requires an explicit mode for new links and saves all visible tools as an exact Custom policy', async () => {
    apiMock.getMCPToolsCatalog.mockResolvedValue(catalog('complete', completeServer(searchTool), completeServer(mirroredTool)) as never);
    const { user, save } = await openForm(0);
    await user.click(link('Research'));
    await user.click(link('Tickets'));
    expect(mode()).toHaveValue('');
    expect(mode('Tickets')).toHaveValue('');
    expect(within(mode()).queryByRole('option', { name: 'None' })).not.toBeInTheDocument();
    await user.selectOptions(mode(), 'custom');
    expect(apiMock.getMCPToolsCatalog).not.toHaveBeenCalled();

    catalogAction('load').focus();
    await user.keyboard('{Enter}');
    const first = await catalogTool(searchTool);
    const second = await catalogTool(mirroredTool);
    first.focus();
    await user.keyboard(' ');
    expect(first).toBeChecked();
    expect(second).not.toBeChecked();
    await user.click(second);
    expect(mode()).toHaveValue('custom');
    expect(apiMock.getMCPToolsCatalog).toHaveBeenCalledTimes(1);
    expect(apiMock.getMCPToolsCatalog).toHaveBeenCalledWith(7, 30);

    await submitInvalid(user, tr('agentFormPage.saving.create'));
    expect(mode('Tickets')).toHaveAccessibleDescription(policyText('modeRequired'));
    expect(apiMock.createAgent).not.toHaveBeenCalled();
    await user.selectOptions(mode('Tickets'), 'all');
    await save();
    expect(apiMock.createAgent).toHaveBeenCalledWith(7, 0, expect.objectContaining({
      mcp_config_ids: [30, 31],
      mcp_tool_policies: expect.arrayContaining([
        { config_id: 30, mode: 'custom', tools: [searchTool, mirroredTool] },
        { config_id: 31, mode: 'all', tools: [] },
      ]),
    }));
  });

  it('asks for a mode on a legacy link that grants no tools before saving', async () => {
    const { user, save } = await openForm(12, [{ config_id: 30, mode: 'none', tools: [] }]);
    expect(mode()).toHaveValue('');
    await submitInvalid(user, tr('agentFormPage.saving.saveChanges'));
    expect(mode()).toHaveAccessibleDescription(policyText('modeRequired'));
    expect(apiMock.updateAgent).not.toHaveBeenCalled();
    await user.selectOptions(mode(), 'all');
    await save();
    expect(apiMock.updateAgent).toHaveBeenCalledWith(7, 12, expect.objectContaining({
      mcp_tool_policies: [{ config_id: 30, mode: 'all', tools: [] }],
    }));
  });

  it('restores Custom and All, preserves an unlisted ref, and omits the unlinked policy', async () => {
    const custom: AgentMcpToolPolicy = { config_id: 30, mode: 'custom', tools: [searchTool, legacyTool] };
    apiMock.getMCPToolsCatalog.mockResolvedValue(catalog('complete', completeServer(searchTool), completeServer(mirroredTool)) as never);
    const { user, save } = await openForm(12, [custom, { config_id: 31, mode: 'all', tools: [] }]);
    expect(mode()).toHaveValue('custom');
    expect(mode('Tickets')).toHaveValue('all');
    await user.click(catalogAction('load'));
    expect(await catalogTool(searchTool)).toBeChecked();
    expect(await catalogTool(mirroredTool)).not.toBeChecked();
    const unlisted = screen.getByRole('group', { name: policyText('unlisted') });
    expect(within(unlisted).getByRole('checkbox', { name: policyText('toolReference', legacyTool) })).toBeChecked();
    await user.click(link('Tickets'));
    expect(screen.queryByRole('combobox', { name: policyText('label', { name: 'Tickets' }) })).not.toBeInTheDocument();
    await save();
    expect(apiMock.updateAgent).toHaveBeenCalledWith(7, 12, expect.objectContaining({
      mcp_config_ids: [30],
      mcp_tool_policies: [custom],
    }));
  });

  it('only adds an explicit policy for a changed link when the existing policy was omitted', async () => {
    const { user, save } = await openForm(12, undefined, [30]);
    await user.click(link('Tickets'));
    await user.selectOptions(mode('Tickets'), 'all');
    expect(apiMock.getMCPToolsCatalog).not.toHaveBeenCalled();
    await save();
    expect(apiMock.updateAgent).toHaveBeenCalledWith(7, 12, expect.objectContaining({
      mcp_config_ids: [30, 31],
      mcp_tool_policies: [{ config_id: 31, mode: 'all', tools: [] }],
    }));
  });

  it('announces loading, failure, partial and empty results without changing the saved selection', async () => {
    const pending = deferred<McpToolCatalog>();
    const custom: AgentMcpToolPolicy = { config_id: 30, mode: 'custom', tools: [searchTool, legacyTool] };
    apiMock.getMCPToolsCatalog
      .mockReturnValueOnce(pending.promise as never)
      .mockResolvedValueOnce(catalog('partial', completeServer(searchTool), {
        server: legacyTool.server, source: 'live', status: 'failed', tools: [],
      }) as never)
      .mockResolvedValueOnce(catalog('empty') as never);
    const { user, save } = await openForm(12, [custom]);

    await user.click(catalogAction('load'));
    expect(screen.getByText(policyText('loading')).closest('[role="status"]')).toBeInTheDocument();
    pending.reject(new Error('Sensitive remote details'));
    expect(await screen.findByRole('alert')).toHaveTextContent(policyText('failed'));
    expect(screen.queryByText('Sensitive remote details')).not.toBeInTheDocument();

    await user.click(catalogAction('retry'));
    expect(await catalogTool(searchTool)).toBeChecked();
    expect(screen.getByText(policyText('partial')).closest('[role="status"]')).toBeInTheDocument();
    expect(within(screen.getByRole('group', { name: legacyTool.server })).getByText(policyText('server.failed'))).toBeInTheDocument();

    await user.click(catalogAction('retry'));
    expect((await screen.findByText(policyText('empty'))).closest('[role="status"]')).toBeInTheDocument();
    expect(within(screen.getByRole('group', { name: policyText('unlisted') })).getAllByRole('checkbox')).toHaveLength(2);
    await save();
    expect(apiMock.updateAgent).toHaveBeenCalledWith(7, 12, expect.objectContaining({ mcp_tool_policies: [custom] }));
  });

  it('saves only profile IDs, restores them on reopen, and previews an exact deduplicated union', async () => {
    apiMock.getMCPToolProfiles.mockResolvedValue([
      { config_id: 30, profile_id: 1, name: 'Primary tools', tools: [searchTool], usage_count: 0 },
      { config_id: 30, profile_id: 2, name: 'Mirrored tools', tools: [searchTool, mirroredTool], usage_count: 0 },
      { config_id: 31, profile_id: 3, name: 'Other connection', tools: [legacyTool], usage_count: 0 },
    ]);
    const { user, save, unmount } = await openForm(12, [
      { config_id: 30, mode: 'custom', tools: [legacyTool] }, { config_id: 31, mode: 'all', tools: [] },
    ]);
    await user.selectOptions(mode(), 'profiles');
    const primary = await screen.findByRole('checkbox', { name: 'Primary tools' });
    expect(screen.getByText(policyText('profileNoTools'))).toBeVisible();
    expect(screen.queryByRole('checkbox', { name: 'Other connection' })).not.toBeInTheDocument();
    primary.focus();
    await user.keyboard(' ');
    await user.click(screen.getByRole('checkbox', { name: 'Mirrored tools' }));
    expect(screen.getAllByText(policyText('toolReference', searchTool))).toHaveLength(1);
    expect(screen.getByText(policyText('toolReference', mirroredTool))).toBeVisible();
    expect(screen.queryByText(policyText('toolReference', legacyTool))).not.toBeInTheDocument();
    expect(apiMock.getMCPToolProfiles).toHaveBeenCalledExactlyOnceWith(7, 30);
    expect(apiMock.getMCPToolsCatalog).not.toHaveBeenCalled();
    await save();
    const saved: AgentMcpToolPolicy[] = [
      { config_id: 31, mode: 'all', tools: [] }, { config_id: 30, mode: 'profiles', profile_ids: [1, 2] },
    ];
    expect(apiMock.updateAgent).toHaveBeenCalledWith(7, 12, expect.objectContaining({ mcp_tool_policies: saved }));
    unmount();
    await openForm(12, saved);
    expect(mode()).toHaveValue('profiles');
    expect(mode('Tickets')).toHaveValue('all');
    expect(await screen.findByRole('checkbox', { name: 'Primary tools' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Mirrored tools' })).toBeChecked();
  });

  it('retains references across load failure and retry and requires at least one profile', async () => {
    apiMock.getMCPToolProfiles.mockRejectedValueOnce(new Error('private server details')).mockResolvedValueOnce([
      { config_id: 30, profile_id: 1, name: 'Empty profile', tools: [], usage_count: 1 },
    ]);
    const { user, save } = await openForm(12, [{ config_id: 30, mode: 'profiles', profile_ids: [1, 99] }]);
    const missing = (id: number) => screen.getByRole('checkbox', { name: policyText('profileUnavailable', { id }) });
    expect(await screen.findByText(policyText('profileFailed'))).toBeVisible();
    expect(screen.queryByText('private server details')).not.toBeInTheDocument();
    expect(missing(1)).toBeChecked();
    expect(missing(99)).toBeChecked();
    apiMock.updateAgent.mockRejectedValueOnce(apiError(409));
    const saveLabel = tr('agentFormPage.saving.saveChanges');
    await user.click(screen.getByRole('button', { name: saveLabel }));
    await waitFor(() => expect(apiMock.updateAgent).toHaveBeenCalledWith(7, 12, expect.objectContaining({
      mcp_tool_policies: [{ config_id: 30, mode: 'profiles', profile_ids: [1, 99] }],
    })));
    await waitFor(() => expect(screen.getByRole('button', { name: saveLabel })).toBeEnabled());
    expect(missing(99)).toBeChecked();
    await user.click(screen.getByRole('button', { name: policyText('profileRetry') }));
    const empty = await screen.findByRole('checkbox', { name: 'Empty profile' });
    expect(empty).toBeChecked();
    expect(missing(99)).toBeChecked();
    await user.click(missing(99));
    expect(screen.getByText(policyText('profileNoTools'))).toBeVisible();
    await user.click(empty);
    await submitInvalid(user, saveLabel);
    expect(mode()).toHaveAccessibleDescription(policyText('profilesRequired'));
    expect(apiMock.updateAgent).toHaveBeenCalledTimes(1);
    await user.click(empty);
    await save();
    expect(apiMock.updateAgent).toHaveBeenLastCalledWith(7, 12, expect.objectContaining({
      mcp_tool_policies: [{ config_id: 30, mode: 'profiles', profile_ids: [1] }],
    }));
  });
});