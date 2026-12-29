"""What a benchmark's result means: the headline, the direction, the change.

Pure functions, so these tests build records by hand. Every behaviour of the
page's numbers that is decided on the server is pinned here: the stated
condition a chat headline is read at, the direction of each figure, a result
that measured nothing, and the change against the previous benchmark.
"""

from __future__ import annotations

import pytest

from spark_pulse.tools import benchmark_figures as figures


def _test(users=1, context=0, prompt=512, reply=128, tps=50.0, ttft=400.0, pp=2000.0):
    return {
        "concurrency": users,
        "context_size": context,
        "prompt_size": prompt,
        "response_size": reply,
        "prefill_phase": False,
        "pp_tps": pp,
        "tg_tps": tps,
        "peak_tps": tps and tps * 1.1,
        "ttft_ms": ttft,
    }


def _record(
    bid="a", results=None, status="completed", started="2026-01-01T00:00:00", **kw
):
    return {
        "benchmark_id": bid,
        "recipe_id": "bundled/q",
        "recipe_name": "Q",
        "status": status,
        "started_at": started,
        "results": results,
        **kw,
    }


GRID = {
    "tests": [
        _test(1, 0, 512, tps=50.0, ttft=300.0),
        _test(4, 0, 512, tps=140.0, ttft=500.0),
        _test(1, 8192, 512, tps=44.0, ttft=2400.0),
        _test(4, 8192, 512, tps=100.0, ttft=4000.0),
    ]
}


class TestChatHeadline:
    def test_it_is_one_user_at_the_smallest_context_not_an_average(self):
        head = figures.headline(GRID)

        # The mean of every test's speed would be 83.5, which is no situation.
        assert head["key"] == "single_user_tps"
        assert head["value"] == 50.0
        assert head["condition"] == {"users": 1, "context_tokens": 512}
        assert head["beside"] == [
            {
                "key": "first_token_seconds",
                "value": 0.3,
                "unit": "s",
                "direction": "lower",
                "group": "wait",
            }
        ]

    def test_the_best_total_speed_says_at_how_many_users(self):
        by_key = {f["key"]: f for f in figures.figures(GRID)}

        assert by_key["best_total_tps"]["value"] == 140.0
        assert by_key["best_total_tps"]["users"] == 4
        assert by_key["first_token_seconds"]["value"] == 0.3
        assert by_key["prefill_tps"]["value"] == 2000.0

    def test_one_number_of_users_has_no_best_total_to_repeat_the_first(self):
        keys = {
            f["key"] for f in figures.figures({"tests": [_test(), _test(context=4096)]})
        }

        assert "best_total_tps" not in keys

    def test_a_grid_without_one_user_is_read_at_its_fewest_and_says_so(self):
        head = figures.headline({"tests": [_test(2, tps=80.0), _test(8, tps=200.0)]})

        assert head["key"] == "base_tps"
        assert head["condition"]["users"] == 2

    def test_a_context_load_phase_is_not_a_measured_reply(self):
        loading = {**_test(tps=1.0, context=4096), "prefill_phase": True}

        head = figures.headline({"tests": [loading, _test(tps=60.0)]})

        assert head["value"] == 60.0

    def test_failed_requests_leave_no_headline(self):
        empty = {"tests": [_test(tps=None, ttft=None, pp=None)]}

        assert figures.headline(empty) is None
        assert figures.figures(empty) == []


class TestStates:
    def test_a_finished_one_with_figures_is_measured(self):
        assert figures.state_of(_record(results=GRID)) == "measured"
        assert figures.usable(_record(results=GRID))

    def test_a_finished_one_without_figures_measured_nothing(self):
        empty = _record(results={"tests": [_test(tps=None)]})

        assert figures.state_of(empty) == "nothing"
        assert not figures.usable(empty)

    def test_an_error_is_failed_with_the_reason(self):
        failed = _record(status="error", results={"error": "HTTP 400: nope"})

        assert figures.state_of(failed) == "failed"
        assert figures.reason_of(failed) == "HTTP 400: nope"

    def test_a_running_one_reports_its_progress(self):
        running = _record(
            status="running", results=None, progress={"done": 3, "total": 12}
        )

        assert figures.state_of(running) == "measuring"
        assert figures.progress_of(running) == {"done": 3, "total": 12}

    def test_progress_beyond_the_total_or_without_one_is_not_reported(self):
        over = _record(status="running", progress={"done": 20, "total": 12})

        assert figures.progress_of(over) == {"done": 12, "total": 12}
        assert figures.progress_of(_record(status="running")) is None
        assert (
            figures.progress_of(
                _record(status="running", progress={"done": 1, "total": 0})
            )
            is None
        )
        # A finished one has no progress to show.
        assert (
            figures.progress_of(_record(results=GRID, progress={"done": 1, "total": 2}))
            is None
        )


