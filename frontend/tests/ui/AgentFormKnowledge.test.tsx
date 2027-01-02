import { act, screen, waitFor, within } from '@testing-library/react';
import { Link, Route, Routes } from 'react-router-dom';
import { describe, expect, it } from 'vitest';

import AgentFormPage from '../../src/pages/AgentFormPage';
import { ApiError } from '../../src/services/api';
import i18n from '../../src/i18n';
import { apiMock } from './apiMock';
import { deferred, renderWithProviders, tr } from './testUtils';

const silo = (
  id: number,
  name: string,
  hasRepository: boolean,
  fields: string[],
  canGetFiles = true,
  canSaveFiles = false,
) => ({
  silo_id: id,
  name,
  vector_db_type: 'PGVECTOR',
  has_repository: hasRepository,
  can_get_files: canGetFiles,
  can_save_files: canSaveFiles,
  metadata_definition: { fields: fields.map((field) => ({ name: field, type: 'str', description: '' })) },
});

const HANDBOOK = silo(1, 'Handbook', true, ['lang'], false);
const WEB = silo(2, 'Web pages', false, ['section']);
const APP_SILOS = [
  { silo_id: 1, name: 'Handbook', has_repository: true },
  { silo_id: 2, name: 'Web pages', has_repository: false },
  { silo_id: 3, name: 'Archive', has_repository: true },
];
const STORED_FILTERS = [{ field: 'lang', op: '$eq', value: 'es' }];

type Overrides = Record<string, unknown>;

const agentDetail = (overrides: Overrides = {}) => ({
    agent_id: 3,
    name: 'Helper',
    system_prompt: 'x',
    prompt_template: '{question}',
    type: 'agent',
    service_id: 1,
    temperature: 0.7,
    silo_ids: [1, 2],
    attached_silos: [HANDBOOK, WEB],
    rag_fixed_filters: STORED_FILTERS,
    ai_services: [],
    sandbox_services: [],
    silos: APP_SILOS,
    output_parsers: [],
    tools: [],
    mcp_configs: [],
    skills: [],
    middlewares: [],
    ...overrides,
});

function setup(overrides: Overrides = {}, agentId = 3) {
  apiMock.getApp.mockResolvedValue({ app_id: 7, name: 'Demo', user_role: 'editor' } as never);
  apiMock.getAgent.mockResolvedValue(agentDetail(overrides) as never);
  apiMock.getAgentMCPUsage.mockResolvedValue({ mcp_servers: [] } as never);
  apiMock.getAgentMarketplaceProfile.mockRejectedValue(new Error('none'));
  apiMock.getScheduledTasks.mockResolvedValue([] as never);
  apiMock.getA2AConnections.mockResolvedValue([] as never);
  apiMock.updateAgentMarketplaceProfile.mockResolvedValue({} as never);
  apiMock.updateAgent.mockResolvedValue({} as never);
  apiMock.getEmbeddingServices.mockResolvedValue([] as never);
  apiMock.getSilo.mockResolvedValue({
    silo_id: 3,
    name: 'Archive',
    metadata_fields: [{ name: 'year', type: 'int', description: '' }],
  } as never);
  apiMock.getAvailableChatFilterFields.mockResolvedValue({ fields: [{ name: 'lang', type: 'str' }] } as never);
  return renderWithProviders(
    <>
      <Link to="/apps/7/agents/4">other agent</Link>
      <Link to="/apps/7/agents/3">first agent</Link>
      <Routes>
        <Route path="/apps/:appId/agents/:agentId" element={<AgentFormPage />} />
      </Routes>
    </>,
    { path: `/apps/7/agents/${agentId}` },
  );
}

type User = ReturnType<typeof setup>['user'];

const knowledgeTab = () => screen.findByRole('tab', { name: new RegExp(`^${tr('agentFormPage.tabs.knowledge')}`) });

async function openKnowledge(user: User) {
  await user.click(await knowledgeTab());
}

const saveButton = () => screen.getByRole('button', { name: tr('agentFormPage.saving.saveChanges') });

async function save(user: User) {
  await user.click(saveButton());
  await waitFor(() => expect(apiMock.updateAgent).toHaveBeenCalledTimes(1));
  return apiMock.updateAgent.mock.calls[0][2] as unknown as Record<string, unknown>;
}

/** The knowledge fields a save really sent: one left out keeps its value on the server. */
const knowledgeOf = (payload: Record<string, unknown>) =>
  Object.fromEntries(
    Object.entries(payload).filter(([key]) => ['silo_ids', 'silo_settings', 'rag_fixed_filters'].includes(key)),
  );

async function addSilo(user: User, id: number) {
  await user.selectOptions(addSelect(), String(id));
  await user.click(screen.getByRole('button', { name: tr('agentFormPage.knowledge.add') }));
}

const addSelect = () => screen.getByRole('combobox', { name: tr('agentFormPage.knowledge.addLabel') });
const removeButton = (name: string) =>
  screen.getByRole('button', { name: tr('agentFormPage.knowledge.remove', { name }) });
const moveDown = (name: string) =>
  screen.getByRole('button', { name: tr('agentFormPage.middlewares.moveDown', { name }) });
const moveUp = (name: string) =>
  screen.getByRole('button', { name: tr('agentFormPage.middlewares.moveUp', { name }) });
const getFiles = (name: string) =>
  screen.getByRole('checkbox', { name: `${tr('agentFormPage.knowledge.getFiles')} ${name}` });
