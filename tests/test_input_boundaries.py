"""What a caller's text may become: a path, a file name, a command-line word.

Each value that comes from a request is checked at the one place that turns it
into a path or an argument, and what is accepted is what the product has always
accepted: ids with dots, dashes and underscores, OCI slugs, refs, a cache
directory that is itself a link.
"""

from __future__ import annotations

import importlib
import os

import pytest

from spark_pulse.agent import bundle
from spark_pulse.tools import hub_cache, redaction

registry = importlib.import_module("spark_pulse.tools.registry")
models = importlib.import_module("spark_pulse.tools.models")


class TestAModelIdBecomesOneCacheEntry:
    @pytest.mark.parametrize(
        "model_id",
        [
            "Qwen/Qwen3-8B",
            "org/name.v2_final-1",
            "solo-name",
            "a.b/c.d",
            "RedHatAI/Qwen3.8-27B-NVFP4",
        ],
    )
    def test_a_valid_id_is_a_models_entry_directly_in_the_hub(self, tmp_path, model_id):
        entry = hub_cache.entry_dir(str(tmp_path), model_id)

        assert os.path.dirname(entry) == str(tmp_path)
        assert os.path.basename(entry) == "models--" + model_id.replace("/", "--")

    @pytest.mark.parametrize(
        "model_id",
        [
            "",
            "..",
            "../x",
            "a/../b",
            "/abs",
            "a//b",
            "-flag",
            "a b",
            "a\x00b",
            "a/.",
            "a/b/",
        ],
    )
    def test_anything_else_is_refused(self, tmp_path, model_id):
        with pytest.raises(ValueError):
            hub_cache.entry_dir(str(tmp_path), model_id)

    def test_a_hub_that_is_a_link_keeps_its_own_spelling(self, tmp_path):
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "hub"
        link.symlink_to(real)

        entry = hub_cache.entry_dir(str(link), "org/name")

        assert entry == str(link / "models--org--name")

    def test_the_local_path_of_a_model_goes_through_it(self, tmp_path, monkeypatch):
        monkeypatch.setattr(models, "hub_dir", lambda: tmp_path)

        assert models.local_repo_path("org/name") == tmp_path / "models--org--name"
        with pytest.raises(ValueError):
            models.local_repo_path("../escape")


class TestARevisionAndACommitStayInTheirDirectory:
    def _entry(self, tmp_path):
        repo = tmp_path / "models--org--name"
        (repo / "refs").mkdir(parents=True)
        (repo / "refs" / "main").write_text("a" * 40)
        (tmp_path / "outside").write_text("b" * 40)
        return repo

    def test_a_ref_is_read_and_a_name_that_climbs_is_not(self, tmp_path):
        repo = self._entry(tmp_path)

        assert hub_cache.resolve_commit(str(repo), "main") == "a" * 40
        assert hub_cache.resolve_commit(str(repo), "../../outside") is None
        assert hub_cache.resolve_commit(str(repo), "/etc/passwd") is None

    def test_a_snapshot_and_a_manifest_are_named_by_one_plain_name(self, tmp_path):
        repo = str(self._entry(tmp_path))
        commit = "c" * 40

        assert hub_cache.snapshot_dir(repo, commit) == f"{repo}/snapshots/{commit}"
        assert hub_cache.manifest_path(repo, commit) == f"{repo}/trees/{commit}.json"
        for bad in ("..", "../x", "a/b", ""):
            with pytest.raises(ValueError):
                hub_cache.snapshot_dir(repo, bad)
            with pytest.raises(ValueError):
                hub_cache.manifest_path(repo, bad)


class TestAnArgumentNeverReadsAsAnOption:
    def test_the_hub_cli_is_not_asked_about_an_id_that_starts_with_a_dash(
        self, monkeypatch
    ):
        monkeypatch.setattr(models.shutil, "which", lambda name: "/usr/bin/hf")
        calls = []
        monkeypatch.setattr(models.subprocess, "run", lambda *a, **k: calls.append(a))

        for model_id, revision in (("--help", None), ("org/name", "--force")):
            verdict = models._hf_cache_verify(model_id, revision)
            assert verdict["state"] == "unavailable"

        assert calls == []

    def test_an_image_reference_that_is_an_option_is_refused_before_any_command(self):
        ran = []

        def runner(argv, timeout=120):
            ran.append(argv)
            raise AssertionError("nothing may run")

        for ref in ("--privileged", "-v", "ghcr.io/x/y z", "x;y"):
            with pytest.raises(ValueError):
                registry.seed(ref, runner=runner)

        assert ran == []

    @pytest.mark.parametrize(
        "ref",
        [
            "ghcr.io/owner/repo:tag",
            "ghcr.io/owner/repo@sha256:" + "0" * 64,
            "localhost:5000/a/b:1.2-rc.1",
            "vllm/vllm-openai:v0.10.1+cu129",
        ],
    )
    def test_an_ordinary_reference_is_accepted(self, ref):
        assert registry.check_image_ref(ref) == ref


class TestATargetIsOneOfTheKnownStrings:
    def test_a_known_target_is_the_tables_own_string(self):
        for target in bundle.ALL_TARGETS:
            assert bundle.known_target(target) == target
            assert bundle.known_target(target) is not None

    @pytest.mark.parametrize(
        "target", ["", "../x", "aarch64-unknown-linux-musl/../../x", "nothing"]
    )
    def test_anything_else_is_none_of_them(self, target):
        assert bundle.known_target(target) == ""
        with pytest.raises(bundle.MissingAgentBinary):
            bundle.agent_binary(target)

    def test_the_refusal_still_names_where_a_binary_would_be(self):
        with pytest.raises(bundle.MissingAgentBinary) as caught:
            bundle.agent_binary("sparc64-unknown-nothing")

        assert "spark-pulse-agent-sparc64-unknown-nothing" in str(caught.value)


class TestAFailureShownToAPersonIsOneRedactedLine:
    def test_the_first_line_only(self):
        exc = RuntimeError(
            "could not reach it\nTraceback (most recent call last):\n  ..."
        )

        assert redaction.failure_line(exc) == "could not reach it"

    def test_a_credential_in_the_message_is_not_carried(self):
        exc = RuntimeError("login failed --api-key sk-very-secret-value")

        assert "sk-very-secret-value" not in redaction.failure_line(exc)

    def test_an_exception_with_no_message_is_its_type(self):
        assert redaction.failure_line(KeyError()) == "KeyError"