class TestDirection:
    @pytest.mark.parametrize(
        ("direction", "percent", "expected"),
        [
            ("higher", 10.0, "better"),
            ("higher", -10.0, "worse"),
            ("lower", 10.0, "worse"),
            ("lower", -10.0, "better"),
            ("higher", 1.0, "same"),
            ("lower", -1.5, "same"),
            ("neutral", 50.0, "neutral"),
        ],
    )
    def test_better_is_better_whatever_the_sign(self, direction, percent, expected):
        assert figures.verdict(direction, percent) == expected

    def test_every_figure_a_kind_lists_is_declared_with_a_direction(self):
        listed = {k for keys in figures.KIND_FIGURES.values() for k in keys}
        listed |= {k for _, beside in figures.HEADLINES.values() for k in beside}
        listed |= {k for k, _ in figures.HEADLINES.values()}

        assert listed <= set(figures.METRICS)
        assert all(
            m["direction"] in {"higher", "lower", "neutral"}
            for m in figures.METRICS.values()
        )

    def test_seconds_and_energy_and_error_rate_are_lower_is_better(self):
        for key in (
            "seconds_per_item",
            "gpu_energy_wh_per_item",
            "word_error_rate",
            "first_token_seconds",
        ):
            assert figures.METRICS[key]["direction"] == "lower"

    def test_what_the_node_drew_is_neither_better_nor_worse(self):
        assert figures.METRICS["gpu_power_mean_w"]["direction"] == "neutral"


class TestOtherKinds:
    def test_a_picture_is_seconds_each_at_its_size(self):
        results = {
            "kind": "image",
            "seconds_per_item": 4.8,
            "megapixels_per_second": 0.218,
            "settings": {"size": "1024x1024", "steps": 4},
            "gpu_power_mean_w": 61.5,
            "samples": 9,
        }

        head = figures.headline(results)

        assert (head["key"], head["value"], head["unit"]) == (
            "seconds_per_item",
            4.8,
            "s",
        )
        assert head["condition"] == {"size": "1024x1024", "steps": 4}
        keys = [f["key"] for f in figures.figures(results)]
        # A raw count is not a figure; the node's power is listed last, grouped.
        assert "samples" not in keys and keys[-1] == "gpu_power_mean_w"

    def test_an_error_rate_is_a_percentage_and_lower_is_better(self):
        results = {
            "kind": "transcription",
            "word_error_rate": 0.0625,
            "compute_seconds_per_audio_second": 0.05,
        }

        wer = next(f for f in figures.figures(results) if f["key"] == "word_error_rate")

        assert (
            wer["value"] == 6.25 and wer["unit"] == "%" and wer["direction"] == "lower"
        )

    def test_a_kind_with_no_figure_for_its_headline_measured_nothing(self):
        assert figures.headline({"kind": "image", "seconds_per_item": None}) is None
        assert figures.headline({"kind": "unheard-of", "seconds_per_item": 1}) is None
        assert figures.headline(None) is None