const filterField = (row: number) =>
  screen.getByRole('combobox', { name: tr('agentFormPage.ragConfig.filterField', { row }) });
const filterValue = (row: number) =>
  screen.getByRole('textbox', { name: tr('agentFormPage.ragConfig.filterValue', { row }) });
const removeFilter = (row: number) =>
  screen.getByRole('button', { name: tr('agentFormPage.ragConfig.removeFilterRow', { row }) });
const addFilter = () => screen.getByRole('button', { name: tr('agentFormPage.ragConfig.addFilter') });
const tabByKey = (key: string) =>
  screen.getByRole('tab', { name: new RegExp(`^${tr(`agentFormPage.tabs.${key}`)}`) });
const filesWarning = (silos: string) => tr('agentFormPage.knowledge.fixedFiltersWarning', { silos });

describe('agent form: knowledge tab', () => {
  it('leaves out silos, their settings and the fixed filters when saving without changes', async () => {
    const { user } = setup();
    await knowledgeTab();

    const payload = await save(user);

    expect(knowledgeOf(payload)).toStrictEqual({});
    expect(payload).not.toHaveProperty('silo_id');
  });

  it('leaves them out after only visiting the tab', async () => {
    const { user } = setup();
    await openKnowledge(user);

    expect(knowledgeOf(await save(user))).toStrictEqual({});
  });

  it('leaves them out when only the description changes', async () => {
    const { user } = setup();
    await knowledgeTab();
    await user.type(
      screen.getByRole('textbox', { name: new RegExp(`^${tr('agentFormPage.fields.description')}`) }),
      'Answers questions',
    );

    const payload = await save(user);

    expect(payload.description).toBe('Answers questions');
    expect(knowledgeOf(payload)).toStrictEqual({});
  });

  it('sends only the silo whose switch was changed', async () => {
    const { user } = setup({ silo_ids: [1, 3], attached_silos: [HANDBOOK, silo(3, 'Archive', true, [])] });
    await openKnowledge(user);

    await user.click(getFiles('Archive'));

    expect(knowledgeOf(await save(user))).toStrictEqual({
      silo_settings: [{ silo_id: 3, can_get_files: false }],
    });
  });

  it('leaves out a switch that was put back', async () => {
    const { user } = setup();
    await openKnowledge(user);

    await user.click(getFiles('Handbook'));
    await user.click(getFiles('Handbook'));

    expect(knowledgeOf(await save(user))).toStrictEqual({});
  });

  it('sends "get files" on for a silo removed and added again, even if it already was', async () => {
    const { user } = setup({ silo_ids: [2, 1], attached_silos: [WEB, silo(1, 'Handbook', true, ['lang'])] });
    await openKnowledge(user);

    await user.click(removeButton('Handbook'));
    await addSilo(user, 1);

    // The list ends as it was loaded, so it is not sent.
    expect(knowledgeOf(await save(user))).toStrictEqual({
      silo_settings: [{ silo_id: 1, can_get_files: true, can_save_files: false }],
    });
  });

  it('sends the switch of a silo added again and turned off, as it was before', async () => {
    const { user } = setup({ silo_ids: [2, 1], attached_silos: [WEB, HANDBOOK] });
    await openKnowledge(user);

    await user.click(removeButton('Handbook'));
    await addSilo(user, 1);
    await user.click(getFiles('Handbook'));

    expect(knowledgeOf(await save(user))).toStrictEqual({
      silo_settings: [{ silo_id: 1, can_get_files: false, can_save_files: false }],
    });
  });

  it('starts the next save from what the previous one stored', async () => {
    const { user } = setup();
    await openKnowledge(user);
    await user.click(getFiles('Handbook'));
    expect(knowledgeOf(await save(user))).toStrictEqual({
      silo_settings: [{ silo_id: 1, can_get_files: true }],
    });
    apiMock.getAgent.mockResolvedValue(
      agentDetail({ attached_silos: [{ ...HANDBOOK, can_get_files: true }, WEB] }) as never,
    );

    // A successful save leaves the page; the agent is opened again.
    await user.click(screen.getByRole('link', { name: 'first agent' }));
    await openKnowledge(user);
    expect(getFiles('Handbook')).toBeChecked();
    await user.click(saveButton());

    await waitFor(() => expect(apiMock.updateAgent).toHaveBeenCalledTimes(2));
    expect(knowledgeOf(apiMock.updateAgent.mock.calls[1][2] as unknown as Record<string, unknown>)).toStrictEqual({});
  });

  it.each([
    ['nothing attached', [], { silo_ids: [], silo_settings: [], rag_fixed_filters: [] }],
    ['a silo', [3], { silo_ids: [3], silo_settings: [{ silo_id: 3, can_get_files: true, can_save_files: false }],
      rag_fixed_filters: [] }],
  ])('sends every knowledge field of a new agent with %s', async (_case, added, expected) => {
    const { user } = setup({ agent_id: 0, name: '', silo_ids: [], attached_silos: [], rag_fixed_filters: null }, 0);
    apiMock.createAgent.mockResolvedValue({} as never);
    await openKnowledge(user);
    for (const id of added) await addSilo(user, id);
    await user.click(tabByKey('basic'));
    await user.type(screen.getByRole('textbox', { name: new RegExp(`^${tr('agentFormPage.fields.name')}`) }), 'New');

    await user.click(screen.getByRole('button', { name: tr('agentFormPage.saving.create') }));

    await waitFor(() => expect(apiMock.createAgent).toHaveBeenCalledTimes(1));
    expect(knowledgeOf(apiMock.createAgent.mock.calls[0][2] as unknown as Record<string, unknown>)).toStrictEqual(
      expected,
    );
  });

  it('shows the "get files" switch only for silos with a repository', async () => {
    const { user } = setup();
    await openKnowledge(user);

    expect(getFiles('Handbook')).not.toBeChecked();
    expect(
      within(screen.getByRole('group', { name: 'Web pages' })).queryByRole('checkbox'),
    ).not.toBeInTheDocument();
  });

  it('adds a silo with the keyboard, announces it and keeps the focus in the list', async () => {
    const { user } = setup();
    await openKnowledge(user);

    await user.selectOptions(addSelect(), '3');
    const add = screen.getByRole('button', { name: tr('agentFormPage.knowledge.add') });
    add.focus();
    await user.keyboard('{Enter}');

    expect(
      screen.getByText(tr('agentFormPage.knowledge.added', { name: 'Archive', position: 3, total: 3 })),
    ).toHaveAttribute('aria-live', 'polite');
    // Nothing is left to add, so the focus goes to the new silo.
    await waitFor(() => expect(removeButton('Archive')).toHaveFocus());
    expect(addSelect()).toBeDisabled();

    expect(knowledgeOf(await save(user))).toStrictEqual({
      silo_ids: [1, 2, 3],
      silo_settings: [
        { silo_id: 1, can_get_files: false },
        { silo_id: 3, can_get_files: true, can_save_files: false },
      ],
    });
  });

  it('removes silos with the keyboard and moves the focus to a neighbour, then to the add control', async () => {
    const { user } = setup();
    await openKnowledge(user);

    removeButton('Handbook').focus();
    await user.keyboard('{Enter}');
    await waitFor(() => expect(removeButton('Web pages')).toHaveFocus());
    expect(
      screen.getByText(tr('agentFormPage.knowledge.removed', { name: 'Handbook' })),
    ).toBeInTheDocument();

    await user.keyboard('{Enter}');
    await waitFor(() => expect(addSelect()).toHaveFocus());
    expect(screen.getByText(tr('agentFormPage.knowledge.empty'))).toBeInTheDocument();

    // Without silos the stored fixed filters stay (they may be what restricts access): they are not sent.
    expect(knowledgeOf(await save(user))).toStrictEqual({ silo_ids: [] });
  });

  it('reorders with the keyboard and keeps the focus on the same silo at the ends', async () => {
    const { user } = setup();
    await openKnowledge(user);

    expect(moveUp('Handbook')).toBeDisabled();
    expect(moveDown('Web pages')).toBeDisabled();

    moveDown('Handbook').focus();
    await user.keyboard('{Enter}');

    await waitFor(() => expect(moveUp('Handbook')).toHaveFocus());
    expect(
      screen.getByText(tr('agentFormPage.knowledge.moved', { name: 'Handbook', position: 2, total: 2 })),
    ).toBeInTheDocument();
    expect(knowledgeOf(await save(user))).toStrictEqual({
      silo_ids: [2, 1],
      // Sent although untouched: if someone detached it meanwhile, the list attaches it again, by default with it on.
      silo_settings: [{ silo_id: 1, can_get_files: false }],
    });
  });

  it('keeps the stored filters of an agent without silos and says they are stored', async () => {
    const { user } = setup({ silo_ids: [], attached_silos: [] });
    await openKnowledge(user);

    expect(
      screen.getByText(tr('agentFormPage.knowledge.storedFilters', { count: 1 })),
    ).toBeInTheDocument();
    expect(knowledgeOf(await save(user))).toStrictEqual({});
  });

  it('warns that fixed filters do not limit the files, without blocking the save', async () => {
    const { user } = setup();
    await openKnowledge(user);

    // "Get files" is off: nothing to warn about.
    expect(screen.queryByText(filesWarning('Handbook'))).not.toBeInTheDocument();

    await user.click(getFiles('Handbook'));
    expect(screen.getByText(filesWarning('Handbook')).closest('[role="status"]')).not.toBeNull();

    const payload = await save(user);
    expect(payload.silo_settings).toEqual([{ silo_id: 1, can_get_files: true }]);
  });

  it('does not warn without fixed filters', async () => {
    const { user } = setup({ rag_fixed_filters: [], attached_silos: [silo(1, 'Handbook', true, []), WEB] });
    await openKnowledge(user);

    expect(getFiles('Handbook')).toBeChecked();
    expect(screen.queryByText(filesWarning('Handbook'))).not.toBeInTheDocument();
  });

  it('marks a filter whose field a silo does not declare, naming the silo', async () => {
    const { user } = setup();
    await openKnowledge(user);

    const note = screen.getByText(
      tr('agentFormPage.ragConfig.fieldNotDeclared', { field: 'lang', silos: 'Web pages' }),
      { selector: 'p[id]' },
    );
    const field = screen.getByRole('combobox', { name: tr('agentFormPage.ragConfig.filterField', { row: 1 }) });
    expect(field.getAttribute('aria-describedby')?.split(' ')).toContain(note.id);
    // The fields of every attached silo are offered.
    expect(within(field).getByRole('option', { name: 'section' })).toBeInTheDocument();
  });

  it('reads the fields of a silo that was just added', async () => {
    const { user } = setup();
    await openKnowledge(user);
    expect(apiMock.getSilo).not.toHaveBeenCalled();

    await user.selectOptions(addSelect(), '3');
    await user.click(screen.getByRole('button', { name: tr('agentFormPage.knowledge.add') }));

    expect(await screen.findByRole('option', { name: 'year' })).toBeInTheDocument();
    expect(apiMock.getSilo).toHaveBeenCalledWith(7, 3);
  });

  it.each([
    ['silo_ids: silo 2 cannot be used', 400, undefined, 'silo_ids: silo 2 cannot be used'],
    ['rag_fixed_filters: silo \'Web pages\' bad value', 400, undefined, 'rag_fixed_filters: silo \'Web pages\' bad value'],
    [
      'Validation error',
      422,
      [{ loc: ['body', 'rag_fixed_filters', 0], msg: 'field is required' }],
      'rag_fixed_filters: field is required',
    ],
  ])('shows the server error "%s" in the tab and leads to it', async (message, status, detail, shown) => {
    const { user } = setup();
    apiMock.updateAgent.mockRejectedValue(new ApiError(message, status, detail));
    await knowledgeTab();

    await user.click(saveButton());

    const tab = await knowledgeTab();
    await waitFor(() => expect(tab).toHaveAttribute('aria-selected', 'true'));
    expect(tab).toHaveTextContent('(1)');
    const text = await screen.findByText(shown, { selector: 'p' });
    const isSilos = shown.startsWith('silo_ids');
    const control = isSilos
      ? addSelect()
      : screen.getByRole('button', { name: tr('agentFormPage.ragConfig.addFilter') });
    expect(control.getAttribute('aria-describedby')).toContain(text.id);

    expect(isSilos ? addSelect() : filterField(1)).toHaveAttribute('aria-invalid', 'true');

    await user.click(screen.getByRole('tab', { name: tr('agentFormPage.tabs.basic') }));
    await user.click(screen.getByRole('button', { name: tr('agentFormPage.knowledge.showInTab') }));

    await waitFor(() => expect(isSilos ? addSelect() : filterField(1)).toHaveFocus());
  });

  it('offers chat filters to an agent without silos, through the agents it calls', async () => {
    const { user } = setup({
      silo_ids: [],
      attached_silos: [],
      rag_fixed_filters: [],
      tool_ids: [9],
      exposed_chat_filters: [],
    });
    await openKnowledge(user);

    await user.click(await screen.findByRole('checkbox', { name: 'lang' }));

    expect(apiMock.getAvailableChatFilterFields).toHaveBeenCalledWith(7, 3, [9], []);
    const payload = await save(user);
    expect(payload).toMatchObject({ exposed_chat_filters: ['lang'] });
    expect(knowledgeOf(payload)).toStrictEqual({});
  });

  it('lets an unavailable chat filter be removed', async () => {
    const { user } = setup({
      silo_ids: [],
      attached_silos: [],
      rag_fixed_filters: [],
      tool_ids: [],
      exposed_chat_filters: ['gone'],
    });
    await openKnowledge(user);

    expect(screen.getByText(tr('agentFormPage.chatFilters.unavailable'))).toBeInTheDocument();
    await user.click(screen.getByRole('checkbox', { name: 'gone' }));

    expect((await save(user)).exposed_chat_filters).toEqual([]);
  });

  it('has no knowledge tab for OCR agents and sends no silos', async () => {
    const { user } = setup({ type: 'ocr_agent', silo_ids: [], attached_silos: [], rag_fixed_filters: [] });
    await screen.findByRole('tab', { name: tr('agentFormPage.tabs.advanced') });

    expect(
      screen.queryByRole('tab', { name: tr('agentFormPage.tabs.knowledge') }),
    ).not.toBeInTheDocument();
    const payload = await save(user);
    expect(payload).not.toHaveProperty('silo_ids');
    expect(payload).not.toHaveProperty('silo_settings');
    expect(payload).not.toHaveProperty('rag_fixed_filters');
  });

  it('keeps a silo that is no longer offered by the App visible and removable', async () => {
    const { user } = setup({ silos: [APP_SILOS[2]] });
    await openKnowledge(user);

    await user.click(removeButton('Handbook'));

    expect((await save(user)).silo_ids).toEqual([2]);
  });
});

