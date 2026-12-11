import { useTranslation } from 'react-i18next';
import Alert from '../ui/Alert';
import type { InputChannelAgentOption } from '../../types/inputChannel';

export interface ExposureNoticeProps {
  /** The selected agent, or `null` while none is chosen. */
  readonly agent: InputChannelAgentOption | null;
  /** Display name of the provider (`provider_name`); a neutral wording is used when unknown. */
  readonly providerName: string | null;
  /** i18n key of the provider's own access sentence; a generic one is used when absent. */
  readonly accessKey?: string;
}

const KNOWN_TOOL_KINDS = ['rag', 'mcp', 'a2a', 'code_interpreter', 'agent_tools'] as const;

function isKnownToolKind(kind: string): kind is (typeof KNOWN_TOOL_KINDS)[number] {
  return (KNOWN_TOOL_KINDS as readonly string[]).includes(kind);
}

/** What an input channel exposes: who can use the agent and its tools, who pays, what the model receives. */
export function ExposureNotice({ agent, providerName, accessKey }: Readonly<ExposureNoticeProps>) {
  const { t } = useTranslation('common');
  const provider = providerName ?? t('inputChannels.exposure.providerFallback');
  const kinds = agent ? [...new Set(agent.tool_kinds)] : [];

  return (
    <Alert
      type="warning"
      polite
      title={t('inputChannels.exposure.title')}
      message={
        <div className="space-y-2">
          <p>{t(accessKey ?? 'inputChannels.exposure.access', { provider })}</p>
          {agent === null ? (
            <p>{t('inputChannels.exposure.selectAgent')}</p>
          ) : kinds.length === 0 ? (
            <p>{t('inputChannels.exposure.noTools', { agent: agent.name })}</p>
          ) : (
            <>
              <p>{t('inputChannels.exposure.tools', { agent: agent.name })}</p>
              <ul className="list-disc space-y-0.5 pl-5" aria-label={t('inputChannels.exposure.toolsListLabel')}>
                {kinds.map((kind) => (
                  <li key={kind}>
                    {isKnownToolKind(kind)
                      ? t(`inputChannels.exposure.toolKinds.${kind}`)
                      : t('inputChannels.exposure.toolKinds.unknown')}
                  </li>
                ))}
              </ul>
            </>
          )}
          <ul className="list-disc space-y-0.5 pl-5">
            <li>{t('inputChannels.exposure.billing')}</li>
            <li>{t('inputChannels.exposure.names')}</li>
            <li>{t('inputChannels.exposure.hint')}</li>
            <li>{t('inputChannels.exposure.steering')}</li>
          </ul>
        </div>
      }
    />
  );
}

export default ExposureNotice;
