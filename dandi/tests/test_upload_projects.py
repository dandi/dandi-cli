"""Keep uploads and sync deletions within the selected local Dandiset."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

from click.testing import CliRunner
import pytest
from pytest_mock import MockerFixture

from .test_organize_init import initialize
from .test_organize_inventory import IDENTIFIED
from ..cli.cmd_upload import upload as command
from ..consts import SyncMode
from ..exceptions import UploadError, UploadValidationError
from ..support import manifest
from ..upload import UploadValidation, upload

pytestmark = pytest.mark.ai_generated
RECORDING = "sub-X/sub-X.nwb"


@pytest.fixture
def child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(manifest, "cache_dir", lambda: tmp_path / "cache")
    parent = tmp_path / "registered"
    child = parent / "local"
    assert initialize(child).exit_code == 0
    (parent / "dandiset.yaml").write_text(IDENTIFIED)
    for root in (parent, child):
        (root / "sub-X").mkdir()
        (root / RECORDING).touch()
    return child


@pytest.mark.parametrize(
    "case", ["cwd", "descendant", "file", "lost-marker", "empty-yaml"]
)
def test_unregistered_child_stops_before_authentication(
    child: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, case: str
) -> None:
    client = mocker.patch(
        "dandi.upload.DandiAPIClient.for_dandi_instance",
        side_effect=AssertionError("unexpected archive access"),
    )
    if case == "lost-marker":
        (child / ".dandi/organize-id").unlink()
        (child / ".dandi").rmdir()
    if case == "empty-yaml":
        (child / "dandiset.yaml").write_text("name: Local project")
    monkeypatch.chdir(child / "sub-X" if case == "descendant" else child)
    args = [RECORDING] if case in ("file", "lost-marker") else []
    result = CliRunner().invoke(
        command, ["--validation", "skip", "--sync", "do", *args]
    )
    client.assert_not_called()
    assert result.exit_code == 1, result.output
    assert str(child) in result.output and "dandiset.yaml" in result.output


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        "[",
        "identifier: 2",
        "identifier: DANDI:000002\ndandiset: {identifier: '000001'}",
        "identifier: DANDI:000002\ndandiset: {identifier: 'LINC:000002'}",
    ],
)
def test_ambiguous_registration_stops_locally(
    child: Path, mocker: MockerFixture, metadata: str | None
) -> None:
    path = child / "dandiset.yaml"
    if metadata is None:
        path.symlink_to(child.parent / path.name)
    else:
        path.write_text(metadata)
    client = mocker.patch("dandi.upload.DandiAPIClient.for_dandi_instance")
    with pytest.raises(UploadValidationError, match="dandiset.yaml"):
        upload([child / RECORDING])
    client.assert_not_called()


@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize("whole_parent", [False, True])
def test_mixed_upload_stops_before_path_pruning(
    child: Path, mocker: MockerFixture, registered: bool, whole_parent: bool
) -> None:
    if registered:
        (child / "dandiset.yaml").write_text("identifier: DANDI:000002")
    client = mocker.patch(
        "dandi.upload.DandiAPIClient.for_dandi_instance",
        side_effect=AssertionError("unexpected archive access"),
    )
    parent = child.parent
    paths = [parent if whole_parent else parent / RECORDING, child / RECORDING]
    with pytest.raises(UploadValidationError, match="separately"):
        upload(
            paths,
            allow_any_path=True,
            validation=UploadValidation.IGNORE,
            upload_dandiset_metadata=True,
            sync=SyncMode.DO,
        )
    client.assert_not_called()


class BeforeTransfer(Exception):
    pass


def observe_selection(mocker: MockerFixture) -> tuple[Mock, Mock]:
    """Stop after real file discovery and before any transfer workers start."""
    client = mocker.patch("dandi.upload.DandiAPIClient.for_dandi_instance")
    target = client.return_value.__enter__.return_value.get_dandiset
    check = mocker.patch(
        "dandi.upload.check_upload_inventory", side_effect=BeforeTransfer
    )
    return target, check


@pytest.mark.parametrize(
    "case", ["marker", "registered", "cache", "damaged", "sibling", "zarr", "bids"]
)
def test_parent_discovery_excludes_child(
    child: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    if case == "registered":
        (child / "dandiset.yaml").write_text("identifier: DANDI:000002")
    elif case == "cache":
        (child / ".dandi/organize-id").unlink()
    elif case == "damaged":
        (child / ".dandi/organize-id").unlink()
        (child / "dandiset.yaml").write_text("[")
    elif case == "zarr":
        child = child.rename(child.with_suffix(".zarr"))
    elif case == "bids":
        (child / "dataset_description.json").write_text(
            '{"Name": "test", "BIDSVersion": "1.9.0"}'
        )
    parent = child.parent
    target, check = observe_selection(mocker)
    with pytest.raises(BeforeTransfer):
        upload(
            [parent / RECORDING if case == "sibling" else parent], allow_any_path=True
        )
    target.assert_called_once_with("000001", "draft")
    assert [asset.path for asset in check.call_args.args[1]] == [RECORDING]
    assert (str(child) in caplog.text) == (case != "sibling")


@pytest.mark.parametrize(
    "metadata",
    [
        "identifier: DANDI:000002",
        "dandiset: {identifier: '000002'}",
        "identifier: DANDI:000002\ndandiset: {identifier: '000002'}",
    ],
)
def test_registered_child_uses_its_own_draft(
    child: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, metadata: str
) -> None:
    (child / "dandiset.yaml").write_text(metadata)
    monkeypatch.chdir(child / "sub-X")
    target, check = observe_selection(mocker)
    with pytest.raises(BeforeTransfer):
        upload()
    target.assert_called_once_with("000002", "draft")
    assert [asset.path for asset in check.call_args.args[1]] == [RECORDING]


def test_annex_file_keeps_its_logical_path(child: Path, mocker: MockerFixture) -> None:
    root = child.parent
    path = root / RECORDING
    path.unlink()
    path.symlink_to(root / ".git/annex/objects/XX/YY/key/key")
    (root / ".dandi").mkdir()
    target, check = observe_selection(mocker)
    with pytest.raises(BeforeTransfer):
        upload([path])
    target.assert_called_once_with("000001", "draft")
    assert [asset.path for asset in check.call_args.args[1]] == [RECORDING]


def test_directory_link_cannot_redirect_upload(
    child: Path, mocker: MockerFixture
) -> None:
    link = child / "alias"
    link.symlink_to(child.parent / "sub-X", target_is_directory=True)
    client = mocker.patch("dandi.upload.DandiAPIClient.for_dandi_instance")
    with pytest.raises(UploadValidationError, match="directory link"):
        upload([link / "sub-X.nwb"])
    client.assert_not_called()


def test_parent_cannot_borrow_child_registration(
    child: Path, mocker: MockerFixture
) -> None:
    parent_file = child.parent / "dandiset.yaml"
    child_file = child / parent_file.name
    child_file.write_text("identifier: DANDI:000002")
    parent_file.unlink()
    parent_file.symlink_to(child_file)
    client = mocker.patch("dandi.upload.DandiAPIClient.for_dandi_instance")
    with pytest.raises(UploadValidationError, match="links outside"):
        upload([child.parent])
    client.assert_not_called()


@pytest.mark.parametrize("empty", [False, True])
def test_parent_sync_protects_child_prefix_only(
    child: Path, mocker: MockerFixture, empty: bool
) -> None:
    parent = child.parent
    (parent / RECORDING).unlink()
    (child / RECORDING).unlink()
    (child / "sub-X").rmdir()
    if empty:
        (child / ".dandi/organize-id").unlink()
        (child / ".dandi").rmdir()
    (parent / "linked").symlink_to(child, target_is_directory=True)
    hidden = parent / ".hidden" / "project"
    hidden.mkdir(parents=True)
    (hidden / "dandiset.yaml").write_text("identifier: DANDI:000003")
    client = mocker.patch("dandi.upload.DandiAPIClient.for_dandi_instance")
    remote = client.return_value.__enter__.return_value.get_dandiset.return_value
    protected = Mock(path="local/sub-X/old.nwb")
    removed = Mock(path="local-other/sub-X/old.nwb")
    remote.get_assets_with_path_prefix.return_value = [
        protected,
        Mock(path="linked/sub-X/old.nwb"),
        Mock(path=".hidden/project/old.nwb"),
        removed,
    ]
    upload([parent], sync=SyncMode.DO)
    remote.delete_assets.assert_called_once_with([removed], skip_missing=True)


def test_sync_of_missing_ordinary_directory(child: Path, mocker: MockerFixture) -> None:
    client = mocker.patch("dandi.upload.DandiAPIClient.for_dandi_instance")
    remote = client.return_value.__enter__.return_value.get_dandiset.return_value
    removed = Mock(path="gone/sub-X/old.nwb")
    remote.get_assets_with_path_prefix.return_value = [removed]
    upload([child.parent / "gone"], sync=SyncMode.DO)
    remote.delete_assets.assert_called_once_with([removed], skip_missing=True)


@pytest.mark.parametrize("evidence", ["marker", "metadata", "cache"])
def test_zarr_cannot_include_nested_project(
    child: Path, mocker: MockerFixture, evidence: str
) -> None:
    store = child.parent / "data.zarr"
    array = store / "array"
    array.mkdir(parents=True)
    (array / "0").write_bytes(b"chunk")
    project = child.rename(array / "project")
    if evidence != "marker":
        (project / ".dandi/organize-id").unlink()
    if evidence == "metadata":
        (project / "dandiset.yaml").write_text("identifier: DANDI:000002")
    client = mocker.patch("dandi.upload.DandiAPIClient.for_dandi_instance")
    remote = client.return_value.__enter__.return_value.get_dandiset.return_value
    transfer = mocker.patch("dandi.upload.ZarrAsset.iter_upload")
    with pytest.raises(UploadValidationError, match="nested Dandiset") as exc:
        upload([store], validation=UploadValidation.SKIP, devel_debug=True, sync=True)
    assert str(project) in str(exc.value)
    transfer.assert_not_called()
    remote.delete_assets.assert_not_called()


@pytest.mark.parametrize("interrupted", [False, True])
def test_zarr_checks_ordinary_chunks(
    child: Path, mocker: MockerFixture, interrupted: bool
) -> None:
    store = child.parent / "data.zarr"
    array = store / "array"
    array.mkdir(parents=True)
    (array / ("0.dandidownload" if interrupted else "0")).write_bytes(b"chunk")
    client = mocker.patch("dandi.upload.DandiAPIClient.for_dandi_instance")
    remote = client.return_value.__enter__.return_value.get_dandiset.return_value
    remote.get_asset_by_path.side_effect = BeforeTransfer
    with pytest.raises(UploadError if interrupted else BeforeTransfer) as exc:
        upload([store], validation=UploadValidation.SKIP, devel_debug=True)
    if interrupted:
        assert ".dandidownload" in str(exc.value)
        remote.get_asset_by_path.assert_not_called()
    else:
        remote.get_asset_by_path.assert_called_once_with("data.zarr")
