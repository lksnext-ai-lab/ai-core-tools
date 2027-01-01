import { screen, waitFor } from '@testing-library/react';
import { Route, Routes } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import AgentPlaygroundPage from '../../src/pages/AgentPlaygroundPage';
import { apiMock } from './apiMock';
import { renderWithProviders } from './testUtils';

// The chat is not under test: only what the page hands to it.
const chatProps: Array<{ metadataFields?: Array<{ name: string }>; vectorDbType?: string }> = [];
vi.mock('../../src/components/playground/ChatInterface', () => ({
  default: (props: (typeof chatProps)[number]) => {
    chatProps.push(props);
    return null;
  },
}));

const silo = (id: number, vectorDbType: string, fields: string[]) => ({
  silo_id: id,
  name: `Silo ${id}`,
  vector_db_type: vectorDbType,
  has_repository: false,
  can_get_files: false,
  metadata_definition: fields.length ? { fields: fields.map((name) => ({ name, type: 'str' })) } : null,
});

function open(attached: unknown[]) {
  apiMock.getApp.mockResolvedValue({ app_id: 7, name: 'Demo', user_role: 'editor' } as never);
  apiMock.getAgent.mockResolvedValue({
    agent_id: 3,
    name: 'Helper',
    type: 'agent',
    attached_silos: attached,
  } as never);
  apiMock.listConversations.mockResolvedValue({ conversations: [], total: 0 } as never);
  return renderWithProviders(
    <Routes>
      <Route path="/apps/:appId/agents/:agentId/playground" element={<AgentPlaygroundPage />} />
    </Routes>,
    { path: '/apps/7/agents/3/playground' },
  );
}

const lastChat = () => chatProps[chatProps.length - 1];
const fieldNames = () => lastChat().metadataFields?.map((field) => field.name);

describe('agent playground with several silos', () => {
  beforeEach(() => {
    chatProps.length = 0;
  });

  it('offers the fields of every silo, with the RAG badge and the shape both stores read', async () => {
    open([silo(1, 'PGVECTOR', ['lang']), silo(2, 'QDRANT', ['lang', 'year'])]);

    expect(await screen.findByText('RAG')).toBeInTheDocument();
    expect(fieldNames()).toEqual(['lang', 'year']);
    expect(lastChat().vectorDbType).toBe('PGVECTOR');
  });

  it('uses the Qdrant shape only when every silo is Qdrant', async () => {
    open([silo(1, 'QDRANT', []), silo(2, 'QDRANT', ['year'])]);

    await screen.findByText('RAG');
    expect(lastChat().vectorDbType).toBe('QDRANT');
    expect(fieldNames()).toEqual(['year']);
  });

  it('has no badge nor fields without silos', async () => {
    open([]);

    await waitFor(() => expect(chatProps.length).toBeGreaterThan(0));
    expect(screen.queryByText('RAG')).not.toBeInTheDocument();
    expect(lastChat().metadataFields).toBeUndefined();
  });
});
