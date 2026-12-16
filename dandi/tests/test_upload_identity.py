"""Identity checks use the selected draft before upload starts."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import Mock

from click.testing import CliRunner
from pynwb.file import Subject
import pytest
import requests

from ..cli.cmd_upload import upload as upload_command
from ..consts import DandiInstance
from ..dandiapi import DandiAPIClient, RemoteAsset, RemoteDandiset
from ..exceptions import UploadValidationError
from ..files import NWBAsset
from ..pynwb_utils import make_nwb_file
from ..support.upload import check_upload_inventory
from ..upload import UploadValidation, upload

API = "https://target.invalid/api"
ASSETS = "/dandisets/000001/versions/draft/assets/"
TARGET = "sub-M+1/sub-M+1_ses-2.nwb"
OTHER = "sub-M-1/sub-M-1_ses-1.nwb"


def row(path: str, participant: str | None = "M_1") -> dict:
    return dict(
        path=path,
        asset_id="earlier",
        blob="earlier-blob",
        size=100,
        created="2024-01-01T00:00:00Z",
        modified="2024-01-01T00:00:00Z",
        metadata=dict(
            path=path,
            wasAttributedTo=[dict(schemaKey="Participant", identifier=participant)],
        ),
    )


def page(*rows: dict, count: int | None = None, more: str | None = None) -> Mock:
    response = Mock(status_code=200)
    response.json.return_value = dict(
        results=list(rows), count=len(rows) if count is None else count, next=more
    )
    return response


@pytest.fixture
def remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RemoteDandiset:
    (tmp_path / "dandiset.yaml").write_text("identifier: DANDI:000001\n")
    monkeypatch.setattr("dandi.dandiapi.check_dandi_version", lambda: None)
    client = DandiAPIClient(dandi_instance=DandiInstance("target", None, API))
    monkeypatch.setattr(DandiAPIClient, "for_dandi_instance", lambda *a, **kw: client)
    monkeypatch.setattr(client, "dandi_authenticate", lambda: None)
    monkeypatch.setattr(client, "check_schema_version", lambda: None)
    monkeypatch.setattr(
        requests.Session,
        "send",
        lambda *a, **kw: pytest.fail("Unexpected network access"),
    )
    return client.get_dandiset("000001", "draft")


@pytest.fixture
def incoming(tmp_path: Path, simple1_nwb_metadata: dict[str, Any]) -> NWBAsset:
    file = tmp_path / TARGET
    file.parent.mkdir()
    make_nwb_file(
        file,
        subject=Subject(subject_id="M_1"),
        **dict[str, Any](simple1_nwb_metadata, session_id="2"),
    )
    return NWBAsset(file, tmp_path, TARGET)


@pytest.mark.ai_generated
@pytest.mark.parametrize("problem", ["conflict", "unverified", "inventory"])
def test_upload_checks_before_writes(
    remote: RemoteDandiset,
    incoming: NWBAsset,
    problem: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get = Mock(
        return_value=page(row(OTHER, None if problem == "unverified" else "M-1"))
    )
    if problem == "inventory":
        get.return_value = page(count=1)
    monkeypatch.setattr(remote.client, "get", get)
    written = Mock()
    monkeypatch.setattr(RemoteDandiset, "set_raw_metadata", written)
    monkeypatch.setattr(NWBAsset, "iter_upload", written)
    monkeypatch.setattr(RemoteDandiset, "delete_assets", written)
    with pytest.raises(UploadValidationError) as exc:
        upload(
            [incoming.filepath],
            sync=True,
            upload_dandiset_metadata=True,
            validation=UploadValidation.SKIP,
        )
    assert f"[archive {problem}]" in str(exc.value)
    if problem != "inventory":
        assert OTHER in str(exc.value)
    written.assert_not_called()
    get.assert_called_once()
    assert get.call_args.args == (ASSETS,)
    assert get.call_args.kwargs["params"]["glob"] == "sub-m*1/*.nwb"
    assert get.call_args.kwargs["params"]["metadata"] == "true"
    assert not get.call_args.kwargs["allow_redirects"]


@pytest.mark.ai_generated
@pytest.mark.parametrize("finding", ["inventory", "unverified"])
def test_upload_independent_controls(
    remote: RemoteDandiset,
    incoming: NWBAsset,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    finding: str,
) -> None:
    get = Mock(
        return_value=page(row(OTHER, "M-1"), row("sub-M+1/unknown.nwb", None), count=3)
    )
    monkeypatch.setattr(remote.client, "get", get)
    result = CliRunner().invoke(
        upload_command,
        ["--identity-check", "archive", finding, "warn", str(incoming.filepath)],
    )
    assert result.exit_code == 1, (result.output, result.exception)
    assert "[archive conflict]" in result.output and OTHER in result.output
    assert f"[archive {finding}]" in caplog.text


@pytest.mark.ai_generated
def test_upload_warning_checks_exact_path(
    remote: RemoteDandiset,
    incoming: NWBAsset,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get = Mock(return_value=page(count=1))
    monkeypatch.setattr(remote.client, "get", get)
    exact = Mock(return_value=RemoteAsset.from_data(remote, row(TARGET, "M-1")))
    monkeypatch.setattr(remote, "get_asset_by_path", exact)
    with pytest.raises(UploadValidationError, match="archive conflict"):
        check_upload_inventory(
            remote, [incoming], [("archive", "inventory", "warn")], lambda *_: True
        )
    exact.assert_called_once_with(TARGET)


@pytest.mark.ai_generated
def test_upload_reuses_exact_match(
    remote: RemoteDandiset,
    incoming: NWBAsset,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = row(TARGET)
    digest = incoming.get_digest()
    data["metadata"]["digest"] = {digest.algorithm.value: digest.value}
    get = Mock(return_value=page(data))
    monkeypatch.setattr(remote.client, "get", get)
    write = Mock()
    monkeypatch.setattr(NWBAsset, "iter_upload", write)
    upload([incoming.filepath], validation=UploadValidation.SKIP, devel_debug=True)
    get.assert_called_once()
    write.assert_not_called()


@pytest.mark.ai_generated
def test_upload_group_and_check_state(
    remote: RemoteDandiset,
    incoming: NWBAsset,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get = Mock(return_value=page(row(OTHER), row("sub-Mouse1/other.nwb", "else")))
    monkeypatch.setattr(remote.client, "get", get)
    another = NWBAsset(incoming.filepath, incoming.dandiset_path, "sub-M+1/another.nwb")
    plan = check_upload_inventory(remote, [incoming, another], (), lambda *_: True)
    get.assert_called_once()
    assert set(plan) == {incoming.path, another.path}
    assert plan[TARGET].prior is None
    incoming.filepath.write_bytes(b"changed")
    with pytest.raises(UploadValidationError, match="changed after"):
        plan[TARGET].verify(incoming.filepath)


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "entity, sample",
    [("ses", "Session"), ("tis", "tissuesample"), ("slice", "slice"), ("cell", "cell")],
)
def test_upload_secondary_id(
    remote: RemoteDandiset,
    incoming: NWBAsset,
    monkeypatch: pytest.MonkeyPatch,
    entity: str,
    sample: str,
) -> None:
    from ..organize import LABEL_FIELDS

    path = f"sub-M+1/sub-M+1_{entity}-A+B.nwb"
    field = next(k for k, v in LABEL_FIELDS.items() if v == entity)
    monkeypatch.setattr(
        "dandi.metadata.nwb.get_metadata", lambda p: {"subject_id": "M_1", field: "A_B"}
    )
    data = row(f"sub-M+1/prefix.old_{entity}-A-B.nwb")
    if entity == "ses":
        data["metadata"]["wasGeneratedBy"] = [dict(schemaKey=sample, identifier="A-B")]
    else:
        data["metadata"]["wasDerivedFrom"] = [
            dict(schemaKey="BioSample", sampleType=dict(name=sample), identifier="A-B")
        ]
    monkeypatch.setattr(remote.client, "get", Mock(return_value=page(data)))
    asset = NWBAsset(incoming.filepath, incoming.dandiset_path, path)
    with pytest.raises(UploadValidationError, match=f"Conflicting {field}"):
        check_upload_inventory(remote, [asset], (), lambda *_: True)


@pytest.mark.ai_generated
@pytest.mark.parametrize("reverse", [True, False])
def test_local_warning_never_hides_draft_conflict(
    remote: RemoteDandiset,
    incoming: NWBAsset,
    monkeypatch: pytest.MonkeyPatch,
    simple1_nwb_metadata: dict[str, Any],
    reverse: bool,
) -> None:
    sibling = incoming.filepath.with_name("sub-M+1_ses-3.nwb")
    make_nwb_file(sibling, subject=Subject(subject_id="M-1"), **simple1_nwb_metadata)
    assets = [
        incoming,
        NWBAsset(sibling, incoming.dandiset_path, "sub-M+1/" + sibling.name),
    ]
    if reverse:
        assets.reverse()
    monkeypatch.setattr(remote.client, "get", Mock(return_value=page(row(OTHER))))
    with pytest.raises(UploadValidationError, match="archive conflict"):
        check_upload_inventory(
            remote, assets, [("ambiguous", "conflict", "warn")], lambda *_: True
        )


@pytest.mark.ai_generated
def test_invalid_relation_keeps_conflicting_participant(
    remote: RemoteDandiset, incoming: NWBAsset, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = row(OTHER, "M-1")
    data["metadata"]["wasGeneratedBy"] = False
    monkeypatch.setattr(remote.client, "get", Mock(return_value=page(data)))
    with pytest.raises(UploadValidationError, match="archive conflict"):
        check_upload_inventory(
            remote, [incoming], [("archive", "unverified", "warn")], lambda *_: True
        )


@pytest.mark.ai_generated
def test_unavailable_upload_cannot_bypass_check(
    remote: RemoteDandiset, incoming: NWBAsset
) -> None:
    incoming.filepath.unlink()
    plan = check_upload_inventory(remote, [incoming], (), lambda *_: True)
    incoming.filepath.touch()
    with pytest.raises(UploadValidationError, match="changed after"):
        plan[TARGET].verify(incoming.filepath)


@pytest.mark.ai_generated
def test_exact_detail_supplies_conflict(
    remote: RemoteDandiset, incoming: NWBAsset, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = row(TARGET, "M-1")
    metadata = data.pop("metadata")
    get = Mock(side_effect=[page(data), metadata])
    monkeypatch.setattr(remote.client, "get", get)

    def replacing(asset: NWBAsset, prior: RemoteAsset) -> bool:
        assert prior.get_raw_metadata() == metadata
        return True

    with pytest.raises(UploadValidationError, match="archive conflict"):
        check_upload_inventory(
            remote, [incoming], [("archive", "unverified", "warn")], replacing
        )
    assert get.call_count == 2


@pytest.mark.ai_generated
def test_local_unknown_does_not_waive_remote_unknown(
    remote: RemoteDandiset, incoming: NWBAsset, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("dandi.metadata.nwb.get_metadata", lambda p: {})
    monkeypatch.setattr(remote.client, "get", Mock(return_value=page(row(OTHER, None))))
    with pytest.raises(UploadValidationError, match="archive unverified"):
        check_upload_inventory(
            remote, [incoming], [("ambiguous", "unverified", "warn")], lambda *_: True
        )


@pytest.mark.ai_generated
@pytest.mark.parametrize("name", ["sub-M+1.nwb", "sub-M+1_ses-2.nwb"])
def test_same_path_new_session(
    remote: RemoteDandiset,
    incoming: NWBAsset,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    target = incoming.filepath.rename(incoming.filepath.with_name(name))
    asset = NWBAsset(target, incoming.dandiset_path, "sub-M+1/" + name)
    data = row(asset.path)
    data["metadata"]["wasGeneratedBy"] = [dict(schemaKey="Session", identifier="1")]
    get = Mock(return_value=page(data))
    monkeypatch.setattr(remote.client, "get", get)
    with pytest.raises(UploadValidationError, match="--required-field session_id"):
        check_upload_inventory(remote, [asset], (), lambda *_: True)
    # A skipped path is not a proposed replacement.
    check_upload_inventory(remote, [asset], (), lambda *_: False)
    assert get.call_count == 2
