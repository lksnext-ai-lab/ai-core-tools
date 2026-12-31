import React, { useMemo } from 'react';
import { BrowserRouter as Router, Routes, Route, Navigate } from 'react-router-dom';
import { I18nextProvider } from 'react-i18next';
import { Toaster } from 'sonner';
import { ThemeProvider } from '../themes/ThemeProvider';
import { AuthProvider } from '../auth/AuthConfig';
import { UserProvider } from '../contexts/UserContext';
import { SettingsCacheProvider } from '../contexts/SettingsCacheContext';
import { ConfirmProvider } from '../contexts/ConfirmContext';
import SettingsLayout from '../components/layout/SettingsLayout';
import ScrollToTop from '../components/layout/ScrollToTop';
import { ProtectedLayoutRoute, AdminLayoutRoute, EditorLayoutRoute } from '../components/ProtectedLayoutRoute';
import { configService } from './ConfigService';
import { defaultNavigation } from './defaultNavigation';
import type { AppConfig } from './AppConfig';
import { baseTheme } from '../themes/baseTheme';

import LandingPage from '../pages/LandingPage';
import AppsPage from '../pages/AppsPage';
import MyGroupsPage from '../pages/MyGroupsPage';
import AppDashboard from '../pages/AppDashboard';
import AgentsPage from '../pages/AgentsPage';
import AgentFormPage from '../pages/AgentFormPage';
import ScheduledTasksPage from '../pages/ScheduledTasksPage';
import ScheduledTaskFormPage from '../pages/ScheduledTaskFormPage';
import ScheduledTaskDetailPage from '../pages/ScheduledTaskDetailPage';
import ScheduledTaskRunPage from '../pages/ScheduledTaskRunPage';
import ScheduledTaskRunFileRedirectPage from '../pages/ScheduledTaskRunFileRedirectPage';
import MarketplaceScheduledTaskPage from '../pages/MarketplaceScheduledTaskPage';
import MarketplaceScheduledTaskRunPage from '../pages/MarketplaceScheduledTaskRunPage';
import SilosPage from '../pages/SilosPage';
import SiloFormPage from '../pages/SiloFormPage';
import SiloPlaygroundPage from '../pages/SiloPlaygroundPage';
import RepositoriesPage from '../pages/RepositoriesPage';
import RepositoryFormPage from '../pages/RepositoryFormPage';
import RepositoryDetailPage from '../pages/RepositoryDetailPage';
import RepositoryPlaygroundPage from '../pages/RepositoryPlaygroundPage';
import DomainsPage from '../pages/DomainsPage';
import DomainFormPage from '../pages/DomainFormPage';
import DomainDetailPage from '../pages/DomainDetailPage';
import AgentPlaygroundPage from '../pages/AgentPlaygroundPage';
import AppChatPage from '../pages/AppChatPage';
import AboutPage from '../pages/AboutPage';
import AIServicesPage from '../pages/settings/AIServicesPage';
import APIKeysPage from '../pages/settings/APIKeysPage';
import CollaborationPage from '../pages/settings/CollaborationPage';
import GroupAccessPage from '../pages/settings/GroupAccessPage';
import EmbeddingServicesPage from '../pages/settings/EmbeddingServicesPage';
import SandboxServicesPage from '../pages/settings/SandboxServicesPage';
import AppSettingsPage from '../pages/settings/AppSettingsPage';
import OutputDestinationsPage from '../pages/settings/OutputDestinationsPage';
import MCPConfigsPage from '../pages/settings/MCPConfigsPage';
import A2AConnectionsPage from '../pages/settings/A2AConnectionsPage';
import SkillsPage from '../pages/settings/SkillsPage';
import SkillFormPage from '../pages/settings/SkillFormPage';
import MiddlewaresPage from '../pages/settings/MiddlewaresPage';
import DataStructuresPage from '../pages/settings/DataStructuresPage';
import UsersPage from '../pages/admin/UsersPage';
import UserDetailPage from '../pages/admin/UserDetailPage';
import StatsPage from '../pages/admin/StatsPage';
import AdminMetricsPage from '../pages/admin/AdminMetricsPage';
import SystemSettingsPage from '../pages/admin/SystemSettingsPage';
import SCIMConnectionsPage from '../pages/admin/SCIMConnectionsPage';
import LoginPage from '../pages/LoginPage';
import AuthSuccessPage from '../pages/AuthSuccessPage';
import ProfilePage from '../pages/ProfilePage';
import RegisterPage from '../pages/RegisterPage';
import VerifyEmailPage from '../pages/VerifyEmailPage';
import PasswordResetRequestPage from '../pages/PasswordResetRequestPage';
import PasswordResetPage from '../pages/PasswordResetPage';
import SetPasswordPage from '../pages/SetPasswordPage';
import ChangePasswordPage from '../pages/ChangePasswordPage';
import SubscriptionPage from '../pages/SubscriptionPage';
import SaasUserListPage from '../pages/admin/SaasUserListPage';
import SystemAIServicesPage from '../pages/admin/SystemAIServicesPage';
import SystemEmbeddingServicesPage from '../pages/admin/SystemEmbeddingServicesPage';
import SystemSandboxServicesPage from '../pages/admin/SystemSandboxServicesPage';
import SystemSkillsPage from '../pages/admin/SystemSkillsPage';
import SystemSkillFormPage from '../pages/admin/SystemSkillFormPage';
import TierConfigPage from '../pages/admin/TierConfigPage';
import { DeploymentModeProvider } from '../contexts/DeploymentModeContext';
import { PlatformChatbotProvider } from '../contexts/PlatformChatbotContext';
import PlatformChatbotWidget from '../components/platform-chatbot/PlatformChatbotWidget';
import MCPServersPage from '../pages/MCPServersPage';
import MCPServerFormPage from '../pages/MCPServerFormPage';
import MCPServerDetailPage from '../pages/MCPServerDetailPage';
import MarketplacePage from '../pages/MarketplacePage';
import MarketplaceAgentDetailPage from '../pages/MarketplaceAgentDetailPage';
import MarketplaceChatPage from '../pages/MarketplaceChatPage';
import MarketplaceHomePage from '../pages/MarketplaceHomePage';
import SharePointSourcesPage from '../pages/SharePointSourcesPage';
import SharePointWizardPage from '../pages/SharePointWizardPage';
import SharePointSourceDetailPage from '../pages/SharePointSourceDetailPage';
import AppMetricsPage from '../pages/AppMetricsPage';
import i18n from '../i18n';

