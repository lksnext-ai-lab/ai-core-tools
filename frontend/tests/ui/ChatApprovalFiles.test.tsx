import { act, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { Link, Route, Routes } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import ChatInterface from '../../src/components/playground/ChatInterface';
import { ANNOUNCE_DELAY_MS } from '../../src/hooks/useLateFiles';
import { LATE_REFRESH_DELAYS_MS } from '../../src/hooks/useLateRefresh';
import MarketplaceChatPage from '../../src/pages/MarketplaceChatPage';
import type { StreamEvent } from '../../src/types/streaming';
import { apiMock } from './apiMock';
import { renderWithProviders, tr } from './testUtils';

interface Stream {
  emit(event: StreamEvent): void;
  finish(): void;
  fail(error: Error): void;
}

interface StreamOptions {
  readonly onEvent: (event: StreamEvent) => void;
  readonly signal?: AbortSignal;
}

const FILES = { files: [{ file_id: 'f1', filename: 'report.xlsx', file_type: 'document' }] };
const ALL_DELAYS = LATE_REFRESH_DELAYS_MS[LATE_REFRESH_DELAYS_MS.length - 1];

const interrupt = (approvalId = 'ap-1', name = 'save_file_to_repository', decisions = ['approve', 'reject']) => ({
  type: 'hitl_interrupt' as const,
  data: {
    approval_id: approvalId,
    status: 'pending',
    expires_at: new Date(Date.now() + 3_600_000).toISOString(),
    actions: [{ action_id: `call-${approvalId}`, name, args: { file: 'a.txt' }, allowed_decisions: decisions }],
  },
});

const pausedDone = (extra: Record<string, unknown> = {}): StreamEvent => ({
  type: 'done',
  data: { response: '', conversation_id: 12, files: [], hitl_paused: true, ...extra },
});

/** A stream whose events the test sends one by one. Stopping it rejects it, as `fetch` does. */
function controlled(streams: Stream[], options: StreamOptions): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    options.signal?.addEventListener('abort', () =>
      reject(Object.assign(new Error('aborted'), { name: 'AbortError' })),
    );
    streams.push({ emit: options.onEvent, finish: resolve, fail: reject });
  });
}

async function emit(stream: Stream, event: StreamEvent) {
  await act(async () => stream.emit(event));
}

async function finish(stream: Stream) {
  await act(async () => stream.finish());
}

async function fail(stream: Stream) {
  await act(async () => stream.fail(new Error('connection lost')));
}

/** Pause the run of a stream and end it. */
async function pause(stream: Stream, extra: Record<string, unknown> = {}, approval = interrupt()) {
  await emit(stream, approval);
  await emit(stream, pausedDone(extra));
  await finish(stream);
}

const approve = () => screen.getByRole('button', { name: tr('hitlApproval.approve') });
const reject = () => screen.getByRole('button', { name: tr('hitlApproval.reject') });
const cancelRequest = () => screen.getByRole('button', { name: tr('hitlApproval.cancelRequest') });
const cardTitle = () => screen.getByRole('heading', { name: tr('hitlApproval.required') });
const attached = () => screen.queryByText('report.xlsx');
const newFiles = () => tr('hitlApproval.newFiles', { count: 1 });
/** The status region that holds `text`, if any does. */
const announced = (text: string) =>
  screen.queryAllByRole('status').find((region) => region.textContent === text);

