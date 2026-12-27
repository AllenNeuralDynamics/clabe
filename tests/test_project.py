"""The [tool.clabe] table of pyproject.toml."""

import logging
from pathlib import Path

import pytest

from clabe._project import ProjectError, find_root, read_project


def _write(root: Path, text: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(text, encoding="utf-8")
    return root


def test_reads_the_table(tmp_path):
    root = _write(tmp_path, '[tool.clabe]\nconfig = "settings/rig.yml"\n')
    assert read_project(root).config == Path("settings/rig.yml")


def test_reads_the_version_keys(tmp_path):
    root = _write(
        tmp_path, '[tool.clabe]\nprepare = "scripts/deploy.ps1"\nverify = "scripts/v.py"\nversions = ["2026*"]\n'
    )
    project = read_project(root)
    assert (project.prepare, project.verify) == (Path("scripts/deploy.ps1"), Path("scripts/v.py"))
    assert project.versions == ["2026*"]
    assert read_project(_write(tmp_path / "none", "[tool.clabe]\n")).versions is None


@pytest.mark.parametrize("line", ['prepare = "../x.ps1"', 'verify = "C:/x.ps1"', 'versions = "2026*"'])
def test_wrong_version_keys_are_refused(tmp_path, line):
    with pytest.raises(ProjectError, match=line.split()[0]):
        read_project(_write(tmp_path, f"[tool.clabe]\n{line}\n"))


@pytest.mark.parametrize("text", [None, "", '[project]\nname = "x"\n', "[tool.clabe]\n"])
def test_defaults(tmp_path, text):
    if text is not None:
        _write(tmp_path, text)
    assert read_project(tmp_path).config is None


@pytest.mark.parametrize(
    "value", ["../rig.yml", "a/../../rig.yml", "C:/rig.yml", "/rig.yml", "\\\\\\\\pc\\\\rig.yml", ""]
)
def test_a_path_outside_the_repository_is_refused(tmp_path, value):
    with pytest.raises(ProjectError, match="config"):
        read_project(_write(tmp_path, f'[tool.clabe]\nconfig = "{value}"\n'))


def test_an_unreadable_file_or_a_wrong_table_is_refused(tmp_path):
    with pytest.raises(ProjectError, match="Cannot read"):
        read_project(_write(tmp_path / "a", "not toml ["))
    with pytest.raises(ProjectError, match="must be a table"):
        read_project(_write(tmp_path / "b", "[tool]\nclabe = 1\n"))


def test_unknown_keys_are_reported(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="clabe._project")
    read_project(_write(tmp_path, "[tool.clabe]\nother = 1\n"))
    assert "other" in caplog.text


def test_the_root_is_the_nearest_folder_with_the_table(tmp_path):
    root = _write(tmp_path / "repo", "[tool.clabe]\n")
    nested = _write(root / "submodule", '[project]\nname = "x"\n') / "src"
    nested.mkdir()
    assert find_root(nested) == root.resolve() == find_root(root)
    assert find_root(tmp_path) is None
