"""Deploying a recipe whose model has not been downloaded yet.

The behaviour under test is a chain: a create that cannot proceed says *which*
model is missing, the operator accepts the offer to fetch it, and the
deployment happens when the bytes land — without the browser being involved in
any of it.

Each link is tested where it can actually fail. The error shape is a contract
with the UI, so it is asserted as a shape. The trigger is asserted by driving
the download to completion and looking for the deployment, not by checking
that a hook was registered — a registered hook that never fires is exactly the
bug this would otherwise miss.
"""

from __future__ import annotations

import importlib
import threading
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from spark_pulse import tools
from spark_pulse.app import create_app
from spark_pulse.tools import scheduled_deploys

RECIPE = "bundled/qwen2.5-0.5b-instruct"

#: A model no simulated Spark has in its catalogue.
ABSENT = "nobody/never-downloaded"

#: A second repository a recipe's ``downloads`` names, absent the same way,
#: and the two files of it the run reads.
EXTRA = "nobody/original-checkpoint"
SHARDS = ["model-00047-of-00048.safetensors", "model-00048-of-00048.safetensors"]


@pytest.fixture
def client():
    return TestClient(create_app())


@pytest.fixture
def names_another_repository(monkeypatch):
    """The recipe, naming a second repository under ``downloads``."""
    get_recipe = tools.recipes.get_recipe

    def with_downloads(recipe_id):
        recipe = get_recipe(recipe_id)
        if recipe is not None and recipe_id == RECIPE:
            recipe = {**recipe, "downloads": [{"repo": EXTRA, "patterns": SHARDS}]}
        return recipe

    monkeypatch.setattr(tools.recipes, "get_recipe", with_downloads)


@pytest.fixture(autouse=True)
def _clean_deployments():
    """Undo the deployments these tests create.

    Simulation state outlives the test that made it — the container service is
    one in-memory instance for the whole process, and the database fixture
    cannot reach it. A deployment left behind holds its image, and the image
    tests later find that image "in use by running deployment(s)". The
    pre-flight router tests hit this first; the same rule applies here, and
    more so, because half of these tests exist to create a deployment.
    """
    from spark_pulse import tools

    before = {d["id"] for d in tools.deploy_dispatch.list_deployments()}
    yield
    # Every deploy dispatched to a thread has to have landed before the count
    # is taken, or it lands in the next test's world instead.
    for thread in threading.enumerate():
        if thread.name.startswith("scheduled-deploy-"):
            thread.join(timeout=5)
    for dep in tools.deploy_dispatch.list_deployments():
        if dep["id"] not in before:
            # Twice: the first stops it, the second drops the record.
            tools.deploy_dispatch.stop_deployment(dep["id"])
            tools.deploy_dispatch.delete_deployment(dep["id"])


@pytest.fixture(autouse=True)
def _clean_downloads():
    """Download state is process-global; it leaks into the next test.

    Including the simulated catalogue: a test that drives a download to
    completion leaves that model *present*, and the next test asking for a
    model nobody has would find it already there.
    """
    yield
    real_models = importlib.import_module("spark_pulse.tools.models")
    for module in (real_models, tools.models):
        for name in ("_jobs", "_notified", "_downloaded", "_cancelled", "_deleted"):
            state = getattr(module, name, None)
            if state is not None:
                state.clear()


# ── The error that starts it all ────────────────────────────────────────────


class TestTheMissingModelIsNamed:
    def test_a_create_says_which_model_is_missing(self, client):
        """Not just prose: the id the client needs to offer the download."""
        response = client.post(
            "/api/deployments",
            json={"recipe_id": RECIPE, "model": ABSENT, "skip_preflight": True},
        )

        assert response.status_code == 400
        detail = response.json()["detail"]
        assert detail["missing_model"]["model"] == ABSENT
        assert detail["missing_model"]["recipe_id"] == RECIPE
        assert ABSENT in detail["message"]

    def test_another_planning_failure_is_still_a_plain_message(self, client):
        """Only the missing model is structured; nothing else changed shape."""
        response = client.post(
            "/api/deployments",
            json={"recipe_id": RECIPE, "engine": "not-an-engine"},
        )

        assert response.status_code in (400, 404)
        assert isinstance(response.json()["detail"], str)

    def test_the_preview_reports_it_before_the_deploy_does(self, client):
        """The plan permits a missing model, so it used to say nothing at all.

        An operator pressing Deploy found out from the 400. The preview runs
        first and now carries the answer, which is where they are already
        looking.
        """
        response = client.post(
            "/api/deployments/plan", json={"recipe_id": RECIPE, "model": ABSENT}
        )

        assert response.status_code == 200
        plan = response.json()
        assert plan["model_present"] is False
        assert any(ABSENT in w for w in plan["warnings"])

    def test_a_model_that_is_here_reads_as_present(self, client):
        response = client.post("/api/deployments/plan", json={"recipe_id": RECIPE})

        assert response.json()["model_present"] is True


# ── Accepting the offer ─────────────────────────────────────────────────────


