"""Custom recipes, mods, registries and installed OCI recipes shared across
replicas (#314). Two replicas are two sets of directories on one database."""

from __future__ import annotations

import pytest
from sqlalchemy import select

import spark_pulse.tools.oci_registry as oci
from spark_pulse import cluster, db, library_store
from spark_pulse.tools import custom_files


@pytest.fixture
def ha(tmp_path, monkeypatch):
    path = cluster.generate_key_file(tmp_path / "cluster.key")
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(path))
    monkeypatch.setattr(cluster, "postgres_configured", lambda: True)
    assert cluster.ha_mode()


class Replica:
    """One replica's directories, switched in with :meth:`use`."""

    def __init__(self, root, monkeypatch):
        self.root = root
        self.monkeypatch = monkeypatch

    def use(self):
        r = self.root
        patch = self.monkeypatch.setattr
        patch(custom_files, "_CUSTOM_RECIPES_DIR", r / "custom-recipes")
        patch(custom_files, "_CUSTOM_MODS_DIR", r / "custom-mods")
        patch(oci, "RECIPES_DIR", r / "recipes")
        patch(oci, "REGISTRIES_CONFIG", r / "registries.yaml")
        return self


@pytest.fixture
def two(tmp_path, monkeypatch):
    return (
        Replica(tmp_path / "a", monkeypatch),
        Replica(tmp_path / "b", monkeypatch),
    )


def rows(kind=None):
    with db.session_scope() as session:
        query = select(library_store.LibraryFileRow)
        if kind:
            query = query.where(library_store.LibraryFileRow.kind == kind)
        return sorted(r.path for r in session.scalars(query))


def test_outside_ha_mode_files_stay_and_no_rows_exist(tmp_path, monkeypatch):
    Replica(tmp_path / "a", monkeypatch).use()
    assert not cluster.ha_mode()
    custom_files.save_custom_recipe("custom/mine", "name: Mine\n")
    custom_files.save_custom_mod("custom/m", {"run.sh": "echo"})
    assert (custom_files.custom_recipes_dir() / "mine.yaml").exists()
    library_store.sync_to_files()
    assert rows() == []


def test_a_recipe_a_multi_file_mod_and_a_registry_reach_the_other_replica(ha, two):
    a, b = two
    a.use()
    custom_files.upload_custom_recipe(b"name: Up\n", "up.yaml")
    mod = {"run.sh": "# d\necho", "sub/x.patch": "diff", "t.jinja": "{{x}}"}
    custom_files.save_custom_mod("custom/m", mod)
    oci.add_registry({"name": "mine", "url": "oci://example/x"})
    b.use()
    library_store.sync_to_files()
    content = custom_files.get_custom_recipe_content("custom/up")["content"]
    assert content == "name: Up\n"
    assert custom_files.get_custom_mod_files("custom/m")["files"] == mod
    assert any(r["name"] == "mine" for r in oci._load_registries())
    ids = {r["id"] for r in custom_files.discover_custom_recipes()}
    assert ids == {"custom/up"}


def test_a_deletion_on_one_replica_is_gone_on_the_other_after_the_lease(ha, two):
    a, b = two
    a.use()
    custom_files.save_custom_recipe("custom/x", "name: X\n")
    custom_files.save_custom_mod("custom/m", {"run.sh": "echo", "sub/y": "1"})
    b.use()
    library_store.sync_to_files()
    assert (custom_files.custom_recipes_dir() / "x.yaml").exists()
    a.use()
    assert custom_files.delete_custom_recipe("custom/x")
    assert custom_files.delete_custom_mod("custom/m")
    b.use()
    library_store.sync_to_files()
    assert not (custom_files.custom_recipes_dir() / "x.yaml").exists()
    assert not (custom_files.custom_mods_dir() / "m").exists()


def test_an_installed_oci_recipe_and_its_sidecar_are_shared_by_stem(ha, two):
    a, b = two
    a.use()
    oci.RECIPES_DIR.mkdir(parents=True)
    (oci.RECIPES_DIR / "bonsai.yaml").write_text("name: Bonsai\n")
    (oci.RECIPES_DIR / "bonsai.yaml.meta").write_text("digest: abc\n")
    library_store.push(library_store.OCI_RECIPES)
    b.use()
    library_store.sync_to_files()
    assert (oci.RECIPES_DIR / "bonsai.yaml").read_text() == "name: Bonsai\n"
    assert (oci.RECIPES_DIR / "bonsai.yaml.meta").read_text() == "digest: abc\n"


def test_the_first_ha_start_imports_once_and_renames_stems_before_it(ha, two):
    a, b = two
    a.use()
    oci.RECIPES_DIR.mkdir(parents=True)
    (oci.RECIPES_DIR / "Bonsai 2 (x).yaml").write_text("name: Bonsai 2 (x)\n")
    (oci.RECIPES_DIR / "Bonsai 2 (x).yaml.meta").write_text("digest: abc\n")
    custom_files.custom_recipes_dir().mkdir(parents=True)
    (custom_files.custom_recipes_dir() / "keep.yaml").write_text("name: K\n")
    assert library_store.import_files() is True
    assert library_store.import_files() is False
    # The files stay where they were (renamed to the slug); rows hold slugs.
    assert (oci.RECIPES_DIR / "bonsai-2-x.yaml").exists()
    paths = rows(library_store.OCI_RECIPES)
    assert "bonsai-2-x.yaml" in paths
    assert not any("(" in p for p in paths)
    # A second replica's own file is not imported, and the rename does not run
    # on the rows again.
    b.use()
    oci.RECIPES_DIR.mkdir(parents=True)
    (oci.RECIPES_DIR / "Other.yaml").write_text("name: O\n")
    library_store.sync_to_files()
    assert not (oci.RECIPES_DIR / "Other.yaml").exists()
    assert (oci.RECIPES_DIR / "bonsai-2-x.yaml").exists()


def test_a_hidden_temporary_file_is_not_part_of_the_library(ha, two):
    a, _ = two
    a.use()
    custom_files.save_custom_recipe("custom/x", "name: X\n")
    (custom_files.custom_recipes_dir() / ".x.yaml.123.tmp").write_text("partial")
    library_store.push(library_store.CUSTOM_RECIPES)
    assert rows() == ["x.yaml"]
