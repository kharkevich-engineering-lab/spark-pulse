"""Make the directory an engine reads a LoRA from, inside a run's container.

A recipe's ``loras`` names files as their repositories ship them: one
``<name>.safetensors`` and no config. vLLM and vLLM-Omni take a LoRA as a
directory holding ``adapter_config.json`` and ``adapter_model.safetensors``.
The keys in such a file are already the layout the engine reads, so for each
entry this makes ``<out>/<name>``: a link to the file in the Hugging Face
cache under the second name, and a config read from the file's own header.
Nothing is written into the cache.

It is copied into the container and run there by the container's own Python
(:func:`lifecycle._prepare_loras`), so it imports the standard library only.
``python3 lora_adapters.py <hub> <out> [--link-only] name=owner/repo:file ...``.

``--link-only`` is for an engine that reads the file itself, in whatever
layout it is: the link is made and the file is not opened. There a LoRA of
several files is one entry each, ``name:part=owner/repo:file``, and the link
is ``<out>/<name>/<part>.safetensors``.
"""

import glob
import json
import os
import struct
import sys


def describe(path):
    """Rank and target module names, from the safetensors header."""
    try:
        with open(path, "rb") as f:
            header = json.loads(f.read(struct.unpack("<Q", f.read(8))[0]))
    except (OSError, ValueError, struct.error) as exc:
        raise SystemExit(f"{path}: not a readable safetensors file ({exc})") from exc
    header.pop("__metadata__", None)
    down = {k: v["shape"] for k, v in header.items() if ".lora_A." in k}
    if not down:
        raise SystemExit(
            f"{path}: no lora_A tensors, so this is not a LoRA in the layout the engine reads"
        )
    ranks = {shape[0] for shape in down.values()}
    if len(ranks) != 1:
        raise SystemExit(
            f"{path}: more than one rank ({sorted(ranks)}); one config cannot describe it"
        )
    return ranks.pop(), sorted({k.split(".lora_A.")[0].split(".")[-1] for k in down})


def locate(repo, filename):
    """``filename`` in the revision ``refs/main`` names, else in the newest that has it."""
    try:
        with open(os.path.join(repo, "refs", "main"), encoding="utf-8") as f:
            current = os.path.join(repo, "snapshots", f.read().strip(), filename)
        if os.path.exists(current):
            return current
    except OSError:
        pass
    # The name is the file's, brackets and all, and not a pattern.
    copies = glob.glob(os.path.join(repo, "snapshots", "*", glob.escape(filename)))
    return max(filter(os.path.exists, copies), key=os.path.getmtime, default=None)


def build(entries, hub, out, config=True):
    """Make ``out/<name>`` for every ``name=owner/repo:file`` in ``entries``."""
    for entry in entries:
        name, _, rest = entry.partition("=")
        name, _, part = name.partition(":")
        repo, _, filename = rest.partition(":")
        if not (name and repo and filename):
            raise SystemExit(f"{entry!r} is not name=owner/repo:file")
        found = locate(
            os.path.join(hub, "models--" + repo.replace("/", "--")), filename
        )
        if not found:
            raise SystemExit(
                f"{repo}: {filename} is not in the Hugging Face cache on this node"
            )
        rank, modules = describe(found) if config else (None, [])
        target = os.path.join(out, name)
        os.makedirs(target, exist_ok=True)
        link = os.path.join(target, f"{part or 'adapter_model'}.safetensors")
        if os.path.lexists(link):
            os.remove(link)
        os.symlink(found, link)
        if not config:
            print(f"=====> {link}: {repo}/{filename}")
            continue
        with open(os.path.join(target, "adapter_config.json"), "w") as f:
            # alpha = rank: strength 1.0, which is what a LoRA file with no alpha of its own means.
            json.dump(
                {
                    "peft_type": "LORA",
                    "r": rank,
                    "lora_alpha": rank,
                    "bias": "none",
                    "target_modules": modules,
                },
                f,
            )
        print(
            f"=====> {target}: {repo}/{filename}, rank {rank}, {len(modules)} module names"
        )
    os.chmod(out, 0o755)


if __name__ == "__main__":
    link_only = "--link-only" in sys.argv[3:4]
    build(sys.argv[3 + link_only :], sys.argv[1], sys.argv[2], config=not link_only)