class TestSchedulingTheDeploy:
    def test_it_starts_the_download_and_records_the_deployment(self, client):
        response = client.post(
            "/api/scheduled-deploys",
            json={"recipe_id": RECIPE, "name": "later", "model": ABSENT},
        )

        assert response.status_code == 200
        entry = response.json()
        assert entry["model"] == ABSENT
        assert entry["status"] == "waiting"
        assert entry["name"] == "later"
        # The job id travels with the answer so the caller can follow progress
        # without a second round trip.
        assert entry["download_job_id"]
        assert entry["download"]["model"] == ABSENT

    def test_the_download_fetches_only_what_the_run_needs(self, client, monkeypatch):
        """A GGUF repository holds every packing; the lab's came down at 5 GB
        for a recipe that loads one 400 MB file (#208). The plan says which
        files the run reads, and the download is narrowed to them."""
        planned = {
            "model": ABSENT,
            "model_present": False,
            "model_patterns": ["q4.gguf", "*/q4.gguf"],
        }
        monkeypatch.setattr(
            tools.deploy_dispatch, "plan_deployment", lambda **_kw: planned
        )
        asked: dict = {}

        def start_download(model, **kwargs):
            asked.update(kwargs, model=model)
            return {"id": "job-1", "model": model}

        monkeypatch.setattr(tools.models, "start_download", start_download)

        response = client.post(
            "/api/scheduled-deploys", json={"recipe_id": RECIPE, "model": ABSENT}
        )

        assert response.status_code == 200, response.text
        assert asked["allow_patterns"] == ["q4.gguf", "*/q4.gguf"]

    def test_a_plan_with_no_patterns_downloads_the_whole_repository(
        self, client, monkeypatch
    ):
        planned = {"model": ABSENT, "model_present": False, "model_patterns": []}
        monkeypatch.setattr(
            tools.deploy_dispatch, "plan_deployment", lambda **_kw: planned
        )
        asked: dict = {}
        monkeypatch.setattr(
            tools.models,
            "start_download",
            lambda model, **kw: asked.update(kw) or {"id": "j", "model": model},
        )

        client.post(
            "/api/scheduled-deploys", json={"recipe_id": RECIPE, "model": ABSENT}
        )

        assert asked["allow_patterns"] is None

    def test_the_recipe_supplies_the_model_when_the_request_does_not(self, client):
        """The planner resolves the model; the client should not have to."""
        response = client.post("/api/scheduled-deploys", json={"recipe_id": RECIPE})

        # This recipe's model *is* in the catalogue, so there is nothing to
        # wait for — and saying so is better than queueing a download of
        # something already here.
        assert response.status_code == 409
        assert "already here" in response.json()["detail"]["message"]

    def test_an_unknown_recipe_is_a_404(self, client):
        response = client.post("/api/scheduled-deploys", json={"recipe_id": "nope"})

        assert response.status_code == 404

    def test_it_is_listed_while_it_waits(self, client):
        client.post(
            "/api/scheduled-deploys", json={"recipe_id": RECIPE, "model": ABSENT}
        )

        listed = client.get("/api/scheduled-deploys?active_only=true").json()

        assert [e["model"] for e in listed] == [ABSENT]

    def test_one_entry_can_be_read_by_id(self, client):
        """A caller holding an id should not have to scan the whole list."""
        entry = client.post(
            "/api/scheduled-deploys", json={"recipe_id": RECIPE, "model": ABSENT}
        ).json()

        response = client.get(f"/api/scheduled-deploys/{entry['id']}")

        assert response.status_code == 200
        body = response.json()
        assert body["id"] == entry["id"]
        assert body["model"] == ABSENT

    def test_an_unknown_entry_is_a_404(self, client):
        response = client.get("/api/scheduled-deploys/no-such-entry")

        assert response.status_code == 404
        assert "no-such-entry" in response.json()["detail"]


# ── What happens when the bytes land ────────────────────────────────────────


