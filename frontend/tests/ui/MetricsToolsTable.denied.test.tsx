import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { I18nextProvider } from 'react-i18next';
import { describe, expect, it } from 'vitest';

import { ToolsTable } from '../../src/components/metrics/ToolsTable';
import i18n from '../../src/i18n';
import type { ToolStats } from '../../src/types/metrics';
import { tr } from './testUtils';

const tools: ToolStats[] = [
  {
    tool_name: 'search_web', tool_type: 'BUILTIN', calls: 10, errors: 2, error_rate: 0.25,
    avg_duration_ms: 120, p95_duration_ms: 300,
    denied: 3, would_deny: 1,
    denied_by_reason: { constraint_violation: 2, brand_new_reason: 1 },
    would_deny_by_reason: { unknown: 1 },
  },
  {
    tool_name: 'old_tool', tool_type: 'MCP', calls: 4, errors: 1, error_rate: 0.25,
    avg_duration_ms: null, p95_duration_ms: null,
  },
];

function renderTable() {
  return render(<I18nextProvider i18n={i18n}><ToolsTable tools={tools} /></I18nextProvider>);
}

describe('ToolsTable denied columns', () => {
  it('shows blocked and would-be-blocked columns separate from errors', () => {
    renderTable();
    expect(screen.getByRole('columnheader', { name: tr('metricsDashboard.tools.denied') })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: tr('metricsDashboard.tools.wouldDeny') })).toBeInTheDocument();
    const row = screen.getByText('search_web').closest('tr') as HTMLElement;
    expect(within(row).getByText('3')).toBeInTheDocument();
    expect(within(row).getByText('25%')).toBeInTheDocument();
  });

  it('reveals the reason breakdown by keyboard with a safe fallback for unknown reasons', async () => {
    const user = userEvent.setup();
    renderTable();
    const row = screen.getByText('search_web').closest('tr') as HTMLElement;
    const summary = within(row).getByText('3');
    expect(summary.closest('details')).not.toHaveAttribute('open');
    // Native <details>/<summary> is focusable and toggles on Enter/Space in browsers; jsdom only models the click.
    summary.focus();
    expect(summary).toHaveFocus();
    await user.click(summary);
    expect(summary.closest('details')).toHaveAttribute('open');
    expect(within(row).getByText(tr('metricsDashboard.tools.reasons.constraint_violation'))).toBeInTheDocument();
    expect(within(row).getAllByText(tr('metricsDashboard.tools.reasons.unknown')).length).toBeGreaterThan(0);
  });

  it('tolerates older payloads without the new fields', () => {
    renderTable();
    const row = screen.getByText('old_tool').closest('tr') as HTMLElement;
    expect(within(row).getAllByText('0').length).toBe(2);
  });
});
