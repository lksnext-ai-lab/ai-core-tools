import type { TFunction } from 'i18next';

type CommonT = TFunction<'common'>;

/** Translated app role (owner, administrator, editor, viewer); unknown values are shown as they are. */
export function appRoleLabel(role: string, t: CommonT): string {
  return t(`collaborationPage.roles.${role.toLowerCase()}`, { defaultValue: role });
}

/** Translated platform role (viewer, editor, admin); unknown values are shown as they are. */
export function platformRoleLabel(role: string, t: CommonT): string {
  const keys: Record<string, string> = {
    viewer: 'userManagement.roleViewer',
    editor: 'userManagement.roleEditor',
    admin: 'userManagement.roleAdmin',
  };
  return keys[role] ? t(keys[role]) : role;
}
