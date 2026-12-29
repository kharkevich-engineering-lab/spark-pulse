"""What a benchmark's result means: its figures, their direction and their change.

Pure functions over a stored record, shared by the real module, its simulation
twin and the router, so the page, the REST API and MCP read one answer. Nothing
here touches the store or the network, and nothing is written back: the figures
are derived from what the driver stored every time a record is read, so a result
from before they existed reads the same as one made today.

Three decisions live here and nowhere else.

**A headline is a stated condition, not an average.** A chat benchmark measures
a grid (users x context sizes); the mean of the grid is a number that belongs to
no situation. The headline is one user at the smallest context measured, the best
total speed over all users and at how many that was, and the first-token time at
that same one-user condition.

**Direction is declared once.** `METRICS` says for each figure whether higher or
lower is better, or neither. A comparison colours by it, so more seconds is red
and more tokens a second is green, and a figure that is not better or worse (the
power a node drew) is not coloured at all.

**A benchmark that measured nothing is not a result.** A record with no usable
headline figure is `nothing`, whatever its status said: it is never the newest
result of its recipe and never the previous one something is compared with.
"""

from __future__ import annotations

import json
from typing import Any, Iterable

HIGHER = "higher"
LOWER = "lower"
NEUTRAL = "neutral"

#: Figure groups, in the order a comparison and a detail page list them.
GROUPS = ("speed", "wait", "quality", "node")


def _m(unit: str, direction: str, group: str) -> dict[str, str]:
    return {"unit": unit, "direction": direction, "group": group}


#: Every figure a benchmark can show: its unit, whether more is better, and the
#: group it is listed under. A key not named here is never shown as a figure and
#: never compared, which is how a raw count (samples, requests) stays out of a
#: comparison. The words for each key are in the console's i18n files.
METRICS: dict[str, dict[str, str]] = {
    # Chat, derived from the per-test table.
    "single_user_tps": _m("tok/s", HIGHER, "speed"),
    "base_tps": _m("tok/s", HIGHER, "speed"),
    "best_total_tps": _m("tok/s", HIGHER, "speed"),
    "prefill_tps": _m("tok/s", HIGHER, "speed"),
    "first_token_seconds": _m("s", LOWER, "wait"),
    # Pictures, clips and the audio kinds.
    "seconds_per_item": _m("s", LOWER, "speed"),
    "items_per_minute": _m("/min", HIGHER, "speed"),
    "megapixels_per_second": _m("MP/s", HIGHER, "speed"),
    "seconds_per_step": _m("s", LOWER, "speed"),
    "compute_seconds_per_clip_second": _m("s", LOWER, "speed"),
    "frames_per_second": _m("fps", HIGHER, "speed"),
    "compute_seconds_per_audio_second": _m("s", LOWER, "speed"),
    "first_audio_seconds": _m("s", LOWER, "wait"),
    "warmup_seconds": _m("s", LOWER, "wait"),
    # Embeddings.
    "texts_per_second": _m("texts/s", HIGHER, "speed"),
    "requests_per_second": _m("req/s", HIGHER, "speed"),
    "tokens_per_second": _m("tok/s", HIGHER, "speed"),
    "seconds_per_request": _m("s", LOWER, "speed"),
    # Quality: what the answers were worth.
    "word_error_rate": _m("%", LOWER, "quality"),
    "accuracy": _m("%", HIGHER, "quality"),
    "accuracy_choice": _m("%", HIGHER, "quality"),
    "accuracy_noul": _m("%", HIGHER, "quality"),
    "accuracy_score": _m("%", HIGHER, "quality"),
    "brier": _m("", LOWER, "quality"),
    "brier_calibrated": _m("", LOWER, "quality"),
    "ece": _m("", LOWER, "quality"),
    "ece_calibrated": _m("", LOWER, "quality"),
    "question_seconds_p95": _m("s", LOWER, "wait"),
    "batch_seconds_p50": _m("s", LOWER, "wait"),
    "batch_seconds_p95": _m("s", LOWER, "wait"),
    # What the node did while it measured.
    "gpu_energy_wh_per_item": _m("Wh", LOWER, "node"),
    "gpu_power_mean_w": _m("W", NEUTRAL, "node"),
    "gpu_utilization_mean": _m("%", NEUTRAL, "node"),
    "node_memory_peak_gb": _m("GB", LOWER, "node"),
    "node_memory_rise_gb": _m("GB", LOWER, "node"),
    "gpu_memory_peak_gb": _m("GB", LOWER, "node"),
    "ready_seconds": _m("s", LOWER, "node"),
}

