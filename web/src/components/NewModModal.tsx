/** Modal for creating or uploading a custom mod. */

import { useState, useCallback } from "react";
import { useI18n } from "@/lib/i18n";
import { Save, X } from "lucide-react";
import { AlertModal, Button, ConfirmModal, Field, IconButton, Input, Modal, Textarea } from "@/ui";

/** The refusals the upload answers with a code for; each has a `newMod.error.<code>` line. */
const UPLOAD_ERRORS = [
  "no_file", "bad_name", "zip_too_large", "not_a_zip", "no_run_sh", "unsafe_path", "encrypted",
  "link", "special_file", "too_many_files", "too_large_unpacked", "duplicate",
  "bad_path", "hidden_file", "path_conflict", "save_failed", "mod_refused",
];

interface ModFile {
  name: string;
  content: string;
}

export default function NewModModal({
  open,
  onClose,
  onSave,
  onError,
}: {
  open: boolean;
  onClose: () => void;
  onSave: (id: string, name: string) => Promise<void>;
  onError: (msg: string) => void;
}) {
  const { t } = useI18n();
  const [modName, setModName] = useState("");
  const [files, setFiles] = useState<ModFile[]>([{ name: "run.sh", content: "#!/bin/bash\necho 'Mod: ${modName}'" }]);
  const [saving, setSaving] = useState(false);
  const [errorModal, setErrorModal] = useState<string | null>(null);
  const [dragOver, setDragOver] = useState(false);
  /** A mod whose name is taken: waits for the answer to "replace it?". `file`
   *  is the dropped ZIP; without one it is what was typed here. */
  const [replacing, setReplacing] = useState<{ file?: File; name: string } | null>(null);

  /** What the backend said about a refused ZIP, in the reader's language. */
  const refusal = useCallback(
    (detail: unknown): string => {
      if (detail && typeof detail === "object") {
        const { code, message, params } = detail as {
          code?: string;
          message?: string;
          params?: Record<string, string | number>;
        };
        if (code && UPLOAD_ERRORS.includes(code)) return t(`newMod.error.${code}`, params);
        if (message) return message;
      }
      return typeof detail === "string" && detail ? detail : t("newMod.uploadFailed");
    },
    [t],
  );

  const sendZip = useCallback(
    async (file: File, replace: boolean) => {
      try {
        const typed = modName.trim().toLowerCase().replace(/\s+/g, "-");
        const name = typed || file.name.replace(/\.zip$/i, "") || "uploaded-mod";
        const formData = new FormData();
        formData.append("zip_file", file);
        formData.append("name", name);
        if (replace) formData.append("replace", "true");

        const resp = await fetch("/api/custom-files/mods/upload", {
          method: "POST",
          body: formData,
          credentials: "include",
        });

        if (!resp.ok) {
          const errData = await resp.json().catch(() => ({}));
          const detail = errData.detail;
          if (resp.status === 409 && detail?.code === "mod_exists") {
            setReplacing({ file, name });
            return;
          }
          setErrorModal(refusal(detail));
          return;
        }

        const data = await resp.json();
        await onSave(data.id, data.name);
        onClose();
      } catch (e) {
        onError(e instanceof Error ? e.message : t("newMod.saveFailed"));
      }
    },
    [modName, onSave, onError, onClose, refusal, t],
  );

  const handleZipUpload = useCallback(
    async (file: File) => {
      if (file.size > 10 * 1024 * 1024) {
        setErrorModal(t("newMod.zipTooLarge"));
        return;
      }
      await sendZip(file, false);
    },
    [sendZip, t],
  );

  const handleDragOver = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setDragOver(true);
  }, []);

  const handleDragLeave = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setDragOver(false);
  }, []);

  const handleDrop = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setDragOver(false);
    const file = e.dataTransfer.files[0];
    if (file && file.name.endsWith(".zip")) {
        void handleZipUpload(file);
    } else {
      setErrorModal(t("newMod.zipOnly"));
    }
  }, [handleZipUpload, t]);

  const addFile = () => {
    setFiles(prev => [...prev, { name: "", content: "" }]);
  };

  const removeFile = (index: number) => {
    setFiles(prev => prev.filter((_, i) => i !== index));
  };

  const updateFile = (index: number, field: "name" | "content", value: string) => {
    setFiles(prev => {
      const next = [...prev];
      next[index] = { ...next[index], [field]: value };
      return next;
    });
  };

  const handleSave = async (replace: boolean) => {
    if (!modName.trim()) {
      setErrorModal(t("newMod.nameRequired"));
      return;
    }
    const runSh = files.find(f => f.name === "run.sh");
    if (!runSh || !runSh.content.trim()) {
      setErrorModal(t("newMod.runShRequired"));
      return;
    }
    const name = modName.trim().toLowerCase().replace(/\s+/g, "-");
    setSaving(true);
    try {
      const fileMap: Record<string, string> = {};
      for (const f of files) {
        if (f.name && f.content) {
          fileMap[f.name] = f.content;
        }
      }

      const resp = await fetch(`/api/custom-files/mods/custom/${name}?on_existing=${replace ? "replace" : "refuse"}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(fileMap),
        credentials: "include",
      });

      if (!resp.ok) {
        const errData = await resp.json().catch(() => ({}));
        if (resp.status === 409 && errData.detail?.code === "mod_exists") {
          setReplacing({ name });
          return;
        }
        setErrorModal(errData.detail ? refusal(errData.detail) : t("newMod.saveFailed"));
        return;
      }

      await onSave(`custom/${name}`, modName.trim());
      onClose();
    } catch (e) {
      onError(e instanceof Error ? e.message : t("newMod.saveFailed"));
    } finally {
      setSaving(false);
    }
  };

  const handleCancel = () => {
    setFiles([{ name: "run.sh", content: "#!/bin/bash\necho 'Mod' " }]);
    setModName("");
    onClose();
  };

  if (!open) return null;

  return (
    <>
      <Modal
        open
        onClose={handleCancel}
        size="lg"
        title={t("newMod.title")}
        actions={
          <>
            <Button tip={null} size="sm" onClick={handleCancel}>
              {t("common.cancel")}
            </Button>
            <Button tip={t("tips.newModModal.createMod")}
              size="sm"
              variant="primary"
              icon={Save}
              loading={saving}
              disabled={!modName.trim()}
              onClick={() => void handleSave(false)}
            >
              {saving ? t("common.saving") : t("newMod.create")}
            </Button>
          </>
        }
      >
        <div className="space-y-4">
          <Field tip={t("tips.newModModal.modName")} label={t("newMod.name")}>
            {(control) => (
              <Input
                {...control}
                mono
                type="text"
                value={modName}
                onChange={(e) => setModName(e.target.value)}
                placeholder={t("newMod.namePlaceholder")}
              />
            )}
          </Field>

          {/* Upload ZIP zone */}
          <div>
            <p className="block text-[13px] font-medium mb-1.5">{t("newMod.uploadZip")}</p>
            <div
              onDragOver={handleDragOver}
              onDragLeave={handleDragLeave}
              onDrop={handleDrop}
              className="border border-dashed border-line rounded-sm p-6 text-center cursor-pointer transition-colors text-[14px]"
            >
              <span className={dragOver ? "text-blue2" : "text-muted"}>{t("customFiles.dropZip")}</span>
            </div>
          </div>

          {/* Divider */}
          <div className="flex items-center gap-3">
            <div className="flex-1 h-px bg-line" />
            <span className="text-[13px] text-muted">{t("newMod.orManually")}</span>
            <div className="flex-1 h-px bg-line" />
          </div>

          {/* Files */}
          <div>
            <div className="flex items-center justify-between mb-2">
              <p className="text-[13px] font-medium">{t("newMod.files")}</p>
              <Button tip={t("tips.newModModal.addFile")} size="sm" onClick={addFile}>
                {t("newMod.addFile")}
              </Button>
            </div>
            <div className="space-y-3">
              {files.map((f, i) => (
                <div key={i} className="p-3 rounded-sm bg-bg border border-line space-y-2">
                  <div className="flex items-center gap-2">
                    <Input
                      mono
                      type="text"
                      aria-label={t("newMod.filenamePlaceholder")}
                      value={f.name}
                      onChange={(e) => updateFile(i, "name", e.target.value)}
                      placeholder={t("newMod.filenamePlaceholder")}
                      className="flex-1"
                    />
                    <IconButton
                      size="sm"
                      variant="danger"
                      icon={X}
                      label={t("newMod.removeFile", { name: f.name || t("newMod.file") })}
                      onClick={() => removeFile(i)}
                    />
                  </div>
                  <Textarea
                    mono
                    aria-label={t("newMod.contentOf", { name: f.name || t("newMod.file") })}
                    value={f.content}
                    onChange={(e) => updateFile(i, "content", e.target.value)}
                    placeholder={t("newMod.contentOf", { name: f.name || t("newMod.file") })}
                    rows={4}
                  />
                </div>
              ))}
            </div>
          </div>
        </div>
      </Modal>

      {replacing && (
        <ConfirmModal
          open
          onClose={() => setReplacing(null)}
          onConfirm={async () => {
            const { file } = replacing;
            setReplacing(null);
            await (file ? sendZip(file, true) : handleSave(true));
          }}
          title={t("newMod.replaceTitle")}
          message={t(replacing.file ? "newMod.replaceBody" : "newMod.replaceTypedBody", { name: replacing.name })}
          confirmLabel={t("newMod.replace")}
          confirmVariant="danger"
        />
      )}

      {/* Error modal */}
      {errorModal && (
        <AlertModal
          open={!!errorModal}
          onClose={() => setErrorModal(null)}
          title={t("common.error")}
          message={errorModal}
        />
      )}
    </>
  );
}
