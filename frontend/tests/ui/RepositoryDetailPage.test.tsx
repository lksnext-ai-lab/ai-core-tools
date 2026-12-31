import { screen, waitFor, within } from '@testing-library/react';
import { Route, Routes } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import RepositoryDetailPage from '../../src/pages/RepositoryDetailPage';
import { apiMock } from './apiMock';
import { renderWithProviders, tr } from './testUtils';

const { ApiError } = await vi.importActual<typeof import('../../src/services/api')>('../../src/services/api');

const serverError = (status: number, detail: string) => new ApiError(detail, status, detail);

const resource = (id: number, name: string) => ({
  resource_id: id,
  name,
  uri: `${name}.pdf`,
  file_type: '.pdf',
  created_at: '2026-01-01T10:00:00Z',
});

const media = (status: string) => ({
  media_id: 3,
  name: 'interview',
  source_type: 'upload',
  source_url: null,
  duration: null,
  language: null,
  status,
  processing_mode: null,
  error_message: null,
  create_date: '2026-01-01T10:00:00Z',
  folder_id: null,
});

const folder = (id: number, name: string) => ({
  folder_id: id,
  name,
  repository_id: 5,
  subfolders: [],
  resource_count: 0,
  folder_path: name,
});

function repository(overrides: Record<string, unknown> = {}) {
  return {
    repository_id: 5,
    silo_id: 9,
    name: 'Docs',
    created_at: '2026-01-01T10:00:00Z',
    resources: [resource(1, 'report')],
    folders: [{ folder_id: 1, name: 'HR' }],
    embedding_services: [],
    ai_services: [],
    media: [],
    ...overrides,
  };
}

async function setup(data = repository()) {
  apiMock.getApp.mockResolvedValue({ app_id: 7, name: 'Demo', user_role: 'owner' } as never);
  apiMock.getRepository.mockResolvedValue(data as never);
  apiMock.getFolderTree.mockResolvedValue({ folders: [folder(1, 'HR'), folder(2, 'Legal')] } as never);
  const view = renderWithProviders(
    <Routes>
      <Route path="/apps/:appId/repositories/:repositoryId" element={<RepositoryDetailPage />} />
    </Routes>,
    { path: '/apps/7/repositories/5' },
  );
  await screen.findByRole('button', { name: tr('repositoryDetailPage.actions.uploadFiles') });
  await screen.findAllByRole('button', { name: tr('folderTree.actions') });
  return view;
}

type View = Awaited<ReturnType<typeof setup>>;

const pdf = (name: string) => new File(['x'], name, { type: 'application/pdf' });
const fileInput = (view: View) => view.container.querySelector('input[type="file"]') as HTMLInputElement;
const savedAs = (original: string, stored: string) => tr('repositoryDetailPage.renamed.savedAs', { original, stored });
// The router probe is an <output>, which also has the status role
const notices = () => screen.queryAllByRole('status').filter((element) => element.tagName !== 'OUTPUT');
const findNotice = () => waitFor(() => {
  expect(notices()).toHaveLength(1);
  return notices()[0];
});

async function upload(view: View, names: string[], stored: string[], failed: string[] = []) {
  apiMock.uploadResources.mockResolvedValue({
    created_resources: stored.map((uri, index) => ({ resource_id: 10 + index, uri })),
    failed_files: failed.map((filename) => ({ filename, error: 'Broken file' })),
    indexing_failures: [],
  } as never);
  await view.user.upload(fileInput(view), names.map(pdf));
  await waitFor(() => expect(apiMock.getRepository).toHaveBeenCalledTimes(2));
  await screen.findByRole('button', { name: tr('repositoryDetailPage.actions.uploadFiles') });
}

async function openFolderDialog(view: View, action: 'renameFolder' | 'moveFolder' | 'deleteFolder') {
  // One button per folder, in tree order (the root one has its own name)
  await view.user.click(screen.getAllByRole('button', { name: tr('folderTree.actions') })[0]);
  await view.user.click(screen.getByRole('button', { name: tr(`folderTree.${action}`) }));
  return screen.getByRole('dialog', { name: tr(`repositoryDetailPage.modals.${action}.title`) });
}

const button = (container: HTMLElement, key: string) =>
  within(container).getByRole('button', { name: tr(`repositoryDetailPage.actions.${key}`) });