#: A change smaller than this, in percent, is noise: two runs of one setup differ
#: by a few percent without anything having changed. One threshold for the list,
#: the benchmark's page and the comparison, beside the directions it applies to.
SAME_WITHIN_PERCENT = 3.0

#: Figures kept as a share (0.0625) and shown as a percentage.
SHARES = frozenset(
    {
        "word_error_rate",
        "accuracy",
        "accuracy_choice",
        "accuracy_noul",
        "accuracy_score",
    }
)

#: Per kind: the figure that is the result, and what goes beside it.
HEADLINES: dict[str, tuple[str, tuple[str, ...]]] = {
    "image": ("seconds_per_item", ("megapixels_per_second",)),
    "video": ("seconds_per_item", ("compute_seconds_per_clip_second",)),
    "embedding": ("texts_per_second", ("tokens_per_second",)),
    "speech": ("compute_seconds_per_audio_second", ("first_audio_seconds",)),
    "transcription": ("compute_seconds_per_audio_second", ("word_error_rate",)),
    "music": ("compute_seconds_per_audio_second", ("seconds_per_item",)),
    "decision": ("accuracy", ("seconds_per_item",)),
}

#: Which figures a kind lists, in order. A key that is absent from the result
#: is left out, so a kind lists only what it measured.
KIND_FIGURES: dict[str, tuple[str, ...]] = {
    "chat": (
        "single_user_tps",
        "base_tps",
        "best_total_tps",
        "prefill_tps",
        "first_token_seconds",
    ),
    "image": (
        "seconds_per_item",
        "items_per_minute",
        "megapixels_per_second",
        "seconds_per_step",
        "warmup_seconds",
    ),
    "video": (
        "seconds_per_item",
        "compute_seconds_per_clip_second",
        "frames_per_second",
        "seconds_per_step",
        "warmup_seconds",
    ),
    "embedding": (
        "texts_per_second",
        "requests_per_second",
        "tokens_per_second",
        "seconds_per_request",
        "warmup_seconds",
    ),
    "speech": (
        "compute_seconds_per_audio_second",
        "seconds_per_item",
        "first_audio_seconds",
        "items_per_minute",
        "warmup_seconds",
    ),
    "transcription": (
        "compute_seconds_per_audio_second",
        "word_error_rate",
        "seconds_per_item",
        "items_per_minute",
        "warmup_seconds",
    ),
    "music": (
        "compute_seconds_per_audio_second",
        "seconds_per_item",
        "warmup_seconds",
    ),
    "decision": (
        "accuracy",
        "accuracy_choice",
        "accuracy_noul",
        "accuracy_score",
        "brier",
        "brier_calibrated",
        "ece",
        "ece_calibrated",
        "seconds_per_item",
        "question_seconds_p95",
        "batch_seconds_p50",
        "batch_seconds_p95",
    ),
}

_NODE_FIGURES = (
    "gpu_energy_wh_per_item",
    "gpu_power_mean_w",
    "gpu_utilization_mean",
    "node_memory_peak_gb",
    "node_memory_rise_gb",
    "gpu_memory_peak_gb",
    "ready_seconds",
)


def kind_of(results: dict | None) -> str:
    """The kind a result measured. Results from before a kind was named are chat."""
    kind = (results or {}).get("kind")
    return str(kind) if kind else "chat"


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _generation_tests(results: dict) -> list[dict]:
    """The chat tests that measured a reply, not a context being loaded."""
    tests = [t for t in results.get("tests") or [] if isinstance(t, dict)]
    return [t for t in tests if not t.get("prefill_phase")] or tests


def _prompt_tokens(test: dict) -> int:
    return int(test.get("context_size") or 0) + int(test.get("prompt_size") or 0)


def chat_condition(results: dict) -> dict[str, Any] | None:
    """The one condition a chat headline is read at, or ``None`` with no figures.

    The fewest users measured (one, unless the grid left it out), at the
    smallest prompt measured for them, among the tests that produced a speed.
    """
    usable = [
        t for t in _generation_tests(results) if _num(t.get("tg_tps")) is not None
    ]
    if not usable:
        return None
    users = min(int(t.get("concurrency") or 1) for t in usable)
    at_users = [t for t in usable if int(t.get("concurrency") or 1) == users]
    base = min(at_users, key=_prompt_tokens)
    return {"users": users, "context_tokens": _prompt_tokens(base), "test": base}