describe('agent form: OCR agents', () => {
  const ocr = {
    type: 'ocr_agent',
    silo_ids: [],
    attached_silos: [],
    rag_fixed_filters: [],
    rag_search_type: 'similarity_score_threshold',
    rag_score_threshold: null,
    exposed_chat_filters: ['lang'],
  };

  it('saves without asking for search settings it does not have', async () => {
    const { user } = setup(ocr);
    await screen.findByRole('tab', { name: tr('agentFormPage.tabs.advanced') });

    expect(await save(user)).toMatchObject({
      rag_search_type: 'similarity',
      rag_score_threshold: null,
      exposed_chat_filters: [],
    });
  });

  it('never moves to the hidden Knowledge tab on a server error', async () => {
    const { user } = setup({ ...ocr, rag_search_type: 'similarity' });
    apiMock.updateAgent.mockRejectedValue(new ApiError('exposed_chat_filters references unknown fields', 400));
    await screen.findByRole('tab', { name: tr('agentFormPage.tabs.advanced') });

    await user.click(saveButton());

    expect(await screen.findByRole('alert')).toHaveTextContent('exposed_chat_filters');
    expect(tabByKey('basic')).toHaveAttribute('aria-selected', 'true');
    expect(
      screen.queryByRole('button', { name: tr('agentFormPage.knowledge.showInTab') }),
    ).not.toBeInTheDocument();
  });
});

