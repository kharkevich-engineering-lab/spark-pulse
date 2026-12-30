"""Functional tests for the custom_files router.

These tests use the FastAPI TestClient with real temp directories.

Usage:
    pytest tests/test_router_custom_files.py -v
"""

from __future__ import annotations


from pathlib import Path

import pytest

from spark_pulse.app import create_app
from spark_pulse.tools import custom_files


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    """Create a test FastAPI app with temp custom file directories."""
    monkeypatch.setattr(custom_files, "_CUSTOM_RECIPES_DIR", tmp_path / "cr")
    monkeypatch.setattr(custom_files, "_CUSTOM_MODS_DIR", tmp_path / "cm")
    monkeypatch.setattr(custom_files, "_CUSTOM_RECIPES_DIR", tmp_path / "cr")
    monkeypatch.setattr(custom_files, "_CUSTOM_MODS_DIR", tmp_path / "cm")
    (tmp_path / "cr").mkdir()
    (tmp_path / "cm").mkdir()
    app = create_app()
    from fastapi.testclient import TestClient

    return TestClient(app, raise_server_exceptions=False)


# ── Recipes ────────────────────────────────────────────────────────────────


class TestListCustomRecipes:
    """Test GET /api/custom-files/recipes/list."""

    def test_empty(self, app_client, tmp_path, monkeypatch):
        """Should return empty list when no custom recipes."""
        resp = app_client.get("/api/custom-files/recipes/list")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_returns_recipes(self, app_client, tmp_path, monkeypatch):
        """Should return list of custom recipes."""
        custom_files.save_custom_recipe("custom/test", "name: Test\nmodel: foo")

        resp = app_client.get("/api/custom-files/recipes/list")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["id"] == "custom/test"
        assert data[0]["name"] == "Test"


class TestGetCustomRecipeContent:
    """Test GET /api/custom-files/recipes/{recipe_id}."""

    def test_200_with_content(self, app_client, tmp_path, monkeypatch):
        """Should return YAML content."""
        custom_files.save_custom_recipe("custom/my-recipe", "name: My\nmodel: bar")

        resp = app_client.get("/api/custom-files/recipes/custom/my-recipe")
        assert resp.status_code == 200
        data = resp.json()
        assert data["content"] == "name: My\nmodel: bar"
        assert data["id"] == "custom/my-recipe"

    def test_404_not_found(self, app_client, tmp_path, monkeypatch):
        """Should return 404 for nonexistent recipe."""
        resp = app_client.get("/api/custom-files/recipes/nonexistent")
        assert resp.status_code == 404