class TestChange:
    def _chain(self, *speeds, **kw):
        return [
            _record(
                f"b{i}",
                {**{"tests": [_test(tps=s)]}, "engine": "vllm", "node_count": 1},
                started=f"2026-01-0{i + 1}T00:00:00",
                **kw,
            )
            for i, s in enumerate(speeds)
        ]

    def test_it_is_against_the_previous_benchmark_of_the_same_setup(self):
        shown = {
            r["benchmark_id"]: r["view"]
            for r in figures.present(self._chain(50.0, 54.0))
        }

        assert shown["b0"]["change"] is None
        change = shown["b1"]["change"]
        assert change["previous_id"] == "b0"
        assert (change["percent"], change["verdict"]) == (8.0, "better")

    def test_a_different_engine_node_count_or_settings_is_not_the_previous(self):
        base = self._chain(50.0)[0]
        other_engine = _record(
            "e",
            {**GRID, "engine": "sglang", "node_count": 1},
            started="2026-02-01T00:00:00",
        )
        other_nodes = _record(
            "n",
            {**GRID, "engine": "vllm", "node_count": 2},
            started="2026-02-02T00:00:00",
        )
        other_grid = _record(
            "g",
            {**GRID, "engine": "vllm", "node_count": 1},
            started="2026-02-03T00:00:00",
        )

        shown = {
            r["benchmark_id"]: r["view"]
            for r in figures.present([base, other_engine, other_nodes, other_grid])
        }

        assert all(shown[i]["change"] is None for i in ("e", "n", "g"))

    def test_two_old_records_of_different_models_are_not_each_others_previous(self):
        """No recipe id is not one shared setup: the model tells them apart."""

        def old(bid, model, tps, day):
            return _record(
                bid,
                {"tests": [_test(tps=tps)], "model": model, "engine": "vllm"},
                started=f"2026-01-0{day}T00:00:00",
                recipe_id="",
            )

        shown = {
            r["benchmark_id"]: r["view"]
            for r in figures.present(
                [
                    old("a", "org/Big-27B", 30.0, 1),
                    old("b", "org/Small-4B", 90.0, 2),
                    old("c", "org/Big-27B", 33.0, 3),
                ]
            )
        }

        assert shown["b"]["change"] is None
        assert shown["c"]["change"]["previous_id"] == "a"

    def test_a_record_with_no_recipe_and_no_model_has_nothing_to_be_compared_by(self):
        nameless = [
            _record(
                bid,
                {"tests": [_test(tps=tps)], "engine": "vllm"},
                started=f"2026-01-0{day}T00:00:00",
                recipe_id="",
            )
            for bid, tps, day in (("a", 30.0, 1), ("b", 60.0, 2))
        ]

        shown = {r["benchmark_id"]: r["view"] for r in figures.present(nameless)}

        assert shown["a"]["state"] == shown["b"]["state"] == "measured"
        assert shown["b"]["change"] is None

    def test_one_that_measured_nothing_is_never_the_previous(self):
        first, last = self._chain(50.0, 60.0)
        nothing = _record(
            "x",
            {"tests": [_test(tps=None)], "engine": "vllm", "node_count": 1},
            started="2026-01-05T00:00:00",
        )

        shown = {
            r["benchmark_id"]: r["view"]
            for r in figures.present([first, nothing, last])
        }

        assert shown["x"]["state"] == "nothing" and shown["x"]["headline"] is None
        assert shown["b1"]["change"]["previous_id"] == "b0"

    def test_a_small_move_is_the_same_and_a_lower_is_better_figure_goes_down_well(self):
        slow, fast = (
            _record(
                "s",
                {"kind": "image", "seconds_per_item": 5.0, "settings": {}},
                started="2026-01-01T00:00:00",
            ),
            _record(
                "f",
                {"kind": "image", "seconds_per_item": 4.0, "settings": {}},
                started="2026-01-02T00:00:00",
            ),
        )

        change = {
            r["benchmark_id"]: r["view"]["change"]
            for r in figures.present([slow, fast])
        }["f"]

        assert (change["percent"], change["verdict"]) == (-20.0, "better")


class TestSeriesAndTable:
    def test_two_curves_each_change_one_thing(self):
        curves = figures.series(GRID)

        assert [p["users"] for p in curves["by_users"]] == [1, 4]
        assert curves["by_users"][1]["total_tps"] == 140.0
        # No per-request mean was kept, so a user's own speed is the total over users.
        assert curves["by_users"][1]["per_user_tps"] == 35.0
        assert [p["context_tokens"] for p in curves["by_context"]] == [512, 8704]
        assert curves["by_context"][1]["first_token_seconds"] == 2.4

    def test_a_per_request_mean_the_report_kept_is_used(self):
        results = {
            **GRID,
            "raw": {
                "benchmarks": [
                    {"tg_req_throughput": {"mean": m}} for m in (50.0, 41.0, 44.0, 30.0)
                ]
            },
        }

        assert figures.series(results)["by_users"][1]["per_user_tps"] == 41.0

    def test_a_curve_of_one_point_is_left_out(self):
        assert figures.series({"tests": [_test()]}) == {}
        assert figures.series(None) == {}

    def test_the_table_has_seconds_and_the_whole_prompt(self):
        row = figures.table_rows(GRID)[2]

        assert row["context_tokens"] == 8704 and row["users"] == 1
        assert row["first_token_seconds"] == 2.4