class TestTheDownloadFinishing:
    def test_a_completed_download_creates_the_deployment(self, client):
        """The whole point, asserted end to end through the real trigger.

        The listener is the one the app registers at startup, and the job is
        driven to completion through the module's own publish path — so a hook
        that is registered but never reached fails this test.
        """
        tools.models.add_finish_listener(scheduled_deploys.on_download_finished)
        entry = client.post(
            "/api/scheduled-deploys",
            json={"recipe_id": RECIPE, "name": "arrives", "model": ABSENT},
        ).json()

        _complete(entry["download_job_id"], ABSENT)

        assert scheduled_deploys.get(entry["id"])["status"] == "done"
        names = [d["name"] for d in tools.deploy_dispatch.list_deployments()]
        assert "arrives" in names

    def test_a_failed_download_fails_the_schedule_with_the_reason(self):
        entry = scheduled_deploys.schedule(
            model=ABSENT, download_job_id="job1", request={"recipe_id": RECIPE}
        )

        scheduled_deploys.on_download_finished(
            {"id": "job1", "model": ABSENT, "status": "failed", "error": "no disk"}
        )

        settled = scheduled_deploys.get(entry["id"])
        assert settled["status"] == "failed"
        assert "no disk" in settled["error"]

    def test_a_download_by_another_route_does_not_deploy_from_the_hook(self):
        """An entry acts on its own jobs only; startup reconcile still notices a
        model that arrived any other way."""
        present = tools.models.list_models()[0]["id"]
        entry = scheduled_deploys.schedule(
            model=present,
            download_job_id="job1",
            request={"recipe_id": RECIPE, "name": "other-route", "model": present},
        )

        scheduled_deploys.on_download_finished(
            {"id": "some-other-job", "model": present, "status": "completed"}
        )
        assert scheduled_deploys.get(entry["id"])["status"] == "waiting"

        scheduled_deploys.reconcile()
        assert _settles(entry["id"]) == "done"

    def test_another_jobs_failure_does_not_settle_this_one(self):
        """A failure says nothing about the download this is actually behind."""
        entry = scheduled_deploys.schedule(
            model=ABSENT, download_job_id="job1", request={"recipe_id": RECIPE}
        )

        scheduled_deploys.on_download_finished(
            {"id": "job2", "model": ABSENT, "status": "failed", "error": "boom"}
        )

        assert scheduled_deploys.get(entry["id"])["status"] == "waiting"

    def test_a_download_for_a_different_model_leaves_it_waiting(self):
        entry = scheduled_deploys.schedule(
            model=ABSENT, download_job_id="job1", request={"recipe_id": RECIPE}
        )

        scheduled_deploys.on_download_finished(
            {"id": "job2", "model": "somebody/else", "status": "completed"}
        )

        assert scheduled_deploys.get(entry["id"])["status"] == "waiting"

    def test_a_cancelled_schedule_does_not_deploy(self, client):
        """Cancelling has to win a race it can lose: the download may already
        be finishing when the operator presses the button."""
        entry = client.post(
            "/api/scheduled-deploys",
            json={"recipe_id": RECIPE, "name": "called-off", "model": ABSENT},
        ).json()
        client.delete(f"/api/scheduled-deploys/{entry['id']}")

        scheduled_deploys.on_download_finished(
            {"id": entry["download_job_id"], "model": ABSENT, "status": "completed"}
        )

        assert scheduled_deploys.get(entry["id"])["status"] == "cancelled"
        names = [d["name"] for d in tools.deploy_dispatch.list_deployments()]
        assert "called-off" not in names


# ── A recipe that needs a second repository ─────────────────────────────────


