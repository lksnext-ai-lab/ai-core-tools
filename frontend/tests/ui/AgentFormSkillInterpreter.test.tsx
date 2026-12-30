import { screen } from '@testing-library/react';
import { Route, Routes } from 'react-router-dom';
import { describe, expect, it } from 'vitest';

import AgentFormPage from '../../src/pages/AgentFormPage';
import { apiMock } from './apiMock';
import { renderWithProviders, tr } from './testUtils';

function setupAgentForm(skillIds: number[]) {
  apiMock.getApp.mockResolvedValue({ app_id: 7, name: 'Demo', user_role: 'editor' } as never);
  apiMock.getAgent.mockResolvedValue({
    agent_id: 3,
    name: 'Helper',
    system_prompt: 'x',
    prompt_template: '{question}',
    type: 'agent',
    service_id: 1,
    temperature: 0.7,
    enable_code_interpreter: false,
    ai_services: [],
    sandbox_services: [],
    silos: [],
    output_parsers: [],
    tools: [],
    mcp_configs: [],
    middlewares: [],
    skills: [
      { skill_id: 1, name: 'charts', requires_code_interpreter: true },
      { skill_id: 2, name: 'tone', requires_code_interpreter: false },
    ],
    skill_ids: skillIds,
  } as never);
  apiMock.getAgentMCPUsage.mockResolvedValue({ mcp_servers: [] } as never);
  apiMock.getAgentMarketplaceProfile.mockRejectedValue(new Error('none'));
  apiMock.getScheduledTasks.mockResolvedValue([] as never);
  apiMock.getA2AConnections.mockResolvedValue([] as never);
  apiMock.getEmbeddingServices.mockResolvedValue([] as never);
  return renderWithProviders(
    <Routes>
      <Route path="/apps/:appId/agents/:agentId" element={<AgentFormPage />} />
    </Routes>,
    { path: '/apps/7/agents/3' },
  );
}

async function openAdvanced(user: ReturnType<typeof setupAgentForm>['user']) {
  await user.click(await screen.findByRole('tab', { name: tr('agentFormPage.tabs.advanced') }));
}

const warningTitle = () => screen.queryByText(tr('agentFormPage.advanced.interpreterMissingTitle'));

describe('agent form: skills that require the code interpreter', () => {
  it('warns about the selected skill and turns the interpreter on from the warning', async () => {
    const { user } = setupAgentForm([1]);
    await openAdvanced(user);

    expect(warningTitle()).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: tr('agentFormPage.advanced.enableInterpreter') }));

    expect(warningTitle()).not.toBeInTheDocument();
  });

  it('says nothing when the selected skills do not need it', async () => {
    const { user } = setupAgentForm([2]);
    await openAdvanced(user);

    expect(warningTitle()).not.toBeInTheDocument();
  });
});