class TestCompare:
    def _runs(self):
        a = _record("a", {**GRID, "engine": "vllm", "node_count": 1})
        slower = {
            "tests": [
                _test(1, 0, 512, tps=40.0, ttft=420.0),
                _test(4, 0, 512, tps=150.0, ttft=500.0),
                _test(1, 8192, 512),
                _test(4, 8192, 512),
            ]
        }
        b = _record("b", {**slower, "engine": "sglang", "node_count": 2})
        return {"a": a, "b": b}

    def test_better_is_better_and_the_base_has_no_change(self):
        out = figures.compare(self._runs())
        by_key = {f["key"]: f for g in out["groups"] for f in g["figures"]}

        assert out["base"] == "a"
        assert by_key["single_user_tps"]["values"]["a"]["verdict"] is None
        assert by_key["single_user_tps"]["values"]["b"] == {
            "value": 40.0,
            "percent": -20.0,
            "verdict": "worse",
        }
        # More seconds to the first word is worse although the number went up.
        assert by_key["first_token_seconds"]["values"]["b"]["verdict"] == "worse"
        assert by_key["best_total_tps"]["values"]["b"]["verdict"] == "better"

    def test_figures_are_grouped_in_a_fixed_order(self):
        groups = [g["group"] for g in figures.compare(self._runs())["groups"]]

        assert groups == sorted(groups, key=figures.GROUPS.index)

    def test_it_says_what_the_runs_asked_for_differently(self):
        diff = {
            d["key"]: d["values"]
            for d in figures.compare(self._runs())["settings_diff"]
        }

        assert diff["engine"] == {"a": "vllm", "b": "sglang"}
        assert diff["nodes"] == {"a": 1, "b": 2}
        assert "users" not in diff

    def test_a_figure_only_one_run_has_is_not_compared(self):
        runs = self._runs()
        runs["b"]["results"]["gpu_power_mean_w"] = 55.0
        runs["a"]["results"]["gpu_energy_wh_per_item"] = 0.1

        keys = {f["key"] for g in figures.compare(runs)["groups"] for f in g["figures"]}

        assert "gpu_power_mean_w" not in keys and "gpu_energy_wh_per_item" not in keys

    def test_a_neutral_figure_is_listed_without_a_verdict(self):
        runs = self._runs()
        for r, w in zip(runs.values(), (60.0, 80.0)):
            r["results"]["gpu_power_mean_w"] = w

        power = next(
            f
            for g in figures.compare(runs)["groups"]
            for f in g["figures"]
            if f["key"] == "gpu_power_mean_w"
        )

        assert power["values"]["b"]["verdict"] == "neutral"
        assert power["values"]["b"]["percent"] == 33.3

    def test_an_unknown_base_is_refused_not_replaced(self):
        with pytest.raises(ValueError, match="nope"):
            figures.compare(self._runs(), base_id="nope")
        assert figures.compare(self._runs())["base"] == "a"
        assert figures.compare(self._runs(), base_id="b")["base"] == "b"


class TestDetail:
    def test_it_carries_the_settings_the_curves_and_the_table(self):
        record = _record("a", {**GRID, "engine": "vllm", "node_count": 1})

        shown = figures.detail(record, [record])

        view = shown["view"]
        assert view["settings"] == {
            "users": [1, 4],
            "context_tokens": [512, 8704],
            "reply_tokens": [128],
        }
        assert set(view["series"]) == {"by_users", "by_context"}
        assert len(view["tests"]) == 4
        assert view["engine"] == "vllm" and view["nodes"] == 1

    def test_one_that_finished_between_the_two_reads_is_shown_whole(self):
        done = _record("a", GRID)
        running = {**done, "status": "running", "completed_at": None, "results": None}

        assert figures.detail(running, [done]) == figures.detail(done, [done])
        assert len(figures.detail(running, [done])["view"]["tests"]) == 4

    def test_one_that_measured_nothing_has_no_curves(self):
        record = _record("a", {"tests": [_test(tps=None)]})

        view = figures.detail(record, [record])["view"]

        assert view["state"] == "nothing" and view["series"] == {}

    def test_run_facts_come_from_the_run_and_leave_out_what_it_does_not_say(self):
        assert figures.run_facts({"engine": "vllm", "node_count": 2}) == {
            "engine": "vllm",
            "node_count": 2,
        }
        assert figures.run_facts({"engine": "vllm", "nodes": ["a", "b", "c"]}) == {
            "engine": "vllm",
            "node_count": 3,
        }
        assert figures.run_facts({}) == {}
        assert figures.run_facts(None) == {}


class TestTheNoiseThreshold:
    """One threshold for the list, a benchmark's page and the comparison."""

    def test_a_move_under_three_percent_is_the_same_whichever_way_better_lies(self):
        assert figures.SAME_WITHIN_PERCENT == 3.0
        for direction in (figures.HIGHER, figures.LOWER):
            assert figures.verdict(direction, 2.9) == "same"
            assert figures.verdict(direction, -2.9) == "same"

    def test_three_percent_is_a_move(self):
        assert figures.verdict(figures.HIGHER, 3.0) == "better"
        assert figures.verdict(figures.LOWER, 3.0) == "worse"
