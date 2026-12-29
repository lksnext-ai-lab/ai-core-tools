import { useTranslation } from 'react-i18next';
import type { ProviderSetupStepsProps } from '../types';

export const TEAMS_BOT_DOCS_PATH = 'docs/guides/teams-bot-channel.md';

const STEPS = ['azureBot', 'secret', 'endpoint', 'teamsChannel', 'install'] as const;

/** Summary of what to do in Azure and Teams, with a pointer to the full guide. */
export function TeamsBotSetupSteps({ endpointKnown, docsPath }: Readonly<ProviderSetupStepsProps>) {
  const { t } = useTranslation('common');
  return (
    <details className="rounded-lg border border-line dark:border-line-dark p-3">
      <summary className="cursor-pointer text-sm font-medium text-fg dark:text-fg-dark">
        {t('inputChannels.teamsBot.setup.title')}
      </summary>
      <ol className="mt-3 list-decimal space-y-2 pl-5 text-sm text-fg-secondary dark:text-fg-secondary-dark">
        {STEPS.map((step) => (
          <li key={step}>{t(`inputChannels.teamsBot.setup.steps.${step}`)}</li>
        ))}
      </ol>
      {!endpointKnown && (
        <p className="mt-3 text-sm text-fg-secondary dark:text-fg-secondary-dark">
          {t('inputChannels.teamsBot.setup.endpointAfterCreate')}
        </p>
      )}
      <p className="mt-3 text-sm text-fg-secondary dark:text-fg-secondary-dark">
        {t('inputChannels.teamsBot.setup.guide')} <code className="text-xs break-words">{docsPath}</code>
      </p>
    </details>
  );
}

export default TeamsBotSetupSteps;
