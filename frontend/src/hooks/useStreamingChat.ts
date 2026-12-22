import { useCallback, useEffect, useRef, useState } from 'react';
import type { StreamEvent, ActiveTool, HitlPendingApproval, HitlResume, ToolDeniedEventData } from '../types/streaming';
import { getStreamingMessage } from '../i18n/streaming';
import { randomId } from '../utils/randomId';
import type { ChatTurnConfig, ChatTurnInfo } from '../types/appChat';

function isCodeTool(toolName: string): boolean {
  return toolName === 'code_interpreter' || toolName.endsWith('_repl');
}

export interface ToolOutputLine {
  readonly stream: 'stdout' | 'stderr';
  readonly line: string;
}

export type ToolExecutionStatus =
  | 'awaiting_approval' | 'running' | 'complete' | 'rejected' | 'denied' | 'expired' | 'cancelled';

/** Why the tool-permissions policy blocked a call; `field` is an argument name, never a value. */
export interface ToolDenialInfo {
  readonly code?: string;
  readonly field?: string;
  readonly ref?: string;
}

export interface ToolExecutionRecord {
  readonly id: string;
  readonly toolCallId?: string;
  readonly toolName: string;
  readonly displayName: string;
  readonly parentToolName?: string;
  readonly subagentName?: string;
  readonly subagentId?: number;
  readonly startedAt: number;
  readonly endedAt?: number;
  readonly status: ToolExecutionStatus;
  readonly outputLines: ToolOutputLine[];
  readonly toolInput?: string;     // serialised args from tool_start
  readonly edited?: boolean;       // a reviewer changed the args before it ran
  readonly toolOutput?: string;    // result from tool_end
  readonly denial?: ToolDenialInfo;          // status 'denied': what the policy blocked
  readonly wouldBeDenied?: ToolDenialInfo;   // observe mode: it ran, but the policy would have blocked it
}

function buildToolRecordId(toolName: string, toolCallId?: string): string {
  return toolCallId || `${toolName}-${Date.now()}-${randomId()}`;
}

function buildToolDisplayName(toolName: string, subagentName?: string): string {
  const formattedToolName = toolName.replaceAll('_', ' ');
  return subagentName ? `${subagentName} / ${formattedToolName}` : formattedToolName;
}

interface StreamResult {
  response: string | Record<string, unknown>;
  conversationId: number | null;
  sessionId: string | null;
  files: Array<{ file_id: string; filename: string; file_type: string }>;
  elapsedMs: number;
  /** Set when the turn paused for human approval (nothing to commit yet). */
  pendingApproval: HitlPendingApproval | null;
  /** App Chat only: effective configuration of the turn (`done.turn`) and the `metadata` summary. */
  turn?: ChatTurnInfo | null;
  turnConfig?: ChatTurnConfig | null;
}

export class StreamingChatError extends Error {
  readonly elapsedMs: number;
  /** Conversation the failed turn ran in (known once the `metadata` event arrived): it exists server-side. */
  readonly conversationId: number | null;

  constructor(message: string, elapsedMs: number, cause?: unknown, conversationId: number | null = null) {
    super(message, cause === undefined ? undefined : { cause });
    this.name = 'StreamingChatError';
    this.elapsedMs = elapsedMs;
    this.conversationId = conversationId;
  }
}

export interface StreamFnOptions {
  readonly files?: File[];
  readonly searchParams?: any;
  readonly conversationId?: number | null;
  /** Answer a pending human-in-the-loop approval instead of sending a message. */
  readonly resume?: HitlResume;
  readonly onEvent: (event: StreamEvent) => void;
  readonly signal?: AbortSignal;
}

export type StreamFn = (message: string, options: StreamFnOptions) => Promise<void>;

interface SendOptions {
  readonly files?: File[];
  readonly conversationId?: number | null;
  readonly searchParams?: any;
  readonly resume?: HitlResume;
}

