import { describe, expect, it } from 'vitest';

import i18n from '../../src/i18n';
import {
  INPUT_CHANNEL_API_ERROR_CODES,
  INPUT_CHANNEL_RUNTIME_ERROR_CODES,
  INPUT_CHANNEL_TEST_STATUSES,
  INPUT_CHANNEL_WARNING_CODES,
} from '../../src/utils/inputChannels';

function expectKeys(prefix: string, codes: readonly string[]) {
  for (const code of codes) {
    expect(i18n.exists(`${prefix}.${code}`, { lng: 'en' }), `${prefix}.${code}`).toBe(true);
  }
}

describe('input channel code catalogues', () => {
  it('has an English text for every API error code', () => {
    expectKeys('inputChannels.apiErrors', INPUT_CHANNEL_API_ERROR_CODES);
  });

  it('has an English text for every runtime error code and the generic fallback', () => {
    expectKeys('inputChannels.errors', [...INPUT_CHANNEL_RUNTIME_ERROR_CODES, 'UNKNOWN']);
  });

  it('has an English text for every warning code and the generic fallback', () => {
    expectKeys('inputChannels.warnings', [...INPUT_CHANNEL_WARNING_CODES, 'UNKNOWN']);
  });

  it('has an English text for every connection test status', () => {
    expectKeys('inputChannels.testResult', INPUT_CHANNEL_TEST_STATUSES);
  });

  it('has the generic API fallbacks and the plural rate limit text', () => {
    expectKeys('inputChannels.genericErrors', ['validation', 'notFound', 'conflict']);
    expect(i18n.exists('inputChannels.apiErrors.rateLimitedRetry', { lng: 'en', count: 2 })).toBe(true);
  });
});