describe('agent form: fixed filters', () => {
  it('sends a changed filter together with the silos', async () => {
    const { user } = setup();
    await openKnowledge(user);

    await user.clear(filterValue(1));
    await user.type(filterValue(1), 'eu');

    expect(knowledgeOf(await save(user))).toStrictEqual({
      silo_ids: [1, 2],
      silo_settings: [{ silo_id: 1, can_get_files: false }],
      rag_fixed_filters: [{ field: 'lang', op: '$eq', value: 'eu' }],
    });
  });

  it('leaves out a filter that was edited back to what is stored', async () => {
    const { user } = setup();
    await openKnowledge(user);

    await user.clear(filterValue(1));
    await user.type(filterValue(1), 'es');

    expect(knowledgeOf(await save(user))).toStrictEqual({});
  });

  it('does not send the filters and says the edits are lost when no silo is attached', async () => {
    const { user } = setup();
    await openKnowledge(user);
    await user.clear(filterValue(1));
    await user.type(filterValue(1), 'eu');
    const unsaved = tr('agentFormPage.knowledge.unsavedFilters');
    expect(screen.queryByText(unsaved)).not.toBeInTheDocument();

    await user.click(removeButton('Handbook'));
    await user.click(removeButton('Web pages'));

    expect(screen.getByText(unsaved).closest('[role="status"]')).not.toBeNull();
    expect(knowledgeOf(await save(user))).toStrictEqual({ silo_ids: [] });
  });

  it('keeps the search settings on screen while the threshold is typed without silos', async () => {
    const { user } = setup({
      silo_ids: [],
      attached_silos: [],
      rag_fixed_filters: [],
      rag_search_type: 'similarity_score_threshold',
      rag_score_threshold: null,
    });
    await openKnowledge(user);
    const threshold = () => screen.getByRole('textbox', { name: /score threshold/i });

    await user.type(threshold(), '0.5');

    expect(threshold()).toHaveValue('0.5');
    expect(threshold()).toHaveFocus();
  });

  it('blocks the save instead of dropping a filter whose value was cleared', async () => {
    const { user } = setup();
    await openKnowledge(user);
    await user.clear(filterValue(1));
    await user.click(tabByKey('basic'));

    await user.click(saveButton());

    await waitFor(() => expect(tabByKey('knowledge')).toHaveAttribute('aria-selected', 'true'));
    expect(tabByKey('knowledge')).toHaveTextContent('(1)');
    await waitFor(() => expect(filterValue(1)).toHaveFocus());
    expect(filterValue(1)).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByText(tr('agentFormPage.validation.filterIncomplete'))).toBeInTheDocument();
    expect(apiMock.updateAgent).not.toHaveBeenCalled();

    await user.click(removeFilter(1));
    expect((await save(user)).rag_fixed_filters).toEqual([]);
  });

  it('ignores a new row left empty', async () => {
    const { user } = setup();
    await openKnowledge(user);

    await user.click(addFilter());

    expect(knowledgeOf(await save(user))).toStrictEqual({});
  });

  it('asks for the value of a new row whose field was chosen', async () => {
    const { user } = setup();
    await openKnowledge(user);
    await user.click(addFilter());
    await user.selectOptions(filterField(2), 'section');

    await user.click(saveButton());

    expect(await screen.findByText(tr('agentFormPage.validation.filterIncomplete'))).toBeInTheDocument();
    expect(apiMock.updateAgent).not.toHaveBeenCalled();
  });

  it('shows their server error without silos, and the summary button reaches them', async () => {
    const { user } = setup({ silo_ids: [], attached_silos: [] });
    apiMock.updateAgent.mockRejectedValue(new ApiError("rag_fixed_filters: the field 'lang' is wrong", 400));
    await knowledgeTab();
    await user.click(saveButton());
    await waitFor(() => expect(tabByKey('knowledge')).toHaveAttribute('aria-selected', 'true'));
    await user.click(tabByKey('basic'));

    await user.click(screen.getByRole('button', { name: tr('agentFormPage.knowledge.showInTab') }));

    await waitFor(() => expect(filterField(1)).toHaveFocus());
    expect(filterValue(1)).toHaveAttribute('aria-invalid', 'true');
  });

  it('moves the focus and announces it after removing a filter', async () => {
    const { user } = setup({
      rag_fixed_filters: [...STORED_FILTERS, { field: 'section', op: '$eq', value: 'a' }],
    });
    await openKnowledge(user);

    removeFilter(1).focus();
    await user.keyboard('{Enter}');

    await waitFor(() => expect(removeFilter(1)).toHaveFocus());
    expect(screen.getByText(tr('agentFormPage.ragConfig.filterRemoved', { row: 1 }))).toHaveAttribute(
      'role',
      'status',
    );

    await user.keyboard('{Enter}');
    await waitFor(() => expect(addFilter()).toHaveFocus());
  });

  it('can be saved again after a failed save', async () => {
    const { user } = setup();
    apiMock.updateAgent.mockRejectedValueOnce(new ApiError('silo_ids: silo 2 cannot be used', 400));
    await openKnowledge(user);
    await user.click(saveButton());
    expect(await screen.findByText('silo_ids: silo 2 cannot be used', { selector: 'p' })).toBeInTheDocument();

    await user.click(removeButton('Web pages'));
    expect(screen.queryByText('silo_ids: silo 2 cannot be used', { selector: 'p' })).not.toBeInTheDocument();
    await user.click(saveButton());

    await waitFor(() => expect(apiMock.updateAgent).toHaveBeenCalledTimes(2));
    expect(apiMock.updateAgent.mock.calls[1][2]).toMatchObject({ silo_ids: [1] });
  });
});

