import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import Alert from '../ui/Alert';
import { Badge } from '../ui/Badge';
import type { A2ACardPreview } from '../../types/a2aConnection';
import { isA2AWarningCode, isUnusableReason, safeHttpUrl } from '../../utils/a2aConnections';

export interface A2ACardPreviewPanelProps {
  readonly preview: A2ACardPreview;
  readonly warnings: readonly string[];
  /** True when the preview is the stored snapshot, not a fresh discovery. */
  readonly stored?: boolean;
}

function Row({ label, children }: Readonly<{ label: string; children: ReactNode }>) {
  return (
    <div className="grid grid-cols-1 sm:grid-cols-3 gap-1 sm:gap-3 py-1.5">
      <dt className="text-xs font-medium text-fg-secondary dark:text-fg-secondary-dark">{label}</dt>
      <dd className="sm:col-span-2 text-sm text-fg dark:text-fg-dark break-words min-w-0">{children}</dd>
    </div>
  );
}

function SafeLink({ url, label }: Readonly<{ url: string; label: string }>) {
  const { t } = useTranslation('common');
  const href = safeHttpUrl(url);
  if (!href) return <span>{url}</span>;
  return (
    <a href={href} target="_blank" rel="noopener noreferrer" className="text-info dark:text-info-dark underline">
      {label}
      <span className="sr-only"> ({t('a2aConnectionsPage.opensInNewTab')})</span>
    </a>
  );
}

/** Mode list: `null` means "any type", an empty list "no valid type". Plain text only. */
function Modes({
  modes,
  anyLabel,
  noneLabel,
}: Readonly<{
  modes: readonly string[] | null;
  anyLabel: string;
  noneLabel: string;
}>) {
  if (modes === null) return <>{anyLabel}</>;
  if (modes.length === 0) return <>{noneLabel}</>;
  return (
    <span className="flex flex-wrap gap-1">
      {modes.map((mode, index) => (
        <code
          key={`mode-${index}`}
          className="text-xs px-1.5 py-0.5 rounded bg-surface-hover dark:bg-surface-hover-dark"
        >
          {mode}
        </code>
      ))}
    </span>
  );
}

/** Read-only view of the normalized agent card (every card-derived value is rendered as text). */
export function A2ACardPreviewPanel({ preview, warnings, stored = false }: Readonly<A2ACardPreviewPanelProps>) {
  const { t } = useTranslation('common');
  const p = 'a2aConnectionForm.preview';
  const provider = preview.provider.organization;
  const interfaceInfo = preview.rpc_url
    ? `${preview.rpc_binding ?? ''} ${preview.rpc_protocol_version ?? ''}`.trim()
    : '';
  const reason = isUnusableReason(preview.unusable_reason)
    ? t(`a2aConnectionsPage.unusableReasons.${preview.unusable_reason}`)
    : t('a2aConnectionsPage.unusableReasons.UNKNOWN');

  return (
    <section
      aria-labelledby="a2a-preview-title"
      className="rounded-lg border border-line dark:border-line-dark p-4 space-y-3"
    >
      <div className="flex flex-wrap items-center gap-2">
        <h3 id="a2a-preview-title" className="text-sm font-semibold text-fg dark:text-fg-dark">
          {t(`${p}.title`)}
        </h3>
        <Badge
          label={preview.usable ? t('a2aConnectionsPage.usable') : t('a2aConnectionsPage.unusable')}
          variant={preview.usable ? 'success' : 'warning'}
        />
        {stored && <Badge label={t(`${p}.storedSnapshot`)} variant="default" />}
      </div>

      {!preview.usable && <Alert type="warning" message={reason} polite={stored} />}

      {preview.rpc_origin_differs && (
        <Alert
          type="warning"
          polite={stored}
          title={t(`${p}.originDiffersTitle`)}
          message={t(`${p}.originDiffers`, {
            origin: preview.rpc_origin ?? '',
          })}
        />
      )}

      {warnings.map((code, index) => (
        <Alert
          key={`warning-${index}`}
          type="warning"
          polite={stored}
          message={
            isA2AWarningCode(code) ? t(`a2aConnectionForm.warnings.${code}`) : t('a2aConnectionForm.warnings.UNKNOWN')
          }
        />
      ))}

      <dl className="divide-y divide-line dark:divide-line-dark">
        <Row label={t(`${p}.name`)}>{preview.name}</Row>
        {preview.description && <Row label={t(`${p}.description`)}>{preview.description}</Row>}
        {provider && (
          <Row label={t(`${p}.provider`)}>
            {preview.provider.url ? <SafeLink url={preview.provider.url} label={provider} /> : provider}
          </Row>
        )}
        {preview.version && <Row label={t(`${p}.version`)}>{preview.version}</Row>}
        {preview.documentation_url && (
          <Row label={t(`${p}.documentation`)}>
            <SafeLink url={preview.documentation_url} label={t(`${p}.openDocumentation`)} />
          </Row>
        )}
        <Row label={t(`${p}.rpcUrl`)}>
          {preview.rpc_url ? (
            <>
              <code className="text-xs break-all">{preview.rpc_url}</code>
              {interfaceInfo && (
                <span className="block text-xs text-fg-secondary dark:text-fg-secondary-dark">{interfaceInfo}</span>
              )}
            </>
          ) : (
            t(`${p}.noBinding`)
          )}
        </Row>
        <Row label={t(`${p}.capabilities`)}>
          <ul className="flex flex-wrap gap-1">
            {(
              [
                ['streaming', preview.capabilities.streaming],
                ['pushNotifications', preview.capabilities.push_notifications],
                ['extendedCard', preview.capabilities.extended_card],
              ] as const
            ).map(([key, supported]) => (
              <li key={key}>
                <Badge
                  label={t(`${p}.${supported ? 'capabilityOn' : 'capabilityOff'}`, { capability: t(`${p}.${key}`) })}
                  variant={supported ? 'info' : 'default'}
                />
              </li>
            ))}
          </ul>
        </Row>
        <Row label={t(`${p}.inputModes`)}>
          <Modes modes={preview.default_input_modes} anyLabel={t(`${p}.anyType`)} noneLabel={t(`${p}.noModes`)} />
        </Row>
        <Row label={t(`${p}.outputModes`)}>
          <Modes modes={preview.default_output_modes} anyLabel={t(`${p}.anyType`)} noneLabel={t(`${p}.noModes`)} />
        </Row>
        <Row label={t(`${p}.acceptedFiles`)}>
          <Modes
            modes={preview.accepted_input_modes}
            anyLabel={t(`${p}.anyType`)}
            noneLabel={t(`${p}.noAcceptedTypes`)}
          />
        </Row>
        <Row label={t(`${p}.security`)}>
          {preview.security_schemes.length === 0 ? (
            t(`${p}.noSecurity`)
          ) : (
            <ul className="space-y-0.5">
              {preview.security_schemes.map((scheme, index) => (
                <li key={`scheme-${index}`} className="text-xs">
                  <span className="font-medium">{scheme.name}</span>
                  {' - '}
                  {[scheme.kind, scheme.http_scheme, scheme.location, scheme.param_name].filter(Boolean).join(' / ')}
                </li>
              ))}
            </ul>
          )}
        </Row>
      </dl>
    </section>
  );
}

export default A2ACardPreviewPanel;
