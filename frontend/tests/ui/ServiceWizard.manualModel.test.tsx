import { screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import { ApiError } from '../../src/services/api';
import ServiceWizard from '../../src/components/services/wizard/ServiceWizard';
import type { ListProviderModelsResponse, ProviderModelInfo } from '../../src/types/services';
import { apiMock } from './apiMock';
import { renderWithProviders, tr } from './testUtils';

const OLLAMA_LABEL = 'Ollama / Self-hosted';

const CHAT_MODEL: ProviderModelInfo = {
  id: 'inkling-2-mini:latest',
  display_name: 'inkling-2-mini:latest',
  family: null,
  context_window: null,
  owned_by: null,
  capabilities: {
    chat: true,
    embedding: false,
    vision: false,
    audio: false,
    function_calling: true,
    tool_use: true,
    reasoning: false,
    json_mode: false,
  },
  deprecated: false,
  created_at: null,
  source: 'api',
};

function listing(models: readonly ProviderModelInfo[]): ListProviderModelsResponse {
  return { provider: 'Custom', models: [...models], requires_manual_input: false, warnings: [] };
}

function nextButton(): HTMLButtonElement {
  return screen.getByRole('button', { name: tr('serviceWizard.next') }) as HTMLButtonElement;
}

function saveButton(): HTMLButtonElement {
  return screen.getByRole('button', { name: tr('serviceWizard.save') }) as HTMLButtonElement;
}

async function openModelStep() {
  const onSave = vi.fn().mockResolvedValue(undefined);
  const view = renderWithProviders(
    <ServiceWizard isOpen kind="ai" scope="app" appId={7} onClose={vi.fn()} onSave={onSave} />,
  );
  const { user } = view;
  await user.click(screen.getByRole('radio', { name: OLLAMA_LABEL }));
  await user.click(nextButton());
  // Credentials: base_url is pre-filled and the API key is optional for Ollama.
  await user.click(nextButton());
  return { ...view, onSave };
}

describe('ServiceWizard model step — manual model id', () => {
  it('enables Next and saves the typed id when the provider returns no models', async () => {
    apiMock.listAIServiceProviderModels.mockResolvedValue(listing([]) as never);
    const { user, onSave } = await openModelStep();

    const field = await screen.findByLabelText(tr('serviceWizard.modelStep.modelId'));
    expect(nextButton()).toBeDisabled();
    await user.type(field, 'nemotron-3.5-lightning:latest');
    expect(nextButton()).toBeEnabled();

    await user.click(nextButton());
    await user.click(saveButton());

    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    expect(onSave.mock.calls[0][0]).toMatchObject({
      provider: 'Custom',
      model_name: 'nemotron-3.5-lightning:latest',
      name: `${OLLAMA_LABEL} - nemotron-3.5-lightning:latest`,
    });
  });

  it('enables Next and saves the typed id when the listing fails', async () => {
    apiMock.listAIServiceProviderModels.mockRejectedValue(new ApiError('Not found', 404) as never);
    const { user, onSave } = await openModelStep();

    const field = await screen.findByLabelText(new RegExp(tr('serviceWizard.modelStep.modelId')));
    await user.type(field, '  inkling-2-mini:latest  ');
    expect(nextButton()).toBeEnabled();

    await user.click(nextButton());
    await user.click(saveButton());

    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    expect(onSave.mock.calls[0][0]).toMatchObject({ model_name: 'inkling-2-mini:latest' });
  });

  it('still saves a model picked from the list', async () => {
    apiMock.listAIServiceProviderModels.mockResolvedValue(listing([CHAT_MODEL]) as never);
    const { user, onSave } = await openModelStep();

    const card = await screen.findByRole('radio', {
      name: tr('serviceWizard.modelStep.selectModel', { model: CHAT_MODEL.display_name }),
    });
    expect(nextButton()).toBeDisabled();
    await user.click(card);
    expect(nextButton()).toBeEnabled();

    await user.click(nextButton());
    await user.click(saveButton());

    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    expect(onSave.mock.calls[0][0]).toMatchObject({ model_name: CHAT_MODEL.id });
  });
});

describe('ServiceWizard edit-model mode', () => {
  const EXISTING = {
    service_id: 3,
    name: 'Ollama chat',
    provider: 'Custom',
    model_name: 'old-model:latest',
    api_key: '',
    base_url: 'http://ollama.internal:11434',
  };

  async function openEditModelStep() {
    const onSave = vi.fn().mockResolvedValue(undefined);
    const view = renderWithProviders(
      <ServiceWizard
        isOpen
        kind="ai"
        scope="app"
        appId={7}
        mode="edit-model"
        initialService={EXISTING}
        onClose={vi.fn()}
        onSave={onSave}
      />,
    );
    // Edit mode opens on the credentials step.
    await view.user.click(nextButton());
    return { ...view, onSave };
  }

  it('saves the model picked from the list instead of the stored one', async () => {
    apiMock.listAIServiceProviderModels.mockResolvedValue(listing([CHAT_MODEL]) as never);
    const { user, onSave } = await openEditModelStep();

    await user.click(
      await screen.findByRole('radio', {
        name: tr('serviceWizard.modelStep.selectModel', { model: CHAT_MODEL.display_name }),
      }),
    );
    await user.click(nextButton());
    await user.click(saveButton());

    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    expect(onSave.mock.calls[0][0]).toMatchObject({ model_name: CHAT_MODEL.id });
  });

  it('saves the id typed over the stored one when the provider returns no models', async () => {
    apiMock.listAIServiceProviderModels.mockResolvedValue(listing([]) as never);
    const { user, onSave } = await openEditModelStep();

    const field = await screen.findByLabelText(tr('serviceWizard.modelStep.modelId'));
    expect(field).toHaveValue(EXISTING.model_name);
    await user.clear(field);
    await user.type(field, 'new-model:4b');
    await user.click(nextButton());
    await user.click(saveButton());

    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    expect(onSave.mock.calls[0][0]).toMatchObject({ model_name: 'new-model:4b' });
  });
});
