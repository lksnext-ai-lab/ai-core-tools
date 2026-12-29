import type { InputChannelProviderUi } from './types';
import { teamsBotProviderUi } from './teamsBot';

export type { InputChannelProviderUi } from './types';

/**
 * Form UI of each input provider by backend `provider_key`. The only generic file that names a provider:
 * a provider without an entry is shown as "not supported" and its form is never rendered.
 */
const REGISTRY: Readonly<Record<string, InputChannelProviderUi>> = {
  teams_bot: teamsBotProviderUi,
};

export function getProviderUi(providerKey: string): InputChannelProviderUi | null {
  return Object.hasOwn(REGISTRY, providerKey) ? REGISTRY[providerKey] : null;
}
