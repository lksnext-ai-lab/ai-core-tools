import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import type { UserEvent } from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import MiddlewareForm from '../../src/components/forms/MiddlewareForm';
import { agentToolName } from '../../src/constants/middlewares';
import { apiMock } from './apiMock';
import { deferred, renderWithProviders, tr } from './testUtils';

/** Characterization of the "Human approval" tool-selection block of MiddlewareForm. */

const AGENTS = [
  { agent_id: 1, name: 'Support Bot', is_tool: true },
  { agent_id: 2, name: 'Not a tool', is_tool: false },
  { agent_id: 3, name: 'Data Fetcher (v2)', is_tool: true },
];
const A2A = [{ id: 9, name: 'Weather Agent', tool_name: 'a2a_weather' }];
const MCP = [
  { config_id: 30, name: 'Tickets' },
  { config_id: 31, name: 'Files' },
];

function setupApi(overrides: { agents?: unknown; a2a?: unknown; mcp?: unknown } = {}) {
  apiMock.getAgents.mockResolvedValue((overrides.agents ?? AGENTS) as never);
  apiMock.getA2AConnections.mockResolvedValue((overrides.a2a ?? A2A) as never);
  apiMock.getMCPConfigs.mockResolvedValue((overrides.mcp ?? MCP) as never);
}

function renderForm(props: Record<string, unknown> = {}) {
  const onSubmit = vi.fn().mockResolvedValue(undefined);
  const onCancel = vi.fn();
  const onDirtyChange = vi.fn();
  const view = renderWithProviders(
    <MiddlewareForm appId={7} onSubmit={onSubmit} onCancel={onCancel} onDirtyChange={onDirtyChange} {...props} />,
  );
  return { ...view, onSubmit, onCancel, onDirtyChange };
}

async function renderHitl() {
  const ctx = renderForm();
  await ctx.user.click(screen.getByRole('radio', { name: tr('middlewaresPage.types.human_in_the_loop.label') }));
  await screen.findByRole('checkbox', { name: /Support Bot/ });
  await screen.findByRole('checkbox', { name: /Weather Agent/ });
  await screen.findByText('Tickets');
  return ctx;
}

const tool = (name: string | RegExp) => screen.getByRole('checkbox', { name }) as HTMLInputElement;
const decision = (d: 'approve' | 'edit' | 'reject', toolName: string) =>
  screen.getByRole('checkbox', {
    name: tr('middlewareForm.approval.decisionAria', {
      decision: tr(`middlewareForm.approval.decisions.${d}`),
      tool: toolName,
    }),
  }) as HTMLInputElement;
const saveButton = () => screen.getByRole('button', { name: tr('formActions.create') });
const timeoutField = () => screen.getByLabelText(/Time to answer \(minutes\)/) as HTMLInputElement;
/** Sets the minutes field in one change event (user.type into the controlled number field drops/reorders characters, so a single change event is used). */
const setMinutes = (value: string) => fireEvent.change(timeoutField(), { target: { value } });
const showFirstServerTools = (user: UserEvent) =>
  user.click(screen.getAllByRole('button', { name: new RegExp(tr('middlewareForm.approval.showTools')) })[0]);
const customInput = () => screen.getByLabelText(tr('middlewareForm.approval.otherTool')) as HTMLInputElement;

async function addCustom(user: UserEvent, name: string) {
  await user.type(customInput(), name);
  await user.click(screen.getByRole('button', { name: tr('middlewareForm.approval.addTool') }));
}

beforeEach(() => {
  setupApi();
});