def chat_figures(results: dict) -> dict[str, Any]:
    """The chat headline figures, by key, read off the stored per-test table.

    ``single_user_tps`` is the generation speed at one user and the smallest
    prompt; ``base_tps`` stands in for it when no test ran a single user.
    ``best_total_tps`` is the best total speed over the users measured at that
    same prompt, with ``best_total_users`` saying how many; it is left out when
    only one number of users was measured, which would repeat the first.
    ``first_token_seconds`` is read at the same condition as the speed.
    """
    found = chat_condition(results)
    if found is None:
        return {}
    base = found["test"]
    out: dict[str, Any] = {}
    speed = _num(base.get("tg_tps"))
    out["single_user_tps" if found["users"] == 1 else "base_tps"] = speed
    first = _num(base.get("ttft_ms"))
    out["first_token_seconds"] = first / 1000 if first is not None else None
    out["prefill_tps"] = _num(base.get("pp_tps"))
    same_prompt = [
        t
        for t in _generation_tests(results)
        if _prompt_tokens(t) == found["context_tokens"]
        and _num(t.get("tg_tps")) is not None
    ]
    if len({int(t.get("concurrency") or 1) for t in same_prompt}) > 1:
        best = max(same_prompt, key=lambda t: float(t["tg_tps"]))
        out["best_total_tps"] = float(best["tg_tps"])
        out["best_total_users"] = int(best.get("concurrency") or 1)
    return out


def _figure_value(key: str, value: float) -> float:
    """A share is shown as a percentage; every other figure as it is."""
    if key in SHARES:
        return round(value * 100, 2)
    return round(value, 4) if abs(value) < 1000 else round(value, 1)


def _values(results: dict, kind: str) -> dict[str, Any]:
    """Every figure of ``results`` by key: derived for chat, stored otherwise."""
    if kind == "chat":
        values = chat_figures(results)
    else:
        values = {}
    for key in (*KIND_FIGURES.get(kind, ()), *_NODE_FIGURES):
        if key not in values and key in results:
            values[key] = results.get(key)
    return values


def figures(results: dict | None, kind: str | None = None) -> list[dict[str, Any]]:
    """The figures of a result worth showing, each with its unit and direction.

    Only a number that was measured: a figure the engine or the node did not
    give is absent, never zero. The order is the group order of `GROUPS`, then
    the kind's own order.
    """
    if not isinstance(results, dict):
        return []
    kind = kind or kind_of(results)
    values = _values(results, kind)
    order = (*KIND_FIGURES.get(kind, ()), *_NODE_FIGURES)
    listed: list[dict[str, Any]] = []
    for key in order:
        number = _num(values.get(key))
        meta = METRICS.get(key)
        if number is None or meta is None:
            continue
        figure = {"key": key, "value": _figure_value(key, number), **meta}
        if key == "best_total_tps" and values.get("best_total_users"):
            figure["users"] = values["best_total_users"]
        listed.append(figure)
    listed.sort(key=lambda f: GROUPS.index(f["group"]))
    return listed


def headline(results: dict | None, kind: str | None = None) -> dict[str, Any] | None:
    """The result in one figure, the figures beside it and the condition it holds at.

    ``None`` when the record measured nothing: no figure the kind's headline is
    made of. That is the one test of "was there a result".

    A chat record from before the test table was kept (a single stored
    throughput and no ``tests``) has no condition to read a figure at, so it
    reads as measuring nothing. That is accepted: guessing a condition for it
    would put an average back that the page exists to avoid. Nothing is
    rewritten; the record stays in the store.
    """
    if not isinstance(results, dict):
        return None
    kind = kind or kind_of(results)
    values = _values(results, kind)
    if kind == "chat":
        found = chat_condition(results)
        if found is None:
            return None
        key = "single_user_tps" if found["users"] == 1 else "base_tps"
        beside: tuple[str, ...] = ("first_token_seconds",)
        condition: dict[str, Any] = {
            "users": found["users"],
            "context_tokens": found["context_tokens"],
        }
    else:
        if kind not in HEADLINES:
            return None
        key, beside = HEADLINES[kind]
        settings = results.get("settings") or {}
        condition = {
            k: settings[k]
            for k in ("size", "steps", "batch_size", "seconds", "language", "api")
            if settings.get(k) is not None
        }
        if kind == "video":
            condition.update(
                {
                    k: results[k]
                    for k in ("clip_size", "clip_seconds")
                    if results.get(k) is not None
                }
            )
    number = _num(values.get(key))
    if number is None:
        return None
    meta = METRICS[key]

    def one(name: str) -> dict[str, Any] | None:
        value = _num(values.get(name))
        if value is None or name not in METRICS:
            return None
        return {"key": name, "value": _figure_value(name, value), **METRICS[name]}

    return {
        "key": key,
        "value": _figure_value(key, number),
        **meta,
        "beside": [f for f in map(one, beside) if f],
        "condition": condition,
    }


