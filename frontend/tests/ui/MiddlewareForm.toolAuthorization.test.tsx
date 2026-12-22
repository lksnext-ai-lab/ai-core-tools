import { fireEvent, screen, waitFor } from '@testing-library/react';
import type { UserEvent } from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import MiddlewareForm from '../../src/components/forms/MiddlewareForm';
import { invalidateToolCatalog } from '../../src/hooks/useToolCatalog';
import { apiMock } from './apiMock';
import { renderWithProviders, tr } from './testUtils';

/** "Tool permissions" (tool_authorization) form: AC-26..29, AC-35 and server 422 errors next to the field. */

const CATALOG = {
  tools: [
    {
      name: 'search_docs_1',
      group: 'platform',
      args_schema: { properties: { query: { type: 'string' }, k: { type: 'integer' } }, required: ['query'] },
    },
    { name: 'load_skill', group: 'platform', args_schema: null },
    { name: 'server:web_search', group: 'server', args_schema: null },
  ],
};

const T = 'middlewareForm.toolAuth';

function renderForm(props: Record<string, unknown> = {}) {
  const onSubmit = vi.fn().mockResolvedValue(undefined);
  const view = renderWithProviders(<MiddlewareForm appId={7} onSubmit={onSubmit} onCancel={vi.fn()} {...props} />);
  return { ...view, onSubmit };
}

async function renderPolicy(props: Record<string, unknown> = {}) {
  const ctx = renderForm(props);
  await ctx.user.click(screen.getByRole('radio', { name: tr('middlewaresPage.types.tool_authorization.label') }));
  await screen.findByRole('checkbox', { name: /search_docs_1/ });
  return ctx;
}

const rowControl = (part: string, n: number, tool: string) =>
  screen.getByLabelText(tr(`${T}.rules.aria.${part}`, { n, tool })) as HTMLInputElement | HTMLSelectElement;
const saveButton = () => screen.getByRole('button', { name: tr('formActions.create') });
const modeTab = (mode: 'enforce' | 'observe') => screen.getByRole('tab', { name: tr(`${T}.mode.${mode}`) });

async function addCustomTool(user: UserEvent, name: string) {
  await user.type(screen.getByLabelText(tr('middlewareForm.approval.otherTool')), name);
  await user.click(screen.getByRole('button', { name: tr('middlewareForm.approval.addTool') }));
}

async function addRule(user: UserEvent, tool: string) {
  await user.click(screen.getByRole('button', { name: tr(`${T}.rules.addAria`, { tool }) }));
}

async function openTool(user: UserEvent, tool: string) {
  await user.click(screen.getByRole('button', { name: tool }));
}

beforeEach(() => {
  invalidateToolCatalog();
  apiMock.getAgents.mockResolvedValue([] as never);
  apiMock.getA2AConnections.mockResolvedValue([] as never);
  apiMock.getMCPConfigs.mockResolvedValue([] as never);
  apiMock.getToolCatalog.mockResolvedValue(CATALOG as never);
});

describe('MiddlewareForm tool permissions - defaults (AC-35)', () => {
  it('opens a new policy with "Block" and "Observe only" selected', async () => {
    await renderPolicy();
    expect(screen.getByRole('radio', { name: tr(`${T}.default.deny`) })).toBeChecked();
    expect(screen.getByRole('radio', { name: tr(`${T}.default.allow`) })).not.toBeChecked();
    expect(modeTab('observe')).toHaveAttribute('aria-selected', 'true');
    expect(modeTab('enforce')).toHaveAttribute('aria-selected', 'false');
  });

  it('never mentions the engine name', async () => {
    await renderPolicy();
    expect(document.body.textContent?.toLowerCase()).not.toContain('tenuo');
  });
});

describe('MiddlewareForm tool permissions - platform group (AC-29)', () => {
  it('shows the platform tools group only for tool permissions', async () => {
    const { user } = await renderPolicy();
    expect(screen.getByText(tr(`${T}.platformTools`))).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: /server:web_search/ })).toBeInTheDocument();
    expect(screen.getByText('Web search')).toBeInTheDocument();
    expect(apiMock.getToolCatalog).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole('radio', { name: tr('middlewaresPage.types.human_in_the_loop.label') }));
    expect(screen.queryByText(tr(`${T}.platformTools`))).not.toBeInTheDocument();
    expect(screen.queryByRole('checkbox', { name: /search_docs_1/ })).not.toBeInTheDocument();
  });

  it('loads the catalog once per App even when the form is reopened', async () => {
    const first = await renderPolicy();
    first.unmount();
    await renderPolicy();
    expect(apiMock.getToolCatalog).toHaveBeenCalledTimes(1);
  });
});

