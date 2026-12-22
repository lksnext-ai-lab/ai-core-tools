import { useState } from 'react';
import { screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import ChatInterface from '../../src/components/playground/ChatInterface';
import type { StreamEvent } from '../../src/types/streaming';
import { apiMock } from './apiMock';
import { renderWithProviders, tr } from './testUtils';

const { ApiError } = await vi.importActual<typeof import('../../src/services/api')>('../../src/services/api');

interface Turn {
  emit(event: StreamEvent): void;
  finish(): void;
  fail(error: unknown): void;
}

function setup() {
  const turns: Turn[] = [];
  apiMock.getAgentChatFilters.mockResolvedValue({ filters: [] } as never);
  apiMock.listAttachedFiles.mockResolvedValue({ files: [] } as never);
  apiMock.listPlaygroundMedia.mockResolvedValue([] as never);
  apiMock.getConversationHistory.mockResolvedValue({ messages: [] } as never);
  apiMock.getConversationWithHistory.mockResolvedValue({ session_id: 's', messages: [], pending_approval: null } as never);
  apiMock.chatWithAgentStream.mockImplementation(((
    _appId: number,
    _agentId: number,
    _message: string,
    options: { onEvent: (event: StreamEvent) => void },
  ) =>
    new Promise<void>((resolve, reject) => {
      turns.push({ emit: options.onEvent, finish: resolve, fail: reject });
    })) as never);
  return turns;
}

function Playground() {
  const [conversationId, setConversationId] = useState<number | null>(null);
  return (
    <ChatInterface
      appId={7}
      agentId={3}
      agentName="Helper"
      conversationId={conversationId}
      onConversationCreated={setConversationId}
    />
  );
}

async function sendMessage(user: ReturnType<typeof renderWithProviders>['user'], turns: Turn[]) {
  await user.type(screen.getByRole('textbox', { name: tr('agentPlayground.chat.messagePlaceholder', { agent: 'Helper' }) }), 'go');
  await user.click(screen.getByRole('button', { name: tr('agentPlayground.chat.sendMessage') }));
  await waitFor(() => expect(turns).toHaveLength(1));
}

const startEvent = (id = 'c1'): StreamEvent => ({
  type: 'tool_start',
  data: { tool_name: 'send_email', tool_call_id: id, tool_input: '{"to":"x"}' },
});

describe('tool permissions in the playground tool history', () => {
  it('shows a denied call with its argument and ref, and a later tool_end does not overwrite it', async () => {
    const turns = setup();
    const { user } = renderWithProviders(<Playground />);
    await sendMessage(user, turns);

    turns[0].emit(startEvent());
    turns[0].emit({
      type: 'tool_denied',
      data: { tool_call_id: 'c1', tool: 'send_email', ref: 'ref-9', code: 'constraint_violation', field: 'to', mode: 'enforce' },
    });
    turns[0].emit({ type: 'tool_end', data: { tool_name: 'send_email', tool_call_id: 'c1', tool_output: 'blocked' } });

    const expected = [
      tr('toolHistory.denied'),
      tr('toolHistory.deniedArgument', { field: 'to' }),
      tr('toolHistory.deniedRef', { ref: 'ref-9' }),
    ].join(' · ');
    expect(await screen.findByText(expected)).toBeInTheDocument();
    expect(screen.queryByText(tr('toolHistory.completed'))).not.toBeInTheDocument();
  });

  it('treats tool_end outcome denied as denied, taking precedence over a rejection', async () => {
    const turns = setup();
    const { user } = renderWithProviders(<Playground />);
    await sendMessage(user, turns);

    turns[0].emit(startEvent());
    turns[0].emit({ type: 'tool_end', data: { tool_name: 'send_email', tool_call_id: 'c1', tool_output: 'no', outcome: 'denied' } });
    expect(await screen.findByText(tr('toolHistory.denied'))).toBeInTheDocument();

    // The details can arrive after the terminal tool_end.
    turns[0].emit({ type: 'tool_denied', data: { tool_call_id: 'c1', tool: 'send_email', ref: 'r1', mode: 'enforce' } });
    expect(
      await screen.findByText([tr('toolHistory.denied'), tr('toolHistory.deniedRef', { ref: 'r1' })].join(' · ')),
    ).toBeInTheDocument();
    expect(screen.queryByText(tr('toolHistory.rejected'))).not.toBeInTheDocument();
  });

  it('in observe mode the call completes and is labelled as one that would have been blocked', async () => {
    const turns = setup();
    const { user } = renderWithProviders(<Playground />);
    await sendMessage(user, turns);

    turns[0].emit(startEvent());
    turns[0].emit({ type: 'tool_denied', data: { tool_call_id: 'c1', tool: 'send_email', ref: 'r2', field: 'to', mode: 'observe' } });
    turns[0].emit({ type: 'tool_end', data: { tool_name: 'send_email', tool_call_id: 'c1', tool_output: 'ok' } });

    const expected = [
      tr('toolHistory.wouldBeDenied'),
      tr('toolHistory.deniedArgument', { field: 'to' }),
      tr('toolHistory.deniedRef', { ref: 'r2' }),
    ].join(' · ');
    expect(await screen.findByText(expected)).toBeInTheDocument();
    expect(screen.getByText(tr('toolHistory.completed'))).toBeInTheDocument();
    expect(screen.queryByText(tr('toolHistory.denied'))).not.toBeInTheDocument();
  });
});

describe('tool permission failures of a turn', () => {
  it.each([
    ['HTTP 409 TOOL_POLICY_INVALID', 409, 'TOOL_POLICY_INVALID', 'appChat.transportErrors.toolPolicyInvalid'],
    ['HTTP 503 TOOL_POLICY_UNAVAILABLE', 503, 'TOOL_POLICY_UNAVAILABLE', 'appChat.transportErrors.toolPolicyUnavailable'],
  ])('translates %s', async (_label, status, code, key) => {
    const turns = setup();
    const { user } = renderWithProviders(<Playground />);
    await sendMessage(user, turns);
    turns[0].fail(new ApiError('English backend text', status, undefined, code));
    expect(await screen.findByText(tr(key))).toBeInTheDocument();
  });

  it.each([
    ['tool_policy_invalid', 'appChat.transportErrors.toolPolicyInvalid'],
    ['tool_policy_unavailable', 'appChat.transportErrors.toolPolicyUnavailable'],
  ])('translates the SSE error code %s', async (code, key) => {
    const turns = setup();
    const { user } = renderWithProviders(<Playground />);
    await sendMessage(user, turns);
    turns[0].emit({ type: 'error', data: { message: 'English backend text', code } });
    turns[0].finish();
    expect(await screen.findByText(tr(key))).toBeInTheDocument();
    expect(screen.queryByText('English backend text')).not.toBeInTheDocument();
  });
});
