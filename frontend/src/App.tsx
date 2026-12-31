/*
 * IA-Core-Tools - AI Toolbox Platform
 * Copyright (C) 2024 LKS Next
 *
 * This program is free software: you can redistribute it and/or modify
 * it under the terms of the GNU Affero General Public License as published by
 * the Free Software Foundation, either version 3 of the License, or
 * (at your option) any later version.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU Affero General Public License for more details.
 *
 * You should have received a copy of the GNU Affero General Public License
 * along with this program.  If not, see <https://www.gnu.org/licenses/>.
 */

import { AppRoot } from './core/AppRoot';
import { baseTheme } from './themes/baseTheme';
import type { AppConfig } from './core/AppConfig';
import { getRuntimeConfig } from './core/runtimeConfig';
import { parseOidcProvider } from './auth/oidcSession';

const appConfig: AppConfig = {
  name: 'Mattin AI',
  logo: '/mattin-small.png',
  favicon: '/favicon.ico',

  // Client organization chip in the header — hidden unless VITE_ORGANIZATION_NAME is set
  organization: getRuntimeConfig('VITE_ORGANIZATION_NAME')
    ? { name: getRuntimeConfig('VITE_ORGANIZATION_NAME'), logo: getRuntimeConfig('VITE_ORGANIZATION_LOGO') || undefined }
    : undefined,

  themeProps: {
    defaultTheme: 'base',
    customThemes: {
      'base': baseTheme
    },
    showThemeSelector: false
  },
  
  headerProps: {
    title: 'Mattin AI'
  },
  
  footerProps: {
    copyright: '© 2024 Mattin AI',
    showVersion: true
  },
  
  authProps: {
    enabled: getRuntimeConfig('VITE_OIDC_ENABLED') === 'true',
    oidc: {
      authority: getRuntimeConfig('VITE_OIDC_AUTHORITY'),
      client_id: getRuntimeConfig('VITE_OIDC_CLIENT_ID'),
      callbackPath: '/auth/success',
      scope: getRuntimeConfig('VITE_OIDC_SCOPE', 'openid profile email'),
      audience: getRuntimeConfig('VITE_OIDC_AUDIENCE'),
      provider: parseOidcProvider(getRuntimeConfig('VITE_OIDC_PROVIDER')),
      providerName: getRuntimeConfig('VITE_OIDC_PROVIDER_NAME').trim() || undefined
    }
  },
  
  apiConfig: {
    baseUrl: getRuntimeConfig('VITE_API_BASE_URL', 'http://localhost:8000'),
    timeout: 30000,
    retries: 3
  },
  
  features: {
    showSidebar: true,
    showHeader: true,
    showFooter: true
  }
};

function App() {
  return <AppRoot config={appConfig} />;
}

export default App;