describe('agent form: loading', () => {
  it('ignores the response of an agent that was left, and starts without its errors', async () => {
    const { user } = setup();
    apiMock.updateAgent.mockRejectedValue(new ApiError('silo_ids: silo 2 cannot be used', 400));
    await openKnowledge(user);
    await user.click(saveButton());
    await screen.findByText('silo_ids: silo 2 cannot be used', { selector: 'p' });

    const late = deferred<unknown>();
    apiMock.getAgent.mockImplementation((async (_appId: number, id: number) =>
      id === 4 ? late.promise : agentDetail({ name: 'Third load' })) as never);
    await user.click(screen.getByRole('link', { name: 'other agent' }));
    await user.click(screen.getByRole('link', { name: 'first agent' }));
    await knowledgeTab();
    await act(async () => {
      late.resolve(agentDetail({ agent_id: 4, name: 'Left behind', silo_ids: [], attached_silos: [] }));
    });

    expect(removeButton('Handbook')).toBeInTheDocument();
    expect(tabByKey('knowledge')).not.toHaveTextContent('(1)');
    expect(screen.queryByText('silo_ids: silo 2 cannot be used', { selector: 'p' })).not.toBeInTheDocument();
    await user.click(tabByKey('basic'));
    expect(screen.getByRole('textbox', { name: new RegExp(`^${tr('agentFormPage.fields.name')}`) })).toHaveValue(
      'Third load',
    );
  });

  it('says when the fields of a silo could not be read and reads them again on request', async () => {
    const { user } = setup();
    await openKnowledge(user);
    apiMock.getSilo.mockRejectedValueOnce(new Error('boom'));
    await user.selectOptions(addSelect(), '3');
    await user.click(screen.getByRole('button', { name: tr('agentFormPage.knowledge.add') }));
    const message = tr('agentFormPage.knowledge.fieldsLoadFailed', { silos: 'Archive' });
    expect((await screen.findByText(message)).closest('[role="status"]')).not.toBeNull();

    await user.click(screen.getByRole('button', { name: tr('serviceUsage.retry') }));

    expect(await screen.findByRole('option', { name: 'year' })).toBeInTheDocument();
    expect(screen.queryByText(message)).not.toBeInTheDocument();
    await waitFor(() => expect(addFilter()).toHaveFocus());
  });
});