@pytest.mark.usefixtures("names_another_repository")
class TestARecipeThatNamesAnotherRepository:
    """``downloads``: repositories a run needs on its nodes beside its model.

    They are held to the model's own presence rule, fetched by the same offer
    and waited for by the same record.
    """

    def test_a_create_names_the_repository_when_only_it_is_missing(self, client):
        response = client.post(
            "/api/deployments", json={"recipe_id": RECIPE, "skip_preflight": True}
        )

        assert response.status_code == 400
        detail = response.json()["detail"]
        assert detail["missing_model"]["model"] == EXTRA
        assert detail["missing_model"]["recipe_id"] == RECIPE
        assert EXTRA in detail["message"]
        assert "the recipe's downloads names" in detail["message"]

    def test_a_create_names_the_model_first_when_both_are_missing(self, client):
        response = client.post(
            "/api/deployments",
            json={"recipe_id": RECIPE, "model": ABSENT, "skip_preflight": True},
        )

        assert response.json()["detail"]["missing_model"]["model"] == ABSENT

    def test_the_preview_says_which_repository_is_missing(self, client):
        """``model_present`` stays the model's alone; the rest is listed."""
        plan = client.post("/api/deployments/plan", json={"recipe_id": RECIPE}).json()

        assert plan["model_present"] is True
        assert [
            (d["repo"], d["patterns"], d["present"]) for d in plan["downloads"]
        ] == [(EXTRA, SHARDS, False)]
        assert any(EXTRA in w for w in plan["warnings"])

    def test_a_recipe_that_names_none_plans_an_empty_list(self, client, monkeypatch):
        monkeypatch.undo()
        plan = client.post("/api/deployments/plan", json={"recipe_id": RECIPE}).json()

        assert plan["downloads"] == []

    def test_both_missing_start_two_downloads_and_it_waits_for_both(self, client):
        tools.models.add_finish_listener(scheduled_deploys.on_download_finished)
        response = client.post(
            "/api/scheduled-deploys",
            json={
                "recipe_id": RECIPE,
                "name": "both",
                "model": ABSENT,
                "revision": "abc123",
            },
        )

        assert response.status_code == 200, response.text
        entry = response.json()
        jobs = entry["downloads"]
        assert [j["model"] for j in jobs] == [ABSENT, EXTRA]
        assert entry["download"] == jobs[0]
        assert jobs[1]["allow_patterns"] == SHARDS
        # The request's revision is the model's, not the other repository's.
        assert [j["revision"] for j in jobs] == ["abc123", None]
        assert scheduled_deploys.jobs_of(entry) == [j["id"] for j in jobs]

        _complete(jobs[0]["id"], ABSENT)
        assert scheduled_deploys.get(entry["id"])["status"] == "waiting"

        _complete(jobs[1]["id"], EXTRA)
        assert scheduled_deploys.get(entry["id"])["status"] == "done"
        names = [d["name"] for d in tools.deploy_dispatch.list_deployments()]
        assert "both" in names

    def test_a_refused_download_calls_off_the_ones_this_request_started(self, client):
        """The model's job started, the other repository's was refused: no
        schedule is recorded, so nothing would ever wait on the first."""
        real = tools.models.start_downloads

        def _refuse_the_extra(repo, **kwargs):
            if repo == EXTRA:
                raise ValueError("refused for the test")
            return real(repo, **kwargs)

        with patch.object(tools.models, "start_downloads", _refuse_the_extra):
            response = client.post(
                "/api/scheduled-deploys",
                json={"recipe_id": RECIPE, "model": ABSENT},
            )

        assert response.status_code == 400
        jobs = [j for j in tools.models.list_downloads() if j["model"] == ABSENT]
        # A queued job is cancelled at once; a running one is asked to stop.
        assert jobs and all(
            j["status"] == "cancelled" or j.get("cancel_requested") for j in jobs
        )
        assert scheduled_deploys.listing() == []

    def test_a_job_that_was_already_running_is_not_called_off(self, client):
        before = tools.models.start_downloads(ABSENT)
        real = tools.models.start_downloads

        def _refuse_the_extra(repo, **kwargs):
            if repo == EXTRA:
                raise ValueError("refused for the test")
            return real(repo, **kwargs)

        with patch.object(tools.models, "start_downloads", _refuse_the_extra):
            response = client.post(
                "/api/scheduled-deploys",
                json={"recipe_id": RECIPE, "model": ABSENT},
            )

        assert response.status_code == 400
        kept = tools.models.get_download(before[0]["id"])
        assert kept["status"] != "cancelled" and not kept.get("cancel_requested")

    def test_with_the_model_here_only_the_repository_is_downloaded(self, client):
        tools.models.add_finish_listener(scheduled_deploys.on_download_finished)
        response = client.post(
            "/api/scheduled-deploys", json={"recipe_id": RECIPE, "name": "extra-only"}
        )

        assert response.status_code == 200, response.text
        entry = response.json()
        assert [j["model"] for j in entry["downloads"]] == [EXTRA]
        assert entry["download"]["allow_patterns"] == SHARDS
        assert entry["download_job_id"] == entry["download"]["id"]
        assert entry["model"] != EXTRA

        _complete(entry["download_job_id"], EXTRA)

        assert scheduled_deploys.get(entry["id"])["status"] == "done"
        names = [d["name"] for d in tools.deploy_dispatch.list_deployments()]
        assert "extra-only" in names

    def test_with_everything_here_there_is_nothing_to_wait_for(self, client):
        tools.models._record_downloaded(EXTRA, 1_000)

        response = client.post("/api/scheduled-deploys", json={"recipe_id": RECIPE})

        assert response.status_code == 409
        assert "already here" in response.json()["detail"]["message"]

    def test_one_failed_download_settles_it(self, client):
        entry = client.post(
            "/api/scheduled-deploys", json={"recipe_id": RECIPE, "model": ABSENT}
        ).json()

        scheduled_deploys.on_download_finished(
            {"id": entry["downloads"][1]["id"], "status": "failed", "error": "gated"}
        )

        settled = scheduled_deploys.get(entry["id"])
        assert settled["status"] == "failed"
        assert "gated" in settled["error"]

    def test_the_schedule_answers_for_the_repository_it_waits_on(self, client):
        entry = client.post("/api/scheduled-deploys", json={"recipe_id": RECIPE}).json()

        assert [e["id"] for e in scheduled_deploys.for_model(EXTRA)] == [entry["id"]]

    def test_a_restart_does_not_deploy_while_the_repository_downloads(self, client):
        """The model being here says nothing about the other repository: a
        record whose only job fetches it is settled by that job, never by the
        catalogue's answer for the model."""
        entry = client.post(
            "/api/scheduled-deploys", json={"recipe_id": RECIPE, "name": "restarted"}
        ).json()
        assert tools.models.get_model(entry["model"]) is not None

        assert scheduled_deploys.reconcile() == 0
        assert scheduled_deploys.get(entry["id"])["status"] == "waiting"

        # It lands while nothing is listening; the next reconcile reads the job.
        tools.models._record_downloaded(EXTRA, 1_000)
        tools.models._set_job(entry["download_job_id"], status="completed")

        assert scheduled_deploys.reconcile() == 1
        assert _settles(entry["id"]) == "done"

    def test_a_repository_download_that_died_with_the_process_is_reported(self):
        present = tools.models.list_models()[0]["id"]
        entry = scheduled_deploys.schedule(
            model=present,
            download_job_id="gone",
            extra_repos=[EXTRA],
            request={"recipe_id": RECIPE, "model": present},
        )

        assert scheduled_deploys.reconcile() == 1

        settled = scheduled_deploys.get(entry["id"])
        assert settled["status"] == "failed"
        assert "restarted" in settled["error"]
        assert "may still be running" in settled["error"]

    def test_a_download_two_models_share_outlives_one_cancellation(self, monkeypatch):
        """Two recipes with different models may name the same repository, and
        then share its job; the first cancellation must leave it running."""
        cancelled: list[str] = []
        monkeypatch.setattr(tools.models, "cancel_download", cancelled.append)
        first, second = (
            scheduled_deploys.schedule(
                model=model,
                download_job_id="shared",
                extra_repos=[EXTRA],
                request={"recipe_id": RECIPE, "model": model},
            )
            for model in ("org/one", "org/two")
        )

        scheduled_deploys.cancel(first["id"])
        assert cancelled == []

        scheduled_deploys.cancel(second["id"])
        assert cancelled == ["shared"]