describe('MiddlewareForm human approval - loading', () => {
  it('does not load tools while another type is selected', async () => {
    renderForm();
    expect(screen.getByRole('radio', { name: tr('middlewaresPage.types.guardrails.label') })).toBeChecked();
    expect(apiMock.getAgents).not.toHaveBeenCalled();
    expect(apiMock.getMCPConfigs).not.toHaveBeenCalled();
    expect(apiMock.getA2AConnections).not.toHaveBeenCalled();
  });

  it('loads agents, MCP configs and A2A connections for the app when the type is chosen', async () => {
    await renderHitl();
    expect(apiMock.getAgents).toHaveBeenCalledWith(7);
    expect(apiMock.getMCPConfigs).toHaveBeenCalledWith(7);
    expect(apiMock.getA2AConnections).toHaveBeenCalledWith(7);
  });

  it('renames the untouched name to the type label', async () => {
    await renderHitl();
    expect(screen.getByLabelText(/^Name/)).toHaveValue('Human approval');
  });

  it('shows only agents marked as tools, with the sanitized tool name', async () => {
    await renderHitl();
    const group = screen.getByRole('group', { name: tr('middlewareForm.approval.agentsAsTools') });
    expect(within(group).getAllByRole('checkbox')).toHaveLength(2);
    expect(within(group).getByText('Support Bot')).toBeInTheDocument();
    expect(within(group).getByText(agentToolName('Support Bot'))).toBeInTheDocument();
    expect(agentToolName('Data Fetcher (v2)')).toBe('Data_Fetcher__v2_');
    expect(within(group).getByText('Data_Fetcher__v2_')).toBeInTheDocument();
    expect(within(group).queryByText('Not a tool')).not.toBeInTheDocument();
  });

  it('shows A2A connections by their tool name', async () => {
    await renderHitl();
    const group = screen.getByRole('group', { name: tr('middlewareForm.approval.a2aTools') });
    expect(within(group).getByText('Weather Agent')).toBeInTheDocument();
    expect(within(group).getByText('a2a_weather')).toBeInTheDocument();
  });

  it('shows the empty-state messages when there is nothing to pick', async () => {
    setupApi({ agents: [{ agent_id: 2, name: 'Not a tool', is_tool: false }], a2a: [], mcp: [] });
    const { user } = renderForm();
    await user.click(screen.getByRole('radio', { name: tr('middlewaresPage.types.human_in_the_loop.label') }));
    expect(await screen.findByText(tr('middlewareForm.approval.noAgents'))).toBeInTheDocument();
    expect(await screen.findByText(tr('middlewareForm.approval.noA2a'))).toBeInTheDocument();
    expect(await screen.findByText(tr('middlewareForm.approval.noMcpServers'))).toBeInTheDocument();
  });

  it('keeps the other groups usable when a load fails', async () => {
    apiMock.getAgents.mockRejectedValue(new Error('boom'));
    apiMock.getA2AConnections.mockRejectedValue(new Error('boom'));
    apiMock.getMCPConfigs.mockResolvedValue(MCP as never);
    const { user } = renderForm();
    await user.click(screen.getByRole('radio', { name: tr('middlewaresPage.types.human_in_the_loop.label') }));
    expect(await screen.findByText('Tickets')).toBeInTheDocument();
    expect(screen.getByText(tr('middlewareForm.approval.noAgents'))).toBeInTheDocument();
    expect(screen.getByText(tr('middlewareForm.approval.noA2a'))).toBeInTheDocument();
    await addCustom(user, 'send_email');
    expect(tool('send_email')).toBeChecked();
  });
});

