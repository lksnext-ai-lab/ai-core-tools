import { screen, waitFor, within } from '@testing-library/react';
import { Route, Routes } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import MCPConfigForm from '../../src/components/forms/MCPConfigForm';
import Modal from '../../src/components/ui/Modal';
import type { McpToolCatalog, McpToolProfile } from '../../src/services/api';
import { apiError, apiMock } from './apiMock';
import { renderWithProviders, tr } from './testUtils';

const tool = { server: 'Original Server', tool: 'Search.Raw' };
const profile: McpToolProfile = { config_id: 30, profile_id: 9, name: 'Research', tools: [tool], usage_count: 1 };
const config = { config_id: 30, name: 'Connection', config: '{"secret":"not sent"}', description: '', created_at: '' };
const catalog: McpToolCatalog = {
  config_id: 30,
  status: 'complete',
  servers: [{ server: tool.server, source: 'live', status: 'complete', tools: [{ name: tool.tool, description: '' }] }],
};
const text = (key: string, options?: Record<string, unknown>) => tr(`mcpConfigsPage.profiles.${key}`, options);
const policyText = (key: string, options?: Record<string, unknown>) => tr(`agentFormPage.advanced.mcpPolicy.${key}`, options);

function openConnection(canEditProfiles = true, configId = 30) {
  const onSubmit = vi.fn(async () => {});
  const onClose = vi.fn();
  const { user, unmount } = renderWithProviders(
    <Routes>
      <Route path="/apps/:appId/mcp" element={
        <Modal isOpen onClose={onClose} title={tr('mcpConfigsPage.editTitle')}>
          <MCPConfigForm mcpConfig={{ ...config, config_id: configId }} canEditProfiles={canEditProfiles}
            onSubmit={onSubmit} onCancel={onClose} />
        </Modal>
      } />
    </Routes>, { path: '/apps/7/mcp' },
  );
  return { user, onSubmit, onClose, unmount };
}

describe('MCP connection profile management', () => {
  it('discovers by saved app and connection ID and creates a profile with original tool identity', async () => {
    apiMock.getMCPToolProfiles.mockResolvedValue([]);
    apiMock.getMCPToolsCatalog.mockResolvedValue(catalog);
    apiMock.saveMCPToolProfile.mockResolvedValue(profile);
    const { user, onSubmit } = openConnection();
    const add = await screen.findByRole('button', { name: text('add') });
    add.focus();
    await user.keyboard('{Enter}');
    const name = screen.getByRole('textbox', { name: text('name') });
    expect(name).toBeRequired();
    await waitFor(() => expect(name).toHaveFocus());
    await user.keyboard(' Research ');
    expect(screen.getByRole('button', { name: text('save') })).toBeDisabled();
    expect(screen.getByRole('button', { name: text('save') })).toHaveAccessibleDescription(text('toolsRequired'));
    await user.click(screen.getByRole('button', { name: policyText('load') }));
    const checkbox = within(await screen.findByRole('group', { name: tool.server })).getByRole('checkbox', { name: tool.tool });
    checkbox.focus();
    await user.keyboard(' ');
    expect(screen.getByRole('button', { name: text('save') })).toBeEnabled();
    expect(screen.queryByText(text('toolsRequired'))).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: text('save') }));
    const edit = await screen.findByRole('button', { name: text('editNamed', { name: profile.name }) });
    await waitFor(() => expect(edit).toHaveFocus());
    expect(apiMock.getMCPToolsCatalog).toHaveBeenCalledExactlyOnceWith(7, 30);
    expect(apiMock.testMCPConnectionWithConfig).not.toHaveBeenCalled();
    expect(apiMock.saveMCPToolProfile).toHaveBeenCalledExactlyOnceWith(7, 30, { name: profile.name, tools: [tool] }, undefined);
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('confirms edits with a fresh usage count, preserves blocked deletions, and removes the profile on retry', async () => {
    apiMock.getMCPToolProfiles.mockResolvedValue([profile]);
    apiMock.getMCPToolProfile.mockResolvedValue({ ...profile, usage_count: 4 });
    apiMock.saveMCPToolProfile.mockResolvedValue({ ...profile, name: 'Updated' });
    apiMock.deleteMCPToolProfile.mockRejectedValueOnce(apiError(409)).mockResolvedValueOnce(undefined);
    const { user, onSubmit, onClose } = openConnection();
    await user.click(await screen.findByRole('button', { name: text('editNamed', { name: profile.name }) }));
    const name = screen.getByRole('textbox', { name: text('name') });
    await waitFor(() => expect(name).toHaveFocus());
    await user.clear(name);
    await user.type(name, 'Updated');
    const save = () => screen.getByRole('button', { name: text('save') });
    await user.click(save());
    const confirmation = () => screen.findByRole('dialog', { name: text('confirmEditTitle') });
    expect(await confirmation()).toHaveTextContent(text('confirmEdit', { count: 4 }));
    expect(apiMock.saveMCPToolProfile).not.toHaveBeenCalled();
    await user.keyboard('{Escape}');
    expect(name).toHaveValue('Updated');
    await waitFor(() => expect(name).toHaveFocus());
    expect(onClose).not.toHaveBeenCalled();
    expect(apiMock.saveMCPToolProfile).not.toHaveBeenCalled();
    await user.click(save());
    await user.click(within(await confirmation()).getByRole('button', { name: text('save') }));
    expect(apiMock.saveMCPToolProfile).toHaveBeenCalledExactlyOnceWith(7, 30, { name: 'Updated', tools: [tool] }, 9);
    const edit = await screen.findByRole('button', { name: text('editNamed', { name: 'Updated' }) });
    await waitFor(() => expect(edit).toHaveFocus());

    const deleteButton = () => screen.findByRole('button', { name: text('deleteNamed', { name: 'Updated' }) });
    await user.click(await deleteButton());
    const dialog = await screen.findByRole('dialog', { name: text('delete') });
    await user.click(within(dialog).getByRole('button', { name: tr('delete') }));
    expect(await screen.findByText(text('inUse'))).toBeVisible();
    expect(apiMock.deleteMCPToolProfile).toHaveBeenCalledExactlyOnceWith(7, 30, 9);
    const retry = await deleteButton();
    await waitFor(() => expect(retry).toHaveFocus());
    await user.keyboard('{Enter}');
    const retryDialog = await screen.findByRole('dialog', { name: text('delete') });
    await user.click(within(retryDialog).getByRole('button', { name: tr('delete') }));
    await waitFor(() => expect(retry).not.toBeInTheDocument());
    expect(edit).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('button', { name: text('add') })).toHaveFocus());
    expect(apiMock.deleteMCPToolProfile).toHaveBeenCalledTimes(2);
    expect(apiMock.deleteMCPToolProfile).toHaveBeenLastCalledWith(7, 30, 9);
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('does not fetch profiles for unauthorized editors or unsaved connections', () => {
    const { unmount } = openConnection(false);
    expect(screen.queryByRole('region', { name: text('title') })).not.toBeInTheDocument();
    unmount();
    openConnection(true, 0);
    expect(screen.queryByRole('region', { name: text('title') })).not.toBeInTheDocument();
    expect(apiMock.getMCPToolProfiles).not.toHaveBeenCalled();
  });
});