# ── Calling it off ──────────────────────────────────────────────────────────


class TestCancelling:
    def test_cancelling_takes_the_download_with_it(self, client):
        entry = client.post(
            "/api/scheduled-deploys", json={"recipe_id": RECIPE, "model": ABSENT}
        ).json()

        client.delete(f"/api/scheduled-deploys/{entry['id']}")

        job = tools.models.get_download(entry["download_job_id"])
        assert job["status"] == "cancelled" or job.get("cancel_requested")

    def test_the_download_can_be_kept(self, client):
        """ "Do not deploy this" and "stop fetching 20 GB" are two wishes."""
        entry = client.post(
            "/api/scheduled-deploys", json={"recipe_id": RECIPE, "model": ABSENT}
        ).json()

        client.delete(f"/api/scheduled-deploys/{entry['id']}?cancel_download=false")

        job = tools.models.get_download(entry["download_job_id"])
        assert job["status"] != "cancelled"
        assert not job.get("cancel_requested")

    def test_one_cancellation_does_not_starve_the_other_deployment(self, client):
        """Two deployments behind one model is a normal thing to ask for.

        Both schedules share the one download job — that is the dedupe working
        — so cancelling the first must leave the second's bytes coming.
        """
        first = client.post(
            "/api/scheduled-deploys",
            json={"recipe_id": RECIPE, "name": "one", "model": ABSENT},
        ).json()
        second = client.post(
            "/api/scheduled-deploys",
            json={"recipe_id": RECIPE, "name": "two", "model": ABSENT},
        ).json()
        assert first["download_job_id"] == second["download_job_id"]

        client.delete(f"/api/scheduled-deploys/{first['id']}")

        job = tools.models.get_download(first["download_job_id"])
        assert job["status"] != "cancelled"
        assert not job.get("cancel_requested")

    def test_cancelling_an_unknown_schedule_is_a_404(self, client):
        assert client.delete("/api/scheduled-deploys/nope").status_code == 404


# ── Surviving a restart ─────────────────────────────────────────────────────


class TestCancellingWhileTheRunIsBeingCreated:
    def test_it_is_refused_and_the_entry_still_says_deploying(self, client):
        entry = scheduled_deploys.schedule(
            model=ABSENT, download_job_id="job1", request={"recipe_id": RECIPE}
        )
        assert scheduled_deploys._claim(entry["id"])  # the model arrived

        response = client.delete(f"/api/scheduled-deploys/{entry['id']}")

        assert response.status_code == 409
        assert "already being created" in response.json()["detail"]
        assert scheduled_deploys.get(entry["id"])["status"] == "deploying"

    def test_a_second_cancel_is_told_cancelled_and_not_being_created(self, monkeypatch):
        entry = scheduled_deploys.schedule(
            model=ABSENT, download_job_id="job1", request={"recipe_id": RECIPE}
        )
        update = scheduled_deploys.update
        raced = []

        def racing(table):
            # The other request lands between this one's read and its write.
            if not raced:
                raced.append(True)
                scheduled_deploys.cancel(entry["id"], cancel_download=False)
            return update(table)

        monkeypatch.setattr(scheduled_deploys, "update", racing)
        settled = scheduled_deploys.cancel(entry["id"], cancel_download=False)
        assert settled["status"] == "cancelled"

    def test_the_tool_raises_rather_than_record_cancelled(self):
        entry = scheduled_deploys.schedule(
            model=ABSENT, download_job_id="job1", request={"recipe_id": RECIPE}
        )
        scheduled_deploys._claim(entry["id"])

        with pytest.raises(scheduled_deploys.AlreadyDeploying):
            scheduled_deploys.cancel(entry["id"])

        scheduled_deploys._finish(entry["id"], "done", deployment_id="d1")
        assert scheduled_deploys.get(entry["id"])["status"] == "done"

    def test_a_waiting_entry_is_still_cancelled(self):
        entry = scheduled_deploys.schedule(
            model=ABSENT, download_job_id="job1", request={"recipe_id": RECIPE}
        )
        assert scheduled_deploys.cancel(entry["id"])["status"] == "cancelled"
        assert not scheduled_deploys._claim(entry["id"])