describe('agent form: names, announcements and focus', () => {
  it('names each "get files" switch after its silo and resets it when the silo is added again', async () => {
    const { user } = setup();
    await openKnowledge(user);
    expect(getFiles('Handbook')).not.toBeChecked();

    await user.click(removeButton('Handbook'));
    await user.selectOptions(addSelect(), '1');
    await user.click(screen.getByRole('button', { name: tr('agentFormPage.knowledge.add') }));

    expect(getFiles('Handbook')).toBeChecked();
    expect((await save(user)).silo_settings).toEqual([
      { silo_id: 1, can_get_files: true, can_save_files: false },
    ]);
  });

  it('tells apart silos that share a name, and only those', async () => {
    const { user } = setup({
      silo_ids: [1, 2],
      attached_silos: [silo(1, 'Docs', true, []), silo(2, 'Web pages', false, [])],
      silos: [
        { silo_id: 1, name: 'Docs', has_repository: true },
        { silo_id: 2, name: 'Web pages', has_repository: false },
        { silo_id: 3, name: 'Docs', has_repository: true },
      ],
    });
    await openKnowledge(user);

    expect(removeButton('Docs (#1)')).toBeInTheDocument();
    expect(getFiles('Docs (#1)')).toBeInTheDocument();
    expect(removeButton('Web pages')).toBeInTheDocument();
    expect(within(addSelect()).getByRole('option', { name: 'Docs (#3)' })).toBeInTheDocument();

    await user.selectOptions(addSelect(), '3');
    await user.click(screen.getByRole('button', { name: tr('agentFormPage.knowledge.add') }));

    expect(
      screen.getByText(tr('agentFormPage.knowledge.added', { name: 'Docs (#3)', position: 3, total: 3 })),
    ).toBeInTheDocument();
  });

  it('announces its messages from regions that were already there', async () => {
    const { user } = setup({ rag_fixed_filters: [] });
    await openKnowledge(user);
    const regions = () => Array.from(document.querySelectorAll('[role="status"]'));
    const before = regions();

    await user.click(getFiles('Handbook'));
    await user.click(addFilter());
    await user.selectOptions(filterField(1), 'lang');
    await user.type(filterValue(1), 'es');

    for (const text of [
      filesWarning('Handbook'),
      tr('agentFormPage.ragConfig.fieldNotDeclared', { field: 'lang', silos: 'Web pages' }),
    ]) {
      const region = before.find((candidate) => candidate.textContent?.includes(text));
      expect(region).toBeDefined();
      // A live region inside another one would be announced twice.
      expect(region?.querySelector('[role="status"], [role="alert"]')).toBeNull();
    }
  });

  it('keeps the focus on an unavailable chat filter that was unticked', async () => {
    const { user } = setup({
      silo_ids: [],
      attached_silos: [],
      rag_fixed_filters: [],
      tool_ids: [],
      exposed_chat_filters: ['gone'],
    });
    await openKnowledge(user);
    const box = () => screen.getByRole('checkbox', { name: 'gone' });

    box().focus();
    await user.keyboard(' ');

    expect(box()).not.toBeChecked();
    expect(box()).toHaveFocus();
  });

  it('marks the rejected chat filter and takes the summary button to it', async () => {
    const { user } = setup({ exposed_chat_filters: ['lang', 'gone'] });
    apiMock.updateAgent.mockRejectedValue(
      new ApiError(
        "exposed_chat_filters references unknown metadata fields: ['gone']. Available fields: ['author', 'lang']",
        400,
      ),
    );
    await openKnowledge(user);
    await screen.findByRole('checkbox', { name: 'lang' });
    await user.click(saveButton());
    await screen.findByRole('button', { name: tr('agentFormPage.knowledge.showInTab') });

    await user.click(screen.getByRole('button', { name: tr('agentFormPage.knowledge.showInTab') }));

    const box = screen.getByRole('checkbox', { name: 'gone' });
    expect(box).toHaveAttribute('aria-invalid', 'true');
    await waitFor(() => expect(box).toHaveFocus());
    // The message also lists the valid fields: naming one there does not reject it.
    expect(screen.getByRole('checkbox', { name: 'lang' })).not.toHaveAttribute('aria-invalid', 'true');
  });
});