describe('MiddlewareForm human approval - MCP tools', () => {
  it('lists MCP servers with a lazy "show tools" button and does not call the server up front', async () => {
    await renderHitl();
    expect(screen.getAllByRole('button', { name: new RegExp(tr('middlewareForm.approval.showTools')) })).toHaveLength(2);
    expect(apiMock.testMCPConnection).not.toHaveBeenCalled();
  });

  it('loads the tools of one server on demand and makes them selectable', async () => {
    apiMock.testMCPConnection.mockResolvedValue({
      status: 'success',
      tools: [{ name: 'create_ticket' }, { name: 'close_ticket' }],
    } as never);
    const { user } = await renderHitl();
    await showFirstServerTools(user);
    expect(apiMock.testMCPConnection).toHaveBeenCalledWith(7, 30);
    expect(await screen.findByRole('checkbox', { name: 'create_ticket' })).not.toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'close_ticket' })).toBeInTheDocument();
    // The button of the loaded server is gone; the other server keeps its own.
    expect(screen.getAllByRole('button', { name: new RegExp(tr('middlewareForm.approval.showTools')) })).toHaveLength(1);

    await user.click(screen.getByRole('checkbox', { name: 'create_ticket' }));
    expect(screen.getByRole('checkbox', { name: 'create_ticket' })).toBeChecked();
    expect(decision('approve', 'create_ticket')).toBeChecked();
  });

  it('shows a loading label and disables the other show-tools buttons while loading', async () => {
    const pending = deferred<unknown>();
    apiMock.testMCPConnection.mockReturnValue(pending.promise as never);
    const { user } = await renderHitl();
    await showFirstServerTools(user);
    expect(await screen.findByRole('button', { name: new RegExp(`^${tr('middlewareForm.approval.loadingTools')}`) })).toBeDisabled();
    expect(screen.getByRole('button', { name: new RegExp(tr('middlewareForm.approval.showTools')) })).toBeDisabled();
    pending.resolve({ status: 'success', tools: [] });
    expect(await screen.findByText(tr('middlewareForm.approval.noTools'))).toBeInTheDocument();
  });

  it('shows the server message when the connection test does not succeed, and allows retrying', async () => {
    apiMock.testMCPConnection.mockResolvedValue({ status: 'error', message: 'Bad credentials' } as never);
    const { user } = await renderHitl();
    await showFirstServerTools(user);
    expect(await screen.findByText('Bad credentials')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: new RegExp(tr('middlewareForm.approval.showTools')) })).toHaveLength(2);
  });

  it('falls back to the generic message when a failed test has no message', async () => {
    apiMock.testMCPConnection.mockResolvedValue({ status: 'error' } as never);
    const { user } = await renderHitl();
    await showFirstServerTools(user);
    expect(await screen.findByText(tr('middlewareForm.mcp.connectionFailed'))).toBeInTheDocument();
  });

  it('shows the error message when the request throws', async () => {
    apiMock.testMCPConnection.mockRejectedValue(new Error('Network down'));
    const { user } = await renderHitl();
    await showFirstServerTools(user);
    expect(await screen.findByText('Network down')).toBeInTheDocument();
  });
});

describe('MiddlewareForm human approval - selecting tools', () => {
  it('shows no decisions table until a tool is selected', async () => {
    await renderHitl();
    expect(screen.queryByText(tr('middlewareForm.approval.reviewerActions'))).not.toBeInTheDocument();
  });

  it('selects an agent tool with approve and reject by default, and deselects it again', async () => {
    const { user } = await renderHitl();
    await user.click(tool(/Support Bot/));
    expect(tool(/Support Bot/)).toBeChecked();
    expect(screen.getByText(tr('middlewareForm.approval.reviewerActions'))).toBeInTheDocument();
    expect(decision('approve', 'Support_Bot')).toBeChecked();
    expect(decision('edit', 'Support_Bot')).not.toBeChecked();
    expect(decision('reject', 'Support_Bot')).toBeChecked();

    await user.click(tool(/Support Bot/));
    expect(tool(/Support Bot/)).not.toBeChecked();
    expect(screen.queryByText(tr('middlewareForm.approval.reviewerActions'))).not.toBeInTheDocument();
  });

  it('selects A2A tools under their tool name', async () => {
    const { user } = await renderHitl();
    await user.click(tool(/Weather Agent/));
    expect(decision('approve', 'a2a_weather')).toBeChecked();
  });

  it('lists every selected tool in the decisions table', async () => {
    const { user } = await renderHitl();
    await user.click(tool(/Support Bot/));
    await user.click(tool(/Weather Agent/));
    const table = screen.getByRole('table');
    expect(within(table).getByText('Support_Bot')).toBeInTheDocument();
    expect(within(table).getByText('a2a_weather')).toBeInTheDocument();
  });

  it('toggles each decision of a tool independently', async () => {
    const { user } = await renderHitl();
    await user.click(tool(/Support Bot/));
    await user.click(decision('edit', 'Support_Bot'));
    expect(decision('edit', 'Support_Bot')).toBeChecked();
    await user.click(decision('approve', 'Support_Bot'));
    expect(decision('approve', 'Support_Bot')).not.toBeChecked();
    expect(decision('reject', 'Support_Bot')).toBeChecked();
    await user.click(decision('approve', 'Support_Bot'));
    expect(decision('approve', 'Support_Bot')).toBeChecked();
  });

  it('keeps a deselected-and-reselected tool at the default decisions', async () => {
    const { user } = await renderHitl();
    await user.click(tool(/Support Bot/));
    await user.click(decision('edit', 'Support_Bot'));
    await user.click(tool(/Support Bot/));
    await user.click(tool(/Support Bot/));
    expect(decision('edit', 'Support_Bot')).not.toBeChecked();
  });
});

