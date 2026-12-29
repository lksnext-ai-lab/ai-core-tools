import type { InputChannelProviderUi } from '../types';
import { TeamsBotConfigFields } from './TeamsBotConfigFields';
import { TEAMS_BOT_DOCS_PATH, TeamsBotSetupSteps } from './TeamsBotSetupSteps';
import { buildTeamsBotPublicConfig, initialTeamsBotDraft, validateTeamsBot } from './teamsBotValidation';

/** Form UI of the Microsoft Teams bot channel. */
export const teamsBotProviderUi: InputChannelProviderUi = {
  ConfigFields: TeamsBotConfigFields,
  SetupSteps: TeamsBotSetupSteps,
  docsPath: TEAMS_BOT_DOCS_PATH,
  exposureAccessKey: 'inputChannels.teamsBot.exposureAccess',
  initialConfig: initialTeamsBotDraft,
  buildPublicConfig: buildTeamsBotPublicConfig,
  validate: validateTeamsBot,
};
