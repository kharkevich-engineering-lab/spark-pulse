"""The real llama-benchy, against a stub OpenAI server.

``tests/test_tools_benchmarking.py`` hands ``_summarize_benchy`` the report a
fake wrote. If llama-benchy renames a flag, changes a report field or starts
needing something its release notes did not mention, that suite stays green and
the Benchmarks page says "no result". This one runs the tool the
``benchmarking`` extra installs, with the argv the product builds, against
``tests/openai_stub.py``, and reads the report with the product's own summary.

It needs the extra, and two downloads llama-benchy makes itself (the tokenizer
from the Hugging Face hub and the text it builds prompts from), so it runs in
the job that installs the extra and has network (``SPARK_PULSE_NETWORK_TESTS=1``);
elsewhere it skips. ``SPARK_PULSE_REQUIRE_BENCHY=1`` makes a missing extra a
failure rather than a skip.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess

import pytest

from tests import openai_stub

if importlib.util.find_spec("llama_benchy") is None:
    if os.environ.get("SPARK_PULSE_REQUIRE_BENCHY"):
        pytest.fail(
            "SPARK_PULSE_REQUIRE_BENCHY is set but llama-benchy is not installed"
        )
    pytest.skip("the benchmarking extra is not installed", allow_module_level=True)

pytestmark = pytest.mark.skipif(
    not os.environ.get("SPARK_PULSE_NETWORK_TESTS"),
    reason="llama-benchy downloads its tokenizer and text; SPARK_PULSE_NETWORK_TESTS=1",
)


def test_the_product_argv_runs_llama_benchy_and_its_report_is_read(tmp_path):
    from spark_pulse.tools.benchmark_figures import headline
    from spark_pulse.tools.benchmarking import _benchy_command, _summarize_benchy

    server, base_url = openai_stub.serve()
    out = tmp_path / "result.json"
    try:
        command = _benchy_command(
            base_url,
            str(out),
            {
                "model": openai_stub.MODEL,
                "tokenizer": "gpt2",
                "runs": 1,
                "pp": [32],
                "tg": [8],
                "depth": [0],
                "concurrency": [1],
            },
        )
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=600, check=False
        )
    finally:
        server.shutdown()
        server.server_close()

    assert done.returncode == 0, f"{done.stdout[-1500:]}\n{done.stderr[-1500:]}"
    summary = _summarize_benchy(json.loads(out.read_text()))

    assert summary["tool"] == "llama-benchy"
    assert summary["model"] == openai_stub.MODEL
    # Not asserted: against a stub that answers instantly, llama-benchy has no
    # time to divide a prefill rate by and may report none, or a huge one.
    assert summary["raw"]["latency_ms"] is not None
    (test,) = summary["tests"]
    assert test["tg_tps"] and test["tg_tps"] > 0, (test, done.stdout[-1500:])
    assert test["ttft_ms"] is not None
    # The figure the page leads with is read off this very report.
    found = headline(summary)
    assert found and found["value"] == pytest.approx(test["tg_tps"], rel=0.01)
    assert (test["concurrency"], test["prompt_size"], test["response_size"]) == (
        1,
        32,
        8,
    )