describe('MiddlewareForm tool permissions - payload (AC-26)', () => {
  it('sends the exact config with a rule of every type, a platform tool and a server tool', async () => {
    const { user, onSubmit } = await renderPolicy();
    await user.click(modeTab('enforce'));
    await user.click(screen.getByRole('checkbox', { name: /search_docs_1/ }));
    await user.click(screen.getByRole('checkbox', { name: /server:web_search/ }));
    await addCustomTool(user, 'http_get');

    // Platform tool with a known schema: arguments come from a select and "5" becomes 5 (integer).
    await openTool(user, 'search_docs_1');
    await addRule(user, 'search_docs_1');
    await user.selectOptions(rowControl('arg', 1, 'search_docs_1'), 'k');
    fireEvent.change(rowControl('value', 1, 'search_docs_1'), { target: { value: '5' } });
    await addRule(user, 'search_docs_1');
    await user.selectOptions(rowControl('arg', 2, 'search_docs_1'), 'query');
    await user.selectOptions(rowControl('type', 2, 'search_docs_1'), 'one_of');
    await user.type(rowControl('value', 2, 'search_docs_1'), 'Alpha{Enter}beta{Enter}');
    await user.click(screen.getByRole('checkbox', { name: tr(`${T}.rules.allowUnknown`) }));

    // Custom tool without schema: free-text argument names, one rule of every type.
    await openTool(user, 'http_get');
    const specs: Array<[string, string]> = [
      ['e', 'exact'], ['o', 'one_of'], ['n', 'not_one_of'], ['p', 'pattern'], ['r', 'regex'], ['g', 'range'],
      ['s', 'subpath'], ['u', 'url_safe'], ['q', 'url_pattern'], ['c', 'cidr'], ['x', 'shlex'], ['y', 'any'],
    ];
    for (const [i, [arg, type]] of specs.entries()) {
      const n = i + 1;
      await addRule(user, 'http_get');
      fireEvent.change(rowControl('arg', n, 'http_get'), { target: { value: arg } });
      await user.selectOptions(rowControl('type', n, 'http_get'), type);
    }
    const text = (n: number, value: string) => fireEvent.change(rowControl('value', n, 'http_get'), { target: { value } });
    text(1, 'GET');
    await user.type(rowControl('value', 2, 'http_get'), 'a{Enter}1{Enter}');
    await user.type(rowControl('value', 3, 'http_get'), 'rm{Enter}');
    text(4, 'docs/*');
    text(5, '^[a-z]+$');
    fireEvent.change(rowControl('min', 6, 'http_get'), { target: { value: '1' } });
    fireEvent.change(rowControl('max', 6, 'http_get'), { target: { value: '10' } });
    text(7, '/workspace');
    await user.type(rowControl('value', 8, 'http_get'), 'example.com{Enter}');
    text(9, 'https://example.com/*');
    text(10, '10.0.0.0/8');
    await user.type(rowControl('value', 11, 'http_get'), 'ls{Enter}git{Enter}');

    await user.click(saveButton());

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    expect(onSubmit).toHaveBeenCalledWith({
      name: tr('middlewaresPage.types.tool_authorization.label'),
      description: '',
      middleware_type: 'tool_authorization',
      config: {
        default: 'deny',
        mode: 'enforce',
        tools: {
          search_docs_1: {
            args: {
              k: { type: 'exact', value: 5 },
              query: { type: 'one_of', values: ['Alpha', 'beta'] },
            },
            allow_unknown_args: true,
          },
          'server:web_search': { args: {}, allow_unknown_args: false },
          http_get: {
            args: {
              e: { type: 'exact', value: 'GET' },
              o: { type: 'one_of', values: ['a', '1'] },
              n: { type: 'not_one_of', values: ['rm'] },
              p: { type: 'pattern', pattern: 'docs/*' },
              r: { type: 'regex', pattern: '^[a-z]+$' },
              g: { type: 'range', min: 1, max: 10 },
              s: { type: 'subpath', root: '/workspace' },
              u: { type: 'url_safe', allow_domains: ['example.com'] },
              q: { type: 'url_pattern', pattern: 'https://example.com/*' },
              c: { type: 'cidr', cidr: '10.0.0.0/8' },
              x: { type: 'shlex', allow: ['ls', 'git'] },
              y: { type: 'any' },
            },
            allow_unknown_args: false,
          },
        },
      },
    });
  });

  it('does not offer an argument-rule editor for server tools', async () => {
    const { user } = await renderPolicy();
    await user.click(screen.getByRole('checkbox', { name: /server:web_search/ }));
    expect(screen.queryByRole('button', { name: tr(`${T}.rules.addAria`, { tool: 'server:web_search' }) })).not.toBeInTheDocument();
  });
});