describe('Repository page: stored names', () => {
  it('tells when an uploaded file was stored under another name', async () => {
    const view = await setup();
    await upload(view, ['report.pdf'], ['report-2.pdf']);
    expect(await findNotice()).toHaveTextContent(savedAs('report.pdf', 'report-2.pdf'));
  });

  it('lists every renamed file', async () => {
    const view = await setup();
    await upload(view, ['report.pdf', 'plan.pdf', 'report.pdf'], ['report-2.pdf', 'plan.pdf', 'report-3.pdf']);
    const notice = await findNotice();
    expect(notice).toHaveTextContent(savedAs('report.pdf', 'report-2.pdf'));
    expect(notice).toHaveTextContent(savedAs('report.pdf', 'report-3.pdf'));
    expect(notice).not.toHaveTextContent('plan.pdf');
  });

  it('shows no notice when names are kept', async () => {
    const view = await setup();
    await upload(view, ['new.pdf'], ['new.pdf']);
    expect(notices()).toHaveLength(0);
  });

  it('matches the stored names when another file failed', async () => {
    const view = await setup();
    await upload(view, ['bad.pdf', 'report.pdf'], ['report-2.pdf'], ['bad.pdf']);
    expect(await findNotice()).toHaveTextContent(savedAs('report.pdf', 'report-2.pdf'));
    expect(notices()[0]).not.toHaveTextContent('bad.pdf');
    expect(screen.getByRole('alert')).toHaveTextContent('bad.pdf: Broken file');
  });

  it('tells when a moved file was renamed', async () => {
    const view = await setup();
    apiMock.moveResource.mockResolvedValue({ uri: 'report-2.pdf' } as never);
    await view.user.click(screen.getByRole('button', { name: tr('repositoryDetailPage.actions.moveFile', { name: 'report' }) }));
    const dialog = screen.getByRole('dialog', { name: tr('repositoryDetailPage.modals.moveFile.title') });
    await view.user.selectOptions(within(dialog).getByRole('combobox'), '1');
    await view.user.click(button(dialog, 'move'));
    expect(await findNotice()).toHaveTextContent(savedAs('report.pdf', 'report-2.pdf'));
  });

  it('shows the reason of a refused upload and lets the same file be picked again', async () => {
    const view = await setup();
    apiMock.uploadResources.mockRejectedValue(serverError(503, 'No upload slot is free. Try again'));
    await view.user.upload(fileInput(view), pdf('report.pdf'));
    expect(await screen.findByRole('alert')).toHaveTextContent('No upload slot is free. Try again');
    expect(fileInput(view).files).toHaveLength(0);
  });
});

describe('Repository page: refused operations', () => {
  it('shows why a folder cannot be renamed, in the dialog and then on the page', async () => {
    const view = await setup();
    apiMock.updateFolder.mockRejectedValue(serverError(409, 'A folder with this name already exists'));
    const dialog = await openFolderDialog(view, 'renameFolder');
    await view.user.click(button(dialog, 'rename'));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('A folder with this name already exists');

    await view.user.click(button(dialog, 'cancel'));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent('A folder with this name already exists');

    // Opening a dialog again starts clean
    const reopened = await openFolderDialog(view, 'renameFolder');
    expect(within(reopened).queryByRole('alert')).not.toBeInTheDocument();
  });

  it('shows why a folder cannot be moved', async () => {
    const view = await setup();
    apiMock.moveFolder.mockRejectedValue(serverError(409, 'A video or audio file is being processed'));
    const dialog = await openFolderDialog(view, 'moveFolder');
    await view.user.click(button(dialog, 'move'));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('A video or audio file is being processed');
  });

  it('reloads both lists after a failed folder deletion', async () => {
    const view = await setup();
    apiMock.deleteFolder.mockRejectedValue(serverError(500, 'Failed to delete folder completely'));
    const dialog = await openFolderDialog(view, 'deleteFolder');
    // Answering after a tick, like the network does: the page shows its loading state and remounts the tree
    apiMock.getRepository.mockImplementation((async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
      return repository({ resources: [] });
    }) as never);
    await view.user.click(button(dialog, 'delete'));

    expect(await screen.findByRole('alert')).toHaveTextContent('Failed to delete folder completely');
    await waitFor(() => expect(apiMock.getFolderTree).toHaveBeenCalledTimes(2));
    expect(apiMock.getRepository).toHaveBeenCalledTimes(2);
    expect(screen.queryByText('report')).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('keeps a document that could not be deleted and shows why', async () => {
    const view = await setup();
    apiMock.deleteResource.mockRejectedValue(serverError(500, 'The file could not be deleted'));
    await view.user.click(screen.getByRole('button', { name: tr('repositoryDetailPage.actions.deleteFile', { name: 'report' }) }));
    const dialog = screen.getByRole('dialog', { name: tr('repositoryDetailPage.modals.deleteFile.title') });
    await view.user.click(button(dialog, 'delete'));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('The file could not be deleted');
    expect(screen.getByText('report')).toBeInTheDocument();
  });

  it('uses a translated message when the server gives no reason', async () => {
    const view = await setup();
    apiMock.moveResource.mockRejectedValue(new ApiError('API Error: 500 Internal Server Error', 500));
    await view.user.click(screen.getByRole('button', { name: tr('repositoryDetailPage.actions.moveFile', { name: 'report' }) }));
    const dialog = screen.getByRole('dialog', { name: tr('repositoryDetailPage.modals.moveFile.title') });
    await view.user.click(button(dialog, 'move'));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent(tr('repositoryDetailPage.errors.moveFile'));
  });
});

describe('Repository page: media that could not be deleted', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('is kept, shows why and is polled again', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    apiMock.getMediaStatus.mockResolvedValue(media('processing') as never);
    const view = await setup(repository({ resources: [], media: [media('processing')] }));
    apiMock.deleteMedia.mockRejectedValue(serverError(500, 'The video or audio file could not be deleted'));

    const row = screen.getByRole('row', { name: /interview/ });
    // Icon buttons of a media row: move, delete
    await view.user.click(within(row).getAllByRole('button')[1]);
    const dialog = screen.getByRole('dialog', { name: tr('repositoryDetailPage.modals.deleteMedia.title') });
    await view.user.click(button(dialog, 'delete'));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('The video or audio file could not be deleted');
    expect(screen.getByRole('heading', { name: 'interview', hidden: true })).toBeInTheDocument();

    apiMock.getMediaStatus.mockClear();
    await vi.advanceTimersByTimeAsync(3000);
    expect(apiMock.getMediaStatus).toHaveBeenCalledWith(7, 5, 3);
    view.unmount();
  });
});