class TestReconcile:
    def test_a_model_that_arrived_while_it_was_down_still_deploys(self):
        """The hook is an optimisation; this is the guarantee."""
        present = tools.models.list_models()[0]["id"]
        entry = scheduled_deploys.schedule(
            model=present,
            download_job_id="job1",
            request={"recipe_id": RECIPE, "name": "recovered", "model": present},
        )

        assert scheduled_deploys.reconcile() == 1

        # Dispatched to a thread on purpose: creating a deployment pulls an
        # image, and doing that inline would hold up the control plane's
        # startup, which is where this runs.
        assert _settles(entry["id"]) == "done"
        names = [d["name"] for d in tools.deploy_dispatch.list_deployments()]
        assert "recovered" in names

    def test_a_download_that_died_with_the_process_is_reported(self):
        entry = scheduled_deploys.schedule(
            model=ABSENT, download_job_id="gone", request={"recipe_id": RECIPE}
        )

        assert scheduled_deploys.reconcile() == 1

        settled = scheduled_deploys.get(entry["id"])
        assert settled["status"] == "failed"
        assert "restarted" in settled["error"]
        assert "not followed to its end" in settled["error"]

    def test_a_half_downloaded_model_is_not_a_model_that_arrived(self):
        """A cache entry that exists is not a verified snapshot: a download cut
        off by a restart leaves half of one, and the deploy it would start
        fails in the engine minutes later."""
        present = tools.models.list_models()[0]["id"]
        entry = scheduled_deploys.schedule(
            model=present,
            download_job_id="gone",
            request={"recipe_id": RECIPE, "name": "partial", "model": present},
        )

        with patch.object(
            tools.models,
            "verify_local",
            return_value={"state": "partial", "reason": "3 of 42 files"},
        ):
            assert scheduled_deploys.reconcile() == 1

        settled = scheduled_deploys.get(entry["id"])
        assert settled["status"] == "failed"
        assert "does not verify" in settled["error"]
        assert "partial" not in [
            d["name"] for d in tools.deploy_dispatch.list_deployments()
        ]

    def test_a_half_downloaded_model_whose_download_is_running_keeps_waiting(self):
        present = tools.models.list_models()[0]["id"]
        entry = scheduled_deploys.schedule(
            model=present,
            download_job_id="running",
            request={"recipe_id": RECIPE, "model": present},
        )
        with (
            patch.object(
                tools.models,
                "verify_local",
                return_value={"state": "partial", "reason": "3 of 42 files"},
            ),
            patch.object(
                tools.models,
                "get_download",
                return_value={"id": "running", "status": "running"},
            ),
        ):
            assert scheduled_deploys.reconcile() == 0

        assert scheduled_deploys.get(entry["id"])["status"] == "waiting"

    def test_a_download_that_finished_and_was_cleared_is_not_a_restart(self):
        """Clear finished drops the job; what it fetched is on disk and
        verifies, so the entry deploys instead of reporting a restart."""
        present = tools.models.list_models()[0]["id"]
        entry = scheduled_deploys.schedule(
            model=present,
            download_job_id="cleared",
            extra_repos=[EXTRA],
            request={"recipe_id": RECIPE, "name": "cleared", "model": present},
        )
        tools.models._record_downloaded(EXTRA, 1_000)

        assert scheduled_deploys.reconcile() == 1

        assert _settles(entry["id"]) == "done"

    def test_a_cleared_download_whose_files_do_not_verify_is_reported(self):
        present = tools.models.list_models()[0]["id"]
        entry = scheduled_deploys.schedule(
            model=present,
            download_job_id="cleared",
            extra_repos=[EXTRA],
            request={"recipe_id": RECIPE, "model": present},
        )
        with patch.object(
            tools.models, "verify_local", return_value={"state": "partial"}
        ):
            assert scheduled_deploys.reconcile() == 1

        assert scheduled_deploys.get(entry["id"])["status"] == "failed"

    def test_a_model_that_cannot_be_verified_is_not_present(self):
        present = tools.models.list_models()[0]["id"]
        entry = scheduled_deploys.schedule(
            model=present,
            download_job_id="gone",
            request={"recipe_id": RECIPE, "model": present},
        )
        with patch.object(tools.models, "verify_local", side_effect=OSError("io")):
            scheduled_deploys.reconcile()

        assert scheduled_deploys.get(entry["id"])["status"] == "failed"

    def test_an_interrupted_deploy_is_reported_not_retried(self):
        """Half a create may have started a container; doing it twice is worse."""
        entry = scheduled_deploys.schedule(
            model=ABSENT, download_job_id="job1", request={"recipe_id": RECIPE}
        )
        scheduled_deploys._finish(entry["id"], scheduled_deploys.STATUS_DEPLOYING)

        scheduled_deploys.reconcile()

        settled = scheduled_deploys.get(entry["id"])
        assert settled["status"] == "failed"
        assert "restarted" in settled["error"]

    def test_only_one_caller_can_claim_an_entry(self):
        """Two control planes on one database must not both deploy it.

        The read-then-write this replaced had a window in which both saw
        ``waiting`` — and the operator got two containers for one deployment
        they asked for once.
        """
        entry = scheduled_deploys.schedule(
            model=ABSENT, download_job_id="job1", request={"recipe_id": RECIPE}
        )

        assert scheduled_deploys._claim(entry["id"]) is True
        assert scheduled_deploys._claim(entry["id"]) is False

    def test_a_settled_entry_is_left_alone(self):
        entry = scheduled_deploys.schedule(
            model=ABSENT, download_job_id="job1", request={"recipe_id": RECIPE}
        )
        scheduled_deploys.cancel(entry["id"], cancel_download=False)

        assert scheduled_deploys.reconcile() == 0
        assert scheduled_deploys.get(entry["id"])["status"] == "cancelled"


