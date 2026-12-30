---
title: Recipes
description: Find a recipe, install more from a collection, copy and edit one, write your own, and use a mod.
---

A recipe is one file that says which model to run, on which engine, with which arguments. Recipes come from three places: the set bundled with Spark Pulse, **collections** published to an OCI registry, and your own files. They all appear in one catalogue on **Recipes**. The field-by-field format is in the [recipe format](../reference/recipe-format.md) reference.

## Find one

Each row names the recipe and its model, the engines that can serve it, whether it needs one node or several, what it serves (chat, embeddings, pictures and so on), the download size, and its state. It also marks a recipe that is already running.

- The tabs filter by state: **All**, **Installed**, **Available** (in a collection, not yet installed) and **Updates**.
- The selectors filter by **Source** (bundled, collections or custom) and by kind. **Filter recipes** searches the name and the model. ⌘K (Ctrl K elsewhere) searches recipes, runs, nodes and models from any page.
- A recipe that cannot run on this fleet is hidden behind **Show N recipes that don't run here**. The row says why: no engine image is published for this machine's platform, or the recipe needs two or more nodes and you have one. It can be read, not deployed.

**Quick deploy** on a row starts the recipe with its defaults on the nodes Automatic picks, and opens the run. It stops and asks when the pre-flight fails, the memory does not add up, the model is not downloaded, or the recipe is already running.

**Deploy**, or a click on the row, opens the recipe's page to choose first. It has where the recipe runs, **Deploy**, and what the recipe sets. The page has its own address, `/recipes/bundled/qwen3.8-27b` for example, so it can be bookmarked or sent. [Deploying a model](deploying.md) takes it from there.

![A recipe's page: where it runs on the left, Deploy and its preview on the right](../assets/screenshots/recipe.png)

## Install from a collection

A collection is a set of recipes published as an OCI artifact. Recipes in a collection show as *Available* until you install them.

1. Open **Recipes**, then **Sources**. It lists each registry, whether it answers, its collection and versions, and how many recipes are installed.
2. If your registry is not there, press **Add source**. Give it a name and a URL such as `ghcr.io/owner/recipe-repo`. For a private registry, choose a token or a username and password. Press **Test** to see that it answers. An unreachable registry is the usual reason a collection's recipes are missing.
3. Go back to **Catalogue** and press **Install** on a recipe.

A recipe that is installed from a collection and has a newer version shows *Update*. **Update all** applies every update, and leaves recipes with hand edits alone. It says how many it skipped. A recipe whose installed file you changed by hand shows *Local*, and updating it asks first, because that replaces your changes. A **Customize** change is kept apart from the file, so updates do not touch it. *Removed upstream* marks a recipe the newest version no longer ships. It keeps working. **Uninstall** removes one.

The **Auto-update** switch on a source checks for new versions in the background and installs them. It never replaces a recipe whose file you changed by hand. **Run now** does the same once, whether or not the switch is on.

The same from the command line:

```bash
spark-pulse oci add-registry my-recipes ghcr.io/owner/recipe-repo
spark-pulse recipes list                     # the collections the registries offer
spark-pulse recipes install COLLECTION --dry-run
spark-pulse recipes update --all
spark-pulse recipes auto-update --enable
```

## Copy and edit a recipe

**Customize** on a recipe's page opens a form for its name, model, container, engine, command, default parameters, environment variables, build arguments and mods. **Edit as YAML** shows the same recipe as text. Deleting `env`, `build_args` or `mods` there empties it; any other field you delete keeps its value. Text that is not a recipe is not saved, and the form says why. **Save** keeps your changes apart from the original file, so a bundled recipe or a collection can update without losing them. **Cancel** goes back without saving, and **Reset** returns the recipe to the original. A recipe that has changes reads **Edit custom** instead of **Customize**.

To make a separate recipe instead, copy the YAML from **Edit as YAML**, press **New recipe**, paste it, change `name` and save. Then the original stays as it was and yours is listed beside it.

## Write your own

**New recipe** takes a YAML file, dropped or chosen, or text you type. **Validate recipe** checks it and reports each problem against the field it belongs to. **Save recipe** writes it to `~/.config/spark-pulse/custom-recipes`, and it appears under the **Custom** filter. If a custom recipe already has that name, it asks before replacing it. Both recipe formats are accepted. Opening a custom recipe edits its file: **Save** checks it the same way, and asks first when a deploy would refuse it, so that a draft can still be kept.

A small one:

```yaml
recipe_version: "2"
name: My Qwen 0.5B
model: Qwen/Qwen2.5-0.5B-Instruct
engine: vllm

params:
  gpu_memory_utilization: 0.2
  max_model_len: 8192

engines:
  vllm:
    args: --enable-prefix-caching
```

Under the **Custom** filter, **Your recipe files** lists the files in that directory. Each opens in an editor, with a delete beside it. Files you place in the directory yourself are read directly. From the command line, check any file or folder against the published schema before you use it:

```bash
spark-pulse recipes validate my-qwen.yaml
```

## LoRAs

A LoRA is a small file that changes how a model draws or writes, a picture style for example. A recipe can list several under `loras:`, each with its repository and file. They download with the model, and a run has them all ready.

The recipe's page and the run's **Overview** list them. A request uses one at a time: put its **Path**, a name and a scale in the request's `lora` field, and the **Trigger**, if it has one, in the prompt. The [recipe format](../reference/recipe-format.md#loras) has the fields and an example request.

LoRAs work on nodes that run the engine in a container, so not on a Mac. Whether an engine can apply a LoRA to the model depends on the engine. vLLM-Omni has been tried, and SGLang Diffusion, which uses one LoRA for every request until it is told another: the run's **Overview** says which call does that.

## Mods

A mod is a `run.sh` plus any files it needs, applied inside the container before the engine starts. Use one to patch an engine, add a package or change a config file. **Mods**, under Library, lists them.

1. Press **New mod**. Give it a name, add `run.sh` and any other files, or drop a ZIP of up to 10 MB. A mod must have a `run.sh`. If the name is taken, it asks before replacing that mod.
2. Name it in a recipe: add it under **Mods** in **Customize**, or under `mods:` in the YAML.
3. Deploy. The Preview lists the mods the run will use.

A ZIP is unpacked and saved as the mod, with the name you typed or the ZIP's file name. `run.sh` goes at its top, or inside the one folder that holds everything, which is dropped. It holds at most 500 files and 50 MB unpacked. It is refused, and nothing is saved, if a file path is absolute or climbs out with `..`, if anything in it is a link, an encrypted entry or not a plain file, if a name has a control character or is over 100 characters, if a file starts with a dot (hidden files are not shared between replicas), if a path is both a file and a folder, or if the files fail the checks below. A mod of that name that already exists is replaced only after you confirm. Finder's `__MACOSX` and `.DS_Store` entries are left out. Files are saved without the executable bit, as the editor saves them. The dialog says what was wrong in the language you use.

A mod is found only in your own directory, `~/.config/spark-pulse/custom-mods`, by a plain directory name. Mods are checked before they run. A `run.sh` that would delete the filesystem, format a disk, reboot the machine or shut it down is refused. One that calls `curl`, `wget` or `pip` is allowed, flagged or refused as **Settings → Runs → Mods that download files** says ([Settings](settings.md#runs)).
