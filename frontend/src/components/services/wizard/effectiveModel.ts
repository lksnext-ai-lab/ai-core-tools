import type { ProviderModelInfo } from '../../../types/services';

/**
 * The model id the wizard validates, names and saves: the model picked from
 * the provider listing, otherwise the id typed by hand (manual-input
 * providers, an empty listing or a failed listing).
 */
export function getEffectiveModelId(
  selected: ProviderModelInfo | null,
  manualModelName: string,
): string {
  return selected?.id ?? manualModelName.trim();
}