interface AppRootProps {
  config: AppConfig;
}

export const AppRoot: React.FC<AppRootProps> = ({ config }) => {
  const clientConfig = useMemo(() => ({
    clientId: 'library-client',
    name: config.name || 'AI Core Tools',
    theme: config.themeProps?.customThemes?.[config.themeProps?.defaultTheme || 'default'] || baseTheme,
    auth: config.authProps ? {
      type: config.authProps.enabled ? 'oidc' as const : 'session' as const,
      oidc: config.authProps.oidc ? {
        enabled: true,
        authority: config.authProps.oidc.authority,
        clientId: config.authProps.oidc.client_id,
        redirectUri: `${globalThis.location.origin}${config.authProps.oidc.callbackPath || '/auth/success'}`,
        scope: config.authProps.oidc.scope || 'openid profile email'
      } : undefined
    } : { type: 'session' as const },
    branding: {
      companyName: config.name || 'AI Core Tools',
      logo: config.logo || '/mattin-small.png',
      favicon: config.favicon || '/favicon.ico',
      headerTitle: config.headerProps?.title || config.name || 'AI Core Tools'
    },
    api: config.apiConfig ? {
      baseUrl: config.apiConfig.baseUrl ?? 'http://localhost:8000',
      timeout: config.apiConfig.timeout || 30000,
      retries: config.apiConfig.retries || 3
    } : undefined,
    navigation: config.navigationConfig
  }), [config]);

  // Applied during render, not in an effect: child providers' effects run first
  // and their bootstrap requests (/internal/me, /internal/config) need the API base URL.
  if (configService.getClientConfig() !== clientConfig) {
    configService.setClientConfig(clientConfig);
  }

  const features = config.features || {};
  
  const mergedNavigationConfig = config.navigationConfig || defaultNavigation;

  const commonLayoutProps = useMemo(() => ({
    navigationConfig: mergedNavigationConfig,
    headerProps: {
      ...config.headerProps,
      title: config.headerProps?.title || config.name,
      logoUrl: config.headerProps?.logoUrl || config.logo,
      organization: config.organization
    },
    footerProps: config.footerProps,
    layoutProps: config.layoutProps,
    navigationProps: config.navigationProps,
    showSidebar: features.showSidebar !== false,
    showHeader: features.showHeader !== false,
    showFooter: features.showFooter !== false,
  }), [mergedNavigationConfig, config, features]);

  return (
    <I18nextProvider i18n={i18n}>
    <ThemeProvider theme={clientConfig.theme}>
      
<Toaster
  position="bottom-center"
  closeButton
  toastOptions={{
    unstyled: true,
    classNames: {
      toast: `
        relative flex items-center gap-3
        rounded-lg
        bg-ink dark:bg-ink-dark
        px-4 py-3 pr-12 shadow-lg
      `,

      title: "text-sm font-medium",
      description: "text-xs opacity-80",

      error: "text-error-dark dark:text-error",
      success: "text-success-dark dark:text-success",
      warning: "text-bronze-dark dark:text-bronze",
      info: "text-info-dark dark:text-info",
      loading: "text-fg-dark dark:text-fg",

      icon: "text-current [&_svg]:stroke-current",

      closeButton: `
        !absolute !left-auto !right-3 !top-1/2
        !-translate-y-1/2
        !bg-transparent !border-0 !shadow-none
        !text-ink-on dark:!text-ink-on-dark
        [&_svg]:!w-5 [&_svg]:!h-5
        cursor-pointer
      `,
    },
  }}
/>

      <AuthProvider config={config.authProps}>
        <UserProvider>
          <SettingsCacheProvider>
            <DeploymentModeProvider>
            <PlatformChatbotProvider>
            <Router>
              <ScrollToTop />
              <ConfirmProvider>
              <Routes>
                {/* Public routes */}
                <Route path="/login" element={<LoginPage />} />
                <Route path="/auth/success" element={<AuthSuccessPage />} />
                <Route path="/register" element={<RegisterPage />} />
                <Route path="/verify-email" element={<VerifyEmailPage />} />
                <Route path="/password-reset/request" element={<PasswordResetRequestPage />} />
                <Route path="/password-reset" element={<PasswordResetPage />} />
                <Route path="/set-password" element={<SetPasswordPage />} />
                <Route path="/change-password" element={
                  <ProtectedLayoutRoute
                    {...commonLayoutProps}
                    mainProps={{
                      className: "relative isolate flex flex-col before:content-[''] before:absolute before:inset-0 before:z-0 before:bg-ink/40 dark:before:bg-black/60 before:pointer-events-none [&>div]:relative [&>div]:z-10 [&>div]:flex-1 [&>div]:min-h-0 [&>div]:flex [&>div]:flex-col",
                    }}
                  >
                    <ChangePasswordPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/" element={<LandingPage />} />

                <Route path="/apps" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <AppsPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/my-groups" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                    <MyGroupsPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/profile" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <ProfilePage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/marketplace" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                    <MarketplacePage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/marketplace/agents/:agentId" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                    <MarketplaceAgentDetailPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/marketplace/scheduled-tasks/:taskId" element={<ProtectedLayoutRoute {...commonLayoutProps}><MarketplaceScheduledTaskPage /></ProtectedLayoutRoute>} />
                <Route path="/marketplace/scheduled-tasks/:taskId/runs/:runId" element={<ProtectedLayoutRoute {...commonLayoutProps}><MarketplaceScheduledTaskRunPage /></ProtectedLayoutRoute>} />
                <Route path="/marketplace/scheduled-tasks/:taskId/conversation" element={<ProtectedLayoutRoute {...commonLayoutProps}><MarketplaceScheduledTaskRunPage /></ProtectedLayoutRoute>} />

                <Route path="/marketplace/chat/:conversationId" element={
                  <ProtectedLayoutRoute
                    {...commonLayoutProps}
                    mainProps={{ className: '!p-0 [&>div]:max-w-none [&>div]:h-full' }}
                  >
                    <MarketplaceChatPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/home" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                    <MarketplaceHomePage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <AppDashboard />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/agents" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <AgentsPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/agents/:agentId" element={
                  <EditorLayoutRoute {...commonLayoutProps}>
                      <AgentFormPage />
                  </EditorLayoutRoute>
                } />
                <Route path="/apps/:appId/chat" element={<ProtectedLayoutRoute {...commonLayoutProps}><AppChatPage /></ProtectedLayoutRoute>} />
                <Route path="/apps/:appId/chat/:conversationId" element={<ProtectedLayoutRoute {...commonLayoutProps}><AppChatPage /></ProtectedLayoutRoute>} />
                <Route path="/apps/:appId/scheduled-tasks" element={<ProtectedLayoutRoute {...commonLayoutProps}><ScheduledTasksPage /></ProtectedLayoutRoute>} />
                <Route path="/apps/:appId/scheduled-tasks/new" element={<EditorLayoutRoute {...commonLayoutProps}><ScheduledTaskFormPage /></EditorLayoutRoute>} />
                <Route path="/apps/:appId/scheduled-tasks/:taskId/edit" element={<EditorLayoutRoute {...commonLayoutProps}><ScheduledTaskFormPage /></EditorLayoutRoute>} />
                <Route path="/apps/:appId/scheduled-tasks/:taskId" element={<ProtectedLayoutRoute {...commonLayoutProps}><ScheduledTaskDetailPage /></ProtectedLayoutRoute>} />
                <Route path="/apps/:appId/scheduled-tasks/:taskId/runs/:runId" element={<ProtectedLayoutRoute {...commonLayoutProps}><ScheduledTaskRunPage /></ProtectedLayoutRoute>} />
                <Route path="/apps/:appId/scheduled-tasks/:taskId/runs/:runId/files/:fileId" element={<ProtectedLayoutRoute {...commonLayoutProps}><ScheduledTaskRunFileRedirectPage /></ProtectedLayoutRoute>} />
                <Route path="/apps/:appId/scheduled-tasks/:taskId/conversation" element={<ProtectedLayoutRoute {...commonLayoutProps}><ScheduledTaskRunPage /></ProtectedLayoutRoute>} />

                <Route path="/apps/:appId/agents/:agentId/playground" element={
                  <EditorLayoutRoute {...commonLayoutProps}>
                      <AgentPlaygroundPage />
                  </EditorLayoutRoute>
                } />

                <Route path="/apps/:appId/silos" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <SilosPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/silos/:siloId" element={
                  <EditorLayoutRoute {...commonLayoutProps}>
                      <SiloFormPage />
                  </EditorLayoutRoute>
                } />

                <Route path="/apps/:appId/silos/:siloId/playground" element={
                  <EditorLayoutRoute {...commonLayoutProps}>
                      <SiloPlaygroundPage />
                  </EditorLayoutRoute>
                } />

                <Route path="/apps/:appId/repositories" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <RepositoriesPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/repositories/:repositoryId" element={
                  <EditorLayoutRoute {...commonLayoutProps}>
                      <RepositoryFormPage />
                  </EditorLayoutRoute>
                } />

                <Route path="/apps/:appId/repositories/:repositoryId/detail" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <RepositoryDetailPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/repositories/:repositoryId/playground" element={
                  <EditorLayoutRoute {...commonLayoutProps}>
                      <RepositoryPlaygroundPage />
                  </EditorLayoutRoute>
                } />

                <Route path="/apps/:appId/domains" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <DomainsPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/domains/:domainId" element={
                  <EditorLayoutRoute {...commonLayoutProps}>
                      <DomainFormPage />
                  </EditorLayoutRoute>
                } />

                <Route path="/apps/:appId/domains/:domainId/detail" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <DomainDetailPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/sharepoint" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <SharePointSourcesPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/sharepoint/new" element={
                  <EditorLayoutRoute {...commonLayoutProps}>
                      <SharePointWizardPage />
                  </EditorLayoutRoute>
                } />

                <Route path="/apps/:appId/sharepoint/:sourceId" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <SharePointSourceDetailPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/metrics" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <AppMetricsPage />
                  </ProtectedLayoutRoute>
                } />
                <Route path="/apps/:appId/mcp-servers" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <MCPServersPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/mcp-servers/new" element={
                  <EditorLayoutRoute {...commonLayoutProps}>
                      <MCPServerFormPage />
                  </EditorLayoutRoute>
                } />

                <Route path="/apps/:appId/mcp-servers/:serverId" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <MCPServerDetailPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/mcp-servers/:serverId/edit" element={
                  <EditorLayoutRoute {...commonLayoutProps}>
                      <MCPServerFormPage />
                  </EditorLayoutRoute>
                } />

                <Route path="/apps/:appId/skills" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <SkillsPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/skills/new" element={
                  <EditorLayoutRoute {...commonLayoutProps}>
                      <SkillFormPage />
                  </EditorLayoutRoute>
                } />

                <Route path="/apps/:appId/skills/:skillId/edit" element={
                  <EditorLayoutRoute {...commonLayoutProps}>
                      <SkillFormPage />
                  </EditorLayoutRoute>
                } />

                <Route path="/apps/:appId/middlewares" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                    <MiddlewaresPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/settings" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <SettingsLayout><AppSettingsPage /></SettingsLayout>
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/settings/general" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <SettingsLayout><AppSettingsPage /></SettingsLayout>
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/settings/output-destinations" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <SettingsLayout><OutputDestinationsPage /></SettingsLayout>
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/settings/ai-services" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <SettingsLayout><AIServicesPage /></SettingsLayout>
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/settings/embedding-services" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <SettingsLayout><EmbeddingServicesPage /></SettingsLayout>
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/settings/sandbox-services" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <SettingsLayout><SandboxServicesPage /></SettingsLayout>
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/settings/mcp-configs" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <SettingsLayout><MCPConfigsPage /></SettingsLayout>
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/settings/a2a-connections" element={
                  <EditorLayoutRoute {...commonLayoutProps}>
                      <SettingsLayout><A2AConnectionsPage /></SettingsLayout>
                  </EditorLayoutRoute>
                } />

                <Route path="/apps/:appId/settings/api-keys" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <SettingsLayout><APIKeysPage /></SettingsLayout>
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/settings/data-structures" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <SettingsLayout><DataStructuresPage /></SettingsLayout>
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/settings/collaboration" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <SettingsLayout><CollaborationPage /></SettingsLayout>
                  </ProtectedLayoutRoute>
                } />

                <Route path="/apps/:appId/settings/group-access" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                    <SettingsLayout><GroupAccessPage /></SettingsLayout>
                  </ProtectedLayoutRoute>
                } />

                <Route path="/admin/users" element={
                  <AdminLayoutRoute {...commonLayoutProps}>
                    <UsersPage />
                  </AdminLayoutRoute>
                } />
                <Route path="/admin/users/:userId" element={
                  <AdminLayoutRoute {...commonLayoutProps}>
                    <UserDetailPage />
                  </AdminLayoutRoute>
                } />
                <Route path="/admin/stats" element={
                  <AdminLayoutRoute {...commonLayoutProps}>
                    <StatsPage />
                  </AdminLayoutRoute>
                } />

                <Route path="/admin/metrics" element={
                  <AdminLayoutRoute {...commonLayoutProps}>
                    <AdminMetricsPage />
                  </AdminLayoutRoute>
                } />

                <Route path="/admin/settings" element={
                  <AdminLayoutRoute {...commonLayoutProps}>
                    <SystemSettingsPage />
                  </AdminLayoutRoute>
                } />

                <Route path="/admin/scim" element={
                  <AdminLayoutRoute {...commonLayoutProps}>
                    <SCIMConnectionsPage />
                  </AdminLayoutRoute>
                } />

                <Route path="/admin/saas-users" element={
                  <AdminLayoutRoute {...commonLayoutProps}>
                    <SaasUserListPage />
                  </AdminLayoutRoute>
                } />

                <Route path="/admin/system-ai-services" element={
                  <AdminLayoutRoute {...commonLayoutProps}>
                    <SystemAIServicesPage />
                  </AdminLayoutRoute>
                } />

                <Route path="/admin/system-embedding-services" element={
                  <AdminLayoutRoute {...commonLayoutProps}>
                    <SystemEmbeddingServicesPage />
                  </AdminLayoutRoute>
                } />

                <Route path="/admin/system-sandbox-services" element={
                  <AdminLayoutRoute {...commonLayoutProps}>
                    <SystemSandboxServicesPage />
                  </AdminLayoutRoute>
                } />

                <Route path="/admin/system-skills" element={
                  <AdminLayoutRoute {...commonLayoutProps}>
                    <SystemSkillsPage />
                  </AdminLayoutRoute>
                } />

                <Route path="/admin/system-skills/new" element={
                  <AdminLayoutRoute {...commonLayoutProps}>
                    <SystemSkillFormPage />
                  </AdminLayoutRoute>
                } />

                <Route path="/admin/system-skills/:skillId/edit" element={
                  <AdminLayoutRoute {...commonLayoutProps}>
                    <SystemSkillFormPage />
                  </AdminLayoutRoute>
                } />

                <Route path="/admin/tier-config" element={
                  <AdminLayoutRoute {...commonLayoutProps}>
                    <TierConfigPage />
                  </AdminLayoutRoute>
                } />

                <Route path="/subscription" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                    <SubscriptionPage />
                  </ProtectedLayoutRoute>
                } />

                <Route path="/about" element={
                  <ProtectedLayoutRoute {...commonLayoutProps}>
                      <AboutPage />
                    </ProtectedLayoutRoute>
                } />

                <Route path="*" element={<Navigate to="/apps" replace />} />
              </Routes>
              <PlatformChatbotWidget />
              </ConfirmProvider>
            </Router>
            </PlatformChatbotProvider>
            </DeploymentModeProvider>
          </SettingsCacheProvider>
        </UserProvider>
      </AuthProvider>
    </ThemeProvider>
    </I18nextProvider>
  );
};
