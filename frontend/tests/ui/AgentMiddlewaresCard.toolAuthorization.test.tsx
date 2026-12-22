import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { I18nextProvider } from 'react-i18next';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import AgentMiddlewaresCard, { type AgentMiddlewareOption } from '../../src/components/forms/AgentMiddlewaresCard';
import type { EffectiveToolsResponse } from '../../src/core/types';
import i18n from '../../src/i18n';
import { apiMock } from './apiMock';
import { tr } from './testUtils';

/** AC-30: the tool-permissions middleware is pinned last, flagged in observe mode and warns from effective-tools. */

const N = 'agentFormPage.middlewares';
const P = `${N}.toolPolicy`;

const POLICY: AgentMiddlewareOption = { middleware_id: 1, name: 'Permisos', middleware_type: 'tool_authorization' };
const PII: AgentMiddlewareOption = { middleware_id: 2, name: 'PII guard', middleware_type: 'pii' };
const LIMIT: AgentMiddlewareOption = { middleware_id: 3, name: 'Limit calls', middleware_type: 'model_call_limit' };

function effective(over: Partial<EffectiveToolsResponse> = {}): EffectiveToolsResponse {
  return {
    agent_id: 9,
    policy: { middleware_id: 1, name: 'Permisos', mode: 'enforce', default: 'deny' },
    policy_status: 'valid',
    tools: [],
    mcp_configs: [],
    orphan_rules: [],
    unverified_rules: [],
    reserved_rule_names: [],
    ...over,
  };
}

function renderCard(props: Partial<React.ComponentProps<typeof AgentMiddlewaresCard>> = {}) {
  const onChange = vi.fn();
  render(
    <I18nextProvider i18n={i18n}>
      <AgentMiddlewaresCard
        middlewares={[POLICY, PII, LIMIT]}
        selectedIds={[1, 2, 3]}
        savedSelectedIds={[1, 2, 3]}
        hasMemory={false}
        onChange={onChange}
        onRequireMemory={vi.fn()}
        onManage={vi.fn()}
        {...props}
      />
    </I18nextProvider>,
  );
  return { onChange };
}

const orderItems = () => within(screen.getByRole('list')).getAllByRole('listitem');

beforeEach(() => {
  apiMock.getAgentEffectiveTools.mockReset();
});