# ── Firing once ─────────────────────────────────────────────────────────────


class TestTheHookFiresOnce:
    def test_two_publishes_of_one_terminal_state_call_the_hook_once(self):
        """A queued job cancelled through the API is settled twice: once by
        ``cancel_download`` and again by the thread that picks it up. A hook
        that starts a deployment must not run for both."""
        models = importlib.import_module("spark_pulse.tools.models")
        seen: list[dict] = []
        listener = seen.append
        models.add_finish_listener(listener)
        try:
            job = {"id": "dup", "model": "m", "status": "cancelled"}
            models._publish_job(models.EVENT_CANCELLED, job)
            models._publish_job(models.EVENT_CANCELLED, job)
        finally:
            models._finish_hooks.remove(listener)
            models._notified.discard("dup")

        assert len(seen) == 1

    def test_a_listener_that_raises_does_not_lose_the_job(self):
        models = importlib.import_module("spark_pulse.tools.models")

        def angry(_job):
            raise RuntimeError("boom")

        seen: list[dict] = []
        listener = seen.append
        models.add_finish_listener(angry)
        models.add_finish_listener(listener)
        try:
            models._publish_job(
                models.EVENT_COMPLETED,
                {"id": "raises", "model": "m", "status": "completed"},
            )
        finally:
            models._finish_hooks.remove(angry)
            models._finish_hooks.remove(listener)
            models._notified.discard("raises")

        assert len(seen) == 1


def _settles(entry_id: str, timeout: float = 5.0) -> str:
    """The entry's status once it has left the active states."""
    deadline = time.monotonic() + timeout
    status = ""
    while time.monotonic() < deadline:
        status = str((scheduled_deploys.get(entry_id) or {}).get("status") or "")
        if status not in ("waiting", "deploying"):
            return status
        time.sleep(0.02)
    return status


def _complete(job_id: str, model: str) -> None:
    """Drive a simulated download to completion through its own publish path."""
    tools.models._record_downloaded(model, 1_000)
    job = tools.models._set_job(job_id, status="completed", bytes_done=1_000)
    tools.models._publish_job(tools.models.EVENT_COMPLETED, job)


# ── The run it starts copies to its nodes first ─────────────────────────────


class TestTheScheduledRunCopiesToItsNodesFirst:
    """The download landed on the control node and the run spans two nodes.

    The copy is a step of the Docker backend's start, so the deploy a finished
    download triggers makes it like any other: there is one implementation,
    and this holds the scheduled path to it.
    """

    def test_the_worker_is_sent_the_model_before_any_rank_is_created(
        self, client, monkeypatch
    ):
        lifecycle = importlib.import_module(
            "spark_pulse.tools.backends.docker.lifecycle"
        )
        nodes = {
            n.is_control_plane: n.address for n in tools.node_registry.list_nodes()
        }
        control, worker = nodes[True], nodes[False]
        order: list[tuple[str, str]] = []

        def presence(model, asked, **_kwargs):
            return {
                "model": model,
                "local": True,
                "local_state": "verified",
                "local_report": {"state": "verified", "bytes_expected": 1_000},
                "nodes": [
                    {"node": n, "state": "absent", "present": False, "error": None}
                    for n in asked
                ],
            }

        def replicate(model, to, **_kwargs):
            order.append(("copy", f"{model} to {','.join(to)}"))
            return {
                "model": model,
                "ok": True,
                "warnings": [],
                "results": [{"node": n, "ok": True, "bytes_done": 1_000} for n in to],
            }

        create_rank = lifecycle._create_rank

        def creating(service, plan_obj, rank_plan, warnings):
            order.append(("create", rank_plan.node))
            return create_rank(service, plan_obj, rank_plan, warnings)

        monkeypatch.setattr(tools.models, "presence", presence)
        monkeypatch.setattr(tools.models, "replicate_to_nodes", replicate)
        monkeypatch.setattr(lifecycle, "_create_rank", creating)
        tools.models.add_finish_listener(scheduled_deploys.on_download_finished)

        entry = client.post(
            "/api/scheduled-deploys",
            json={
                "recipe_id": RECIPE,
                "name": "spans-two",
                "model": ABSENT,
                "nodes": [control, worker],
                "params": {"tensor_parallel": 2},
            },
        ).json()
        _complete(entry["download_job_id"], ABSENT)

        settled = scheduled_deploys.get(entry["id"])
        assert settled["status"] == "done", settled.get("error")
        dep_id = settled["deployment_id"]
        for thread in threading.enumerate():
            if thread.name == f"native-deploy-{dep_id}":
                thread.join(timeout=10)

        assert order[0] == ("copy", f"{ABSENT} to {worker}")
        assert [kind for kind, _ in order].count("copy") == 1
        assert {node for kind, node in order if kind == "create"} == {control, worker}
        record = tools.deploy_dispatch.get_deployment(dep_id)
        assert record["status"] in ("starting", "running"), record.get("error_message")


# ── What the run it started is doing ────────────────────────────────────────


