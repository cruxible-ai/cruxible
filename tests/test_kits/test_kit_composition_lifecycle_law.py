"""CI lifecycle invariant for cross-kit composition over required external SubjectKinds.

Candidate enforceable law: a kit that declares a required external SubjectKind
relationship retains its owning-kit dependency on build, refuses install when
the required kit or SubjectKind is absent (preview and commit alike), preserves
required SubjectKinds and their key ClaimTypes across provider-kit upgrades
before and after user data exists, refuses removal under a dependent kit, and
preserves intentional optional references without forcing dependencies.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, ClassVar

import pytest

from cruxible_client import Field, Ref, Subject
from cruxible_client.contracts.errors import CoreError
from cruxible_client.contracts.kit_requires import KitRequirement
from cruxible_client.contracts.kits import KitAddRequest, KitBuildRequest, KitRemoveRequest
from tests.test_client.test_w4a_resolved_authoring_output import _make_sdk
from tests.test_server.conftest import _fresh_playbill_http


class _RequirementV1(Subject):
    kind: ClassVar[str] = "assurance.requirement"
    slug: Annotated[str, Field(key=True)]
    statement: str


class _RequirementV11(Subject):
    kind: ClassVar[str] = "assurance.requirement"
    slug: Annotated[str, Field(key=True)]
    statement: str
    severity: str | None = None


class _RequirementOtherV2(Subject):
    kind: ClassVar[str] = "assurance.other"
    slug: Annotated[str, Field(key=True)]


class _Machine(Subject):
    kind: ClassVar[str] = "plant.machine"
    slug: Annotated[str, Field(key=True)]
    governed_by: Ref[_RequirementV1]


class _OptionalMachine(Subject):
    kind: ClassVar[str] = "optplant.machine"
    slug: Annotated[str, Field(key=True)]
    related: Ref[_OptionalMachine | _RequirementV1] | None = None


class _Control(Subject):
    kind: ClassVar[str] = "controls.control"
    slug: Annotated[str, Field(key=True)]


class _OtherControl(Subject):
    kind: ClassVar[str] = "controls.other"
    slug: Annotated[str, Field(key=True)]


class _CrossOwnerMachine(Subject):
    kind: ClassVar[str] = "plant.machine"
    slug: Annotated[str, Field(key=True)]
    governed_by: Ref[_RequirementV1 | _Control]


@contextmanager
def _disposable_sdk(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        with contextmanager(_fresh_playbill_http)(root, mp) as (app, instance_id, _key):
            yield _make_sdk(app, instance_id, root / "workspace")


def _build(sdk, kit_id: str, version: str):
    return sdk._client.build_kit(
        sdk._instance_id, KitBuildRequest(kit_id=kit_id, version=version, owns=(f"{kit_id}.",))
    ).bundle


def _add(sdk, bundle, *, dry_run: bool = False, retire_dependents: tuple[str, ...] = ()):
    return sdk._client.add_kit(
        sdk._instance_id,
        KitAddRequest(bundle=bundle, dry_run=dry_run, retire_dependents=retire_dependents),
    )


def _remove(sdk, kit_id: str, *, dry_run: bool = False):
    return sdk._client.remove_kit(
        sdk._instance_id, KitRemoveRequest(kit_id=kit_id, dry_run=dry_run)
    )


def test_cross_owner_union_requires_both_kits_and_one_live_kind(tmp_path: Path) -> None:
    with _disposable_sdk(tmp_path / "owners") as sdk:
        with sdk.tx(because="Define the two alternatives") as tx:
            tx.schema(_RequirementV1, _Control)
        assurance = _build(sdk, "assurance", "1.0.0")
        controls = _build(sdk, "controls", "1.1.0")

    with _disposable_sdk(tmp_path / "new-releases") as sdk:
        with sdk.tx(because="Build releases without the original alternatives") as tx:
            tx.schema(_RequirementOtherV2, _OtherControl)
        new_assurance = _build(sdk, "assurance", "2.0.0")
        new_controls = _build(sdk, "controls", "2.0.0")

    with _disposable_sdk(tmp_path / "publisher") as sdk:
        assert _add(sdk, controls).status == "accepted"
        assert _add(sdk, assurance).status == "accepted"
        with sdk.tx(because="Allow either an assurance requirement or a control") as tx:
            tx.schema(_CrossOwnerMachine)
        plant = _build(sdk, "plant", "1.0.0")
        assert plant.manifest.requires == (
            KitRequirement(kit_id="assurance", min_version="1.0.0"),
            KitRequirement(kit_id="controls", min_version="1.1.0"),
        )

    with _disposable_sdk(tmp_path / "consumer") as sdk:
        assert _add(sdk, controls).status == "accepted"
        # A valid control alone cannot satisfy the manifest.
        for dry_run in (True, False):
            with pytest.raises(CoreError) as missing:
                _add(sdk, plant, dry_run=dry_run)
            assert missing.value.error_code == "cruxible.kit.requires_missing"
        # Both kits are now present. Only the control kind is live.
        assert _add(sdk, new_assurance).status == "accepted"
        assert _add(sdk, plant, dry_run=True).status == "would_propose"
        assert _add(sdk, plant).status == "accepted"
        with pytest.raises(CoreError) as required:
            _remove(sdk, "assurance")
        assert required.value.error_code == "cruxible.kit.remove_required"
        upgraded = _add(sdk, new_controls)
        assert upgraded.status == "accepted"
        assert {item.identity: item.action for item in upgraded.plan}[
            "SubjectKind:controls.control"
        ] == "keep"
        with sdk.tx(because="Use the surviving alternative") as tx:
            tx.put(_Control(slug="temp"))
            tx.put(_CrossOwnerMachine(slug="fan", governed_by=Ref("controls.control/temp")))
        assert tx.receipt.status == "accepted"

    with _disposable_sdk(tmp_path / "no-live-kind") as sdk:
        assert _add(sdk, new_assurance).status == "accepted"
        assert _add(sdk, new_controls).status == "accepted"
        for dry_run in (True, False):
            with pytest.raises(CoreError) as unresolved:
                _add(sdk, plant, dry_run=dry_run)
            assert unresolved.value.error_code == "cruxible.kit.requires_unresolved"


def test_cross_kit_subject_kind_composition_lifecycle_invariant(tmp_path: Path) -> None:
    # Build assurance 1.0.0, additive 1.1.0, breaking 2.0.0, plant 1.0.0, and optplant 1.0.0.
    with _disposable_sdk(tmp_path / "build-a1") as sdk:
        with sdk.tx(because="Define assurance 1.0.0") as tx:
            tx.schema(_RequirementV1)
        assurance_10 = _build(sdk, "assurance", "1.0.0")
        assert assurance_10.manifest.requires == ()

    with _disposable_sdk(tmp_path / "build-a11") as sdk:
        with sdk.tx(because="Define assurance 1.1.0") as tx:
            tx.schema(_RequirementV11)
        assurance_11 = _build(sdk, "assurance", "1.1.0")

    with _disposable_sdk(tmp_path / "build-a2") as sdk:
        with sdk.tx(because="Define assurance 2.0.0 dropping requirement") as tx:
            tx.schema(_RequirementOtherV2)
        assurance_20 = _build(sdk, "assurance", "2.0.0")

    with _disposable_sdk(tmp_path / "build-plant") as sdk:
        assert _add(sdk, assurance_10).status == "accepted"
        with sdk.tx(because="Define plant referencing assurance.requirement") as tx:
            tx.schema(_Machine)
        plant = _build(sdk, "plant", "1.0.0")

    # 1. Build discovers the required kit and leaves external SubjectKinds out of the bundle.
    assert plant.manifest.requires == (KitRequirement(kit_id="assurance", min_version="1.0.0"),)
    assert not any(path.startswith("subject-kinds/assurance.") for path in plant.contents())
    assert plant.manifest.provenance is not None

    # Optional union with a local kind never forces a dependency even when assurance is installed.
    with _disposable_sdk(tmp_path / "build-opt") as sdk:
        assert _add(sdk, assurance_10).status == "accepted"
        with sdk.tx(because="Define optional union referencing local or assurance kind") as tx:
            tx.schema(_OptionalMachine)
        optplant = _build(sdk, "optplant", "1.0.0")
    assert optplant.manifest.requires == ()
    assert "requires" not in optplant.manifest.model_dump(mode="json")

    # 2. Fresh install without assurance refuses identically on preview and commit.
    with _disposable_sdk(tmp_path / "fresh-bare") as sdk:
        for dry_run in (True, False):
            with pytest.raises(CoreError) as exc:
                _add(sdk, plant, dry_run=dry_run)
            assert getattr(exc.value, "error_code", None) == "cruxible.kit.requires_missing"
        # Optional kit installs cleanly alone.
        assert _add(sdk, optplant, dry_run=True).status == "would_propose"
        assert _add(sdk, optplant, dry_run=False).status == "accepted"

    # 3. Fresh install beside higher-version assurance 2.0.0 missing requirement refuses.
    with _disposable_sdk(tmp_path / "fresh-v2") as sdk:
        assert _add(sdk, assurance_20).status == "accepted"
        for dry_run in (True, False):
            with pytest.raises(CoreError) as exc:
                _add(sdk, plant, dry_run=dry_run)
            assert getattr(exc.value, "error_code", None) == "cruxible.kit.requires_unresolved"

    # 4. Pre-data lifecycle: removal refused, additive upgrade clean, breaking upgrade
    # preserves assurance.requirement + slug so plant remains usable, and forced retire refuses.
    with _disposable_sdk(tmp_path / "lifecycle-pre-data") as sdk:
        assert _add(sdk, assurance_10).status == "accepted"
        assert _add(sdk, plant, dry_run=True).status == "would_propose"
        assert _add(sdk, plant, dry_run=False).status == "accepted"

        for dry_run in (True, False):
            with pytest.raises(CoreError) as exc:
                _remove(sdk, "assurance", dry_run=dry_run)
            assert getattr(exc.value, "error_code", None) == "cruxible.kit.remove_required"

        assert _add(sdk, assurance_11, dry_run=True).status == "would_propose"
        assert _add(sdk, assurance_11, dry_run=False).status == "accepted"

        preview_v2 = _add(sdk, assurance_20, dry_run=True)
        assert preview_v2.status == "would_propose"
        assert {item.path: item.action for item in preview_v2.plan}[
            "subject-kinds/assurance.requirement.json"
        ] == "keep"
        commit_v2 = _add(sdk, assurance_20, dry_run=False)
        assert commit_v2.status == "accepted"
        assert {item.path: item.action for item in commit_v2.plan}[
            "subject-kinds/assurance.requirement.json"
        ] == "keep"

        # Forced retirement under installed plant refuses on preview and commit.
        for dry_run in (True, False):
            with pytest.raises(CoreError) as exc:
                _add(
                    sdk,
                    assurance_20,
                    dry_run=dry_run,
                    retire_dependents=("SubjectKind:assurance.requirement",),
                )
            assert getattr(exc.value, "error_code", None) == "cruxible.kit.requires_unresolved"

        # Dependent kit remains genuinely usable after the 2.0.0 upgrade: create an
        # assurance.requirement Subject by key and link a plant.machine to it.
        class _PreservedRequirement(Subject):
            kind: ClassVar[str] = "assurance.requirement"
            slug: Annotated[str, Field(key=True)]

        with sdk.tx(because="Use preserved cross-kit SubjectKind after 2.0.0 upgrade") as tx:
            tx.put(_PreservedRequirement(slug="temp"))
            tx.put(_Machine(slug="compressor", governed_by=Ref("assurance.requirement/temp")))
        assert tx.receipt.status == "accepted"
        machine = sdk.get(_Machine, "compressor")
        assert machine.governed_by == Ref("assurance.requirement/temp")

    # 5. Populated-data lifecycle: additive upgrade preserves existing linked data,
    # removal stays blocked until dependent kit is removed (and no data remains).
    with _disposable_sdk(tmp_path / "lifecycle-with-data") as sdk:
        assert _add(sdk, assurance_10).status == "accepted"
        assert _add(sdk, plant).status == "accepted"
        with sdk.tx(because="Populate cross-kit link") as tx:
            tx.put(_RequirementV1(slug="temp", statement="Maintain operating temperature"))
            tx.put(_Machine(slug="compressor", governed_by=Ref("assurance.requirement/temp")))
        assert tx.receipt.status == "accepted"

        with pytest.raises(CoreError) as exc:
            _remove(sdk, "assurance")
        assert getattr(exc.value, "error_code", None) == "cruxible.kit.remove_required"

        assert _add(sdk, assurance_11).status == "accepted"
        machine = sdk.get(_Machine, "compressor")
        req = sdk.get(_RequirementV11, machine.governed_by.id)
        assert req.statement == "Maintain operating temperature"
        assert req.severity is None