describe('MiddlewareForm tool permissions - validation (AC-27)', () => {
  it('blocks "Block" + "Enforce" with no tools', async () => {
    const { user, onSubmit } = await renderPolicy();
    await user.click(modeTab('enforce'));
    await user.click(saveButton());
    expect(onSubmit).not.toHaveBeenCalled();
    expect(await screen.findByText(tr('middlewareForm.validation.toolAuthNoTools'))).toBeInTheDocument();
  });

  it('only warns about "Block" with no tools while observing, and saves', async () => {
    const { user, onSubmit } = await renderPolicy();
    expect(screen.getByText(tr(`${T}.warnings.denyEmptyObserve`))).toBeInTheDocument();
    await user.click(saveButton());
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
  });

  it('blocks a range with min greater than max and an empty list', async () => {
    const { user, onSubmit } = await renderPolicy();
    await addCustomTool(user, 'http_get');
    await openTool(user, 'http_get');
    await addRule(user, 'http_get');
    fireEvent.change(rowControl('arg', 1, 'http_get'), { target: { value: 'n' } });
    await user.selectOptions(rowControl('type', 1, 'http_get'), 'range');
    fireEvent.change(rowControl('min', 1, 'http_get'), { target: { value: '5' } });
    fireEvent.change(rowControl('max', 1, 'http_get'), { target: { value: '2' } });
    await addRule(user, 'http_get');
    fireEvent.change(rowControl('arg', 2, 'http_get'), { target: { value: 'm' } });
    await user.selectOptions(rowControl('type', 2, 'http_get'), 'one_of');

    await user.click(saveButton());

    expect(onSubmit).not.toHaveBeenCalled();
    expect(await screen.findByText(tr(`${T}.validation.rangeOrder`))).toBeInTheDocument();
    expect(screen.getByText(tr(`${T}.validation.emptyList`))).toBeInTheDocument();
  });

  it('opens a collapsed panel and focuses the first rule error, with the error linked to its control', async () => {
    const { user, onSubmit } = await renderPolicy();
    await addCustomTool(user, 'http_get');
    await openTool(user, 'http_get');
    await addRule(user, 'http_get');
    await user.selectOptions(rowControl('type', 1, 'http_get'), 'one_of');
    await openTool(user, 'http_get'); // collapse it again
    expect(screen.getByRole('button', { name: 'http_get' })).toHaveAttribute('aria-expanded', 'false');

    await user.click(saveButton());

    expect(onSubmit).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.getByRole('button', { name: 'http_get' })).toHaveAttribute('aria-expanded', 'true'));
    await waitFor(() => expect(rowControl('arg', 1, 'http_get')).toHaveFocus());
    expect(rowControl('arg', 1, 'http_get')).toHaveAttribute('aria-invalid', 'true');
    expect(rowControl('arg', 1, 'http_get').getAttribute('aria-describedby')).toContain('-error');
    expect(screen.getByText(tr(`${T}.rules.errorsBadge`, { count: 2 }))).toBeInTheDocument();
    expect(rowControl('value', 1, 'http_get')).toHaveAttribute('aria-invalid', 'true');
  });

  it('blocks an empty or duplicated argument name', async () => {
    const { user, onSubmit } = await renderPolicy();
    await addCustomTool(user, 'http_get');
    await openTool(user, 'http_get');
    await addRule(user, 'http_get');
    await addRule(user, 'http_get');
    fireEvent.change(rowControl('arg', 2, 'http_get'), { target: { value: 'a' } });
    await addRule(user, 'http_get');
    fireEvent.change(rowControl('arg', 3, 'http_get'), { target: { value: 'a' } });
    await user.click(saveButton());
    expect(onSubmit).not.toHaveBeenCalled();
    expect(await screen.findByText(tr(`${T}.validation.argRequired`))).toBeInTheDocument();
    expect(screen.getByText(tr(`${T}.validation.argDuplicated`))).toBeInTheDocument();
  });

  it('warns about a regex that does not compile but still saves', async () => {
    const { user, onSubmit } = await renderPolicy();
    await addCustomTool(user, 'http_get');
    await openTool(user, 'http_get');
    await addRule(user, 'http_get');
    fireEvent.change(rowControl('arg', 1, 'http_get'), { target: { value: 'url' } });
    await user.selectOptions(rowControl('type', 1, 'http_get'), 'regex');
    fireEvent.change(rowControl('value', 1, 'http_get'), { target: { value: '(' } });
    expect(screen.getByText(tr(`${T}.warnings.regexInvalid`))).toBeInTheDocument();
    await user.click(saveButton());
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
  });
});