describe('MiddlewareForm human approval - custom tools', () => {
  it('disables Add until a name is typed', async () => {
    const { user } = await renderHitl();
    const add = screen.getByRole('button', { name: tr('middlewareForm.approval.addTool') });
    expect(add).toBeDisabled();
    await user.type(customInput(), '   ');
    expect(add).toBeDisabled();
    await user.type(customInput(), 'x');
    expect(add).toBeEnabled();
  });

  it('adds a custom tool with the button, trimmed, clears the input and shows it checked', async () => {
    const { user } = await renderHitl();
    await addCustom(user, '  send_email  ');
    expect(customInput()).toHaveValue('');
    expect(tool('send_email')).toBeChecked();
    expect(decision('approve', 'send_email')).toBeChecked();
    expect(decision('reject', 'send_email')).toBeChecked();
    expect(decision('edit', 'send_email')).not.toBeChecked();
  });

  it('adds a custom tool with Enter without submitting the form', async () => {
    const { user, onSubmit } = await renderHitl();
    await user.type(customInput(), 'delete_user{Enter}');
    expect(tool('delete_user')).toBeChecked();
    expect(customInput()).toHaveValue('');
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('ignores a duplicate custom name instead of toggling it off', async () => {
    const { user } = await renderHitl();
    await addCustom(user, 'send_email');
    await user.type(customInput(), 'send_email{Enter}');
    expect(tool('send_email')).toBeChecked();
    expect(customInput()).toHaveValue('');
  });

  it('can uncheck a custom tool, which removes it everywhere', async () => {
    const { user } = await renderHitl();
    await addCustom(user, 'send_email');
    await user.click(tool('send_email'));
    expect(screen.queryByRole('checkbox', { name: 'send_email' })).not.toBeInTheDocument();
    expect(screen.queryByRole('table')).not.toBeInTheDocument();
  });

  it('typing a known tool name via the custom field just selects the known tool (no extra checkbox)', async () => {
    const { user } = await renderHitl();
    await addCustom(user, 'Support_Bot');
    expect(tool(/Support Bot/)).toBeChecked();
    expect(screen.queryByRole('checkbox', { name: 'Support_Bot' })).not.toBeInTheDocument();
    expect(screen.getAllByRole('checkbox', { name: /Support_Bot/ })).toHaveLength(1 + 3); // tool + 3 decision boxes
  });

  it('shows a selected MCP-only tool as a custom checkbox until the server tools are loaded', async () => {
    const { user } = await renderHitl();
    await addCustom(user, 'create_ticket');
    expect(screen.getAllByRole('checkbox', { name: 'create_ticket' })).toHaveLength(1);
    apiMock.testMCPConnection.mockResolvedValue({ status: 'success', tools: [{ name: 'create_ticket' }] } as never);
    await showFirstServerTools(user);
    // Wait for the load to finish (the first server's button is gone), then the tool lives in the server group.
    await waitFor(() =>
      expect(screen.getAllByRole('button', { name: new RegExp(tr('middlewareForm.approval.showTools')) })).toHaveLength(1));
    const serverGroup = screen.getByText('Tickets').parentElement?.parentElement as HTMLElement;
    const inServer = within(serverGroup).getByRole('checkbox', { name: 'create_ticket' });
    expect(inServer).toBeChecked();
    expect(screen.getAllByRole('checkbox', { name: 'create_ticket' })).toEqual([inServer]);
  });
});

describe('MiddlewareForm human approval - editing an existing middleware', () => {
  it('shows saved tools that are not known as checked custom tools that can be unchecked', async () => {
    const middleware = {
      middleware_id: 4,
      name: 'Approvals',
      description: 'd',
      middleware_type: 'human_in_the_loop',
      config: {
        interrupt_on: {
          Support_Bot: { allowed_decisions: ['approve'] },
          legacy_tool: { allowed_decisions: ['approve', 'edit', 'reject'] },
        },
        description_prefix: 'Tool execution requires approval',
        approval_timeout_seconds: 7200,
      },
    };
    const { user, onSubmit } = renderForm({ middleware });
    await screen.findByRole('checkbox', { name: /Support Bot/ });
    expect(tool(/Support Bot/)).toBeChecked();
    expect(tool('legacy_tool')).toBeChecked();
    expect(timeoutField()).toHaveValue(120);
    expect(decision('approve', 'Support_Bot')).toBeChecked();
    expect(decision('reject', 'Support_Bot')).not.toBeChecked();

    await user.click(tool('legacy_tool'));
    await user.click(screen.getByRole('button', { name: tr('formActions.update') }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalled());
    expect(onSubmit).toHaveBeenCalledWith({
      name: 'Approvals',
      description: 'd',
      middleware_type: 'human_in_the_loop',
      config: {
        interrupt_on: { Support_Bot: { allowed_decisions: ['approve'] } },
        description_prefix: 'Tool execution requires approval',
        approval_timeout_seconds: 7200,
      },
    });
  });
});

describe('MiddlewareForm human approval - validation and submit', () => {
  it('shows no error before the first submit attempt', async () => {
    await renderHitl();
    expect(screen.queryByText(tr('middlewareForm.validation.selectApprovalTool'))).not.toBeInTheDocument();
  });

  it('requires at least one tool, does not submit, and focuses the custom tool field', async () => {
    const { user, onSubmit } = await renderHitl();
    await user.click(saveButton());
    expect(await screen.findByText(tr('middlewareForm.validation.selectApprovalTool'))).toBeInTheDocument();
    expect(onSubmit).not.toHaveBeenCalled();
    expect(customInput()).toHaveFocus();
    expect(customInput()).toHaveAccessibleDescription(tr('middlewareForm.validation.selectApprovalTool'));
  });

  it('clears the tool error live once a tool is selected', async () => {
    const { user } = await renderHitl();
    await user.click(saveButton());
    await screen.findByText(tr('middlewareForm.validation.selectApprovalTool'));
    await user.click(tool(/Support Bot/));
    expect(screen.queryByText(tr('middlewareForm.validation.selectApprovalTool'))).not.toBeInTheDocument();
  });

  it('rejects a tool without decisions, names the tool and focuses its first decision box', async () => {
    const { user, onSubmit } = await renderHitl();
    await user.click(tool(/Support Bot/));
    await user.click(decision('approve', 'Support_Bot'));
    await user.click(decision('reject', 'Support_Bot'));
    await user.click(saveButton());
    expect(await screen.findByText(tr('middlewareForm.validation.allowDecision', { tool: 'Support_Bot' }))).toBeInTheDocument();
    expect(onSubmit).not.toHaveBeenCalled();
    expect(decision('approve', 'Support_Bot')).toHaveFocus();
  });

  it('reports the first tool without decisions when several are selected', async () => {
    const { user } = await renderHitl();
    await addCustom(user, 'alpha');
    await addCustom(user, 'beta');
    await user.click(decision('approve', 'beta'));
    await user.click(decision('reject', 'beta'));
    await user.click(saveButton());
    expect(await screen.findByText(tr('middlewareForm.validation.allowDecision', { tool: 'beta' }))).toBeInTheDocument();
    expect(decision('approve', 'beta')).toHaveFocus();
  });

  it.each(['0', '10081'])('rejects an approval time of %s minutes and focuses the field', async (minutes) => {
    const { user, onSubmit } = await renderHitl();
    await user.click(tool(/Support Bot/));
    setMinutes(minutes);
    await user.click(saveButton());
    expect(await screen.findByText(tr('middlewareForm.validation.approvalTimeout'))).toBeInTheDocument();
    expect(onSubmit).not.toHaveBeenCalled();
    expect(timeoutField()).toHaveFocus();
  });

  it('[known quirk] rejects an empty approval time while the field still shows 60', async () => {
    const { user, onSubmit } = await renderHitl();
    await user.click(tool(/Support Bot/));
    setMinutes('');
    // KNOWN BUG (characterized, not endorsed): the field falls back to 60 while the stored value is ''. Flip this expectation when fixed.
    expect(timeoutField()).toHaveValue(60);
    await user.click(saveButton());
    expect(await screen.findByText(tr('middlewareForm.validation.approvalTimeout'))).toBeInTheDocument();
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it.each([
    ['1', 60],
    ['10080', 604800],
  ])('accepts the boundary approval time of %s minutes', async (minutes, seconds) => {
    const { user, onSubmit } = await renderHitl();
    await user.click(tool(/Support Bot/));
    setMinutes(minutes);
    await user.click(saveButton());
    await waitFor(() => expect(onSubmit).toHaveBeenCalled());
    expect(onSubmit.mock.calls[0][0].config.approval_timeout_seconds).toBe(seconds);
  });

  it('focuses the first invalid field in form order and shows a summary with several errors', async () => {
    const { user, onSubmit } = await renderHitl();
    await user.clear(screen.getByLabelText(/^Name/));
    await user.click(saveButton());
    expect(await screen.findByText(tr('middlewareForm.validation.summaryTitle', { count: 2 }))).toBeInTheDocument();
    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByLabelText(/^Name/)).toHaveFocus();
    expect(screen.getByRole('button', { name: tr('middlewareForm.validation.selectApprovalTool') })).toBeInTheDocument();
  });

  it('focuses the timeout before the tool field when both are invalid', async () => {
    const { user } = await renderHitl();
    setMinutes('0');
    await user.click(saveButton());
    expect((await screen.findAllByText(tr('middlewareForm.validation.selectApprovalTool'))).length).toBeGreaterThan(0);
    expect(timeoutField()).toHaveFocus();
  });

  it('submits the exact payload with defaults', async () => {
    const { user, onSubmit } = await renderHitl();
    await user.click(tool(/Support Bot/));
    await user.click(saveButton());
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    expect(onSubmit).toHaveBeenCalledWith({
      name: 'Human approval',
      description: '',
      middleware_type: 'human_in_the_loop',
      config: {
        interrupt_on: { Support_Bot: { allowed_decisions: ['approve', 'reject'] } },
        description_prefix: 'Tool execution requires approval',
        approval_timeout_seconds: 3600,
      },
    });
  });

  it('submits a mixed selection, custom decisions (in canonical order), name, description and timeout', async () => {
    apiMock.testMCPConnection.mockResolvedValue({ status: 'success', tools: [{ name: 'create_ticket' }] } as never);
    const { user, onSubmit } = await renderHitl();
    await user.click(tool(/Weather Agent/));
    await showFirstServerTools(user);
    await user.click(await screen.findByRole('checkbox', { name: 'create_ticket' }));
    await addCustom(user, 'send_email');
    await user.click(decision('edit', 'send_email'));
    await user.click(decision('approve', 'send_email'));
    await user.click(decision('reject', 'a2a_weather'));
    await user.click(decision('edit', 'a2a_weather'));

    const name = screen.getByLabelText(/^Name/);
    await user.clear(name);
    await user.type(name, '  Needs sign-off  ');
    await user.type(screen.getByLabelText(/^Description/), ' Be careful ');
    setMinutes('15');
    await user.click(saveButton());

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    expect(onSubmit).toHaveBeenCalledWith({
      name: 'Needs sign-off',
      description: 'Be careful',
      middleware_type: 'human_in_the_loop',
      config: {
        interrupt_on: {
          a2a_weather: { allowed_decisions: ['approve', 'edit'] },
          create_ticket: { allowed_decisions: ['approve', 'reject'] },
          send_email: { allowed_decisions: ['edit', 'reject'] },
        },
        description_prefix: 'Tool execution requires approval',
        approval_timeout_seconds: 900,
      },
    });
  });

  it('shows the server error when saving fails and keeps the selection', async () => {
    const { user, onSubmit } = await renderHitl();
    onSubmit.mockRejectedValueOnce(new Error('Server says no'));
    await user.click(tool(/Support Bot/));
    await user.click(saveButton());
    expect(await screen.findByText('Server says no')).toBeInTheDocument();
    expect(tool(/Support Bot/)).toBeChecked();
  });

  it('reports dirty state once a tool is selected', async () => {
    const { user, onDirtyChange } = await renderHitl();
    await user.click(tool(/Support Bot/));
    await waitFor(() => expect(onDirtyChange).toHaveBeenLastCalledWith(true));
  });

  it('calls onCancel from the cancel button', async () => {
    const { user, onCancel } = await renderHitl();
    await user.click(screen.getByRole('button', { name: tr('formActions.cancel') }));
    expect(onCancel).toHaveBeenCalled();
  });
});