interface UseStreamingChatReturn {
  readonly streamingContent: string;
  readonly activeTools: ActiveTool[];
  readonly thinkingMessage: string | null;
  readonly isStreaming: boolean;
  readonly responseElapsedMs: number;
  readonly streamError: string | null;
  /** Human-in-the-loop approval the conversation is waiting for. */
  readonly pendingApproval: HitlPendingApproval | null;
  readonly setPendingApproval: (approval: HitlPendingApproval | null) => void;
  readonly codeOutputLines: string[];
  readonly isCodeRunning: boolean;
  readonly toolExecutionHistory: ToolExecutionRecord[];
  readonly clearToolHistory: () => void;
  /** Close tool rows still waiting for approval (the approval was cancelled or expired). */
  readonly settleAwaitingTools: (status: 'cancelled' | 'expired') => void;
  readonly sendMessage: (message: string, options?: SendOptions) => Promise<StreamResult>;
  readonly abortStream: () => void;
}

function buildActiveTool(
  toolName: string,
  toolCallId?: string,
  subagentName?: string,
  subagentId?: number,
  parentToolName?: string,
): ActiveTool {
  return {
    name: toolName,
    toolCallId,
    displayName: toolName.replaceAll('_', ' '),
    parentToolName,
    subagentName,
    subagentId,
    status: 'running' as const,
    startedAt: Date.now(),
  };
}

function markToolComplete(toolName: string, toolCallId?: string) {
  return (prev: ActiveTool[]): ActiveTool[] =>
    prev.map((t) =>
      t.status === 'running' &&
      (
        (toolCallId && t.toolCallId === toolCallId) ||
        (!toolCallId && t.name === toolName)
      )
        ? { ...t, status: 'complete' as const }
        : t,
    );
}

function isOpenRecord(record: ToolExecutionRecord): boolean {
  return record.status === 'running' || record.status === 'awaiting_approval';
}

function setRecordStatus(from: ToolExecutionStatus, to: ToolExecutionStatus) {
  return (prev: ToolExecutionRecord[]): ToolExecutionRecord[] =>
    prev.some((record) => record.status === from)
      ? prev.map((record) => (record.status === from ? { ...record, status: to } : record))
      : prev;
}

function completeMatchingToolRecords(
  prev: ToolExecutionRecord[],
  toolName: string,
  toolCallId?: string,
  toolOutput?: string,
  outcome?: 'rejected' | 'denied',
): ToolExecutionRecord[] {
  const endedAt = Date.now();
  let changed = false;
  const rejected = outcome === 'rejected';
  const denied = outcome === 'denied';

  const updated = prev.map((record) => {
    // A rejection is shown as soon as it is sent; its tool_end only adds the reason. A policy denial
    // takes precedence over a human rejection and is terminal: it only receives its output once.
    const awaitsReason =
      (rejected && record.status === 'rejected' && record.toolOutput === undefined) ||
      (denied && (record.status === 'rejected' || record.status === 'denied') && record.toolOutput === undefined);
    const matches =
      (isOpenRecord(record) || awaitsReason) &&
      (
        (toolCallId && record.toolCallId === toolCallId) ||
        (!toolCallId && record.toolName === toolName)
      );

    if (!matches) return record;
    changed = true;
    let status: ToolExecutionStatus = 'complete';
    if (denied) status = 'denied';
    else if (rejected) status = 'rejected';
    return { ...record, status, endedAt, toolOutput };
  });

  return changed ? updated : prev;
}

/**
 * Applies a `tool_denied` event to its record. Enforced: the call is blocked (terminal `denied`). Observe: the
 * call keeps its status and only gets the "would have been blocked" mark. Events for unknown calls are ignored.
 */
