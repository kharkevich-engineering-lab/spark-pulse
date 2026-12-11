"""Custom recipes, mods, registries and installed OCI recipes shared across
replicas (#314). Two replicas are two sets of directories on one database."""

from __future__ import annotations

import pytest
from sqlalchemy import select

import spark_pulse.tools.oci_registry as oci
from spark_pulse import cluster, db, library_store
from spark_pulse.tools import custom_files


@pytest.fixture(autouse=True)
def _pruned(tmp_path, monkeypatch):
    monkeypatch.setattr(library_store, "pruned_dir", lambda: tmp_path / "pruned")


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
    # ... it is set aside, not deleted.
    kept = list(library_store.pruned_dir().rglob("Other.yaml"))
    assert len(kept) == 1 and kept[0].read_text() == "name: O\n"
    assert (oci.RECIPES_DIR / "bonsai-2-x.yaml").exists()


def test_a_hidden_temporary_file_is_not_part_of_the_library(ha, two):
    a, _ = two
    a.use()
    custom_files.save_custom_recipe("custom/x", "name: X\n")
    (custom_files.custom_recipes_dir() / ".x.yaml.123.tmp").write_text("partial")
    library_store.push(library_store.CUSTOM_RECIPES)
    assert rows() == ["x.yaml"]


def test_concurrent_uploads_are_both_kept(ha, two):
    import threading

    a, _ = two
    a.use()
    gate = threading.Barrier(2)

    def upload(name):
        gate.wait()
        custom_files.upload_custom_recipe(f"name: {name}\n".encode(), f"{name}.yaml")

    threads = [threading.Thread(target=upload, args=(n,)) for n in ("one", "two")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert rows(library_store.CUSTOM_RECIPES) == ["one.yaml", "two.yaml"]
    assert {p.name for p in custom_files.custom_recipes_dir().iterdir()} == {
        "one.yaml",
        "two.yaml",
    }


def test_a_standby_changes_its_own_files_and_no_row(ha, two, monkeypatch):
    from spark_pulse.tools import leadership

    a, _ = two
    a.use()
    monkeypatch.setattr(leadership, "is_leader", lambda: False)
    custom_files.save_custom_recipe("custom/x", "name: X\n")
    assert (custom_files.custom_recipes_dir() / "x.yaml").exists()
    assert rows() == []


def test_nothing_is_pruned_before_the_import_and_a_failed_import_stops_the_save(
    ha, two, monkeypatch
):
    a, _ = two
    a.use()
    custom_files.custom_recipes_dir().mkdir(parents=True)
    keep = custom_files.custom_recipes_dir() / "keep.yaml"
    keep.write_text("name: K\n")
    library_store.pull()  # no rows: the file is imported, never pruned
    assert keep.exists()

    def boom(kind):
        raise RuntimeError("database down")

    monkeypatch.setattr(library_store, "import_kind", boom)
    with pytest.raises(RuntimeError):
        custom_files.save_custom_recipe("custom/new", "name: N\n")
    assert keep.exists()
    assert not (custom_files.custom_recipes_dir() / "new.yaml").exists()
    assert rows() == ["keep.yaml"]  # the earlier pull imported it, not removed it


def test_a_symlinked_recipe_is_shared_and_survives_a_pull(ha, two, tmp_path):
    a, _ = two
    a.use()
    real = tmp_path / "elsewhere.yaml"
    real.write_text("name: Linked\n")
    custom_files.custom_recipes_dir().mkdir(parents=True)
    link = custom_files.custom_recipes_dir() / "linked.yaml"
    link.symlink_to(real)
    library_store.import_files()
    assert rows(library_store.CUSTOM_RECIPES) == ["linked.yaml"]
    library_store.pull()
    assert link.is_symlink() and link.read_text() == "name: Linked\n"


def test_registry_credentials_are_sealed_in_the_row(ha, two):
    a, b = two
    a.use()
    oci.add_registry(
        {"name": "p", "url": "oci://x/y", "auth": {"token": "tok-secret-123"}}
    )
    with db.session_scope() as session:
        row = session.scalars(
            select(library_store.LibraryFileRow).where(
                library_store.LibraryFileRow.kind == library_store.REGISTRIES
            )
        ).one()
        assert b"tok-secret-123" not in bytes(row.content)
        assert "tok-secret-123" not in row.sha256
    b.use()
    library_store.sync_to_files()
    regs = {r["name"]: r for r in oci._load_registries()}
    assert regs["p"]["auth"]["token"] == "tok-secret-123"


def test_the_outermost_call_pushes_every_kind_a_nested_one_touched(ha, two):
    a, _ = two
    a.use()
    with library_store.syncing(library_store.CUSTOM_RECIPES):
        custom_files.custom_recipes_dir().mkdir(parents=True, exist_ok=True)
        (custom_files.custom_recipes_dir() / "r.yaml").write_text("name: R\n")
        with library_store.syncing(library_store.CUSTOM_MODS):
            (custom_files.custom_mods_dir() / "m").mkdir(parents=True)
            (custom_files.custom_mods_dir() / "m" / "run.sh").write_text("echo")
    assert rows() == ["m/run.sh", "r.yaml"]


def test_an_overlong_path_is_skipped_not_fatal(ha, two):
    a, _ = two
    a.use()
    root = custom_files.custom_mods_dir() / "m"
    root.mkdir(parents=True)
    (root / "run.sh").write_text("echo")
    (root / ("x" * 250)).mkdir()
    (root / ("x" * 250) / ("y" * 250)).write_text("big path")
    assert library_store.import_files() is True
    assert rows() == ["m/run.sh"]


def test_a_replica_joining_later_contributes_the_kinds_the_cluster_lacks(ha, two):
    a, b = two
    a.use()
    custom_files.custom_recipes_dir().mkdir(parents=True)
    (custom_files.custom_recipes_dir() / "r.yaml").write_text("name: R\n")
    assert library_store.import_files() is True
    b.use()
    oci.RECIPES_DIR.mkdir(parents=True)
    (oci.RECIPES_DIR / "bonsai.yaml").write_text("name: B\n")
    oci.REGISTRIES_CONFIG.write_text("registries: []\n")
    library_store.sync_to_files()
    assert rows(library_store.OCI_RECIPES) == ["bonsai.yaml"]
    assert rows(library_store.REGISTRIES) == ["registries.yaml"]
    assert (oci.RECIPES_DIR / "bonsai.yaml").exists()
    assert oci.REGISTRIES_CONFIG.exists()
    # and the other replica's recipe reached it
    assert (custom_files.custom_recipes_dir() / "r.yaml").exists()


def test_a_skipped_file_keeps_its_row_and_its_bytes(ha, two, monkeypatch):
    a, _ = two
    a.use()
    custom_files.save_custom_recipe("custom/big", "name: Big\n")
    assert rows() == ["big.yaml"]
    monkeypatch.setattr(library_store, "MAX_BYTES", 3)
    library_store.push(library_store.CUSTOM_RECIPES)
    assert rows() == ["big.yaml"]
    library_store.pull(library_store.CUSTOM_RECIPES)
    assert (custom_files.custom_recipes_dir() / "big.yaml").read_text() == "name: Big\n"
    assert not library_store.pruned_dir().exists()


# -- #404: renames are pushed, failures push nothing, fetches hold no lock -----------


def _spy_push(monkeypatch):
    calls = []
    real = library_store.push

    def spy(*kinds):
        calls.append(kinds)
        return real(*kinds)

    monkeypatch.setattr(library_store, "push", spy)
    return calls


def test_a_listing_that_renames_pushes_once_and_one_that_changes_nothing_pushes_nothing(
    ha, two, monkeypatch
):
    a, _ = two
    a.use()
    oci.RECIPES_DIR.mkdir(parents=True)
    (oci.RECIPES_DIR / "seed.yaml").write_text("name: seed\n")
    library_store.import_files()
    (oci.RECIPES_DIR / "Bonsai 2 (x).yaml").write_text("name: Bonsai 2 (x)\n")
    (oci.RECIPES_DIR / "Bonsai 2 (x).yaml.meta").write_text("digest: abc\n")
    # Rows written before the slug rule held the old stem.
    library_store.push(library_store.OCI_RECIPES)
    calls = _spy_push(monkeypatch)
    oci.list_oci_recipes()
    assert calls == [(library_store.OCI_RECIPES,)]
    paths = rows(library_store.OCI_RECIPES)
    assert "bonsai-2-x.yaml" in paths and "bonsai-2-x.yaml.meta" in paths
    assert not any("(" in p for p in paths)
    assert "previous_names" in (oci.RECIPES_DIR / "bonsai-2-x.yaml.meta").read_text()
    oci.list_oci_recipes()
    assert len(calls) == 1


def test_a_failing_mutation_pushes_nothing_and_keeps_its_exception(
    ha, two, monkeypatch
):
    a, _ = two
    a.use()
    calls = _spy_push(monkeypatch)

    class Boom(Exception):
        pass

    with pytest.raises(Boom):
        with library_store.syncing(library_store.CUSTOM_RECIPES):
            raise Boom("nope")
    assert calls == []
    assert library_store._frame.kinds is None


def test_a_failing_push_after_a_good_mutation_is_logged_and_raised(
    ha, two, monkeypatch, caplog
):
    a, _ = two
    a.use()

    def broken(*kinds):
        raise RuntimeError("db gone")

    monkeypatch.setattr(library_store, "push", broken)
    with pytest.raises(RuntimeError, match="db gone"):
        with library_store.syncing(library_store.CUSTOM_RECIPES):
            custom_files.custom_recipes_dir().mkdir(parents=True, exist_ok=True)
            (custom_files.custom_recipes_dir() / "r.yaml").write_text("name: R\n")
    assert "could not push" in caplog.text


def test_a_slow_fetch_does_not_block_another_oci_write(ha, two, monkeypatch):
    import threading

    a, _ = two
    a.use()
    started, release = threading.Event(), threading.Event()

    def slow(*args, **kwargs):
        started.set()
        assert release.wait(10)
        raise RuntimeError("registry gave up")

    monkeypatch.setattr(oci, "_pull_oci_to_layout", slow)
    monkeypatch.setattr(oci, "get_default_registry", lambda: {"name": "r", "url": "u"})
    errors = []

    def install():
        try:
            oci.install_oci_recipe("c", "r", "1")
        except RuntimeError as exc:
            errors.append(exc)

    worker = threading.Thread(target=install)
    worker.start()
    assert started.wait(10)
    done = threading.Event()

    def other_write():
        with library_store.syncing(library_store.OCI_RECIPES):
            pass
        done.set()

    other = threading.Thread(target=other_write)
    other.start()
    try:
        assert done.wait(5), "the fetch is holding the kind's lock"
    finally:
        release.set()
        worker.join(10)
        other.join(10)
    assert len(errors) == 1


def _collection(*names):
    return [
        {"filename": f"{n}.yaml", "content": f"name: {n}\n", "digest": f"sha256:{n}"}
        for n in names
    ]


def test_a_collection_install_failing_on_the_second_recipe_leaves_nothing_behind(
    ha, two, monkeypatch
):
    a, _ = two
    a.use()
    oci.RECIPES_DIR.mkdir(parents=True)
    (oci.RECIPES_DIR / "keep.yaml").write_text("name: keep\n")
    library_store.import_files()
    before = rows(library_store.OCI_RECIPES)
    monkeypatch.setattr(
        oci,
        "_fetch_collection",
        lambda *args, **kwargs: ({"name": "r"}, _collection("one", "two")),
    )
    real_meta = oci._write_recipe_meta

    def meta(filename, *args, **kwargs):
        if filename == "two.yaml":
            raise OSError("disk full")
        return real_meta(filename, *args, **kwargs)

    monkeypatch.setattr(oci, "_write_recipe_meta", meta)
    calls = _spy_push(monkeypatch)
    with pytest.raises(OSError, match="disk full"):
        oci.install_collection("c", "1")
    assert calls == []
    assert sorted(p.name for p in oci.RECIPES_DIR.iterdir()) == ["keep.yaml"]
    assert rows(library_store.OCI_RECIPES) == before == ["keep.yaml"]


def test_a_failed_change_puts_back_what_it_changed_and_removed(ha, two):
    a, _ = two
    a.use()
    oci.RECIPES_DIR.mkdir(parents=True)
    (oci.RECIPES_DIR / "x.yaml").write_text("name: x\n")
    (oci.RECIPES_DIR / "y.yaml").write_text("name: y\n")
    library_store.import_files()
    with pytest.raises(RuntimeError):
        with library_store.syncing(library_store.OCI_RECIPES):
            (oci.RECIPES_DIR / "x.yaml").write_text("changed\n")
            (oci.RECIPES_DIR / "y.yaml").unlink()
            raise RuntimeError("boom")
    assert (oci.RECIPES_DIR / "x.yaml").read_text() == "name: x\n"
    assert (oci.RECIPES_DIR / "y.yaml").read_text() == "name: y\n"


def test_update_reads_its_defaults_from_the_pulled_meta(ha, two, monkeypatch):
    a, b = two
    a.use()
    oci.RECIPES_DIR.mkdir(parents=True)
    (oci.RECIPES_DIR / "alpha.yaml").write_text("name: alpha\n")
    oci._write_recipe_meta("alpha.yaml", "reg", "pack", "3.0.0", "sha256:x")
    library_store.import_files()
    b.use()  # another replica's directory, empty until it pulls
    seen = []

    def fetch(*args):
        seen.append(args)
        return {"name": "reg"}, {}

    monkeypatch.setattr(oci, "_fetch_recipe", fetch)
    monkeypatch.setattr(oci, "_write_recipe", lambda *a, **k: {"action": "updated"})
    oci.update_oci_recipe("alpha.yaml", "pack")
    assert seen == [("pack", "alpha.yaml", "3.0.0", "reg")]


def test_update_refuses_when_the_meta_goes_between_fetch_and_write(
    ha, two, monkeypatch
):
    a, _ = two
    a.use()
    oci.RECIPES_DIR.mkdir(parents=True)
    (oci.RECIPES_DIR / "alpha.yaml").write_text("name: alpha\n")
    oci._write_recipe_meta("alpha.yaml", "reg", "pack", "1.0.0", "sha256:x")
    library_store.import_files()

    def fetch(*args):
        oci.uninstall_oci_recipe("alpha.yaml")  # somebody else, meanwhile
        return {"name": "reg"}, {}

    monkeypatch.setattr(oci, "_fetch_recipe", fetch)
    written = []
    monkeypatch.setattr(oci, "_write_recipe", lambda *a, **k: written.append(a))
    with pytest.raises(ValueError, match="not an OCI-installed recipe"):
        oci.update_oci_recipe("alpha.yaml", "pack")
    assert written == []


def test_the_rename_sweep_waits_inside_a_frame_that_would_break_the_lock_order(ha, two):
    a, _ = two
    a.use()
    oci.RECIPES_DIR.mkdir(parents=True)
    (oci.RECIPES_DIR / "seed.yaml").write_text("name: seed\n")
    library_store.import_files()
    (oci.RECIPES_DIR / "Old Stem.yaml").write_text("name: O\n")
    library_store.push(library_store.OCI_RECIPES)
    with library_store.syncing(library_store.REGISTRIES):
        assert oci.normalize_installed_recipe_names() == []
        assert (oci.RECIPES_DIR / "Old Stem.yaml").exists()
    assert oci.normalize_installed_recipe_names()
    assert (oci.RECIPES_DIR / "old-stem.yaml").exists()
    assert "old-stem.yaml" in rows(library_store.OCI_RECIPES)


def test_apply_updates_pulls_once_and_pushes_once(ha, two, monkeypatch):
    a, _ = two
    a.use()
    monkeypatch.setattr(
        oci,
        "_fetch_collection",
        lambda name, version, reg: ({"name": "r"}, _collection(name)),
    )
    calls = _spy_push(monkeypatch)
    results = oci.apply_updates(
        [
            {"collection": "c1", "target_version": "1"},
            {"collection": "c2", "target_version": "1"},
        ]
    )
    assert [r["success"] for r in results] == [True, True]
    assert calls == [(library_store.OCI_RECIPES,)]
    assert "c1.yaml" in rows(library_store.OCI_RECIPES)
    assert "c2.yaml" in rows(library_store.OCI_RECIPES)


def test_apply_updates_pushes_the_good_collection_and_not_the_one_that_failed_halfway(
    ha, two, monkeypatch
):
    a, _ = two
    a.use()
    monkeypatch.setattr(
        oci,
        "_fetch_collection",
        lambda name, version, reg: ({"name": "r"}, _collection(name)),
    )
    real_meta = oci._write_recipe_meta

    def meta(filename, *args, **kwargs):
        if filename == "c2.yaml":
            raise OSError("disk full")  # after c2.yaml itself was written
        return real_meta(filename, *args, **kwargs)

    monkeypatch.setattr(oci, "_write_recipe_meta", meta)
    calls = _spy_push(monkeypatch)
    results = oci.apply_updates(
        [
            {"collection": "c1", "target_version": "1"},
            {"collection": "c2", "target_version": "1"},
        ]
    )
    assert [r["success"] for r in results] == [True, False]
    assert "disk full" in results[1]["error"]
    assert calls == [(library_store.OCI_RECIPES,)]
    assert not (oci.RECIPES_DIR / "c2.yaml").exists()
    assert (oci.RECIPES_DIR / "c1.yaml").exists()
    assert rows(library_store.OCI_RECIPES) == ["c1.yaml", "c1.yaml.meta"]


def test_a_two_kind_push_that_fails_on_the_second_says_it_is_partial(
    ha, two, monkeypatch
):
    a, _ = two
    a.use()
    real_push = library_store.push

    def push(*kinds):
        if kinds == (library_store.REGISTRIES,):
            raise RuntimeError("database went away")
        return real_push(*kinds)

    monkeypatch.setattr(library_store, "push", push)
    oci.RECIPES_DIR.mkdir(parents=True, exist_ok=True)
    with pytest.raises(
        library_store.PartialPush, match="partial.*oci-recipes.*registries"
    ) as err:
        with library_store.syncing(library_store.OCI_RECIPES, library_store.REGISTRIES):
            (oci.RECIPES_DIR / "one.yaml").write_text("name: one\n")
            oci.REGISTRIES_CONFIG.write_text("registries: []\n")
    assert not isinstance(err.value, RuntimeError)
    import copy
    import pickle

    for clone in (copy.copy(err.value), pickle.loads(pickle.dumps(err.value))):
        assert clone.pushed == err.value.pushed and clone.failed == err.value.failed
    assert err.value.pushed == [library_store.OCI_RECIPES]
    assert err.value.failed == [library_store.REGISTRIES]
    assert "database went away" in str(err.value.__cause__)
    # the kind that pushed keeps its file and rows; the other is put back
    assert (oci.RECIPES_DIR / "one.yaml").exists()
    assert rows(library_store.OCI_RECIPES) == ["one.yaml"]
    assert not oci.REGISTRIES_CONFIG.exists()
    assert rows(library_store.REGISTRIES) == []


def test_a_failed_push_of_one_kind_leaves_no_rows_of_it(ha, two, monkeypatch):
    """push(kind) is one transaction: a failure part-way writes nothing, so a
    later pull cannot lay half-written rows over the restored files."""
    a, _ = two
    a.use()
    oci.RECIPES_DIR.mkdir(parents=True, exist_ok=True)
    (oci.RECIPES_DIR / "keep.yaml").write_text("name: keep\n")
    library_store.push(library_store.OCI_RECIPES)
    before = rows(library_store.OCI_RECIPES)

    (oci.RECIPES_DIR / "a.yaml").write_text("name: a\n")
    (oci.RECIPES_DIR / "b.yaml").write_text("name: b\n")
    real = library_store._encode
    seen = []

    def encode(kind, path, data):
        seen.append(path)
        if path == "b.yaml":
            raise RuntimeError("encode failed")
        return real(kind, path, data)

    monkeypatch.setattr(library_store, "_encode", encode)
    with pytest.raises(RuntimeError, match="encode failed"):
        library_store.push(library_store.OCI_RECIPES)
    assert "a.yaml" in seen  # the first row was staged before the failure
    assert rows(library_store.OCI_RECIPES) == before


def test_a_partial_push_is_answered_as_partial_by_the_app():
    import asyncio
    import json

    from spark_pulse.app import create_app

    handler = create_app().exception_handlers[library_store.PartialPush]
    exc = library_store.PartialPush(["a"], ["b"], RuntimeError("psycopg: down"))
    exc.__cause__ = RuntimeError("psycopg: password authentication failed")
    response = asyncio.run(handler(None, exc))
    body = json.loads(response.body)
    assert response.status_code == 409
    assert body["partial"] is True and "partial" in body["detail"]
    assert "psycopg" not in response.body.decode()
    assert body["pushed"] == ["a"] and body["failed"] == ["b"]
