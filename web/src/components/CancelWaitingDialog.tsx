/** Calling off a deploy that waits on its model: what happens to the download
 *  is said and chosen here, since tens of gigabytes may already have landed. */

import { useState } from "react";
import { cancelScheduledDeploy } from "@/lib/api";
import { useT } from "@/lib/i18n";
import type { ScheduledDeploy } from "@/lib/types";
import { ConfirmModal, Tip } from "@/ui";

export interface CancelWaitingDialogProps {
  entry: ScheduledDeploy;
  onClose: () => void;
  onDone: () => void;
  onError: (error: unknown) => void;
}

export default function CancelWaitingDialog({ entry, onClose, onDone, onError }: CancelWaitingDialogProps) {
  const t = useT();
  const [stopDownload, setStopDownload] = useState(true);

  const confirm = async () => {
    try {
      await cancelScheduledDeploy(entry.id, !stopDownload);
    } catch (e) {
      onError(e);
    }
    onDone();
    onClose();
  };

  return (
    <ConfirmModal
      open
      onClose={onClose}
      onConfirm={confirm}
      title={t("runs.cancelWaitingTitle")}
      message={
        <>
          {t("runs.cancelWaitingBody", { name: entry.name })}
          <label className="mt-3 flex items-center gap-2">
            <Tip text={t("tips.cancelWaitingDialog.stopDownload")}><input
              type="checkbox"
              className="accent-[var(--blue)]"
              checked={stopDownload}
              onChange={(e) => setStopDownload(e.target.checked)}
            /></Tip>
            {t("runs.cancelWaitingStopDownload", { model: entry.model })}
          </label>
        </>
      }
      confirmLabel={t("runs.cancelWaitingConfirm")}
      confirmVariant="danger"
    />
  );
}
