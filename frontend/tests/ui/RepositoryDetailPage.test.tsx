import { act, configure, screen, waitFor, within } from '@testing-library/react';
import { Route, Routes } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import RepositoryDetailPage from '../../src/pages/RepositoryDetailPage';
import i18n from '../../src/i18n';
import { apiMock } from './apiMock';
import { deferred, renderWithProviders, tr, trPattern } from './testUtils';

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

function mockApi(data: ReturnType<typeof repository>) {
  apiMock.getApp.mockResolvedValue({ app_id: 7, name: 'Demo', user_role: 'owner' } as never);
  apiMock.getRepository.mockResolvedValue(data as never);
  apiMock.getFolderTree.mockResolvedValue({ folders: [folder(1, 'HR'), folder(2, 'Legal')] } as never);
}

function renderPage() {
  return renderWithProviders(
    <Routes>
      <Route path="/apps/:appId/repositories/:repositoryId" element={<RepositoryDetailPage />} />
    </Routes>,
    { path: '/apps/7/repositories/5' },
  );
}

async function setup(data = repository()) {
  mockApi(data);
  const view = renderPage();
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

// `created` holds [name the server received, stored name] pairs
async function upload(view: View, created: Array<[string, string]>, failed: string[] = []) {
  apiMock.uploadResources.mockResolvedValue({
    created_resources: created.map(([original_filename, uri], index) => ({ resource_id: 10 + index, uri, original_filename })),
    failed_files: failed.map((filename) => ({ filename, error: 'Broken file' })),
    indexing_failures: [],
  } as never);
  await view.user.upload(fileInput(view), [...created.map(([name]) => name), ...failed].map(pdf));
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
    await upload(view, [['report.pdf', 'report-2.pdf']]);
    expect(await findNotice()).toHaveTextContent(savedAs('report.pdf', 'report-2.pdf'));
  });

  it('lists every renamed file', async () => {
    const view = await setup();
    await upload(view, [['report.pdf', 'report-2.pdf'], ['plan.pdf', 'plan.pdf'], ['report.pdf', 'report-3.pdf']]);
    const notice = await findNotice();
    expect(notice).toHaveTextContent(savedAs('report.pdf', 'report-2.pdf'));
    expect(notice).toHaveTextContent(savedAs('report.pdf', 'report-3.pdf'));
    expect(notice).not.toHaveTextContent('plan.pdf');
  });

  it('shows no notice when names are kept', async () => {
    const view = await setup();
    await upload(view, [['new.pdf', 'new.pdf']]);
    expect(notices()).toHaveLength(0);
  });

  it('uses the name the server received, with a failed file in the same upload', async () => {
    const view = await setup();
    await upload(view, [['report.pdf', 'report-2.pdf']], ['bad.pdf']);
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
  it('shows why a folder cannot be renamed, in that dialog only', async () => {
    const view = await setup();
    apiMock.updateFolder.mockRejectedValue(serverError(409, 'A folder with this name already exists'));
    const dialog = await openFolderDialog(view, 'renameFolder');
    await view.user.click(button(dialog, 'rename'));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('A folder with this name already exists');

    await view.user.click(button(dialog, 'cancel'));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();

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

  it('reloads both lists after a failed folder deletion, without replacing the page', async () => {
    const view = await setup();
    apiMock.deleteFolder.mockRejectedValue(serverError(500, 'Failed to delete folder completely'));
    const dialog = await openFolderDialog(view, 'deleteFolder');
    const reload = deferred<ReturnType<typeof repository>>();
    apiMock.getRepository.mockReturnValue(reload.promise as never);
    await view.user.click(button(dialog, 'delete'));

    expect(await screen.findByRole('alert')).toHaveTextContent('Failed to delete folder completely');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(document.activeElement).toContainElement(screen.getByRole('alert'));
    expect(document.body).not.toHaveFocus();
    // Still on screen while the reload runs
    expect(screen.getByText('report')).toBeInTheDocument();
    await waitFor(() => expect(apiMock.getFolderTree).toHaveBeenCalledTimes(2));
    reload.resolve(repository({ resources: [] }));
    await waitFor(() => expect(screen.queryByText('report')).not.toBeInTheDocument());
  });

  it('keeps the reason of the failed deletion when the reload fails too', async () => {
    const view = await setup();
    apiMock.deleteFolder.mockRejectedValue(serverError(500, 'Failed to delete folder completely'));
    const dialog = await openFolderDialog(view, 'deleteFolder');
    const reload = deferred<ReturnType<typeof repository>>();
    apiMock.getRepository.mockReturnValue(reload.promise as never);
    await view.user.click(button(dialog, 'delete'));
    await screen.findByRole('alert');
    await act(async () => reload.reject(new Error('down')));

    expect(screen.getByRole('alert')).toHaveTextContent('Failed to delete folder completely');
  });

  it.each(['succeeds', 'fails'])('ignores a slow reload that %s after a newer one', async (outcome) => {
    const view = await setup();
    apiMock.deleteFolder.mockRejectedValue(serverError(500, 'Failed to delete folder completely'));
    const dialog = await openFolderDialog(view, 'deleteFolder');
    const slow = deferred<ReturnType<typeof repository>>();
    apiMock.getRepository.mockReturnValue(slow.promise as never);
    await view.user.click(button(dialog, 'delete'));
    await screen.findByRole('alert');

    apiMock.deleteResource.mockResolvedValue(undefined as never);
    apiMock.getRepository.mockResolvedValue(repository({ resources: [] }) as never);
    const deletion = await openRow(view, fileButton('deleteFile'), 'deleteFile');
    await view.user.click(button(deletion, 'delete'));
    await waitFor(() => expect(screen.queryByText('report')).not.toBeInTheDocument());

    await act(async () => (outcome === 'fails' ? slow.reject(new Error('down')) : slow.resolve(repository())));
    expect(screen.queryByText('report')).not.toBeInTheDocument();
    expect(screen.queryByText(tr('repositoryDetailPage.errors.loadRepository'))).not.toBeInTheDocument();
  });

  it('goes back to the root when the selected folder is gone after a reload', async () => {
    const view = await setup();
    apiMock.deleteFolder.mockRejectedValue(serverError(500, 'Failed to delete folder completely'));
    await view.user.click(screen.getAllByRole('button', { name: 'HR' })[0]); // the tree's one
    expect(screen.queryByText('report')).not.toBeInTheDocument();
    const dialog = await openFolderDialog(view, 'deleteFolder');
    apiMock.getRepository.mockResolvedValue(repository({ folders: [] }) as never);
    await view.user.click(button(dialog, 'delete'));

    expect(await screen.findByText('report')).toBeInTheDocument();
    const breadcrumb = screen.getByRole('navigation', { name: tr('repositoryDetailPage.folderPath') });
    expect(within(breadcrumb).getByRole('button', { name: tr('repositoryDetailPage.root') })).toHaveAttribute('aria-current', 'page');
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

const deleteButtonOfMedia = () =>
  // Icon buttons of a media row: move, delete
  within(screen.getByRole('row', { name: /interview/ })).getAllByRole('button')[1];

const withMedia = () => repository({ resources: [], media: [media('processing')] });

describe('Repository page: media polling', () => {
  afterEach(() => {
    vi.useRealTimers();
    configure({ reactStrictMode: false });
  });

  it('keeps a media item that could not be deleted and polls it again', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    apiMock.getMediaStatus.mockResolvedValue(media('processing') as never);
    const view = await setup(withMedia());
    apiMock.deleteMedia.mockRejectedValue(serverError(500, 'The video or audio file could not be deleted'));

    await view.user.click(deleteButtonOfMedia());
    const dialog = screen.getByRole('dialog', { name: tr('repositoryDetailPage.modals.deleteMedia.title') });
    await view.user.click(button(dialog, 'delete'));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('The video or audio file could not be deleted');
    expect(screen.getByRole('heading', { name: 'interview', hidden: true })).toBeInTheDocument();

    apiMock.getMediaStatus.mockClear();
    await vi.advanceTimersByTimeAsync(3000);
    expect(apiMock.getMediaStatus).toHaveBeenCalledWith(7, 5, 3);
  });

  it('does not restart polling when the deletion fails after the page is left', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const view = await setup(withMedia());
    const deletion = deferred<void>();
    apiMock.deleteMedia.mockReturnValue(deletion.promise as never);
    await view.user.click(deleteButtonOfMedia());
    await view.user.click(button(screen.getByRole('dialog'), 'delete'));

    view.unmount();
    deletion.reject(serverError(500, 'late'));
    await vi.advanceTimersByTimeAsync(10000);
    expect(apiMock.getMediaStatus).not.toHaveBeenCalled();
  });

  it('does not start polling when the repository arrives after the page is left', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mockApi(withMedia());
    const load = deferred<ReturnType<typeof repository>>();
    apiMock.getRepository.mockReturnValue(load.promise as never);
    const view = renderPage();

    view.unmount();
    load.resolve(withMedia());
    await vi.advanceTimersByTimeAsync(10000);
    expect(apiMock.getMediaStatus).not.toHaveBeenCalled();
  });

  it('still polls in StrictMode', async () => {
    configure({ reactStrictMode: true }); // mounts, unmounts and mounts again
    vi.useFakeTimers({ shouldAdvanceTime: true });
    apiMock.getMediaStatus.mockResolvedValue(media('processing') as never);
    mockApi(withMedia());
    renderPage();
    await screen.findByRole('row', { name: /interview/ });

    await vi.advanceTimersByTimeAsync(3000);
    expect(apiMock.getMediaStatus).toHaveBeenCalledWith(7, 5, 3);
  });
});

type DialogCase = {
  readonly title: string;
  readonly method: string;
  readonly confirmKey: string;
  readonly fallbackKey: string;
  readonly open: (view: View) => Promise<HTMLElement>;
  /** The folder deletion closes its dialog and reports on the page. */
  readonly onPage?: boolean;
};

const openDialog = (modal: string) => screen.getByRole('dialog', { name: tr(`repositoryDetailPage.modals.${modal}.title`) });

async function openRow(view: View, name: string | HTMLElement, modal: string) {
  await view.user.click(typeof name === 'string' ? screen.getByRole('button', { name }) : name);
  return openDialog(modal);
}

const fileButton = (action: 'moveFile' | 'deleteFile') => tr(`repositoryDetailPage.actions.${action}`, { name: 'report' });
const mediaButtons = () => within(screen.getByRole('row', { name: /interview/ })).getAllByRole('button');

const DIALOGS: DialogCase[] = [
  {
    title: 'create folder', method: 'createFolder', confirmKey: 'actions.create', fallbackKey: 'createFolder',
    open: async (view) => {
      await view.user.click(screen.getByRole('button', { name: tr('folderTree.createFolder') }));
      const dialog = openDialog('createFolder');
      await view.user.type(within(dialog).getByRole('textbox'), 'New');
      return dialog;
    },
  },
  {
    title: 'rename folder', method: 'updateFolder', confirmKey: 'actions.rename', fallbackKey: 'renameFolder',
    open: (view) => openFolderDialog(view, 'renameFolder'),
  },
  {
    title: 'move folder', method: 'moveFolder', confirmKey: 'actions.move', fallbackKey: 'moveFolder',
    open: (view) => openFolderDialog(view, 'moveFolder'),
  },
  {
    title: 'delete folder', method: 'deleteFolder', confirmKey: 'actions.delete', fallbackKey: 'deleteFolder', onPage: true,
    open: (view) => openFolderDialog(view, 'deleteFolder'),
  },
  {
    title: 'delete file', method: 'deleteResource', confirmKey: 'actions.delete', fallbackKey: 'deleteFile',
    open: (view) => openRow(view, fileButton('deleteFile'), 'deleteFile'),
  },
  {
    title: 'move file', method: 'moveResource', confirmKey: 'actions.move', fallbackKey: 'moveFile',
    open: (view) => openRow(view, fileButton('moveFile'), 'moveFile'),
  },
  {
    title: 'delete media', method: 'deleteMedia', confirmKey: 'actions.delete', fallbackKey: 'deleteMedia',
    open: (view) => openRow(view, mediaButtons()[1], 'deleteMedia'),
  },
  {
    title: 'move media', method: 'moveMedia', confirmKey: 'actions.move', fallbackKey: 'moveMedia',
    open: (view) => openRow(view, mediaButtons()[0], 'moveMedia'),
  },
  {
    title: 'upload media', method: 'addYouTube', confirmKey: 'upload.upload', fallbackKey: 'uploadMedia',
    open: async (view) => {
      const dialog = await openRow(view, tr('repositoryDetailPage.actions.uploadMedia'), 'uploadMedia');
      await view.user.click(within(dialog).getByRole('button', { name: tr('repositoryDetailPage.upload.youtubeUrl') }));
      await view.user.type(within(dialog).getByRole('textbox', { name: trPattern('repositoryDetailPage.upload.youtubeUrl') }), 'https://youtu.be/x');
      return dialog;
    },
  },
];

const everything = () =>
  repository({
    media: [media('ready')],
    transcription_service_id: 4,
    ai_services: [{ service_id: 4, name: 'Whisper' }],
  });

describe.each(DIALOGS)('Repository page: a failure in the $title dialog', (dialogCase) => {
  async function fail(detail: string) {
    const view = await setup(everything());
    apiMock[dialogCase.method].mockRejectedValue(serverError(409, detail) as never);
    const dialog = await dialogCase.open(view);
    await view.user.click(within(dialog).getByRole('button', { name: tr(`repositoryDetailPage.${dialogCase.confirmKey}`) }));
    const alert = await screen.findByText(detail.trim() || tr(`repositoryDetailPage.errors.${dialogCase.fallbackKey}`));
    return { view, dialog, alert };
  }

  it('shows the server message', async () => {
    const { dialog, alert } = await fail('The repository is busy');
    if (dialogCase.onPage) expect(dialog).not.toBeInTheDocument();
    else {
      expect(dialog).toContainElement(alert);
      // Disabling the button dropped the focus; it must not leave the dialog
      expect(document.activeElement).not.toBe(dialog);
      expect(document.activeElement).toContainElement(alert);
      expect(dialog).toContainElement(document.activeElement as HTMLElement);
    }
  });

  it('uses the translated message for a blank one', async () => {
    const { alert } = await fail('  ');
    expect(alert).toBeInTheDocument();
  });
});

describe('Repository page: a running dialog request', () => {
  it('cannot be repeated or dismissed, and its failure stays in that dialog', async () => {
    const view = await setup();
    const deletion = deferred<void>();
    apiMock.deleteResource.mockReturnValue(deletion.promise as never);
    const dialog = await openRow(view, fileButton('deleteFile'), 'deleteFile');
    await view.user.click(button(dialog, 'delete'));

    expect(button(dialog, 'delete')).toBeDisabled();
    expect(button(dialog, 'cancel')).toBeDisabled();
    await view.user.click(button(dialog, 'delete'));
    await view.user.keyboard('{Escape}');
    await view.user.click(within(dialog).getByRole('button', { name: tr('close') }));
    expect(dialog).toBeInTheDocument();
    expect(apiMock.deleteResource).toHaveBeenCalledTimes(1);

    deletion.reject(serverError(409, 'The repository is busy'));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('The repository is busy');

    // Read in the dialog: not repeated on the page, nor in another dialog
    await view.user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    const other = await openRow(view, fileButton('moveFile'), 'moveFile');
    expect(within(other).queryByRole('alert')).not.toBeInTheDocument();
  });
});

describe('Repository page: refused document upload', () => {
  it('uses the translated message for a blank one', async () => {
    const view = await setup();
    apiMock.uploadResources.mockRejectedValue(serverError(503, ''));
    await view.user.upload(fileInput(view), pdf('report.pdf'));
    expect(await screen.findByRole('alert')).toHaveTextContent(tr('repositoryDetailPage.errors.uploadFiles'));
  });
});

describe('RepositoryDetailPage indexing states', () => {
  const documents = repository({
    resources: [
      { ...resource(1, 'sheet'), status: 'not_indexed', error_message: null },
      { ...resource(2, 'broken'), status: 'error', error_message: 'The embedding service rejected its API key' },
      { ...resource(3, 'fresh'), status: 'error', error_message: 'server text', indexing_pending: true },
      { ...resource(4, 'fine'), status: 'indexed', error_message: null },
      { ...resource(5, 'old'), status: null, error_message: null },
    ],
  });

  const row = (name: string) => screen.getByText(name).closest('tr') as HTMLElement;
  const reindexButton = (name: string) =>
    screen.queryByRole('button', { name: tr('repositoryDetailPage.reindex.ariaLabel', { name }) });
  const states = ['notIndexed', 'failed', 'pending'].map((key) => `repositoryDetailPage.indexing.${key}`);

  it.each(['en', 'es', 'eu'])('tells the states apart in text (%s)', async (language) => {
    await i18n.changeLanguage(language);
    await setup(documents);

    expect(new Set(states.map((key) => tr(key))).size).toBe(3);
    expect(within(row('sheet')).getByText(tr(states[0]))).toBeInTheDocument();
    expect(within(row('sheet')).getByText(tr('repositoryDetailPage.indexing.notIndexedHelp'))).toBeInTheDocument();
    expect(within(row('broken')).getByText(tr(states[1]))).toBeInTheDocument();
    expect(within(row('broken')).getByText('The embedding service rejected its API key')).toBeInTheDocument();
    expect(within(row('fresh')).getByText(tr(states[2]))).toBeInTheDocument();
    expect(within(row('fresh')).getByText(tr('repositoryDetailPage.indexing.pendingHelp'))).toBeInTheDocument();
    expect(within(row('fresh')).queryByText(tr(states[1]))).not.toBeInTheDocument();
    for (const name of ['fine', 'old']) {
      for (const key of states) expect(within(row(name)).queryByText(tr(key))).not.toBeInTheDocument();
    }
  });

  it('does not offer to re-index a file that is not indexed by design', async () => {
    await setup(documents);

    expect(reindexButton('sheet')).not.toBeInTheDocument();
    for (const name of ['broken', 'fresh', 'fine', 'old']) expect(reindexButton(name)).toBeInTheDocument();
  });

  it('keeps the name cell wide enough for the state, and says to reload while it is pending', async () => {
    await setup(documents);

    expect(screen.getByText('fresh').parentElement).toHaveClass('min-w-56');
    expect(within(row('fresh')).getByText(/Reload the page/)).toBeInTheDocument();
  });
});