describe('agent form: where the knowledge settings are', () => {
  const overrides = { exposed_chat_filters: ['lang'], tools: [{ agent_id: 9, name: 'Sub' }], tool_ids: [] };

  it('keeps the silos, search settings and fixed filters out of Configuration', async () => {
    const { user } = setup(overrides);
    await knowledgeTab();

    await user.click(tabByKey('configuration'));

    expect(screen.getByRole('heading', { name: tr('agentFormPage.configuration.title') })).toBeInTheDocument();
    expect(screen.queryByRole('combobox', { name: /silo/i })).not.toBeInTheDocument();
    expect(screen.queryByText(tr('agentFormPage.ragConfig.title'))).not.toBeInTheDocument();
    expect(screen.queryByText(tr('agentFormPage.ragConfig.searchStrategy'))).not.toBeInTheDocument();
    expect(screen.queryByText(tr('agentFormPage.ragConfig.fixedMetadataFilters'))).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: tr('agentFormPage.ragConfig.addFilter') }),
    ).not.toBeInTheDocument();
  });

  it('keeps the chat filters out of Advanced', async () => {
    const { user } = setup(overrides);
    await knowledgeTab();

    await user.click(tabByKey('advanced'));

    expect(screen.getByText(tr('agentFormPage.advanced.availableTools'))).toBeInTheDocument();
    expect(screen.queryByText(tr('agentFormPage.chatFilters.title'))).not.toBeInTheDocument();
    expect(screen.queryByRole('checkbox', { name: 'lang' })).not.toBeInTheDocument();
  });
});

const saveFiles = (name: string) =>
  screen.getByRole('checkbox', { name: `${tr('agentFormPage.knowledge.saveFiles')} ${name}` });
/** Handbook comes with "save files" on. */
const SAVING_HANDBOOK = silo(1, 'Handbook', true, ['lang'], true, true);