def series(results: dict | None) -> dict[str, list[dict[str, Any]]]:
    """The two chat curves: speed against users, first-token time against prompt.

    Users are read at the smallest prompt, the prompt lengths at the fewest
    users, so each curve changes one thing. Per-user speed is the report's own
    per-request mean when it kept one, else the total over the users. Empty for
    a result with no table, and any curve with a single point is left out: a
    line needs two.
    """
    if not isinstance(results, dict):
        return {}
    found = chat_condition(results)
    if found is None:
        return {}
    usable = [
        t for t in _generation_tests(results) if _num(t.get("tg_tps")) is not None
    ]
    raw = [
        e
        for e in (results.get("raw") or {}).get("benchmarks") or []
        if isinstance(e, dict)
    ]
    kept = [e for e in raw if not e.get("is_context_prefill_phase")] or raw
    generation = _generation_tests(results)
    per_request: dict[int, float] = {}
    if len(kept) == len(generation):
        for test, entry in zip(generation, kept):
            stat = entry.get("tg_req_throughput")
            mean = stat.get("mean") if isinstance(stat, dict) else None
            if isinstance(mean, (int, float)):
                per_request[id(test)] = float(mean)

    users_curve = []
    for test in sorted(
        (t for t in usable if _prompt_tokens(t) == found["context_tokens"]),
        key=lambda t: int(t.get("concurrency") or 1),
    ):
        users = int(test.get("concurrency") or 1)
        total = float(test["tg_tps"])
        users_curve.append(
            {
                "users": users,
                "total_tps": round(total, 2),
                "per_user_tps": round(per_request.get(id(test), total / users), 2),
            }
        )
    context_curve = []
    for test in sorted(
        (
            t
            for t in usable
            if int(t.get("concurrency") or 1) == found["users"]
            and _num(t.get("ttft_ms")) is not None
        ),
        key=_prompt_tokens,
    ):
        context_curve.append(
            {
                "context_tokens": _prompt_tokens(test),
                "first_token_seconds": round(float(test["ttft_ms"]) / 1000, 3),
            }
        )
    out: dict[str, list[dict[str, Any]]] = {}
    if len(users_curve) > 1:
        out["by_users"] = users_curve
    if len(context_curve) > 1:
        out["by_context"] = context_curve
    return out


def table_rows(results: dict | None) -> list[dict[str, Any]]:
    """The chat test table with seconds, not milliseconds, and the prompt length."""
    if not isinstance(results, dict):
        return []
    rows = []
    for test in _generation_tests(results):
        first = _num(test.get("ttft_ms"))
        rows.append(
            {
                "users": int(test.get("concurrency") or 1),
                "context_tokens": _prompt_tokens(test),
                "reply_tokens": test.get("response_size"),
                "prefill_tps": _num(test.get("pp_tps")),
                "total_tps": _num(test.get("tg_tps")),
                "peak_tps": _num(test.get("peak_tps")),
                "first_token_seconds": first / 1000 if first is not None else None,
            }
        )
    return rows


def run_facts(deployment: dict | None) -> dict[str, Any]:
    """What the run was when it was measured: its engine and how many nodes.

    Kept on the result, because the run can be stopped and gone by the time
    the result is read.
    """
    deployment = deployment or {}
    facts: dict[str, Any] = {}
    engine = str(deployment.get("engine") or "")
    if engine:
        facts["engine"] = engine
    count = deployment.get("node_count")
    if not isinstance(count, int) or count < 1:
        nodes = deployment.get("nodes") or []
        count = len(nodes) if isinstance(nodes, list) and nodes else None
    if count:
        facts["node_count"] = count
    return facts


