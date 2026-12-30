/** A read that failed, said so, with a way to try again.
 *
 * A list that could not be read is not an empty list, a count of zero or
 * "nothing found": this is the existing error line, with the thing that could
 * not be read named, and a Retry when the caller can ask again.
 */

import { useI18n } from "@/lib/i18n";
import { Button, ErrorLine } from "@/ui";

export default function ReadError({
  what,
  error,
  onRetry,
  className,
}: {
  /** What could not be read, already in the operator's language ("the nodes"). */
  what: string;
  /** The failure; nothing renders without one. */
  error: string | null | undefined;
  onRetry?: () => unknown;
  className?: string;
}) {
  const { t } = useI18n();
  if (!error) return null;
  return (
    <ErrorLine className={className} data-testid="read-error">
      {t("readErrors.failed", { what, error })}
      {onRetry && (
        <>
          {" "}
          <Button tip={null} size="sm" variant="ghost" onClick={() => void onRetry()}>
            {t("readErrors.retry")}
          </Button>
        </>
      )}
    </ErrorLine>
  );
}