function applyToolDenied(
  prev: ToolExecutionRecord[],
  data: ToolDeniedEventData,
): ToolExecutionRecord[] {
  const info: ToolDenialInfo = { code: data.code, field: data.field, ref: data.ref };
  const observe = data.mode === 'observe' || data.enforced === false;
  const toolCallId = data.tool_call_id || undefined;
  let idx = -1;
  if (toolCallId) {
    idx = prev.findIndex((record) => record.toolCallId === toolCallId);
  } else if (data.tool && !data.parent_tool_name && !data.subagent_name && !data.raw_tool_call_id) {
    // Name-based match only for a plain top-level call: a sub-agent's tool of the same name must not be hit.
    for (let i = prev.length - 1; i >= 0; i -= 1) {
      if (prev[i].toolName === data.tool && isOpenRecord(prev[i])) { idx = i; break; }
    }
  }
  if (idx === -1) return prev;
  const updated = [...prev];
  const record = prev[idx];
  updated[idx] = observe
    ? { ...record, wouldBeDenied: info }
    : { ...record, status: 'denied', denial: info, endedAt: record.endedAt ?? Date.now() };
  return updated;
}

function completeOpenTools(prev: ToolExecutionRecord[], fallbackOutput?: string): ToolExecutionRecord[] {
  const endedAt = Date.now();
  let changed = false;

  const updated = prev.map((record) => {
    if (record.status !== 'running') return record;
    changed = true;
    return {
      ...record,
      status: 'complete' as const,
      endedAt,
      toolOutput: record.toolOutput ?? fallbackOutput,
    };
  });

  return changed ? updated : prev;
}

/**
 * Reusable streaming-chat hook that drives the playground/marketplace UX.
 * Pass a `streamFn` that performs the SSE POST and pipes events through
 * `options.onEvent`. The hook owns all transport-agnostic state (tokens,
 * tools, thinking status, abort handling) and exposes a `sendMessage`
 * promise that resolves with the final response payload.
 */