def settings_of(record: dict) -> dict[str, Any]:
    """What a benchmark asked for, flat, in the words a comparison names it by.

    Chat reads it off the tests so an old record has it too; the other kinds
    kept their own ``settings``. The prompt text is left out: it is long and
    never what two runs differ by on purpose.
    """
    results = record.get("results") or {}
    kind = kind_of(results)
    if kind == "chat":
        tests = _generation_tests(results)
        if not tests:
            return {}
        return {
            "users": sorted({int(t.get("concurrency") or 1) for t in tests}),
            "context_tokens": sorted({_prompt_tokens(t) for t in tests}),
            "reply_tokens": sorted(
                {int(t["response_size"]) for t in tests if t.get("response_size")}
            ),
        }
    settings = results.get("settings")
    return dict(settings) if isinstance(settings, dict) else {}


def settings_key(record: dict) -> str:
    """The settings as text, so two benchmarks of one setup have the same key."""
    return json.dumps(settings_of(record), sort_keys=True, default=str)


def state_of(record: dict) -> str:
    """``measuring``, ``failed``, ``nothing`` or ``measured``: what a row says it is."""
    status = str(record.get("status") or "")
    if status in ("running", "queued", "pending"):
        return "measuring"
    results = record.get("results")
    if status == "error":
        return "failed"
    if status == "completed" and headline(results, kind_of(results)) is not None:
        return "measured"
    return "nothing"


def usable(record: dict) -> bool:
    """Whether the record is a result: it finished and measured something."""
    return state_of(record) == "measured"


def reason_of(record: dict) -> str | None:
    """Why a benchmark ended without a result, in the engine's or tool's words."""
    state = state_of(record)
    results = record.get("results") or {}
    if state == "failed":
        return str(results.get("error") or "") or None
    return None


def progress_of(record: dict) -> dict[str, Any] | None:
    """How far a running benchmark is: requests answered of those planned."""
    progress = record.get("progress")
    if state_of(record) != "measuring" or not isinstance(progress, dict):
        return None
    done, total = progress.get("done"), progress.get("total")
    if not isinstance(done, int) or not isinstance(total, int) or total < 1:
        return None
    return {"done": min(done, total), "total": total}


def comparable_key(record: dict) -> tuple[Any, ...] | None:
    """What two benchmarks must share for one to be 'the previous' of the other.

    The model is part of it, so two old records with no recipe id cannot be
    taken for one another when they measured different models. A record that
    names neither a recipe nor a model has nothing to be compared by: ``None``.
    """
    results = record.get("results") or {}
    recipe = record.get("recipe_id") or ""
    model = results.get("model") or ""
    if not recipe and not model:
        return None
    return (
        recipe,
        model,
        results.get("engine") or "",
        results.get("node_count"),
        settings_key(record),
    )


def change(current: dict, previous: dict) -> dict[str, Any] | None:
    """How the headline moved from ``previous`` to ``current``, judged by direction."""
    now = headline(current.get("results"))
    before = headline(previous.get("results"))
    if now is None or before is None or now["key"] != before["key"]:
        return None
    if not before["value"]:
        return None
    pct = (now["value"] - before["value"]) / abs(before["value"]) * 100
    return {
        "previous_id": previous.get("benchmark_id"),
        "previous_at": previous.get("started_at"),
        "key": now["key"],
        "group": now["group"],
        "percent": round(pct, 1),
        "verdict": verdict(now["direction"], pct),
    }


def verdict(direction: str, percent: float) -> str:
    """``better``, ``worse`` or ``same`` for a move of ``percent`` in a figure."""
    if direction == NEUTRAL:
        return "neutral"
    if abs(percent) < SAME_WITHIN_PERCENT:
        return "same"
    return "better" if (percent > 0) == (direction == HIGHER) else "worse"