class TestSaveCustomRecipe:
    """Test PUT /api/custom-files/recipes/{recipe_id}."""

    def test_save_success(self, app_client, tmp_path, monkeypatch):
        """Should save YAML content."""
        resp = app_client.put(
            "/api/custom-files/recipes/custom/new",
            json={"content": "name: New\nmodel: baz"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"saved": True}

    def test_400_empty_content(self, app_client, tmp_path, monkeypatch):
        """Should reject empty YAML content."""
        resp = app_client.put(
            "/api/custom-files/recipes/custom/empty",
            json={"content": ""},
        )
        assert resp.status_code == 400

    def test_400_invalid_yaml(self, app_client, tmp_path, monkeypatch):
        """Should reject invalid YAML."""
        resp = app_client.put(
            "/api/custom-files/recipes/custom/bad",
            json={"content": "not: [[valid"},
        )
        assert resp.status_code == 400

    def test_a_create_is_refused_when_the_name_is_taken(self, app_client):
        url = "/api/custom-files/recipes/custom/mine"
        assert (
            app_client.put(url + "?create=true", json={"content": "name: A"})
        ).status_code == 200

        resp = app_client.put(url + "?create=true", json={"content": "name: B"})

        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "recipe_exists"
        assert app_client.get(url).json()["content"] == "name: A"
        assert app_client.put(url, json={"content": "name: B"}).status_code == 200
        assert app_client.get(url).json()["content"] == "name: B"


class TestDeleteCustomRecipe:
    """Test DELETE /api/custom-files/recipes/{recipe_id}."""

    def test_delete_success(self, app_client, tmp_path, monkeypatch):
        """Should delete a custom recipe."""
        custom_files.save_custom_recipe("custom/del", "name: Del\n")

        resp = app_client.delete("/api/custom-files/recipes/del")
        assert resp.status_code == 200
        assert resp.json() == {"deleted": True}

    def test_404_not_found(self, app_client, tmp_path, monkeypatch):
        """Should return 404 for nonexistent recipe."""
        resp = app_client.delete("/api/custom-files/recipes/nonexistent")
        assert resp.status_code == 404


# ── Mods ──────────────────────────────────────────────────────────────────


class TestListCustomMods:
    """Test GET /api/custom-files/mods/list."""

    def test_empty(self, app_client, tmp_path, monkeypatch):
        """Should return empty list when no custom mods."""
        resp = app_client.get("/api/custom-files/mods/list")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_returns_mods(self, app_client, tmp_path, monkeypatch):
        """Should return list of custom mods."""
        (tmp_path / "cm" / "test-mod").mkdir(parents=True)
        (tmp_path / "cm" / "test-mod" / "run.sh").write_text(
            "#!/bin/bash", encoding="utf-8"
        )

        resp = app_client.get("/api/custom-files/mods/list")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["id"] == "custom/test-mod"
        assert data[0]["has_run_sh"] is True


class TestGetCustomModFiles:
    """Test GET /api/custom-files/mods/{mod_id}."""

    def test_200_with_files(self, app_client, tmp_path, monkeypatch):
        """Should return mod files."""
        mpath = tmp_path / "cm" / "get-mod"
        mpath.mkdir(parents=True)
        (mpath / "run.sh").write_text("#!/bin/bash", encoding="utf-8")
        (mpath / "jinja.j2").write_text("{{ hello }}", encoding="utf-8")

        resp = app_client.get("/api/custom-files/mods/get-mod")
        assert resp.status_code == 200
        data = resp.json()
        assert "run.sh" in data["files"]
        assert "jinja.j2" in data["files"]

    def test_404_not_found(self, app_client, tmp_path, monkeypatch):
        """Should return 404 for nonexistent mod."""
        resp = app_client.get("/api/custom-files/mods/nonexistent")
        assert resp.status_code == 404


class TestSaveCustomMod:
    """Test PUT /api/custom-files/mods/{mod_id}."""

    def test_save_success(self, app_client, tmp_path, monkeypatch):
        """Should save mod files."""
        resp = app_client.put(
            "/api/custom-files/mods/custom/new-mod",
            json={"run.sh": "#!/bin/bash\necho hello", "extra.txt": "data"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"saved": True}

    def test_a_taken_name_is_refused_then_replaced_when_told_to(self, app_client):
        url = "/api/custom-files/mods/custom/m"
        app_client.put(url, json={"run.sh": "old", "extra.txt": "old"})

        resp = app_client.put(url + "?on_existing=refuse", json={"run.sh": "new"})
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "mod_exists"
        assert app_client.get(url).json()["files"]["run.sh"] == "old"

        resp = app_client.put(url + "?on_existing=replace", json={"run.sh": "new"})
        assert resp.status_code == 200
        assert app_client.get(url).json()["files"] == {"run.sh": "new"}
        assert (
            app_client.put(url + "?on_existing=maybe", json={"run.sh": "x"})
        ).status_code == 422


class TestDeleteCustomMod:
    """Test DELETE /api/custom-files/mods/{mod_id}."""

    def test_delete_success(self, app_client, tmp_path, monkeypatch):
        """Should delete a custom mod."""
        mpath = tmp_path / "cm" / "del-mod"
        mpath.mkdir(parents=True)
        (mpath / "run.sh").write_text("#!/bin/bash", encoding="utf-8")

        resp = app_client.delete("/api/custom-files/mods/del-mod")
        assert resp.status_code == 200
        assert resp.json() == {"deleted": True}

    def test_404_not_found(self, app_client, tmp_path, monkeypatch):
        """Should return 404 for nonexistent mod."""
        resp = app_client.delete("/api/custom-files/mods/nonexistent")
        assert resp.status_code == 404


# ── Upload endpoints ──────────────────────────────────────────────────────


class TestUploadRecipe:
    """Test POST /api/custom-files/recipes/upload."""

    def test_upload_yaml(self, app_client, tmp_path, monkeypatch):
        """Should upload a YAML recipe file."""
        file_content = b"name: Uploaded\nmodel: intel/qwen\ncontainer: vllm"
        resp = app_client.post(
            "/api/custom-files/recipes/upload",
            files={"file": ("uploaded.yaml", file_content, "application/x-yaml")},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == "custom/uploaded"
        assert data["name"] == "Uploaded"


def _zip(entries, *, symlink=(), mode=None):
    """A ZIP in memory: ``entries`` is {path: text}; ``symlink`` names paths
    stored as links; ``mode`` gives a path an external mode."""
    import io
    import stat
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path, text in entries.items():
            info = zipfile.ZipInfo(path)
            info.compress_type = zipfile.ZIP_DEFLATED
            kind = stat.S_IFLNK if path in symlink else stat.S_IFREG
            info.external_attr = ((kind | (mode or {}).get(path, 0o644)) & 0xFFFF) << 16
            zf.writestr(info, text)
    return buf.getvalue()


def _limit(monkeypatch, size):
    """Set the mods' size limit on the real module (``tools`` may name the mock)."""
    import sys

    import spark_pulse.tools.launch_script  # noqa: F401

    monkeypatch.setattr(
        sys.modules["spark_pulse.tools.launch_script"], "MAX_MOD_SIZE", size
    )


class TestUploadMod:
    """Test POST /api/custom-files/mods/upload: the ZIP is the mod."""

    def _post(self, client, data, name="bundle", **form):
        return client.post(
            "/api/custom-files/mods/upload",
            files={"zip_file": ("bundle.zip", data, "application/zip")},
            data={"name": name, **form},
        )

    def test_the_files_of_the_zip_are_saved(self, app_client, tmp_path):
        data = _zip(
            {
                "run.sh": "#!/bin/bash\necho real\n",
                "fix.patch": "--- a\n",
                "lib/x.py": "x=1\n",
            }
        )
        resp = self._post(app_client, data)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["id"] == "custom/bundle" and body["saved"] is True
        mod = tmp_path / "cm" / "bundle"
        assert (mod / "run.sh").read_text() == "#!/bin/bash\necho real\n"
        assert (mod / "fix.patch").read_text() == "--- a\n"
        assert (mod / "lib" / "x.py").read_text() == "x=1\n"
        assert body["files"] == ["fix.patch", "lib/x.py", "run.sh"]

    def test_files_are_written_as_the_editor_writes_them(self, app_client, tmp_path):
        data = _zip({"run.sh": "echo\n"}, mode={"run.sh": 0o755})
        assert self._post(app_client, data).status_code == 200
        assert not (tmp_path / "cm" / "bundle" / "run.sh").stat().st_mode & 0o111

    def test_one_top_level_directory_is_stripped(self, app_client, tmp_path):
        data = _zip({"my-mod/run.sh": "echo\n", "my-mod/a/b.txt": "b"})
        assert self._post(app_client, data).status_code == 200
        assert (tmp_path / "cm" / "bundle" / "run.sh").is_file()
        assert (tmp_path / "cm" / "bundle" / "a" / "b.txt").read_text() == "b"

    def test_finder_noise_is_left_out(self, app_client, tmp_path):
        data = _zip({"run.sh": "echo\n", "__MACOSX/._run.sh": "x", ".DS_Store": "x"})
        assert self._post(app_client, data).status_code == 200
        assert sorted(p.name for p in (tmp_path / "cm" / "bundle").iterdir()) == [
            "run.sh"
        ]

    def test_the_name_defaults_to_the_zip_name(self, app_client):
        resp = app_client.post(
            "/api/custom-files/mods/upload",
            files={
                "zip_file": (
                    "from-file.zip",
                    _zip({"run.sh": "echo\n"}),
                    "application/zip",
                )
            },
        )
        assert resp.status_code == 200 and resp.json()["id"] == "custom/from-file"

    def test_it_shows_in_the_list(self, app_client):
        self._post(app_client, _zip({"run.sh": "#!/bin/bash\n# Does a thing\necho\n"}))
        listed = app_client.get("/api/custom-files/mods/list").json()
        assert [m["id"] for m in listed] == ["custom/bundle"]

    def _refused(self, resp, code, status=400):
        assert resp.status_code == status, resp.text
        detail = resp.json()["detail"]
        assert detail["code"] == code and detail["message"]
        return detail

    def test_an_existing_name_is_refused_and_left_alone(self, app_client, tmp_path):
        self._post(app_client, _zip({"run.sh": "echo one\n"}))
        resp = self._post(app_client, _zip({"run.sh": "echo two\n"}))
        self._refused(resp, "mod_exists", 409)
        assert (tmp_path / "cm" / "bundle" / "run.sh").read_text() == "echo one\n"

    def test_replace_swaps_the_whole_mod(self, app_client, tmp_path):
        self._post(app_client, _zip({"run.sh": "echo one\n", "old.txt": "old"}))
        resp = self._post(app_client, _zip({"run.sh": "echo two\n"}), replace="true")
        assert resp.status_code == 200, resp.text
        mod = tmp_path / "cm" / "bundle"
        assert (mod / "run.sh").read_text() == "echo two\n"
        assert not (mod / "old.txt").exists()
        assert [p.name for p in (tmp_path / "cm").iterdir()] == ["bundle"]

    @pytest.mark.parametrize(
        "name",
        ["..", "a/b", "a\\b", ".", ".hidden", "a\x00b", "n" * 300],
        ids=["dots", "slash", "backslash", "dot", "leading-dot", "nul", "long"],
    )
    def test_a_name_other_mods_could_not_have_is_refused(self, app_client, name):
        resp = self._post(app_client, _zip({"run.sh": "echo\n"}), name=name)
        self._refused(resp, "bad_name")

    def test_no_file_is_refused(self, app_client):
        resp = app_client.post("/api/custom-files/mods/upload", data={"name": "x"})
        self._refused(resp, "no_file")

    def test_something_that_is_not_a_zip_is_refused(self, app_client):
        self._refused(self._post(app_client, b"not a zip"), "not_a_zip")

    def test_a_zip_without_run_sh_is_refused(self, app_client, tmp_path):
        self._refused(self._post(app_client, _zip({"readme.md": "x"})), "no_run_sh")
        assert list((tmp_path / "cm").iterdir()) == []

    def test_run_sh_below_the_top_is_not_run_sh(self, app_client):
        data = _zip({"a/run.sh": "echo\n", "b/x": "x"})
        self._refused(self._post(app_client, data), "no_run_sh")

    @pytest.mark.parametrize(
        "path",
        [
            "../run.sh",
            "/etc/run.sh",
            "a/../../run.sh",
            "C:/run.sh",
            "a//run.sh",
            "a\\run.sh",
        ],
    )
    def test_a_path_that_leaves_the_mod_is_refused(self, app_client, tmp_path, path):
        data = _zip({"run.sh": "echo\n", path: "x"})
        self._refused(self._post(app_client, data), "unsafe_path")
        assert list((tmp_path / "cm").iterdir()) == []
        assert not (tmp_path / "run.sh").exists() and not (tmp_path / "etc").exists()

    def test_a_link_is_refused(self, app_client, tmp_path):
        data = _zip({"run.sh": "echo\n", "passwd": "/etc/passwd"}, symlink={"passwd"})
        self._refused(self._post(app_client, data), "link")
        assert list((tmp_path / "cm").iterdir()) == []

    def test_a_device_or_fifo_is_refused(self, app_client):
        import io
        import stat
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("run.sh", "echo\n")
            info = zipfile.ZipInfo("pipe")
            info.external_attr = (stat.S_IFIFO | 0o644) << 16
            zf.writestr(info, "")
        self._refused(self._post(app_client, buf.getvalue()), "special_file")

    def test_an_encrypted_entry_is_refused(self, app_client):
        data = bytearray(_zip({"run.sh": "echo\n"}))
        # Set the "encrypted" bit in the local and the central header.
        import struct

        for sig in (b"PK\x03\x04", b"PK\x01\x02"):
            at = data.find(sig) + (6 if sig == b"PK\x03\x04" else 8)
            flags = struct.unpack_from("<H", data, at)[0] | 1
            struct.pack_into("<H", data, at, flags)
        self._refused(self._post(app_client, bytes(data)), "encrypted")

    def test_too_many_files_are_refused(self, app_client):
        entries = {"run.sh": "echo\n"}
        entries.update({f"f{i}.txt": "x" for i in range(custom_files.MAX_MOD_FILES)})
        self._refused(self._post(app_client, _zip(entries)), "too_many_files")

    def test_a_zip_over_the_packed_limit_is_refused(self, app_client, monkeypatch):
        monkeypatch.setattr(custom_files, "MAX_MOD_ZIP_BYTES", 1000)
        monkeypatch.setattr("spark_pulse.routers.custom_files.MAX_MOD_ZIP_BYTES", 1000)
        import os

        data = _zip({"run.sh": "echo\n", "blob": os.urandom(4000).hex()})
        self._refused(self._post(app_client, data), "zip_too_large")

    def test_files_over_the_unpacked_limit_are_refused(self, app_client, monkeypatch):
        _limit(monkeypatch, 1000)
        data = _zip({"run.sh": "echo\n", "big": "x" * 5000})
        self._refused(self._post(app_client, data), "too_large_unpacked")

    def test_a_damaged_entry_is_refused_not_a_server_error(self, app_client, tmp_path):
        data = bytearray(_zip({"run.sh": "echo\n", "big": "x" * 400}))
        # Stored data of run.sh sits right after its local header; flip a byte.
        at = data.find(b"echo")
        if at == -1:
            at = 30 + len("run.sh") + 2
        data[at] ^= 0xFF
        self._refused(self._post(app_client, bytes(data)), "not_a_zip")
        assert list((tmp_path / "cm").iterdir()) == []

    def test_a_large_file_that_compresses_well_is_accepted(self, app_client):
        # A 2 MB JSON squeezes far past ten to one and is not a bomb: the
        # packed size, the unpacked bytes and the file count are the bounds.
        data = _zip(
            {"run.sh": "echo\n", "data.json": "[" + "0," * (1024 * 1024) + "0]"}
        )
        assert self._post(app_client, data).status_code == 200

    def test_a_file_and_a_folder_of_one_name_are_refused_in_either_order(
        self, app_client, tmp_path
    ):
        for entries in (
            {"run.sh": "echo\n", "a": "x", "a/b": "y"},
            {"run.sh": "echo\n", "a/b": "y", "a": "x"},
        ):
            self._refused(self._post(app_client, _zip(entries)), "path_conflict")
        assert list((tmp_path / "cm").iterdir()) == []

    def test_a_hidden_file_is_refused_by_name_and_noise_is_skipped(self, app_client):
        resp = self._post(app_client, _zip({"run.sh": "echo\n", "lib/.env": "x"}))
        assert self._refused(resp, "hidden_file")["params"]["path"] == "lib/.env"
        data = _zip({"run.sh": "echo\n", "__MACOSX/._run.sh": "x", "d/.DS_Store": "x"})
        assert self._post(app_client, data, name="ok").status_code == 200

    @pytest.mark.parametrize("path", ["a\x01", "x" * 101], ids=["control", "long"])
    def test_a_path_a_filesystem_cannot_hold_is_refused_not_a_500(
        self, app_client, path
    ):
        resp = self._post(app_client, _zip({"run.sh": "echo\n", path: "x"}))
        self._refused(resp, "bad_path")

    def test_a_failure_to_save_is_not_reported_as_an_existing_mod(
        self, app_client, tmp_path, monkeypatch
    ):
        import spark_pulse.tools.custom_files as cf

        def no_space(*_a, **_k):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(cf, "_unpack", no_space)
        resp = self._post(app_client, _zip({"run.sh": "echo\n"}))
        self._refused(resp, "save_failed", 500)
        assert list((tmp_path / "cm").iterdir()) == []

    def test_a_replace_that_cannot_finish_keeps_the_old_mod(
        self, app_client, tmp_path, monkeypatch
    ):
        self._post(app_client, _zip({"run.sh": "echo one\n"}))
        real = Path.rename

        def fail_the_second(self_, to):
            if self_.name.startswith(".upload-"):
                raise OSError(13, "Permission denied")
            return real(self_, to)

        with monkeypatch.context() as m:
            m.setattr(Path, "rename", fail_the_second)
            resp = self._post(
                app_client, _zip({"run.sh": "echo two\n"}), replace="true"
            )
        self._refused(resp, "save_failed", 500)
        assert (tmp_path / "cm" / "bundle" / "run.sh").read_text() == "echo one\n"
        assert [p.name for p in (tmp_path / "cm").iterdir()] == ["bundle"]

    def test_a_failed_rollback_never_deletes_the_old_mod(
        self, app_client, tmp_path, monkeypatch
    ):
        """If the old mod cannot be put back it stays in .replaced-*, and the
        next upload restores it."""
        self._post(app_client, _zip({"run.sh": "echo one\n"}))
        real = Path.rename

        def fail_after_retiring(self_, to):
            if self_.name.startswith(".upload-") or self_.parent.name.startswith(
                ".replaced-"
            ):
                raise OSError(13, "Permission denied")
            return real(self_, to)

        with monkeypatch.context() as m:
            m.setattr(Path, "rename", fail_after_retiring)
            resp = self._post(
                app_client, _zip({"run.sh": "echo two\n"}), replace="true"
            )
        self._refused(resp, "save_failed", 500)
        cm = tmp_path / "cm"
        assert not (cm / "bundle").exists()
        held = [p for p in cm.iterdir() if p.name.startswith(".replaced-")]
        assert (held[0] / "bundle" / "run.sh").read_text() == "echo one\n"
        # The next upload, of another mod, puts it back first.
        assert (
            self._post(app_client, _zip({"run.sh": "echo\n"}), name="b").status_code
            == 200
        )
        assert (cm / "bundle" / "run.sh").read_text() == "echo one\n"
        assert sorted(p.name for p in cm.iterdir()) == ["b", "bundle"]

    def test_a_stale_unpack_is_cleared_by_the_next_upload(self, app_client, tmp_path):
        stale = tmp_path / "cm" / ".upload-abc"
        stale.mkdir(parents=True)
        (stale / "run.sh").write_text("x")
        assert self._post(app_client, _zip({"run.sh": "echo\n"})).status_code == 200
        assert not stale.exists()

    def test_a_dangerous_run_sh_is_refused_as_a_deploy_would(
        self, app_client, tmp_path
    ):
        data = _zip({"run.sh": "#!/bin/bash\nrm -rf /\n"})
        detail = self._refused(self._post(app_client, data), "mod_refused")
        assert "rm" in detail["params"]["reasons"]
        assert list((tmp_path / "cm").iterdir()) == []

    def test_the_network_policy_applies(self, app_client, monkeypatch):
        from spark_pulse.config import config

        monkeypatch.setattr(
            type(config), "mod_network_policy", property(lambda self: "deny")
        )
        data = _zip({"run.sh": "#!/bin/bash\ncurl http://example.com\n"})
        self._refused(self._post(app_client, data), "mod_refused")

    def test_a_warning_is_reported_and_the_mod_saved(self, app_client):
        data = _zip({"run.sh": "#!/bin/bash\nsudo true\n"})
        resp = self._post(app_client, data)
        assert resp.status_code == 200
        assert any("sudo" in w for w in resp.json()["warnings"])


# ── Validation ──────────────────────────────────────────────────────────────


V1_RECIPE = """
name: A v1 Recipe
model: org/model-name
container: vllm-node
command: vllm serve org/model-name --port {port}
defaults:
  port: 8000
""".strip()

V2_RECIPE = """
recipe_version: "2"
name: A v2 Recipe
model: org/model-name
engine: vllm
params:
  port: 8000
engines:
  vllm:
    args: --enable-prefix-caching
""".strip()


class TestValidateRecipe:
    """``POST /api/custom-files/recipes/validate``.

    The endpoint used to check three fields of its own — ``name``, ``model``
    and ``container`` — and ``container`` is a *v1* field. A v2 recipe names an
    ``engine`` and has no container, so the editor refused every valid one with
    "container is required", which is not a thing wrong with the recipe. It
    answers through the same parser a deploy uses now.
    """

    def test_a_v1_recipe_is_accepted(self, app_client):
        response = app_client.post(
            "/api/custom-files/recipes/validate", json={"content": V1_RECIPE}
        )

        assert response.status_code == 200, response.text
        assert response.json() == {
            "valid": True,
            "name": "A v1 Recipe",
            "recipe_version": "1",
            "model": "org/model-name",
        }

    def test_a_v2_recipe_is_accepted(self, app_client):
        """The bug this endpoint had: a valid v2 recipe was refused outright."""
        response = app_client.post(
            "/api/custom-files/recipes/validate", json={"content": V2_RECIPE}
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["valid"] is True
        assert body["recipe_version"] == "2"
        assert body["name"] == "A v2 Recipe"

    def test_a_v2_recipe_is_not_asked_for_a_container(self, app_client):
        response = app_client.post(
            "/api/custom-files/recipes/validate", json={"content": V2_RECIPE}
        )

        assert "container" not in response.text

    def test_each_problem_is_reported_against_its_own_field(self, app_client):
        """One sentence tells you something is wrong; a field tells you where."""
        response = app_client.post(
            "/api/custom-files/recipes/validate", json={"content": "name: Only a name"}
        )

        assert response.status_code == 400
        detail = response.json()["detail"]
        paths = {e["path"] for e in detail["errors"]}
        assert "container" in paths
        assert "command" in paths
        assert detail["message"]

    def test_a_version_nothing_implements_is_refused_by_name(self, app_client):
        response = app_client.post(
            "/api/custom-files/recipes/validate",
            json={"content": 'recipe_version: "9"\nname: Future\n'},
        )

        assert response.status_code == 400
        assert "recipe_version" in str(response.json()["detail"])

    def test_yaml_that_is_not_a_mapping_is_refused(self, app_client):
        response = app_client.post(
            "/api/custom-files/recipes/validate", json={"content": "- just\n- a list\n"}
        )

        assert response.status_code == 400

    def test_broken_yaml_is_refused_rather_than_raised(self, app_client):
        response = app_client.post(
            "/api/custom-files/recipes/validate", json={"content": "name: [unclosed\n"}
        )

        assert response.status_code == 400

    def test_empty_content_says_so(self, app_client):
        response = app_client.post(
            "/api/custom-files/recipes/validate", json={"content": "   "}
        )

        assert response.status_code == 400
        assert "empty" in str(response.json()["detail"]).lower()