describe('MiddlewareForm tool permissions - warnings (AC-28)', () => {
  it('warns when no platform tool is selected and clears it once one is', async () => {
    const { user } = await renderPolicy();
    await addCustomTool(user, 'http_get');
    expect(screen.getByText(tr(`${T}.warnings.denyNoPlatform`))).toBeInTheDocument();
    await user.click(screen.getByRole('checkbox', { name: /load_skill/ }));
    expect(screen.queryByText(tr(`${T}.warnings.denyNoPlatform`))).not.toBeInTheDocument();
  });

  it('explains that observe mode does not block, and that "Allow" with no tools has no effect', async () => {
    const { user } = await renderPolicy();
    expect(screen.getByText(tr(`${T}.warnings.observe`))).toBeInTheDocument();
    await user.click(modeTab('enforce'));
    expect(screen.queryByText(tr(`${T}.warnings.observe`))).not.toBeInTheDocument();
    await user.click(screen.getByRole('radio', { name: tr(`${T}.default.allow`) }));
    expect(screen.getByText(tr(`${T}.warnings.allowEmpty`))).toBeInTheDocument();
  });
});

describe('MiddlewareForm tool permissions - server errors', () => {
  it('shows a 422 next to the rule it points at, even if the tool name has dots', async () => {
    const { user, onSubmit } = await renderPolicy();
    onSubmit.mockRejectedValueOnce(new Error(
      '[{"type":"value_error","loc":["body"],"msg":"Value error, invalid config for tool_authorization (tools.srv.get.args.url): invalid regular expression"}]',
    ));
    await addCustomTool(user, 'srv.get');
    await openTool(user, 'srv.get');
    await addRule(user, 'srv.get');
    fireEvent.change(rowControl('arg', 1, 'srv.get'), { target: { value: 'url' } });
    await user.selectOptions(rowControl('type', 1, 'srv.get'), 'regex');
    fireEvent.change(rowControl('value', 1, 'srv.get'), { target: { value: 'a+' } });
    await user.click(saveButton());

    const message = await screen.findByText('invalid regular expression');
    expect(message).toBeInTheDocument();
    expect(rowControl('value', 1, 'srv.get')).toHaveAttribute('aria-describedby', expect.stringContaining('-error'));
    expect(screen.queryByText(tr('middlewaresPage.saveFailed'))).not.toBeInTheDocument();
  });

  it('shows any other server error as a general form error', async () => {
    const { user, onSubmit } = await renderPolicy();
    onSubmit.mockRejectedValueOnce(new Error('invalid config for tool_authorization (tools): too many pattern rules'));
    await user.click(saveButton());
    expect(await screen.findByText('invalid config for tool_authorization (tools): too many pattern rules')).toBeInTheDocument();
  });
});

describe('MiddlewareForm tool permissions - editing', () => {
  it('opens a stored policy with its mode, default, tools and rules', async () => {
    renderForm({
      middleware: {
        middleware_id: 3,
        name: 'Policy',
        middleware_type: 'tool_authorization',
        config: {
          default: 'allow',
          mode: 'enforce',
          tools: { http_get: { args: { k: { type: 'range', min: 1, max: 3 } }, allow_unknown_args: true } },
        },
      },
    });
    await screen.findByRole('checkbox', { name: /search_docs_1/ });
    expect(screen.getByRole('radio', { name: tr(`${T}.default.allow`) })).toBeChecked();
    expect(modeTab('enforce')).toHaveAttribute('aria-selected', 'true');
    expect(rowControl('arg', 1, 'http_get')).toHaveValue('k');
    expect(rowControl('min', 1, 'http_get')).toHaveValue(1);
    expect(rowControl('max', 1, 'http_get')).toHaveValue(3);
  });
});