def present(records: Iterable[dict]) -> list[dict]:
    """The records with a ``view`` each: what a page needs and the server decides.

    The view has the kind, what the run was (engine, nodes), whether the
    benchmark is measuring, failed, measured nothing or measured, the headline
    and figures, the progress of a running one, and the change against the
    previous benchmark of the same recipe, engine, node count and settings.
    The records themselves are returned as stored.
    """
    ordered = sorted(records, key=lambda r: str(r.get("started_at") or ""))
    last: dict[tuple[Any, ...], dict] = {}
    views: dict[str, dict[str, Any]] = {}
    for record in ordered:
        results = record.get("results") or {}
        kind = kind_of(results)
        state = state_of(record)
        view: dict[str, Any] = {
            "kind": kind,
            "state": state,
            "engine": results.get("engine") or None,
            "nodes": results.get("node_count"),
            "model": results.get("model") or None,
        }
        if state == "measured":
            view["headline"] = headline(results, kind)
            view["figures"] = figures(results, kind)
            key = comparable_key(record)
            previous = last.get(key) if key is not None else None
            view["change"] = change(record, previous) if previous else None
            if key is not None:
                last[key] = record
        else:
            view["headline"] = None
            view["figures"] = []
            view["change"] = None
        view["reason"] = reason_of(record)
        view["progress"] = progress_of(record)
        views[str(record.get("benchmark_id"))] = view
    return [{**r, "view": views[str(r.get("benchmark_id"))]} for r in records]


def detail(record: dict, all_records: Iterable[dict]) -> dict:
    """One record with its view and the extras a detail page reads.

    The list view's fields, and the settings, the charts and the test table.
    Looks the record up among ``all_records`` so its change is the one the
    list shows. Everything is read from that one copy: a benchmark can finish
    after ``record`` was read, and a view made of both would say measured and
    have no tests, for good, since a page stops asking once it is measured.
    """
    shown = present([*all_records])
    me = next(
        (r for r in shown if r.get("benchmark_id") == record.get("benchmark_id")),
        None,
    )
    if me is None:
        me = present([record])[0]
    results = me.get("results") or {}
    me["view"] = {
        **me["view"],
        "settings": settings_of(me),
        "series": series(results) if me["view"]["state"] == "measured" else {},
        "tests": table_rows(results) if kind_of(results) == "chat" else [],
    }
    return me


def compare(runs: dict[str, dict], base_id: str | None = None) -> dict[str, Any]:
    """The figures of ``runs`` set side by side, against one of them.

    ``runs`` is keyed by benchmark id, all of one kind. Only a figure at least
    two of them have is listed, grouped, with each run's value and its change
    from the base: the percentage and a verdict by the figure's direction, so
    better reads the same whatever the sign. ``settings_diff`` names what the
    runs asked for differently, the engine and the nodes included, since a
    figure is only comparable where they match.
    """
    ids = list(runs)
    if base_id is not None and base_id not in runs:
        raise ValueError(f"base_id {base_id} is not one of the benchmarks compared")
    base = base_id or ids[0]
    shown = {rid: figures(r.get("results")) for rid, r in runs.items()}
    keys: list[str] = []
    for listed in shown.values():
        for figure in listed:
            if figure["key"] not in keys:
                keys.append(figure["key"])
    keys.sort(key=lambda k: GROUPS.index(METRICS[k]["group"]))
    by_group: dict[str, list[dict[str, Any]]] = {}
    for key in keys:
        found = {
            rid: next((f["value"] for f in listed if f["key"] == key), None)
            for rid, listed in shown.items()
        }
        if sum(v is not None for v in found.values()) < 2:
            continue
        meta = METRICS[key]
        values: dict[str, dict[str, Any]] = {}
        for rid, value in found.items():
            entry: dict[str, Any] = {"value": value, "percent": None, "verdict": None}
            start = found[base]
            if rid != base and value is not None and start:
                pct = (value - start) / abs(start) * 100
                entry["percent"] = round(pct, 1)
                entry["verdict"] = verdict(meta["direction"], pct)
            values[rid] = entry
        by_group.setdefault(meta["group"], []).append(
            {"key": key, **meta, "values": values}
        )
    asked = {rid: settings_of(r) for rid, r in runs.items()}
    asked_for = {
        rid: {
            **asked[rid],
            "engine": (r.get("results") or {}).get("engine"),
            "nodes": (r.get("results") or {}).get("node_count"),
        }
        for rid, r in runs.items()
    }
    differing = []
    for setting in dict.fromkeys(k for s in asked_for.values() for k in s):
        seen = {rid: s.get(setting) for rid, s in asked_for.items()}
        if len({json.dumps(v, sort_keys=True, default=str) for v in seen.values()}) > 1:
            differing.append({"key": setting, "values": seen})
    return {
        "base": base,
        "groups": [
            {"group": g, "figures": by_group[g]} for g in GROUPS if g in by_group
        ],
        "settings_diff": differing,
    }