class TestTheRunItStarted:
    """``done`` means the deployment was created, not that it came up (lab:
    the run failed on a pull with no amd64 image, and Models said "Deployed")."""

    def _listed(self, client, monkeypatch, record):
        from spark_pulse import tools

        entry = {
            "id": "s-1",
            "model": ABSENT,
            "download_job_id": "j-1",
            "status": "done",
            "deployment_id": "d-1",
        }
        monkeypatch.setattr(
            tools.scheduled_deploys, "listing", lambda active_only=False: [entry]
        )
        monkeypatch.setattr(
            tools.deployment_records,
            "get",
            lambda deployment_id: record if deployment_id == "d-1" else None,
        )
        return client.get("/api/scheduled-deploys").json()[0]

    def test_a_run_that_failed_after_it_was_created_says_so(self, client, monkeypatch):
        listed = self._listed(
            client,
            monkeypatch,
            {"status": "error", "error_message": "no image found for amd64"},
        )
        assert listed["run"] == {
            "id": "d-1",
            "status": "error",
            "error": "no image found for amd64",
        }

    def test_a_run_whose_record_is_gone_is_none(self, client, monkeypatch):
        assert self._listed(client, monkeypatch, None)["run"] is None

    def test_one_not_yet_deployed_has_no_run(self, client):
        client.post(
            "/api/scheduled-deploys", json={"recipe_id": RECIPE, "model": ABSENT}
        )
        listed = client.get("/api/scheduled-deploys?active_only=true").json()
        assert listed[0]["run"] is None


class TestAMemoryRefusalIsSeenWhenTheScheduleIsMade:
    """Not at fire time, after a download that may have taken an hour."""

    @staticmethod
    def _refuse(monkeypatch):
        from spark_pulse.tools import recipe_fit

        recipe_fit._cache.clear()
        monkeypatch.setattr(recipe_fit, "node_capacity", lambda *a, **k: 17 * 2**30)
        monkeypatch.setattr(recipe_fit, "_loaded_weights", lambda *a, **k: 58 * 2**30)
        monkeypatch.setattr(recipe_fit, "_stated_need", lambda recipe: None)

    def test_a_refusal_is_a_400_with_the_way_through_named(self, client, monkeypatch):
        self._refuse(monkeypatch)
        started: list = []
        monkeypatch.setattr(
            tools.models, "start_download", lambda model, **kw: started.append(model)
        )

        response = client.post(
            "/api/scheduled-deploys", json={"recipe_id": RECIPE, "model": ABSENT}
        )

        assert response.status_code == 400
        assert "by memory" in response.json()["detail"]
        assert "skip_memory_fit" in response.json()["detail"]
        assert started == []  # nothing was downloaded for a run that cannot start

    def test_a_schedule_that_chose_to_go_past_it_carries_that_to_the_deploy(
        self, client, monkeypatch
    ):
        self._refuse(monkeypatch)
        monkeypatch.setattr(
            tools.models,
            "start_download",
            lambda model, **kw: {"id": "j", "model": model},
        )

        response = client.post(
            "/api/scheduled-deploys",
            json={"recipe_id": RECIPE, "model": ABSENT, "skip_memory_fit": True},
        )

        assert response.status_code == 200, response.text
        assert response.json()["request"]["skip_memory_fit"] is True

        asked: dict = {}
        monkeypatch.setattr(
            tools.deploy_dispatch,
            "create_deployment",
            lambda **kw: asked.update(kw) or {"id": "d-1"},
        )
        scheduled_deploys._deploy(response.json())
        assert asked["skip_memory_fit"] is True

    def test_a_schedule_that_did_not_choose_it_deploys_without_it(self, monkeypatch):
        entry = {
            "id": "x",
            "request": {"recipe_id": RECIPE, "name": "n"},
        }
        asked: dict = {}
        monkeypatch.setattr(scheduled_deploys, "_claim", lambda _id: True)
        monkeypatch.setattr(scheduled_deploys, "_finish", lambda *a, **k: None)
        monkeypatch.setattr(
            tools.deploy_dispatch,
            "create_deployment",
            lambda **kw: asked.update(kw) or {"id": "d-1"},
        )
        scheduled_deploys._deploy(entry)
        assert asked["skip_memory_fit"] is False


class TestTheNodeIsChosenBeforeTheDownloadStarts:
    def test_the_schedule_keeps_the_node_the_download_goes_to(
        self, client, monkeypatch
    ):
        """Nothing moves a scheduled run between the schedule and the deploy."""
        client.post("/api/deployments", json={"recipe_id": RECIPE, "name": "occupant"})
        started: list = []
        monkeypatch.setattr(
            tools.models,
            "start_download",
            lambda model, **kw: started.append(kw) or {"id": "j", "model": model},
        )

        entry = client.post(
            "/api/scheduled-deploys", json={"recipe_id": RECIPE, "model": ABSENT}
        ).json()

        peer = next(
            n.address for n in tools.node_registry.list_nodes() if n.label == "spark-02"
        )
        assert entry["request"]["nodes"] == [peer]
        assert entry["request"]["placement"]["labels"] == ["spark-02"]