export function useStreamingChat(streamFn: StreamFn): UseStreamingChatReturn {
  const [streamingContent, setStreamingContent] = useState('');
  const [activeTools, setActiveTools] = useState<ActiveTool[]>([]);
  const [thinkingMessage, setThinkingMessage] = useState<string | null>(null);
  const [isStreaming, setIsStreaming] = useState(false);
  const [responseElapsedMs, setResponseElapsedMs] = useState(0);
  const [streamError, setStreamError] = useState<string | null>(null);
  const [pendingApproval, setPendingApproval] = useState<HitlPendingApproval | null>(null);
  const [codeOutputLines, setCodeOutputLines] = useState<string[]>([]);
  const [isCodeRunning, setIsCodeRunning] = useState(false);
  const [toolExecutionHistory, setToolExecutionHistory] = useState<ToolExecutionRecord[]>([]);

  const clearToolHistory = useCallback(() => setToolExecutionHistory([]), []);
  const settleAwaitingTools = useCallback(
    (status: 'cancelled' | 'expired') => setToolExecutionHistory(setRecordStatus('awaiting_approval', status)),
    [],
  );

  const streamFnRef = useRef(streamFn);
  useEffect(() => {
    streamFnRef.current = streamFn;
  }, [streamFn]);

  const abortControllerRef = useRef<AbortController | null>(null);
  const contentRef = useRef('');
  const flushRequestedRef = useRef(false);
  const rafIdRef = useRef<number | null>(null);
  const streamStartedAtRef = useRef<number | null>(null);

  useEffect(() => {
    if (!isStreaming || streamStartedAtRef.current === null) return;

    const updateElapsedTime = () => {
      const startedAt = streamStartedAtRef.current;
      if (startedAt !== null) {
        setResponseElapsedMs(Math.max(0, Math.round(performance.now() - startedAt)));
      }
    };

    updateElapsedTime();
    const intervalId = window.setInterval(updateElapsedTime, 100);
    return () => window.clearInterval(intervalId);
  }, [isStreaming]);

  const abortStream = useCallback(() => {
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
      abortControllerRef.current = null;
    }
  }, []);

  const sendMessage = useCallback(
    async (message: string, options?: SendOptions): Promise<StreamResult> => {
      setStreamingContent('');
      setActiveTools([]);
      setThinkingMessage(getStreamingMessage('thinking'));
      setIsStreaming(true);
      streamStartedAtRef.current = performance.now();
      setResponseElapsedMs(0);
      setStreamError(null);
      setPendingApproval(null);
      setCodeOutputLines([]);
      setIsCodeRunning(false);
      contentRef.current = '';
      flushRequestedRef.current = false;
      if (rafIdRef.current) cancelAnimationFrame(rafIdRef.current);
      rafIdRef.current = null;
      if (options?.resume) {
        // Approved/edited calls start running now; rejected ones never run.
        const rejected = new Set(
          options.resume.decisions.filter((d) => d.type === 'reject').map((d) => d.action_id),
        );
        setToolExecutionHistory((prev) =>
          prev.map((record) => {
            if (record.status !== 'awaiting_approval') return record;
            const isRejected = record.toolCallId !== undefined && rejected.has(record.toolCallId);
            return isRejected
              ? { ...record, status: 'rejected' as const, endedAt: Date.now() }
              : { ...record, status: 'running' as const };
          }),
        );
      }

      const scheduleFlush = () => {
        if (!flushRequestedRef.current) {
          flushRequestedRef.current = true;
          rafIdRef.current = requestAnimationFrame(() => {
            flushRequestedRef.current = false;
            setStreamingContent(contentRef.current);
          });
        }
      };

      const abortController = new AbortController();
      abortControllerRef.current = abortController;

      let conversationId: number | null = options?.conversationId ?? null;
      let sessionId: string | null = null;
      let finalResponse: string | Record<string, unknown> = '';
      let finalFiles: Array<{ file_id: string; filename: string; file_type: string }> = [];
      let elapsedMs = 0;
      let approval: HitlPendingApproval | null = null;
      let errorMessage: string | null = null;
      let receivedDone = false;
      let turn: ChatTurnInfo | null = null;
      let turnConfig: ChatTurnConfig | null = null;

      const getElapsedMs = (): number => {
        const startedAt = streamStartedAtRef.current;
        return startedAt === null ? 0 : Math.max(0, Math.round(performance.now() - startedAt));
      };

      try {
        await streamFnRef.current(message, {
          files: options?.files,
          searchParams: options?.searchParams,
          conversationId: options?.conversationId,
          resume: options?.resume,
          signal: abortController.signal,
          onEvent: (event: StreamEvent) => {
            switch (event.type) {
              case 'token': {
                const content = (event.data as { content?: string }).content || '';
                contentRef.current += content;
                scheduleFlush();
                setThinkingMessage(null);
                break;
              }

              case 'tool_start': {
                const toolName = (event.data as { tool_name?: string }).tool_name || 'unknown';
                const toolCallId = (event.data as { tool_call_id?: string }).tool_call_id || undefined;
                const parentToolName = (event.data as { parent_tool_name?: string }).parent_tool_name || undefined;
                const subagentName = (event.data as { subagent_name?: string }).subagent_name || undefined;
                const subagentId = (event.data as { subagent_id?: number }).subagent_id || undefined;
                const thinkingMsg =
                  (event.data as { message?: string }).message ||
                  getStreamingMessage('using_tool', { name: toolName });
                setThinkingMessage(thinkingMsg);
                setActiveTools((prev) => {
                  if (!toolCallId) {
                    return [...prev, buildActiveTool(toolName, toolCallId, subagentName, subagentId, parentToolName)];
                  }

                  const existingIdx = prev.findIndex(
                    (tool) => tool.toolCallId === toolCallId && tool.status === 'running',
                  );
                  if (existingIdx !== -1) {
                    const updated = [...prev];
                    updated[existingIdx] = {
                      ...updated[existingIdx],
                      parentToolName: updated[existingIdx].parentToolName ?? parentToolName,
                      subagentName: updated[existingIdx].subagentName ?? subagentName,
                      subagentId: updated[existingIdx].subagentId ?? subagentId,
                    };
                    return updated;
                  }

                  return [
                    ...prev,
                    buildActiveTool(toolName, toolCallId, subagentName, subagentId, parentToolName),
                  ];
                });
                if (isCodeTool(toolName)) {
                  setCodeOutputLines([]);
                  setIsCodeRunning(true);
                }
                const toolInput = (event.data as { tool_input?: string }).tool_input ?? undefined;
                const edited = (event.data as { edited?: boolean }).edited === true;
                const newRecord: ToolExecutionRecord = {
                  id: buildToolRecordId(toolName, toolCallId),
                  toolCallId,
                  toolName,
                  displayName: buildToolDisplayName(toolName, subagentName),
                  parentToolName,
                  subagentName,
                  subagentId,
                  startedAt: Date.now(),
                  status: 'running',
                  outputLines: [],
                  toolInput,
                };
                setToolExecutionHistory((prev) => {
                  if (!toolCallId) return [...prev, newRecord];

                  // Tool call ids are unique, so a repeated id (e.g. an edited call) updates its row.
                  const existingIdx = prev.findIndex((record) => record.toolCallId === toolCallId);
                  if (existingIdx === -1) return [...prev, newRecord];

                  const updated = [...prev];
                  updated[existingIdx] = {
                    ...updated[existingIdx],
                    toolName,
                    displayName: buildToolDisplayName(toolName, subagentName),
                    parentToolName: updated[existingIdx].parentToolName ?? parentToolName,
                    subagentName: updated[existingIdx].subagentName ?? subagentName,
                    subagentId: updated[existingIdx].subagentId ?? subagentId,
                    toolInput: edited ? toolInput : updated[existingIdx].toolInput ?? toolInput,
                    edited: updated[existingIdx].edited || edited,
                  };
                  return updated;
                });
                break;
              }

              case 'tool_end': {
                const toolName = (event.data as { tool_name?: string }).tool_name || '';
                const toolCallId = (event.data as { tool_call_id?: string }).tool_call_id || undefined;
                const toolOutput = (event.data as { tool_output?: string }).tool_output ?? undefined;
                const rawOutcome = (event.data as { outcome?: string }).outcome;
                const outcome = rawOutcome === 'denied' || rawOutcome === 'rejected' ? rawOutcome : undefined;
                setActiveTools(markToolComplete(toolName, toolCallId));
                if (isCodeTool(toolName)) {
                  setIsCodeRunning(false);
                }
                setToolExecutionHistory((prev) =>
                  completeMatchingToolRecords(prev, toolName, toolCallId, toolOutput, outcome),
                );
                break;
              }

              case 'tool_denied': {
                const data = event.data as ToolDeniedEventData;
                if (data.mode !== 'observe' && data.enforced !== false) {
                  setActiveTools(markToolComplete(data.tool || '', data.tool_call_id || undefined));
                }
                setToolExecutionHistory((prev) => applyToolDenied(prev, data));
                break;
              }

              case 'thinking': {
                const msg = (event.data as { message?: string }).message;
                if (msg) setThinkingMessage(msg);
                break;
              }

              case 'code_output': {
                const line = (event.data as { line?: string }).line ?? '';
                const toolName = (event.data as { tool_name?: string }).tool_name || undefined;
                const subagentName = (event.data as { subagent_name?: string }).subagent_name || undefined;
                const stream = (event.data as { stream?: 'stdout' | 'stderr' }).stream === 'stderr'
                  ? 'stderr'
                  : 'stdout';
                if (line) {
                  setCodeOutputLines((prev) => [...prev, line]);
                  setToolExecutionHistory((prev) => {
                    const lastRunningIdx = [...prev].map((r, i) => ({ r, i })).reverse()
                      .find(({ r }) =>
                        isCodeTool(r.toolName) &&
                        r.status === 'running' &&
                        (!toolName || r.toolName === toolName),
                      )?.i ?? -1;
                    if (lastRunningIdx === -1) return prev;
                    const updated = [...prev];
                    updated[lastRunningIdx] = {
                      ...updated[lastRunningIdx],
                      displayName: buildToolDisplayName(updated[lastRunningIdx].toolName, subagentName ?? updated[lastRunningIdx].subagentName),
                      subagentName: updated[lastRunningIdx].subagentName ?? subagentName,
                      outputLines: [...updated[lastRunningIdx].outputLines, { stream, line }],
                    };
                    return updated;
                  });
                }
                break;
              }

              case 'metadata': {
                const metaConvId = (event.data as { conversation_id?: number }).conversation_id;
                const metaSessionId = (event.data as { session_id?: string }).session_id;
                if (metaConvId) {
                  conversationId = metaConvId;
                }
                if (metaSessionId) {
                  sessionId = metaSessionId;
                }
                turnConfig = (event.data as { turn_config?: ChatTurnConfig }).turn_config ?? turnConfig;
                break;
              }

              case 'done': {
                const doneData = event.data as {
                  response?: string | Record<string, unknown>;
                  files?: Array<{ file_id: string; filename: string; file_type: string }>;
                  conversation_id?: number;
                  turn?: ChatTurnInfo | null;
                };
                receivedDone = true;
                turn = doneData.turn ?? null;
                finalResponse = doneData.response ?? contentRef.current;
                finalFiles = doneData.files ?? [];
                if (doneData.conversation_id) {
                  conversationId = doneData.conversation_id;
                }
                setActiveTools((prev) =>
                  prev.map((tool) => tool.status === 'running' ? { ...tool, status: 'complete' as const } : tool),
                );
                setToolExecutionHistory((prev) => completeOpenTools(prev));
                setIsCodeRunning(false);
                break;
              }

              case 'error': {
                const errMsg = (event.data as { message?: string }).message || 'Stream error';
                errorMessage = errMsg;
                setStreamError(errMsg);
                setActiveTools((prev) =>
                  prev.map((tool) => tool.status === 'running' ? { ...tool, status: 'complete' as const } : tool),
                );
                setToolExecutionHistory((prev) => completeOpenTools(prev, `[Stream error] ${errMsg}`));
                setIsCodeRunning(false);
                break;
              }

              case 'hitl_interrupt': {
                approval = event.data as unknown as HitlPendingApproval;
                setPendingApproval(approval);
                setToolExecutionHistory(setRecordStatus('running', 'awaiting_approval'));
                break;
              }
            }
          },
        });
        if (errorMessage && !receivedDone) {
          throw new Error(errorMessage);
        }
      } catch (err: unknown) {
        if (err instanceof Error && err.name === 'AbortError') {
          setStreamError(null);
        } else {
          const errMsg = err instanceof Error ? err.message : 'Streaming failed';
          setStreamError(errMsg);
          throw new StreamingChatError(errMsg, getElapsedMs(), err, conversationId);
        }
      } finally {
        elapsedMs = getElapsedMs();
        setResponseElapsedMs(elapsedMs);
        streamStartedAtRef.current = null;
        if (rafIdRef.current) {
          cancelAnimationFrame(rafIdRef.current);
          rafIdRef.current = null;
        }
        flushRequestedRef.current = false;
        setStreamingContent(contentRef.current);
        setIsStreaming(false);
        setThinkingMessage(null);
        setActiveTools((prev) =>
          prev.map((tool) => tool.status === 'running' ? { ...tool, status: 'complete' as const } : tool),
        );
        setToolExecutionHistory((prev) => completeOpenTools(prev));
        setIsCodeRunning(false);
        abortControllerRef.current = null;
      }

      return {
        response: finalResponse || contentRef.current,
        conversationId,
        sessionId,
        files: finalFiles,
        elapsedMs,
        pendingApproval: approval,
        turn,
        turnConfig,
      };
    },
    [],
  );

  return {
    streamingContent,
    activeTools,
    thinkingMessage,
    isStreaming,
    responseElapsedMs,
    streamError,
    pendingApproval,
    setPendingApproval,
    codeOutputLines,
    isCodeRunning,
    toolExecutionHistory,
    clearToolHistory,
    settleAwaitingTools,
    sendMessage,
    abortStream,
  };
}
