from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import click
from click.testing import CliRunner
import pytest
from pytest_mock import MockerFixture

from ..cmd_move import move
from ...dandiapi import DandiAPIClient, RemoteZarrAsset


@pytest.mark.parametrize(
    "cmdline,srcs,kwargs",
    [
        (
            ["src.txt", "dest/"],
            ["src.txt"],
            {
                "dest": "dest/",
                "dandiset": None,
                "dry_run": False,
                "existing": "error",
                "jobs": None,
                "regex": False,
                "work_on": "auto",
                "dandi_instance": "dandi",
                "devel_debug": False,
            },
        ),
        (
            ["src.txt", "other.txt", "dest/"],
            ["src.txt", "other.txt"],
            {
                "dest": "dest/",
                "dandiset": None,
                "dry_run": False,
                "existing": "error",
                "jobs": None,
                "regex": False,
                "work_on": "auto",
                "dandi_instance": "dandi",
                "devel_debug": False,
            },
        ),
        (
            [
                "-d",
                "DANDI:000027",
                "--existing=skip",
                "--dry-run",
                "--jobs",
                "5",
                "--regex",
                "--work-on=remote",
                "--dandi-instance",
                "dandi-sandbox",
                "src.txt",
                "dest/",
            ],
            ["src.txt"],
            {
                "dest": "dest/",
                "dandiset": "DANDI:000027",
                "dry_run": True,
                "existing": "skip",
                "jobs": 5,
                "regex": True,
                "work_on": "remote",
                "dandi_instance": "dandi-sandbox",
                "devel_debug": False,
            },
        ),
    ],
)
def test_move_command(
    mocker: MockerFixture, cmdline: list[str], srcs: list[str], kwargs: dict[str, Any]
) -> None:
    mock_move = mocker.patch("dandi.move.move")
    r = CliRunner().invoke(move, cmdline)
    assert r.exit_code == 0
    mock_move.assert_called_once_with(*srcs, **kwargs)


def test_move_command_too_few_paths(mocker: MockerFixture) -> None:
    mock_move = mocker.patch("dandi.move.move")
    r = CliRunner().invoke(move, ["foo"], standalone_mode=False)
    assert r.exit_code != 0
    # This is a ClickException when map_to_click_exceptions is in effect and a
    # ValueError when it's not (which happens when DANDI_DEVEL is set).
    assert isinstance(r.exception, (click.ClickException, ValueError))
    assert str(r.exception) == "At least two paths are required"
    mock_move.assert_not_called()


@pytest.fixture
def local_move_dandiset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "dandiset.yaml").write_text("identifier: '000001'\n")
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def remote_move_dandiset(mocker: MockerFixture) -> MagicMock:
    client = mocker.patch.object(DandiAPIClient, "for_dandi_instance").return_value
    dandiset = client.get_dandiset.return_value
    dandiset.identifier = "000001"
    return dandiset


@pytest.mark.ai_generated
@pytest.mark.parametrize("suffix", [".zarr", ".ngff"])
@pytest.mark.parametrize("work_on", ["local", "both"])
@pytest.mark.parametrize("overwrite", [False, True], ids=["rename", "overwrite"])
def test_move_zarr_asset(
    local_move_dandiset: Path,
    remote_move_dandiset: MagicMock,
    mocker: MockerFixture,
    suffix: str,
    work_on: str,
    overwrite: bool,
) -> None:
    src = local_move_dandiset / f"original.nii{suffix}"
    dest = local_move_dandiset / f"renamed.nii{suffix}"
    (src / "array").mkdir(parents=True)
    (src / "array" / "0").write_text("source chunk")
    if overwrite:
        dest.mkdir()
        (dest / "old-chunk").write_text("destination chunk")

    remote_src = mocker.Mock(spec=RemoteZarrAsset, path=src.name)
    remote_dest = mocker.Mock(spec=RemoteZarrAsset, path=dest.name)
    remote_move_dandiset.get_assets.return_value = (
        [remote_src, remote_dest] if overwrite else [remote_src]
    )

    args = ["--work-on", work_on, src.name, dest.name]
    if overwrite:
        args.extend(["--existing", "overwrite"])
    result = CliRunner().invoke(move, args)

    assert result.exit_code == 0, result.output
    assert not src.exists()
    assert (dest / "array" / "0").read_text() == "source chunk"
    assert not (dest / "old-chunk").exists()
    if work_on == "both":
        remote_src.rename.assert_called_once_with(dest.name)
        if overwrite:
            remote_dest.delete.assert_called_once_with()
    else:
        remote_move_dandiset.get_assets.assert_not_called()


@pytest.mark.ai_generated
@pytest.mark.parametrize("slash_on", ["source", "destination"])
def test_move_zarr_asset_trailing_slash(
    local_move_dandiset: Path, slash_on: str
) -> None:
    for name in ("source.zarr", "destination.zarr"):
        store = local_move_dandiset / name
        store.mkdir()
        (store / "chunk").write_text(name)
    src = "source.zarr/" if slash_on == "source" else "source.zarr"
    dest = "destination.zarr/" if slash_on == "destination" else "destination.zarr"

    result = CliRunner().invoke(move, ["--work-on", "local", src, dest])

    assert result.exit_code != 0
    assert f"Local path '{slash_on}.zarr/' is a file" in result.output
    for name in ("source.zarr", "destination.zarr"):
        assert (local_move_dandiset / name / "chunk").read_text() == name


@pytest.mark.ai_generated
def test_move_zarr_asset_overwrite_rejects_contained_source(
    local_move_dandiset: Path,
) -> None:
    store = local_move_dandiset / "store.zarr"
    store.mkdir()
    chunk = store / "chunk"
    chunk.write_text("source")

    args = ["-w", "local", "--existing", "overwrite", "store.zarr/chunk", store.name]
    result = CliRunner().invoke(move, args)

    assert result.exit_code != 0
    assert "the destination contains the source" in result.output
    assert chunk.read_text() == "source"


@pytest.mark.ai_generated
@pytest.mark.parametrize("dest_name", ["folder", "folder.zarr"])
def test_move_zarr_asset_to_local_only_destination(
    local_move_dandiset: Path,
    remote_move_dandiset: MagicMock,
    mocker: MockerFixture,
    dest_name: str,
) -> None:
    src = local_move_dandiset / "source.zarr"
    src.mkdir()
    (src / "chunk").write_text("source")
    dest = local_move_dandiset / dest_name
    dest.mkdir()
    (dest / "chunk").write_text("destination")
    remote_src = mocker.Mock(spec=RemoteZarrAsset, path=src.name)
    remote_move_dandiset.get_assets.return_value = [remote_src]

    result = CliRunner().invoke(move, ["--existing", "overwrite", src.name, dest_name])

    assert (dest / "chunk").read_text() == "destination"
    if dest_name == "folder":
        assert result.exit_code == 0, result.output
        assert (dest / src.name / "chunk").read_text() == "source"
        remote_src.rename.assert_called_once_with(f"{dest_name}/{src.name}")
    else:
        assert result.exit_code != 0
        assert "exists locally but not remotely" in result.output
        assert (src / "chunk").read_text() == "source"
        remote_src.rename.assert_not_called()
