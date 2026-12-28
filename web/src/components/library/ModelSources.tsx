/** Where models come from: a name, a hub or a path, and the key of a token.
 *
 * What Settings → Library used to hold for models. A name here is what the
 * download dialog and a recipe's `source` field select. Edits are held here
 * and written by this section's own save bar through `PUT /api/models/sources`.
 */

import { useEffect, useRef, useState } from "react";
import { X } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { fetchModelSources, fetchNodes, fetchSettings, saveModelSources, updateSettings } from "@/lib/api";
import { useQuery } from "@/hooks/useQuery";
import ReadError from "@/components/ReadError";
import type { ModelSource } from "@/lib/types";
import { IconButton, Input, Select, Spinner } from "@/ui";
import SettingsSection, { SettingRow } from "@/components/SettingsSection";
import SourcesSaveBar from "./SourcesSaveBar";

export const NEW_MODEL_SOURCE: ModelSource = {
  name: "",
  type: "hf_hub",
  endpoint: "https://huggingface.co",
  token_secret: "",
};

export interface ModelSourcesProps {
  /** The header's *Add source* bumps this; each change appends an empty source. */
  addTick?: number;
}

export default function ModelSources({ addTick = 0 }: ModelSourcesProps) {
  const { t } = useI18n();
  const { data: saved, error: savedError, refetch } = useQuery(fetchModelSources);
  const { data: settings, error: settingsError, refetch: refetchSettings } = useQuery(fetchSettings);
  const { data: nodes, error: nodesError, refetch: refetchNodes } = useQuery(fetchNodes);
  const [draft, setDraft] = useState<ModelSource[] | null>(null);
  const [downloadDraft, setDownloadDraft] = useState<string | null>(null);
  const [viaDraft, setViaDraft] = useState<string | null>(null);
  const [narrowDraft, setNarrowDraft] = useState<boolean | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const sources = draft ?? saved;

  const seenTick = useRef(addTick);
  useEffect(() => {
    if (addTick === seenTick.current) return;
    seenTick.current = addTick;
    if (sources) setDraft([...sources, { ...NEW_MODEL_SOURCE }]);
    // The list is read at the moment of the press, not a dependency.
  // eslint-disable-next-line react-hooks/exhaustive-deps -- the list is read at the moment of the press, not a trigger
  }, [addTick]);

  if (!sources && savedError) {
    return <ReadError what={t("readErrors.sources")} error={savedError} onRetry={refetch} />;
  }
  if (!sources) {
    return (
      <div className="flex justify-center py-16">
        <Spinner size="lg" label={t("common.loading")} />
      </div>
    );
  }

  const savedDownloadOn = settings?.models?.download_on ?? "control";
  const downloadOn = downloadDraft ?? savedDownloadOn;
  const savedVia = settings?.models?.replicate_via ?? "auto";
  const via = viaDraft ?? savedVia;
  const savedNarrow = settings?.models?.narrow_after_start ?? false;
  const narrow = narrowDraft ?? savedNarrow;
  const sourcesDirty = draft !== null && JSON.stringify(draft) !== JSON.stringify(saved);
  const dirty =
    sourcesDirty ||
    (downloadDraft !== null && downloadDraft !== savedDownloadOn) ||
    (viaDraft !== null && viaDraft !== savedVia) ||
    (narrowDraft !== null && narrowDraft !== savedNarrow);
  const peers = (nodes ?? []).filter((n) => !n.is_control_plane);
  // A saved `node:<id>` whose node has since been removed stays selectable, as
  // what it is, rather than the select silently showing another value.
  const unknownNode =
    downloadOn.startsWith("node:") && !peers.some((n) => `node:${n.id}` === downloadOn)
      ? downloadOn.slice("node:".length)
      : null;
  const patch = (i: number, change: Partial<ModelSource>) =>
    setDraft(sources.map((s, idx) => (idx === i ? { ...s, ...change } : s)));

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      if (draft && sourcesDirty) await saveModelSources(draft);
      const models: {
        download_on?: string;
        replicate_via?: string;
        narrow_after_start?: boolean;
      } = {};
      if (downloadDraft !== null && downloadDraft !== savedDownloadOn) {
        models.download_on = downloadDraft;
      }
      if (viaDraft !== null && viaDraft !== savedVia) models.replicate_via = viaDraft;
      if (narrowDraft !== null && narrowDraft !== savedNarrow) {
        models.narrow_after_start = narrowDraft;
      }
      if (Object.keys(models).length > 0) await updateSettings({ models });
      // The drafts go once the saved values are back, not before: until then
      // the form would read the old ones and look unsaved.
      const fresh = await Promise.all([refetch(), refetchSettings()]);
      // Only when both re-reads landed; a failed one leaves the old values.
      if (fresh.every(Boolean)) {
        setDraft(null);
        setDownloadDraft(null);
        setViaDraft(null);
        setNarrowDraft(null);
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : t("common.unknownError"));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div data-testid="model-sources">
      <ReadError what={t("readErrors.sources")} error={savedError} onRetry={refetch} />
      <ReadError what={t("readErrors.settings")} error={settingsError} onRetry={refetchSettings} />
      <ReadError what={t("readErrors.nodes")} error={nodesError} onRetry={refetchNodes} />
      <SettingsSection first title={t("models.sources")} hint={t("settingsPage.sourcesHint")}>
        <div className="space-y-3">
          {sources.length === 0 && <p className="text-[14px] text-muted">{t("models.noSources")}</p>}
          {sources.map((s, i) => (
            <div
              key={i}
              className="grid grid-cols-1 items-center gap-2 md:grid-cols-[1fr_140px_1fr_1fr_auto]"
            >
              <Input
                aria-label={t("models.sourceName", { n: i + 1 })}
                value={s.name}
                onChange={(e) => patch(i, { name: e.target.value })}
                placeholder={t("models.namePlaceholder")}
              />
              <Select
                aria-label={t("models.sourceType", { n: i + 1 })}
                value={s.type}
                onChange={(e) => patch(i, { type: e.target.value as ModelSource["type"] })}
              >
                <option value="hf_hub">hf_hub</option>
                <option value="local_path">local_path</option>
              </Select>
              {s.type === "hf_hub" ? (
                <>
                  <Input
                    mono
                    aria-label={t("models.sourceEndpoint", { n: i + 1 })}
                    value={s.endpoint ?? ""}
                    onChange={(e) => patch(i, { endpoint: e.target.value })}
                    placeholder="https://huggingface.co"
                  />
                  <Input
                    mono
                    aria-label={t("models.sourceToken", { n: i + 1 })}
                    value={s.token_secret ?? ""}
                    onChange={(e) => patch(i, { token_secret: e.target.value })}
                    placeholder={t("models.tokenPlaceholder")}
                  />
                </>
              ) : (
                <Input
                  mono
                  aria-label={t("models.sourcePath", { n: i + 1 })}
                  value={s.path ?? ""}
                  onChange={(e) => patch(i, { path: e.target.value })}
                  placeholder="/models"
                  className="md:col-span-2"
                />
              )}
              <IconButton
                size="sm"
                icon={X}
                label={t("settingsPage.removeSource", { n: String(i + 1) })}
                onClick={() => setDraft(sources.filter((_, idx) => idx !== i))}
                className="border-transparent text-muted hover:border-line hover:text-bad"
              />
            </div>
          ))}
        </div>
        <SettingRow label={t("models.downloadOn")} hint={t("models.downloadOnHint")}>
          <Select
            aria-label={t("models.downloadOn")}
            value={downloadOn}
            onChange={(e) => setDownloadDraft(e.target.value)}
          >
            <option value="auto">{t("models.downloadOnAuto")}</option>
            <option value="control">{t("models.downloadOnControl")}</option>
            {peers.map((n) => (
              <option key={n.id} value={`node:${n.id}`}>
                {n.name || n.address}
              </option>
            ))}
            {unknownNode && (
              <option value={downloadOn}>{t("models.downloadOnUnknown", { id: unknownNode })}</option>
            )}
          </Select>
        </SettingRow>
        <SettingRow label={t("models.replicateVia")} hint={t("models.replicateViaHint")}>
          <Select
            aria-label={t("models.replicateVia")}
            value={via}
            onChange={(e) => setViaDraft(e.target.value)}
          >
            <option value="auto">{t("models.replicateViaAuto")}</option>
            <option value="pull">{t("models.replicateViaPull")}</option>
            <option value="rsync">{t("models.replicateViaRsync")}</option>
          </Select>
        </SettingRow>
        <SettingRow label={t("models.narrowAfterStart")} hint={t("models.narrowAfterStartHint")}>
          <Select
            aria-label={t("models.narrowAfterStart")}
            value={narrow ? "on" : "off"}
            onChange={(e) => setNarrowDraft(e.target.value === "on")}
          >
            <option value="on">{t("models.narrowAfterStartOn")}</option>
            <option value="off">{t("models.narrowAfterStartOff")}</option>
          </Select>
        </SettingRow>
      </SettingsSection>

      <SourcesSaveBar
        dirty={dirty}
        saving={saving}
        error={error}
        onSave={save}
        onDiscard={() => {
          setDraft(null);
          setDownloadDraft(null);
          setViaDraft(null);
          setNarrowDraft(null);
          setError(null);
        }}
      />
    </div>
  );
}