describe('AgentMiddlewaresCard tool permissions', () => {
  it('shows the policy last with a lock, help text and no move buttons', () => {
    const { onChange } = renderCard();
    const items = orderItems();
    expect(items).toHaveLength(3);
    expect(items[2]).toHaveTextContent('Permisos');
    expect(items[2].querySelector('svg.lucide-lock')).not.toBeNull();
    expect(items[2]).toHaveTextContent(tr(`${P}.pinnedHelp`));
    expect(within(items[2]).queryAllByRole('button')).toHaveLength(0);
    // The last movable one cannot go down into the pinned slot.
    expect(screen.getByRole('button', { name: tr(`${N}.moveDown`, { name: 'Limit calls' }) })).toBeDisabled();
    expect(onChange).not.toHaveBeenCalled();
  });

  it('keeps the policy last when another middleware is moved or toggled', async () => {
    const user = userEvent.setup();
    const { onChange } = renderCard({ selectedIds: [2, 1, 3] });
    await user.click(screen.getByRole('button', { name: tr(`${N}.moveUp`, { name: 'Limit calls' }) }));
    expect(onChange).toHaveBeenLastCalledWith([3, 2, 1]);
    await user.click(screen.getByRole('checkbox', { name: /PII guard/ }));
    expect(onChange).toHaveBeenLastCalledWith([3, 1]);
  });

  it('shows the observation badge only in observe mode', () => {
    renderCard({ middlewares: [{ ...POLICY, config: { mode: 'observe' } }, PII, LIMIT] });
    expect(screen.getAllByText(tr(`${P}.observeBadge`)).length).toBeGreaterThan(0);
  });

  it('does not show the badge in enforce mode', () => {
    renderCard({ middlewares: [{ ...POLICY, config: { mode: 'enforce' } }, PII, LIMIT] });
    expect(screen.queryByText(tr(`${P}.observeBadge`))).toBeNull();
  });

  it('renders the warnings from effective-tools (enforce)', async () => {
    apiMock.getAgentEffectiveTools.mockResolvedValue(effective({
      tools: [
        { name: 'bash', group: 'platform', status: 'denied', hitl: false, contexts: ['root'] },
        { name: 'send_mail', group: 'agent', status: 'denied', hitl: true, contexts: ['root'] },
        { name: 'ok_tool', group: 'agent', status: 'allowed', hitl: false, contexts: ['root'] },
      ],
      orphan_rules: ['ghost'],
      reserved_rule_names: ['load_skill'],
      mcp_configs: [{ config_id: 4, name: 'srv' }],
      unverified_rules: ['mcp_tool'],
    }));
    renderCard({ appId: 3, agentId: 9 });
    expect(await screen.findByText(tr(`${P}.notices.deniedEnforce`, { count: 1, names: 'bash' }))).toBeInTheDocument();
    expect(screen.getByText(tr(`${P}.notices.hitlEnforce`, { count: 1, names: 'send_mail' }))).toBeInTheDocument();
    expect(screen.getByText(tr(`${P}.notices.orphan`, { count: 1, names: 'ghost' }))).toBeInTheDocument();
    expect(screen.getByText(tr(`${P}.notices.reserved`, { count: 1, names: 'load_skill' }))).toBeInTheDocument();
    expect(screen.getByText(tr(`${P}.notices.mcp`))).toBeInTheDocument();
    expect(screen.getByText(tr(`${P}.notices.unverified`, { count: 1, names: 'mcp_tool' }))).toBeInTheDocument();
    expect(apiMock.getAgentEffectiveTools).toHaveBeenCalledWith(3, 9);
  });

  it('says "would be blocked" in observe mode and shows the badge from the policy', async () => {
    apiMock.getAgentEffectiveTools.mockResolvedValue(effective({
      policy: { middleware_id: 1, name: 'Permisos', mode: 'observe', default: 'deny' },
      tools: [{ name: 'bash', group: 'platform', status: 'denied', hitl: false, contexts: ['root'] }],
    }));
    renderCard({ appId: 3, agentId: 9 });
    expect(await screen.findByText(tr(`${P}.notices.deniedObserve`, { count: 1, names: 'bash' }))).toBeInTheDocument();
    expect(screen.getAllByText(tr(`${P}.observeBadge`)).length).toBeGreaterThan(0);
  });

  it('shows an error alert for an invalid policy', async () => {
    apiMock.getAgentEffectiveTools.mockResolvedValueOnce(effective({ policy_status: 'invalid', policy: null }));
    renderCard({ appId: 3, agentId: 9 });
    expect(await screen.findByText(tr(`${P}.notices.invalid`))).toBeInTheDocument();
    expect(screen.getByRole('alert')).toBeInTheDocument();
  });

  it('shows the unavailable notice, not the invalid one', async () => {
    apiMock.getAgentEffectiveTools.mockResolvedValue(effective({ policy_status: 'unavailable', policy: null }));
    renderCard({ appId: 3, agentId: 9 });
    expect(await screen.findByText(tr(`${P}.notices.unavailable`))).toBeInTheDocument();
    expect(screen.queryByText(tr(`${P}.notices.invalid`))).toBeNull();
  });

  it('does not fetch for an unsaved agent or without the policy selected', async () => {
    renderCard();
    renderCard({ appId: 3, agentId: 9, selectedIds: [2, 3] });
    await waitFor(() => expect(apiMock.getAgentEffectiveTools).not.toHaveBeenCalled());
  });

  it('asks to save instead of showing warnings when the selected policy is not the saved one', async () => {
    renderCard({ appId: 3, agentId: 9, savedSelectedIds: [2, 3] });
    expect(await screen.findByText(tr(`${P}.notices.saveToRefresh`))).toBeInTheDocument();
    expect(apiMock.getAgentEffectiveTools).not.toHaveBeenCalled();
  });

  it('does not reload the warnings on unsaved edits and labels them as the saved agent', async () => {
    apiMock.getAgentEffectiveTools.mockResolvedValue(effective({ orphan_rules: ['ghost'] }));
    const props = {
      middlewares: [POLICY, PII, LIMIT], hasMemory: false, onChange: vi.fn(), onRequireMemory: vi.fn(),
      onManage: vi.fn(), appId: 3, agentId: 9, savedSelectedIds: [1, 2, 3],
    };
    const { rerender } = render(
      <I18nextProvider i18n={i18n}><AgentMiddlewaresCard {...props} selectedIds={[1, 2, 3]} /></I18nextProvider>,
    );
    await screen.findByText(tr(`${P}.notices.orphan`, { count: 1, names: 'ghost' }));
    expect(screen.getByText(tr(`${P}.notices.savedNote`))).toBeInTheDocument();
    rerender(<I18nextProvider i18n={i18n}><AgentMiddlewaresCard {...props} selectedIds={[1, 3]} /></I18nextProvider>);
    expect(screen.getByText(tr(`${P}.notices.orphan`, { count: 1, names: 'ghost' }))).toBeInTheDocument();
    expect(apiMock.getAgentEffectiveTools).toHaveBeenCalledTimes(1);
  });

  it('never renders the engine name', async () => {
    apiMock.getAgentEffectiveTools.mockResolvedValue(effective({ orphan_rules: ['ghost'] }));
    renderCard({ appId: 3, agentId: 9 });
    await screen.findByText(tr(`${P}.notices.orphan`, { count: 1, names: 'ghost' }));
    expect(document.body.textContent).not.toMatch(/tenuo/i);
  });
});
