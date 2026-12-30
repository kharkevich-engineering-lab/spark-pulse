/** The editable fields of a recipe: what Customize shows. The page holds Save
 *  and calls it through the ref. */

import { Tip } from "@/ui";
import { useState, useEffect, useImperativeHandle, forwardRef } from "react";
import { useI18n } from "@/lib/i18n";
import type { RecipeDetail, RecipeCustomization, RecipeFormRef } from "@/lib/types";
import { X, Code2 } from "lucide-react";
import { recipeToYaml, yamlToRecipe, type RecipeFields } from "@/lib/recipeYaml";
import LazyCodeEditor from "./LazyCodeEditor";

const RecipeForm = forwardRef<RecipeFormRef, {
  recipe: RecipeDetail;
  onSaveCustomization?: (fields: Partial<RecipeCustomization>) => void;
}>(function RecipeForm({
  recipe,
  onSaveCustomization,
}, ref) {
  const { t } = useI18n();
  const [editAsYaml, setEditAsYaml] = useState(false);
  const [rawYaml, setRawYaml] = useState("");
  const [yamlError, setYamlError] = useState<string | null>(null);
  const [model, setModel] = useState(recipe.model || "");
  const [container, setContainer] = useState(recipe.container || "");
  const [command, setCommand] = useState(recipe.command || "");
  const [editDefaults, setEditDefaults] = useState<Record<string, unknown>>({ ...recipe.defaults });
  const [envEntries, setEnvEntries] = useState<[string, string][]>(
    Object.entries(recipe.env || {}) as [string, string][]
  );
  const [buildArgs, setBuildArgs] = useState<string[]>(recipe.build_args || []);
  const [newEnvKey, setNewEnvKey] = useState("");
  const [newEnvValue, setNewEnvValue] = useState("");
  const [newBuildArg, setNewBuildArg] = useState("");
  const [modsList, setModsList] = useState<string[]>(recipe.mods || []);
  const [newMod, setNewMod] = useState("");

  // The text follows the form's fields until it is edited itself.
  useEffect(() => {
    setRawYaml(recipeToYaml(recipe.name, {
      model, container, command, defaults: editDefaults,
      env: Object.fromEntries(envEntries), build_args: buildArgs, mods: modsList,
    }));
    setYamlError(null);
  }, [recipe.name, model, container, command, editDefaults, envEntries, buildArgs, modsList]);

  /** Only what differs from the recipe: a field that is saved is pinned, and
   *  stops following the recipe's own updates. */
  const changedFrom = (now: Partial<RecipeFields>): Partial<RecipeCustomization> => {
    const fields: Partial<RecipeCustomization> = {};
    const differs = (a: unknown, b: unknown) => JSON.stringify(a) !== JSON.stringify(b);
    if (now.model !== undefined && now.model !== (recipe.model || "")) fields.model = now.model;
    if (now.container !== undefined && now.container !== (recipe.container || "")) fields.container = now.container;
    if (now.command !== undefined && now.command !== (recipe.command || "")) fields.command = now.command;
    const moved = Object.entries(now.defaults ?? {}).filter(([k, v]) => differs(v, recipe.defaults?.[k]));
    if (moved.length > 0) fields.defaults = Object.fromEntries(moved);
    if (now.env && differs(now.env, recipe.env || {})) fields.env = now.env;
    if (now.build_args && differs(now.build_args, recipe.build_args || [])) fields.build_args = now.build_args;
    if (now.mods && differs(now.mods, recipe.mods || [])) fields.mods = now.mods;
    return fields;
  };

  useImperativeHandle(ref, () => ({
    save: () => {
      if (!onSaveCustomization) return;
      if (editAsYaml && rawYaml.trim()) {
        const read = yamlToRecipe(rawYaml);
        if (!read.ok) {
          setYamlError(
            read.field
              ? t("recipeForm.wrongShape", { field: read.field })
              : [t("recipeForm.parseFailed"), read.reason].filter(Boolean).join(": "),
          );
          return;
        }
        setYamlError(null);
        onSaveCustomization(changedFrom(read.fields));
        return;
      }
      // With nothing changed this is empty, and the page still closes the form.
      onSaveCustomization(changedFrom({
        model, container, command, defaults: editDefaults,
        env: Object.fromEntries(envEntries.filter(([k, v]) => k || v)),
        build_args: buildArgs, mods: modsList,
      }));
    },
    cancel: () => {
      setModel(recipe.model || ""); setContainer(recipe.container || "");
      setCommand(recipe.command || ""); setEditDefaults({ ...recipe.defaults });
      setEnvEntries(Object.entries(recipe.env || {}) as [string, string][]);
      setBuildArgs(recipe.build_args || []); setModsList(recipe.mods || []);
      setNewEnvKey(""); setNewEnvValue(""); setNewBuildArg(""); setEditAsYaml(false);
    },
  }));

  const addEnv = () => {
    if (newEnvKey.trim()) { setEnvEntries(prev => [...prev, [newEnvKey.trim(), newEnvValue]]); setNewEnvKey(""); setNewEnvValue(""); }
  };
  const removeEnv = (i: number) => setEnvEntries(prev => prev.filter((_, idx) => idx !== i));
  const addBuildArg = () => { if (newBuildArg.trim()) { setBuildArgs(prev => [...prev, newBuildArg.trim()]); setNewBuildArg(""); } };
  const removeBuildArg = (i: number) => setBuildArgs(prev => prev.filter((_, idx) => idx !== i));
  const addMod = () => { if (newMod.trim() && !modsList.includes(newMod.trim())) { setModsList(prev => [...prev, newMod.trim()]); setNewMod(""); } };
  const removeMod = (mod: string) => setModsList(prev => prev.filter(m => m !== mod));

  // Form fields
  const renderFormFields = () => (
    <div className="space-y-5">
      <div>
        <label className="block text-sm font-medium mb-1">{t("recipeForm.model")}</label>
        <Tip text={t("tips.recipeForm.modelOverride")}><input type="text" value={model} onChange={(e) => { setModel(e.target.value); }}
          placeholder={t("recipeForm.modelPlaceholder")}
          className="w-full px-3 py-2 rounded-sm bg-bg border border-border focus:border-primary focus:outline-none font-mono text-sm text-text-muted disabled:opacity-60" /></Tip>
      </div>
      <div>
        <label className="block text-sm font-medium mb-1">{t("recipeForm.container")}</label>
        <Tip text={t("tips.recipeForm.containerOverride")}><input type="text" value={container} onChange={(e) => { setContainer(e.target.value); }}
          className="w-full px-3 py-2 rounded-sm bg-bg border border-border focus:border-primary focus:outline-none font-mono text-sm disabled:opacity-60" /></Tip>
      </div>
      {command && (
        <div>
          <label className="block text-sm font-medium mb-1">{t("recipeForm.command")}
            <span className="text-xs text-text-muted ml-2 font-normal">{t("recipeForm.useTokens")}</span>
          </label>
          <Tip text={t("tips.recipeForm.commandTemplate")}><textarea value={command} onChange={(e) => { setCommand(e.target.value); }}
            rows={3}
            className="w-full px-3 py-2 rounded-sm bg-bg border border-border focus:border-primary focus:outline-none font-mono text-xs disabled:opacity-60 resize-y" /></Tip>
        </div>
      )}
      {Object.keys(recipe.defaults).length > 0 && (
        <div>
          <div className="flex items-center justify-between mb-2">
            <p className="text-sm font-medium">{t("recipeForm.defaults")}</p>
            <span className="text-xs text-text-muted">{t("recipeForm.editValues")}</span>
          </div>
          <div className="space-y-1">
            {Object.entries(editDefaults).map(([k, v]) => (
              <div key={k} className="flex items-center justify-between text-sm px-3 py-1.5 rounded bg-bg gap-3">
                <span className="font-mono text-text-muted shrink-0">{k}</span>
                                  <Tip text={t("tips.recipeForm.defaultValue")}><input type={typeof v === "number" ? "number" : "text"} value={String(v)}
                    onChange={(e) => { const val = typeof v === "number" ? parseFloat(e.target.value) : e.target.value;
                      setEditDefaults(prev => ({ ...prev, [k]: val })); }}
                    className="w-32 px-2 py-0.5 rounded border border-border focus:border-primary focus:outline-none font-mono text-sm" /></Tip>
              </div>
            ))}
          </div>
        </div>
      )}
      <div>
        <div className="flex items-center justify-between mb-2">
          <p className="text-sm font-medium">{t("recipeForm.env")}</p>
                      <div className="flex items-center gap-2">
              <Tip text={t("tips.recipeForm.newEnvName")}><input type="text" placeholder={t("recipeForm.envKey")} value={newEnvKey} onChange={(e) => setNewEnvKey(e.target.value)}
                className="w-24 px-2 py-0.5 rounded border border-border focus:border-primary focus:outline-none font-mono text-xs" /></Tip>
              <Tip text={t("tips.recipeForm.newEnvValue")}><input type="text" placeholder={t("recipeForm.envValue")} value={newEnvValue} onChange={(e) => setNewEnvValue(e.target.value)}
                className="w-24 px-2 py-0.5 rounded border border-border focus:border-primary focus:outline-none font-mono text-xs" /></Tip>
              <Tip text={t("tips.recipeForm.addEnv")}><button onClick={addEnv} className="text-xs px-2 py-0.5 rounded bg-primary/20 text-blue2 hover:bg-primary/30">{t("recipeForm.add")}</button></Tip>
            </div>
        </div>
        {envEntries.length > 0 ? (
          <div className="space-y-1">
            {envEntries.map((e, i) => (
              <div key={i} className="flex items-center justify-between text-sm px-3 py-1.5 rounded bg-bg gap-3">
                <span className="font-mono text-text-muted shrink-0">{e[0] || "—"}</span>
                <span className="font-mono text-text-muted shrink-0 truncate max-w-[200px]">{e[1] || "—"}</span>
                <Tip text={t("tips.recipeForm.removeEnv")}><button onClick={() => removeEnv(i)} className="text-danger hover:text-danger-hover shrink-0">✕</button></Tip>
              </div>
            ))}
          </div>
        ) : (<p className="text-xs text-text-muted italic">{t("recipeForm.noEnv")}</p>)}
      </div>
      <div>
        <div className="flex items-center justify-between mb-2">
          <p className="text-sm font-medium">{t("recipeForm.buildArgs")}</p>
                      <div className="flex items-center gap-2">
              <Tip text={t("tips.recipeForm.newBuildArg")}><input type="text" placeholder={t("recipeForm.buildArgPlaceholder")} value={newBuildArg} onChange={(e) => setNewBuildArg(e.target.value)}
                className="w-48 px-2 py-0.5 rounded border border-border focus:border-primary focus:outline-none font-mono text-xs" /></Tip>
              <Tip text={t("tips.recipeForm.addBuildArg")}><button onClick={addBuildArg} className="text-xs px-2 py-0.5 rounded bg-primary/20 text-blue2 hover:bg-primary/30">{t("recipeForm.add")}</button></Tip>
            </div>
        </div>
        {buildArgs.length > 0 ? (
          <div className="flex flex-wrap gap-2">
            {buildArgs.map((arg, i) => (
              <span key={i} className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-xs bg-tag-bg font-mono">
                {arg}
                <Tip text={t("tips.recipeForm.removeBuildArg")}><button onClick={() => removeBuildArg(i)} className="text-danger hover:text-danger-hover ml-1">✕</button></Tip>
              </span>
            ))}
          </div>
        ) : (<p className="text-xs text-text-muted italic">{t("recipeForm.noBuildArgs")}</p>)}
      </div>
      <div>
        <div className="flex items-center justify-between mb-2">
          <p className="text-sm font-medium">{t("recipeForm.mods")}</p>
                      <div className="flex items-center gap-2">
              <Tip text={t("tips.recipeForm.newModName")}><input type="text" placeholder={t("recipeForm.modPlaceholder")} value={newMod} onChange={(e) => setNewMod(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && (e.preventDefault(), addMod())}
                className="w-40 px-2 py-0.5 rounded border border-border focus:border-primary focus:outline-none font-mono text-xs" /></Tip>
              <Tip text={t("tips.recipeForm.addMod")}><button onClick={addMod} className="text-xs px-2 py-0.5 rounded bg-primary/20 text-blue2 hover:bg-primary/30">{t("recipeForm.add")}</button></Tip>
            </div>
        </div>
        {modsList.length > 0 ? (
          <div className="flex flex-wrap gap-2">
            {modsList.map(m => (
              <span key={m} className="inline-flex items-center gap-1 px-2.5 py-1 rounded text-xs bg-tag-bg font-mono">
                {m}
                <Tip text={t("tips.recipeForm.removeMod")}><button onClick={() => removeMod(m)} className="text-danger hover:text-danger-hover ml-1"><X size={10} /></button></Tip>
              </span>
            ))}
          </div>
        ) : (<p className="text-xs text-text-muted italic">{t("recipeForm.noMods")}</p>)}
      </div>
    </div>
  );

  // YAML editor
  const renderYamlEditor = () => (
    <div className="flex-1 flex flex-col min-h-0">
      <div className="flex items-center justify-between mb-2">
        <label className="text-sm font-medium">{t("recipeForm.yaml")}</label>
        {yamlError && (<span role="alert" className="text-xs text-danger">{yamlError}</span>)}
      </div>
      <LazyCodeEditor
        value={rawYaml}
        language="yaml"
        onChange={(evn: React.ChangeEvent<HTMLTextAreaElement>) => { setRawYaml(evn.target.value); }}
        padding={16}
        className="flex-1 min-h-[300px] font-mono text-sm"
        spellCheck={false}
      />
      <p className="text-xs text-text-muted mt-2">{t("recipeForm.yamlNote")}</p>
    </div>
  );

  return (
    <div className={"flex min-h-0 flex-col"}>
              <div className="flex items-center gap-2 mb-4">
          <Tip text={t("tips.recipeForm.viewForm")}><button onClick={() => setEditAsYaml(false)}
            className={`px-3 py-1.5 text-sm font-medium rounded transition-colors ${!editAsYaml ? "bg-primary/10 text-blue2" : "text-text-muted hover:text-text"}`}>
            {t("recipeForm.form")}
          </button></Tip>
          <Tip text={t("tips.recipeForm.viewYaml")}><button onClick={() => setEditAsYaml(true)}
            className={`px-3 py-1.5 text-sm font-medium rounded transition-colors flex items-center gap-1.5 ${editAsYaml ? "bg-primary/10 text-blue2" : "text-text-muted hover:text-text"}`}>
            <Code2 size={14} />
            {t("recipeForm.editAsYaml")}
          </button></Tip>
        </div>
      {editAsYaml ? renderYamlEditor() : renderFormFields()}
    </div>
  );
});

export default RecipeForm;
