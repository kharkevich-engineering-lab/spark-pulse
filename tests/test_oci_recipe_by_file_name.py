"""A collection's recipe can be asked for by its file in the repository, and
an install that names no version takes the newest one."""

import json
from unittest.mock import patch

import pytest

import spark_pulse.tools.oci_registry as oci


def _recipe(filename, name, path=""):
    return {
        "filename": filename,
        "content": f"recipe_version: '2'\nname: {name}\nmodel: org/{name}\n",
        "digest": "sha256:x",
        "size": 1,
        "path": path,
    }


CLEF = _recipe("Cloudflare Clef-Flash.yaml", "Cloudflare Clef-Flash", "clef-flash.yaml")
MUSIC = _recipe("MiniMax Music 3.yaml", "MiniMax Music 3", "minimax-music3.yaml")
TP2 = _recipe(
    "Qwen4 (TP=2).yaml", "Qwen4 (TP=2)", "2x-spark-cluster/qwen4-35b-a3b-nvfp4-tp2.yaml"
)


@pytest.mark.parametrize(
    "asked,expected",
    [
        ("clef-flash", CLEF),
        ("clef-flash.yaml", CLEF),
        ("Cloudflare Clef-Flash", CLEF),
        ("cloudflare-clef-flash.yaml", CLEF),
        ("minimax-music3.yaml", MUSIC),
        ("qwen4-35b-a3b-nvfp4-tp2", TP2),
        ("2x-spark-cluster-qwen4-35b-a3b-nvfp4-tp2", TP2),
    ],
)
def test_found_by_listed_name_declared_name_or_repository_file(asked, expected):
    assert oci._find_in_layout([CLEF, MUSIC, TP2], asked) is expected


def test_a_name_two_recipes_answer_to_is_refused_with_both():
    one = _recipe("A.yaml", "A", "shared.yaml")
    two = _recipe("B.yaml", "B", "x/shared.yaml")
    with pytest.raises(ValueError, match="matches 2 recipes.*A, B"):
        oci._find_in_layout([one, two], "shared")


def test_a_collection_without_paths_still_matches_by_name():
    plain = dict(CLEF, path="")
    assert oci._find_in_layout([plain], "Cloudflare Clef-Flash") is plain
    assert oci._find_in_layout([plain], "clef-flash") is None
    assert oci._near_names([plain], "clef-flash") == ["Cloudflare Clef-Flash"]


def test_extract_attaches_the_path_the_pull_recorded(tmp_path):
    (tmp_path / "Laya.yaml").write_text("name: Laya\n")
    (tmp_path / oci.LAYOUT_PATHS_FILE).write_text(
        json.dumps({"Laya.yaml": "laya.yaml"})
    )
    [found] = oci._extract_recipes_from_layout(tmp_path, tmp_path / "x")
    assert found["path"] == "laya.yaml"


def test_pull_records_each_layers_path(tmp_path):
    class Client:
        def get_manifest(self, ref):
            if ref.endswith(":1.0.0"):
                return {
                    "manifests": [
                        {"digest": "sha256:aa", "annotations": {"path": "laya.yaml"}}
                    ]
                }
            return {
                "layers": [
                    {
                        "digest": "sha256:bb",
                        "size": 3,
                        "annotations": {"org.opencontainers.image.title": "Laya.yaml"},
                    }
                ]
            }

        def download_blob(self, ref, digest, out):
            open(out, "w").write("name: Laya\n")

    with patch.object(oci, "_oras_client", return_value=Client()):
        oci._oras_pull_to_layout("ghcr.io/x/y", "1.0.0", tmp_path)
    assert json.loads((tmp_path / oci.LAYOUT_PATHS_FILE).read_text()) == {
        "Laya.yaml": "laya.yaml"
    }


def test_install_without_a_version_takes_the_newest():
    latest = oci.CollectionInfo("spark-recipes", "1.16.1", "", "", "", 0, "", "ghcr")
    with (
        patch.object(oci, "_latest_collection", return_value=latest) as newest,
        patch.object(
            oci, "_fetch_recipe", side_effect=ValueError("stop here")
        ) as fetch,
    ):
        with pytest.raises(ValueError, match="stop here"):
            oci.install_oci_recipe("spark-recipes", "laya", "")
    newest.assert_called_once()
    assert fetch.call_args.args[2] == "1.16.1"
