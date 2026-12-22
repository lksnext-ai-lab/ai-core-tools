import { render, screen } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import { axe } from 'vitest-axe';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import AgentMiddlewaresCard from '../../src/components/forms/AgentMiddlewaresCard';
import MiddlewareForm from '../../src/components/forms/MiddlewareForm';
import i18n from '../../src/i18n';
import { invalidateToolCatalog } from '../../src/hooks/useToolCatalog';
import { apiMock } from './apiMock';
import { renderWithProviders, tr } from './testUtils';

/** Structural WCAG checks (axe) on the tool-permissions form and the agent middlewares card. Contrast is not computable in jsdom. */
const RULES = { rules: { 'color-contrast': { enabled: false }, region: { enabled: false } } };

beforeEach(() => {
  invalidateToolCatalog();
  apiMock.getAgents.mockResolvedValue([] as never);
  apiMock.getA2AConnections.mockResolvedValue([] as never);
  apiMock.getMCPConfigs.mockResolvedValue([] as never);
  apiMock.getToolCatalog.mockResolvedValue({
    tools: [
      { name: 'search_docs_1', group: 'platform', args_schema: { properties: { query: { type: 'string' } }, required: ['query'] } },
      { name: 'load_skill', group: 'platform', args_schema: null },
    ],
  } as never);
});

describe.each(['light', 'dark'])('tool permissions structure (%s theme)', (theme) => {
  const setTheme = () => document.documentElement.classList.toggle('dark', theme === 'dark');

  it('has no axe violations in the tool_authorization form', async () => {
    setTheme();
    const { user, container } = renderWithProviders(<MiddlewareForm appId={7} onSubmit={vi.fn()} onCancel={vi.fn()} />);
    await user.click(screen.getByRole('radio', { name: tr('middlewaresPage.types.tool_authorization.label') }));
    await screen.findByRole('checkbox', { name: /search_docs_1/ });
    await user.click(screen.getByRole('checkbox', { name: /search_docs_1/ }));
    await user.click(screen.getByRole('button', { name: 'search_docs_1' }));
    await user.click(await screen.findByRole('button', { name: tr('middlewareForm.toolAuth.rules.addAria', { tool: 'search_docs_1' }) }));
    expect(await axe(container, RULES)).toHaveNoViolations();
  });

  it('has no axe violations in the agent middlewares card', async () => {
    setTheme();
    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <AgentMiddlewaresCard
          middlewares={[
            { middleware_id: 1, name: 'Permisos', middleware_type: 'tool_authorization' },
            { middleware_id: 2, name: 'PII guard', middleware_type: 'pii' },
          ]}
          selectedIds={[1, 2]}
          hasMemory={false}
          onChange={vi.fn()}
          onRequireMemory={vi.fn()}
          onManage={vi.fn()}
        />
      </I18nextProvider>,
    );
    expect(await axe(container, RULES)).toHaveNoViolations();
  });
});
