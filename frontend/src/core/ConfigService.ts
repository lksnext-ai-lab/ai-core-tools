import type { ClientConfig, ApiConfig } from './types';
import { getRuntimeConfig } from './runtimeConfig';

class ConfigService {
  private static instance: ConfigService;
  private clientConfig: ClientConfig | null = null;
  private apiConfig: ApiConfig | null = null;

  private constructor() {}

  static getInstance(): ConfigService {
    if (!ConfigService.instance) {
      ConfigService.instance = new ConfigService();
    }
    return ConfigService.instance;
  }

  setClientConfig(config: ClientConfig): void {
    this.clientConfig = config;
    this.apiConfig = config.api || this.getDefaultApiConfig();
  }

  getClientConfig(): ClientConfig | null {
    return this.clientConfig;
  }

  getApiConfig(): ApiConfig {
    return this.apiConfig || this.getDefaultApiConfig();
  }

  getApiBaseUrl(): string {
    const apiConfig = this.getApiConfig();
    return apiConfig.baseUrl;
  }

  private getDefaultApiConfig(): ApiConfig {
    const baseUrl =
      getRuntimeConfig('VITE_API_BASE_URL') || import.meta.env.VITE_API_URL || 'http://localhost:8000';

    return {
      baseUrl,
      timeout: 30000,
      retries: 3
    };
  }
}

export const configService = ConfigService.getInstance();
