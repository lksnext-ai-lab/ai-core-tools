import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import ButtonApp from '../ui/ButtonApp';
import { FormTextArea } from '../ui/FormField';
import Modal from '../ui/Modal';

/** Same limit as the backend (schemas/admin_schemas.py BLOCK_REASON_MAX_LENGTH). */
export const BLOCK_REASON_MAX_LENGTH = 500;

export interface BlockAppDialogProps {
  /** Label of the app to block; the dialog is open while it is set. */
  readonly appLabel: string | null;
  readonly onCancel: () => void;
  readonly onConfirm: (reason: string) => void;
}

/** Asks for the (required) reason of an app block, which the app's owner and members will see. */
export function BlockAppDialog({ appLabel, onCancel, onConfirm }: BlockAppDialogProps) {
  const { t } = useTranslation('common');
  const [reason, setReason] = useState('');
  const trimmed = reason.trim();

  useEffect(() => {
    if (appLabel !== null) setReason('');
  }, [appLabel]);

  return (
    <Modal isOpen={appLabel !== null} onClose={onCancel} title={t('adminAppManagement.blockConfirmTitle')} size="medium">
      <form
        className="space-y-4"
        onSubmit={(event) => {
          event.preventDefault();
          if (trimmed) onConfirm(trimmed);
        }}
      >
        <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">
          {t('adminAppManagement.blockConfirmMessage', { app: appLabel ?? '' })}
        </p>
        <FormTextArea
          id="app-block-reason"
          label={t('adminAppManagement.blockReasonLabel')}
          value={reason}
          onChange={(event) => setReason(event.target.value)}
          maxLength={BLOCK_REASON_MAX_LENGTH}
          helpText={t('adminAppManagement.blockReasonHelp')}
          required
          rows={3}
        />
        <div className="flex justify-end gap-2">
          <ButtonApp label={t('cancel')} variant="secondary" onClick={onCancel} />
          <ButtonApp label={t('adminAppManagement.block')} type="submit" variant="dangerSolid" disabled={!trimmed} />
        </div>
      </form>
    </Modal>
  );
}

export default BlockAppDialog;
