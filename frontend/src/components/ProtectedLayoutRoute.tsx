import React from 'react';
import { Layout } from './layout/Layout';
import ProtectedRoute from './ProtectedRoute';
import AdminRoute from './AdminRoute';
import EditorRoute from './EditorRoute';
import type { NavigationConfig } from '../core/types';
import { useChatWideView } from '../hooks/useChatWideView';

interface LayoutRouteProps {
  children: React.ReactNode;
  navigationConfig: NavigationConfig;
  headerProps?: {
    title?: string;
    logoUrl?: string;
    [key: string]: any;
  };
  footerProps?: any;
  layoutProps?: any;
  navigationProps?: any;
  mainProps?: {
    className?: string;
  };
  showSidebar?: boolean;
  showHeader?: boolean;
  showFooter?: boolean;
  routeType?: 'protected' | 'admin' | 'editor';
}

/**
 * Generic component that wraps content with a route protector and Layout.
 * Can be used for both protected and admin routes.
 */
export const LayoutRoute: React.FC<LayoutRouteProps> = ({
  children,
  navigationConfig,
  headerProps,
  footerProps,
  layoutProps,
  navigationProps,
  mainProps,
  showSidebar = true,
  showHeader = true,
  showFooter = true,
  routeType = 'protected',
}) => {
  const RouteWrapper = routeType === 'admin' ? AdminRoute : routeType === 'editor' ? EditorRoute : ProtectedRoute;
  // Chat screens can ask for the wide view, which hides the sidebar. Layout keeps rendering the page in the
  // same position, so toggling it does not remount the chat.
  const [isChatWide] = useChatWideView();

  return (
    <RouteWrapper>
      <Layout
        navigationConfig={navigationConfig}
        headerProps={headerProps}
        footerProps={footerProps}
        layoutProps={layoutProps}
        navigationProps={navigationProps}
        mainProps={mainProps}
        showSidebar={showSidebar && !isChatWide}
        showHeader={showHeader}
        showFooter={showFooter}
      >
        {children}
      </Layout>
    </RouteWrapper>
  );
};

// Convenience exports for backward compatibility and cleaner code
export const ProtectedLayoutRoute: React.FC<Omit<LayoutRouteProps, 'routeType'>> = (props) => (
  <LayoutRoute {...props} routeType="protected" />
);

export const AdminLayoutRoute: React.FC<Omit<LayoutRouteProps, 'routeType'>> = (props) => (
  <LayoutRoute {...props} routeType="admin" />
);

export const EditorLayoutRoute: React.FC<Omit<LayoutRouteProps, 'routeType'>> = (props) => (
  <LayoutRoute {...props} routeType="editor" />
);