async function passTime(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

const fakeTimers = () => vi.useFakeTimers({ shouldAdvanceTime: true });

const CANCELLED = { status: 'completed', response: 'not saved', conversation_id: 12, pending_approval: null };

afterEach(() => {
  vi.useRealTimers();
});

describe('playground: a turn paused for approval', () => {
  function Harness({ initialConversationId }: Readonly<{ initialConversationId: number | null }>) {
    const [conversationId, setConversationId] = useState<number | null>(initialConversationId);
    // As the playground page: another conversation gets a new chat, the one the first turn creates does not.
    const [chatKey, setChatKey] = useState(0);
    const open13 = () => {
      setConversationId(13);
      setChatKey((key) => key + 1);
    };
    const [shown, setShown] = useState(true);
    return (
      <>
        <button type="button" onClick={open13}>open-13</button>
        <button type="button" onClick={() => setShown(false)}>leave</button>
        {shown && (
          <ChatInterface
            key={chatKey}
            appId={7}
            agentId={3}
            agentName="Helper"
            conversationId={conversationId}
            onConversationCreated={setConversationId}
            toolbarStart={<button type="button">elsewhere</button>}
          />
        )}
      </>
    );
  }

  function mockPlayground() {
    const streams: Stream[] = [];
    apiMock.getAgentChatFilters.mockResolvedValue({ filters: [] } as never);
    apiMock.listAttachedFiles.mockResolvedValue({ files: [] } as never);
    apiMock.listPlaygroundMedia.mockResolvedValue([] as never);
    apiMock.getConversationHistory.mockResolvedValue({ messages: [] } as never);
    apiMock.getConversationWithHistory.mockResolvedValue({ messages: [], pending_approval: null } as never);
    apiMock.chatWithAgentStream.mockImplementation(((
      _appId: number,
      _agentId: number,
      _message: string,
      options: StreamOptions,
    ) => controlled(streams, options)) as never);
    apiMock.decideApprovalStream.mockImplementation(((
      _id: string,
      _decisions: unknown,
      options: StreamOptions,
    ) => controlled(streams, options)) as never);
    return streams;
  }

  async function startTurn(initialConversationId: number | null = 12) {
    const streams = mockPlayground();
    const view = renderWithProviders(<Harness initialConversationId={initialConversationId} />);
    await view.user.type(
      await screen.findByRole('textbox', { name: tr('agentPlayground.chat.messagePlaceholder', { agent: 'Helper' }) }),
      'save it',
    );
    await view.user.click(screen.getByRole('button', { name: tr('agentPlayground.chat.sendMessage') }));
    await waitFor(() => expect(streams).toHaveLength(1));
    return { ...view, streams };
  }

  const listCalls = (conversationId = 12) =>
    apiMock.listAttachedFiles.mock.calls.filter((call) => (call as unknown[])[2] === conversationId).length;

  it('shows the card at once, says why it waits, and says when it can be answered', async () => {
    const { streams } = await startTurn();

    await emit(streams[0], interrupt());
    expect(screen.getByText(tr('hitlApproval.preparing'))).toBeInTheDocument();
    expect(screen.queryByText(tr('hitlApproval.statusSingle'))).not.toBeInTheDocument();
    for (const button of [approve(), reject()]) {
      expect(button).toBeDisabled();
      expect(button).toHaveAccessibleDescription(tr('hitlApproval.preparing'));
    }
    expect(announced(tr('hitlApproval.ready'))).toBeUndefined();

    apiMock.listAttachedFiles.mockResolvedValue(FILES as never);
    await emit(streams[0], pausedDone({ files: FILES.files }));
    await finish(streams[0]);

    expect(approve()).toBeEnabled();
    expect(approve()).not.toHaveAttribute('aria-describedby');
    expect(screen.queryByText(tr('hitlApproval.preparing'))).not.toBeInTheDocument();
    expect(announced(tr('hitlApproval.ready'))).toBeDefined();
    await waitFor(() => expect(attached()).toBeInTheDocument());
  });

  it('says it again for the next approval', async () => {
    const { streams, user } = await startTurn();
    await pause(streams[0]);

    await user.click(approve());
    await waitFor(() => expect(streams).toHaveLength(2));
    expect(announced(tr('hitlApproval.ready'))).toBeUndefined();
    await pause(streams[1], {}, interrupt('ap-2'));

    expect(announced(tr('hitlApproval.ready'))).toBeDefined();
    expect(cardTitle()).toHaveFocus();
  });

  it('moves a lost focus to the title of the card', async () => {
    const { streams } = await startTurn();

    await pause(streams[0]);

    expect(cardTitle()).toHaveFocus();
  });

  it('does not take the focus from another control', async () => {
    const { streams } = await startTurn();
    await emit(streams[0], interrupt());
    const elsewhere = screen.getByRole('button', { name: 'elsewhere' });
    elsewhere.focus();

    await emit(streams[0], pausedDone());
    await finish(streams[0]);

    expect(elsewhere).toHaveFocus();
  });

  it('keeps the focus and the late files when the first turn creates the conversation', async () => {
    const { streams } = await startTurn(null);
    const approval = interrupt();
    apiMock.getConversationWithHistory.mockResolvedValue({ messages: [], pending_approval: approval.data } as never);
    fakeTimers();

    await emit(streams[0], { type: 'metadata', data: { conversation_id: 12 } });
    await pause(streams[0], { files_pending: true }, approval);
    await waitFor(() => expect(apiMock.getConversationWithHistory).toHaveBeenCalledWith(12));
    await waitFor(() => expect(cardTitle()).toHaveFocus());

    apiMock.listAttachedFiles.mockResolvedValue(FILES as never);
    await passTime(LATE_REFRESH_DELAYS_MS[0]);

    expect(attached()).toBeInTheDocument();
  });

  it('lists pending files later and announces only new ones', async () => {
    const { streams } = await startTurn();
    fakeTimers();
    await pause(streams[0], { files_pending: true });
    expect(attached()).not.toBeInTheDocument();

    await passTime(LATE_REFRESH_DELAYS_MS[0]);
    expect(announced(tr('hitlApproval.ready'))).toBeDefined();

    apiMock.listAttachedFiles.mockResolvedValue(FILES as never);
    await passTime(LATE_REFRESH_DELAYS_MS[1] - LATE_REFRESH_DELAYS_MS[0]);

    expect(attached()).toBeInTheDocument();
    await passTime(ANNOUNCE_DELAY_MS);
    expect(announced(newFiles())).toBeDefined();
  });

  it('runs once for two paused turns in a row', async () => {
    const { streams, user } = await startTurn();
    fakeTimers();
    await pause(streams[0], { files_pending: true });
    await user.click(approve());
    await waitFor(() => expect(streams).toHaveLength(2));
    await pause(streams[1], { files_pending: true }, interrupt('ap-2'));
    const before = listCalls();

    await passTime(ALL_DELAYS);

    expect(listCalls() - before).toBe(LATE_REFRESH_DELAYS_MS.length);
  });

  it('does not look again when nothing is pending', async () => {
    const { streams } = await startTurn();
    fakeTimers();
    await pause(streams[0]);
    const before = listCalls();

    await passTime(ALL_DELAYS);

    expect(listCalls()).toBe(before);
  });

  it('schedules nothing for a turn that ends after the chat was left', async () => {
    const { streams, user } = await startTurn();
    fakeTimers();
    await emit(streams[0], interrupt());
    await user.click(screen.getByRole('button', { name: 'leave' }));
    await emit(streams[0], pausedDone({ files_pending: true }));
    await finish(streams[0]);
    const before = listCalls();

    // No run is left waiting on a chat that is gone.
    expect(vi.getTimerCount()).toBe(0);
    await passTime(ALL_DELAYS);
    expect(listCalls()).toBe(before);
  });

  it.each([
    ['the chat is left', 'leave'],
    ['another conversation is opened', 'open-13'],
  ])('stops looking when %s', async (_case, button) => {
    const { streams, user } = await startTurn();
    fakeTimers();
    await pause(streams[0], { files_pending: true });
    const before = listCalls();

    await user.click(screen.getByRole('button', { name: button }));
    expect(vi.getTimerCount()).toBe(0);
    await passTime(ALL_DELAYS);

    expect(listCalls()).toBe(before);
  });

  it.each([
    ['fails', fail],
    ['is stopped', async () => {
      await act(async () => screen.getByRole('button', { name: tr('agentPlayground.chat.stopGenerating') }).click());
    }],
  ])('looks for the files when the stream %s after the pause', async (_case, end) => {
    const { streams } = await startTurn();
    fakeTimers();
    await emit(streams[0], interrupt());
    await end(streams[0]);
    apiMock.listAttachedFiles.mockResolvedValue(FILES as never);

    await passTime(LATE_REFRESH_DELAYS_MS[0]);

    expect(attached()).toBeInTheDocument();
  });

  it('looks for the files when the answer to an approval fails after pausing again', async () => {
    const { streams, user } = await startTurn();
    await pause(streams[0]);
    await user.click(approve());
    await waitFor(() => expect(streams).toHaveLength(2));
    fakeTimers();

    await emit(streams[1], interrupt('ap-2', 'second_tool'));
    await fail(streams[1]);

    // The new approval stays: the answered one must not come back over it.
    expect(screen.getByText('second_tool')).toBeInTheDocument();
    expect(screen.queryByText('save_file_to_repository')).not.toBeInTheDocument();
    apiMock.listAttachedFiles.mockResolvedValue(FILES as never);
    await passTime(LATE_REFRESH_DELAYS_MS[0]);
    expect(attached()).toBeInTheDocument();
  });

  it('lists the files again after the request is cancelled', async () => {
    const { streams, user } = await startTurn();
    await pause(streams[0], {}, interrupt('ap-1', 'save_file_to_repository', ['approve']));
    apiMock.cancelApproval.mockResolvedValue(CANCELLED as never);
    apiMock.listAttachedFiles.mockResolvedValue(FILES as never);
    expect(attached()).not.toBeInTheDocument();

    await user.click(cancelRequest());

    await waitFor(() => expect(attached()).toBeInTheDocument());
  });

  it('looks for late files when the cancelled request pauses again', async () => {
    const { streams, user } = await startTurn();
    await pause(streams[0], {}, interrupt('ap-1', 'save_file_to_repository', ['approve']));
    const again = { ...CANCELLED, pending_approval: interrupt('ap-2', 'second_tool').data };
    apiMock.cancelApproval.mockResolvedValue(again as never);
    fakeTimers();
    await user.click(cancelRequest());
    await waitFor(() => expect(screen.getByText('second_tool')).toBeInTheDocument());

    apiMock.listAttachedFiles.mockResolvedValue(FILES as never);
    await passTime(LATE_REFRESH_DELAYS_MS[0]);

    expect(attached()).toBeInTheDocument();
  });
});

describe('marketplace chat: a turn paused for approval', () => {
  async function startTurn() {
    const streams: Stream[] = [];
    apiMock.getMarketplaceConversationHistory.mockResolvedValue({ agent_id: 3, messages: [] } as never);
    apiMock.getMarketplaceAgentDetail.mockResolvedValue(
      { display_name: 'Helper', rating_avg: 0, rating_count: 0 } as never,
    );
    apiMock.getAgentConversationStarters.mockResolvedValue([] as never);
    apiMock.getMarketplaceChatFilters.mockResolvedValue({ filters: [] } as never);
    apiMock.getMarketplaceQuotaUsage.mockResolvedValue({ call_count: 0, quota: 0, is_exempt: true } as never);
    apiMock.listMarketplaceFiles.mockResolvedValue({ files: [] } as never);
    apiMock.chatMarketplaceStream.mockImplementation(((_id: number, _message: string, options: StreamOptions) =>
      controlled(streams, options)) as never);
    apiMock.decideApprovalStream.mockImplementation(((_id: string, _decisions: unknown, options: StreamOptions) =>
      controlled(streams, options)) as never);
    const view = renderWithProviders(
      <>
        <Link to="/marketplace/chat/13">other conversation</Link>
        <Routes>
          <Route path="/marketplace/chat/:conversationId" element={<MarketplaceChatPage />} />
        </Routes>
      </>,
      { path: '/marketplace/chat/12' },
    );
    await waitFor(() => expect(apiMock.listMarketplaceFiles).toHaveBeenCalled());
    await view.user.type(await screen.findByRole('textbox'), 'save it{Enter}');
    await waitFor(() => expect(streams).toHaveLength(1));
    return { ...view, streams };
  }

  const listCalls = () => apiMock.listMarketplaceFiles.mock.calls.length;

  it('shows the card at once, then announces it, takes the lost focus and lists pending files', async () => {
    const { streams } = await startTurn();
    fakeTimers();

    await emit(streams[0], interrupt());
    expect(approve()).toBeDisabled();
    expect(approve()).toHaveAccessibleDescription(tr('hitlApproval.preparing'));
    await emit(streams[0], pausedDone({ files_pending: true }));
    await finish(streams[0]);

    expect(approve()).toBeEnabled();
    expect(announced(tr('hitlApproval.ready'))).toBeDefined();
    expect(cardTitle()).toHaveFocus();

    apiMock.listMarketplaceFiles.mockResolvedValue(FILES as never);
    await passTime(LATE_REFRESH_DELAYS_MS[0]);

    expect(attached()).toBeInTheDocument();
    await passTime(ANNOUNCE_DELAY_MS);
    expect(announced(newFiles())).toBeDefined();
  });

  it('lists the files after a decision, and again later when they are pending', async () => {
    const { streams, user } = await startTurn();
    await pause(streams[0]);
    await user.click(approve());
    await waitFor(() => expect(streams).toHaveLength(2));
    fakeTimers();
    const before = listCalls();

    await pause(streams[1], { files_pending: true }, interrupt('ap-2'));
    expect(listCalls() - before).toBe(1);
    await passTime(ALL_DELAYS);

    expect(listCalls() - before).toBe(1 + LATE_REFRESH_DELAYS_MS.length);
  });

  it('lists the files after the request is cancelled', async () => {
    const { streams, user } = await startTurn();
    await pause(streams[0], {}, interrupt('ap-1', 'save_file_to_repository', ['approve']));
    apiMock.cancelApproval.mockResolvedValue(CANCELLED as never);
    apiMock.listMarketplaceFiles.mockResolvedValue(FILES as never);
    expect(attached()).not.toBeInTheDocument();

    await user.click(cancelRequest());

    await waitFor(() => expect(attached()).toBeInTheDocument());
  });

  it('looks for late files when the cancelled request pauses again', async () => {
    const { streams, user } = await startTurn();
    await pause(streams[0], {}, interrupt('ap-1', 'save_file_to_repository', ['approve']));
    const again = { ...CANCELLED, pending_approval: interrupt('ap-2', 'second_tool').data };
    apiMock.cancelApproval.mockResolvedValue(again as never);
    fakeTimers();
    await user.click(cancelRequest());
    await waitFor(() => expect(screen.getByText('second_tool')).toBeInTheDocument());

    apiMock.listMarketplaceFiles.mockResolvedValue(FILES as never);
    await passTime(LATE_REFRESH_DELAYS_MS[0]);

    expect(attached()).toBeInTheDocument();
  });

  it('keeps the new approval and looks for files when the answer fails after pausing again', async () => {
    const { streams, user } = await startTurn();
    await pause(streams[0]);
    await user.click(approve());
    await waitFor(() => expect(streams).toHaveLength(2));
    fakeTimers();

    await emit(streams[1], interrupt('ap-2', 'second_tool'));
    await fail(streams[1]);

    expect(screen.getByText('second_tool')).toBeInTheDocument();
    expect(screen.queryByText('save_file_to_repository')).not.toBeInTheDocument();
    apiMock.listMarketplaceFiles.mockResolvedValue(FILES as never);
    await passTime(LATE_REFRESH_DELAYS_MS[0]);
    expect(attached()).toBeInTheDocument();
  });

  it('looks for the files when the first stream fails after the pause', async () => {
    const { streams } = await startTurn();
    fakeTimers();
    await emit(streams[0], interrupt());
    await fail(streams[0]);
    apiMock.listMarketplaceFiles.mockResolvedValue(FILES as never);

    await passTime(LATE_REFRESH_DELAYS_MS[0]);

    expect(attached()).toBeInTheDocument();
  });

  it('keeps the turn of a conversation out of the one opened while it streams', async () => {
    const { streams, user } = await startTurn();
    fakeTimers();

    await user.click(screen.getByRole('link', { name: 'other conversation' }));
    await waitFor(() => expect(apiMock.getMarketplaceConversationHistory).toHaveBeenCalledWith(13));
    await screen.findByRole('textbox');
    apiMock.listMarketplaceFiles.mockImplementation(((id: number) =>
      Promise.resolve(id === 12 ? FILES : { files: [] })) as never);
    await pause(streams[0], { files_pending: true });
    await passTime(ALL_DELAYS);

    expect(screen.queryByRole('heading', { name: tr('hitlApproval.required') })).not.toBeInTheDocument();
    expect(screen.queryByText('save it')).not.toBeInTheDocument();
    expect(attached()).not.toBeInTheDocument();
  });
});
