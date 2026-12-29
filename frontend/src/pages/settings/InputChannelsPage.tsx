import { useEffect, useRef, useState } from 'react';
import { toast } from 'sonner';
import { useParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import Modal from '../../components/ui/Modal';
import ReadOnlyBanner from '../../components/ui/ReadOnlyBanner';
import Alert from '../../components/ui/Alert';
import { LoadingState } from '../../components/ui/LoadingState';
import { Title } from '../../components/ui/Title';
import ButtonApp from '../../components/ui/ButtonApp';
import InputChannelList from '../../components/inputChannels/InputChannelList';
import InputChannelForm from '../../components/inputChannels/InputChannelForm';
import { useAppRole } from '../../hooks/useAppRole';
import { useInputChannels } from '../../hooks/useInputChannels';
import { AppRole } from '../../types/roles';

type FormTarget = { readonly mode: 'create' } | { readonly mode: 'edit'; readonly id: number };

function InputChannelsPage() {
  const { appId } = useParams();
  const { t } = useTranslation('common');
  const { hasMinRole, userRole } = useAppRole(appId);
  const canEdit = hasMinRole(AppRole.ADMINISTRATOR);
  const numericAppId = appId ? Number.parseInt(appId, 10) : undefined;
  const state = useInputChannels(appId);
  const { channels, loading, error, enabled, processingAvailable, busy } = state;
  const [formTarget, setFormTarget] = useState<FormTarget | null>(null);
  const headingRef = useRef<HTMLDivElement>(null);
  const [focusHeading, setFocusHeading] = useState(false);

  // After a retry the control that was clicked is gone: land on the heading once the page is back.
  useEffect(() => {
    if (focusHeading && !loading) {
      headingRef.current?.focus();
      setFocusHeading(false);
    }
  }, [focusHeading, loading]);

  function handleRetry() {
    setFocusHeading(true);
    void state.retry();
  }

  async function handleDelete(channel: (typeof channels)[number]) {
    const deleted = await state.remove(channel);
    // The row (and its menu trigger) is gone: keep keyboard focus on the page.
    if (deleted) headingRef.current?.focus();
  }

  const editChannel = formTarget?.mode === 'edit' ? channels.find((item) => item.id === formTarget.id) : undefined;
  const formOpen = formTarget?.mode === 'create' || editChannel !== undefined;

  function handleSaved(_saved: unknown, mode: 'create' | 'edit') {
    toast.success(mode === 'create' ? t('inputChannels.createdToast') : t('inputChannels.savedToast'));
    void state.load();
    // After a creation the form stays open: it shows the messaging endpoint URL to configure on the provider.
    if (mode === 'edit') setFormTarget(null);
  }

  const header = (
    <Title variant="titSecundario" titulo={t('inputChannels.title')} subtitulo={t('inputChannels.subtitle')} />
  );

  if (loading) {
    return (
      <div className="p-6 space-y-6">
        {header}
        <LoadingState variant="page" message={t('inputChannels.loading')} />
      </div>
    );
  }

  if (error) {
    return (
      <div className="p-6">
        <div ref={headingRef} tabIndex={-1} className="outline-none">
          {header}
        </div>
        <Alert type="error" message={error} onDismiss={handleRetry} dismissLabel={t('inputChannels.retry')} />
      </div>
    );
  }

  const publicUrlMissing = channels.some((channel) => channel.messaging_endpoint_url === null);

  return (
    <div className="p-6">
      <div className="flex justify-between items-center mb-6">
        <div ref={headingRef} tabIndex={-1} className="outline-none">
          {header}
        </div>
        {canEdit && (
          <ButtonApp
            label={t('inputChannels.addChannel')}
            disabled={!enabled}
            onClick={() => setFormTarget({ mode: 'create' })}
            icon={<span aria-hidden="true">+</span>}
            variant="primary"
            size="medium"
          />
        )}
      </div>

      {!enabled && (
        <Alert
          type="warning"
          title={t('inputChannels.disabled.title')}
          message={t('inputChannels.disabled.message')}
          polite
          className="mb-4"
        />
      )}

      {!processingAvailable && (
        <Alert
          type="warning"
          title={t('inputChannels.processingUnavailable.title')}
          message={t('inputChannels.processingUnavailable.message')}
          polite
          className="mb-4"
        />
      )}

      {publicUrlMissing && (
        <Alert
          type="warning"
          title={t('inputChannels.publicUrlMissing.title')}
          message={t('inputChannels.publicUrlMissing.message')}
          polite
          className="mb-4"
        />
      )}

      {!canEdit && <ReadOnlyBanner userRole={userRole} minRole={AppRole.ADMINISTRATOR} />}

      <InputChannelList
        channels={channels}
        canEdit={canEdit}
        serverEnabled={enabled}
        busy={busy}
        onEdit={(channel) => setFormTarget({ mode: 'edit', id: channel.id })}
        onToggle={(channel) => void state.setChannelEnabled(channel, !channel.enabled)}
        onTest={(channel) => void state.test(channel)}
        onDelete={(channel) => void handleDelete(channel)}
      />

      {channels.length === 0 && canEdit && (
        <div className="text-center py-6">
          <ButtonApp
            label={t('inputChannels.addFirstChannel')}
            disabled={!enabled}
            onClick={() => setFormTarget({ mode: 'create' })}
            variant="primary"
            size="medium"
          />
        </div>
      )}

      <Alert
        type="info"
        title={t('inputChannels.about.title')}
        className="mt-6"
        message={t('inputChannels.about.description')}
      />

      <Modal
        isOpen={formOpen}
        onClose={() => setFormTarget(null)}
        title={formTarget?.mode === 'edit' ? t('inputChannels.editTitle') : t('inputChannels.createTitle')}
        size="xlarge"
      >
        {formOpen && numericAppId !== undefined && (
          <InputChannelForm
            key={editChannel?.updated_at ?? 'create'}
            appId={numericAppId}
            channel={editChannel}
            onSaved={handleSaved}
            onCancel={() => setFormTarget(null)}
            onStale={(message) => {
              toast.error(message);
              void state.load();
            }}
          />
        )}
      </Modal>
    </div>
  );
}

export default InputChannelsPage;