describe('agent form: saving files to a repository', () => {
  it('has the switch off by default, only for silos with a repository', async () => {
    const { user } = setup();
    await openKnowledge(user);

    expect(saveFiles('Handbook')).not.toBeChecked();
    expect(within(screen.getByRole('group', { name: 'Web pages' })).queryByRole('checkbox')).not.toBeInTheDocument();
    expect(screen.getAllByText(tr('agentFormPage.knowledge.saveFilesWarning'))).toHaveLength(1);
  });

  it('shows one warning above the list and links every switch to it', async () => {
    const { user } = setup({ silo_ids: [1, 3], attached_silos: [HANDBOOK, silo(3, 'Archive', true, [])] });
    await openKnowledge(user);
    const text = tr('agentFormPage.knowledge.saveFilesWarning');

    expect(screen.getAllByText(text)).toHaveLength(1);
    const list = screen.getByRole('group', { name: 'Handbook' }).closest('ol') as HTMLElement;
    expect(screen.getByText(text).compareDocumentPosition(list)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    for (const name of ['Handbook', 'Archive']) {
      expect(saveFiles(name)).toHaveAccessibleDescription(text);
    }
  });

  it('keeps the switch track from shrinking next to a long label', async () => {
    const { user } = setup();
    await openKnowledge(user);

    expect(saveFiles('Handbook').parentElement?.querySelector('label [aria-hidden="true"]')).toHaveClass('shrink-0');
  });

  it('shows no warning when no attached silo has a repository', async () => {
    const { user } = setup({ silo_ids: [2], attached_silos: [WEB] });
    await openKnowledge(user);

    expect(screen.queryByText(tr('agentFormPage.knowledge.saveFilesWarning'))).not.toBeInTheDocument();
  });

  it.each(['en', 'es', 'eu'])('describes the switch with the warning before it is turned on (%s)', async (language) => {
    await i18n.changeLanguage(language);
    const { user } = setup();
    await openKnowledge(user);

    expect(saveFiles('Handbook')).not.toBeChecked();
    expect(saveFiles('Handbook')).toHaveAccessibleDescription(tr('agentFormPage.knowledge.saveFilesWarning'));
    expect(screen.getByText(tr('agentFormPage.knowledge.saveFilesWarning'))).toBeVisible();
  });

  it('sends only the setting that was turned on, with the keyboard', async () => {
    const { user } = setup();
    await openKnowledge(user);

    saveFiles('Handbook').focus();
    await user.keyboard(' ');

    expect(knowledgeOf(await save(user))).toStrictEqual({
      silo_settings: [{ silo_id: 1, can_save_files: true }],
    });
  });

  it('sends it off when it is turned off', async () => {
    const { user } = setup({ attached_silos: [SAVING_HANDBOOK, WEB] });
    await openKnowledge(user);
    expect(saveFiles('Handbook')).toBeChecked();

    await user.click(saveFiles('Handbook'));

    expect(knowledgeOf(await save(user))).toStrictEqual({
      silo_settings: [{ silo_id: 1, can_save_files: false }],
    });
  });

  it('does not send a loaded setting when something else is saved', async () => {
    const { user } = setup({ attached_silos: [SAVING_HANDBOOK, WEB] });
    await openKnowledge(user);

    await user.click(getFiles('Handbook'));
    await user.click(moveDown('Handbook'));

    expect(knowledgeOf(await save(user))).toStrictEqual({
      silo_ids: [2, 1],
      silo_settings: [{ silo_id: 1, can_get_files: false }],
    });
  });

  it('sends it off for a silo removed and added again, never the remembered value', async () => {
    const { user } = setup({ silo_ids: [2, 1], attached_silos: [WEB, SAVING_HANDBOOK] });
    await openKnowledge(user);

    await user.click(removeButton('Handbook'));
    await addSilo(user, 1);
    expect(saveFiles('Handbook')).not.toBeChecked();

    expect(knowledgeOf(await save(user))).toStrictEqual({
      silo_settings: [{ silo_id: 1, can_get_files: true, can_save_files: false }],
    });
  });

  it('forgets a switch turned on before the silo was removed and added again', async () => {
    const { user } = setup();
    await openKnowledge(user);

    await user.click(saveFiles('Handbook'));
    await user.click(removeButton('Handbook'));
    await addSilo(user, 1);

    expect(saveFiles('Handbook')).not.toBeChecked();
    expect((await save(user)).silo_settings).toEqual([{ silo_id: 1, can_get_files: true, can_save_files: false }]);
  });
});

describe('agent form: switches after a failed save', () => {
  /** Saves with the response lost, then again; returns what the second one sent. */
  async function failThenSave(user: User, change: () => Promise<void>) {
    apiMock.updateAgent.mockRejectedValueOnce(new Error('network'));
    await user.click(saveButton());
    await waitFor(() => expect(apiMock.updateAgent).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(saveButton()).toBeEnabled());
    await change();
    await user.click(saveButton());
    await waitFor(() => expect(apiMock.updateAgent).toHaveBeenCalledTimes(2));
    return knowledgeOf(apiMock.updateAgent.mock.calls[1][2] as unknown as Record<string, unknown>);
  }

  it('sends a switch put back off, although it matches what was loaded', async () => {
    const { user } = setup();
    await openKnowledge(user);
    await user.click(saveFiles('Handbook'));

    const sent = await failThenSave(user, () => user.click(saveFiles('Handbook')));

    // Only the switch that was used: the other one was never the user's choice.
    expect(sent).toStrictEqual({ silo_settings: [{ silo_id: 1, can_save_files: false }] });
  });

  it('never sends a loaded "on" that the user did not choose', async () => {
    const { user } = setup({ attached_silos: [SAVING_HANDBOOK, WEB] });
    await openKnowledge(user);
    await user.click(getFiles('Handbook'));

    const sent = await failThenSave(user, async () => {});

    expect(sent).toStrictEqual({ silo_settings: [{ silo_id: 1, can_get_files: false }] });
  });

  it('sends the list again for a silo added before the failed save and removed after it', async () => {
    const { user } = setup();
    await openKnowledge(user);
    await addSilo(user, 3);
    await user.click(saveFiles('Archive'));

    const sent = await failThenSave(user, () => user.click(removeButton('Archive')));

    expect(sent).toMatchObject({ silo_ids: [1, 2] });
  });

  it('sends nothing again after a save the server refused', async () => {
    const { user } = setup();
    await openKnowledge(user);
    await addSilo(user, 3);
    apiMock.updateAgent.mockRejectedValueOnce(new ApiError('silo_ids: not allowed', 400));
    await user.click(saveButton());
    await waitFor(() => expect(apiMock.updateAgent).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(saveButton()).toBeEnabled());

    await openKnowledge(user);
    await user.click(removeButton('Archive'));
    await user.click(saveButton());

    await waitFor(() => expect(apiMock.updateAgent).toHaveBeenCalledTimes(2));
    expect(apiMock.updateAgent.mock.calls[1][2]).not.toHaveProperty('silo_ids');
  });

  it('sends a fixed filter that was changed and put back', async () => {
    const { user } = setup();
    await openKnowledge(user);
    const type = async (value: string) => {
      await user.clear(filterValue(1));
      await user.type(filterValue(1), value);
    };
    await type('eu');

    const sent = await failThenSave(user, () => type('es'));

    expect(sent).toMatchObject({ silo_ids: [1, 2], rag_fixed_filters: STORED_FILTERS });
  });
});
