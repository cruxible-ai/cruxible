"""Read a provider package's registration metadata.

A provider package ships a ``registration.json`` (schema 3,
:class:`~cruxible_client.contracts.provider_registration.PackageRegistration`)
naming its runtime manifest (schema 2, one row per entrypoint, by
package-relative path and digest), declaring its typed operations inline
(``{name, description, source, serves, in, out, effect, may_truncate?,
refusals, entrypoint}``, Contracts named ``name@N``) and carrying every shape
they reach in ``declares``. Runtime requirements are keyed by the entrypoint
they belong to, and the wheel's ``cruxible.providers`` entry points are exactly
``{operation: entrypoint}``.

Every resource reference, digest, entry point and extra is checked here, and
no package code is imported or executed. Only schema 3 is read: rebuild an
older package with the provider runtime's ``write_registration``.
"""

from __future__ import annotations

import configparser
import email.parser
import email.policy
import hashlib
import io
import json
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.metadata import PathDistribution
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZipInfo

import yaml
from packaging.utils import canonicalize_name

from cruxible_client.contracts._wheel_zip import (
    MAX_METADATA_COMPRESSION_RATIO,
    MAX_METADATA_MEMBER_BYTES,
    MAX_UNPACKED_WHEEL_BYTES,
    MAX_WHEEL_ZIP_ENTRIES,
    index_bounded_wheel_zip,
    read_bounded_zip_member,
)
from cruxible_client.contracts.provider_registration import (
    REGISTRATION_SCHEMA_VERSION,
    PackageRegistration,
    RegistrationResource,
)
from cruxible_client.contracts.providers import ProviderRuntimeManifest
from cruxible_core.providers.package_registration import PackageRegistrationDocumentV1

REGISTRATION_FILE = "registration.json"
_SHA256_PREFIX = "sha256:"


def _read_resource(resource: RegistrationResource, root: Path) -> bytes:
    """One package file the registration names, refusing an escape or a digest mismatch."""

    root = root.resolve(strict=True)
    path = root / resource.path
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"resource is missing: {resource.path}") from exc
    if path.is_symlink() or not resolved.is_relative_to(root):
        raise ValueError(f"resource escapes package: {resource.path}")
    data = path.read_bytes()
    if _SHA256_PREFIX + hashlib.sha256(data).hexdigest() != resource.digest:
        raise ValueError(f"resource digest mismatch: {resource.path}")
    return data


def _yaml_document(content: bytes, *, label: str) -> object:
    try:
        return yaml.safe_load(content.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ValueError(f"{label} is not readable YAML or JSON") from exc


def read_package_registration(root: Path) -> PackageRegistrationDocumentV1:
    """Read the registration a package directory ships (``registration.json``, schema 3)."""

    raw = (root / REGISTRATION_FILE).read_bytes()
    try:
        version = json.loads(raw).get("schema_version")
    except (UnicodeDecodeError, ValueError, AttributeError) as exc:
        raise ValueError("registration.json is not a JSON object") from exc
    if version != REGISTRATION_SCHEMA_VERSION:
        raise ValueError(
            f"registration.json schema {version!r} is not read; schema 3 declares the "
            "capabilities each operation serves and carries the shapes it reaches (rebuild "
            "the package with the provider runtime's write_registration)"
        )
    registration = PackageRegistration.model_validate_json(raw)
    manifest_document = _yaml_document(
        _read_resource(registration.manifest, root), label="provider manifest"
    )
    if not isinstance(manifest_document, dict):
        raise ValueError("provider manifest must be a mapping")
    if manifest_document.get("schema_version") != 2:
        raise ValueError(
            f"provider manifest schema {manifest_document.get('schema_version')!r} is not "
            "read; a schema-2 manifest keys implementations by entrypoint"
        )
    return PackageRegistrationDocumentV1(
        schema_version=3,
        manifest=ProviderRuntimeManifest.model_validate(manifest_document),
        operations=registration.operations,
        declares=registration.declares,
        runtime_requirements=registration.runtime_requirements,
    )


def _distribution_registration(distribution: PathDistribution) -> PackageRegistrationDocumentV1:
    """Locate the descriptor through the wheel's own metadata; import nothing."""

    files = distribution.files or ()
    matches = [path for path in files if path.name == REGISTRATION_FILE]
    if len(matches) != 1:
        raise ValueError("provider distribution must contain exactly one registration.json")
    document = read_package_registration(Path(str(distribution.locate_file(matches[0]))).parent)
    manifest = document.manifest
    if canonicalize_name(distribution.metadata["Name"]) != canonicalize_name(
        manifest.distribution.name
    ):
        raise ValueError("distribution name differs from manifest")
    if distribution.version != manifest.distribution.version:
        raise ValueError("distribution version differs from manifest")
    # One entry point per operation, named by it and valued by its entrypoint.
    expected = {item.name: item.entrypoint for item in document.operations}
    entries = [ep for ep in distribution.entry_points if ep.group == "cruxible.providers"]
    actual = {ep.name: ep.value for ep in entries}
    if len(actual) != len(entries) or actual != expected:
        raise ValueError("distribution entry points differ from the registered operations")
    extras = set(distribution.metadata.get_all("Provides-Extra") or ())
    for implementation in manifest.implementations:
        if not set(implementation.requires_extras) <= extras:
            raise ValueError("manifest requires an extra absent from distribution")
    return document


@contextmanager
def _unpacked(path: Path) -> Iterator[Path]:
    """The wheel's members in disposable storage, refusing unsafe archives."""

    with TemporaryDirectory(prefix="cruxible-wheel-") as temporary, ZipFile(path) as archive:
        root = Path(temporary)
        seen: set[str] = set()
        if sum(item.file_size for item in archive.infolist()) > MAX_UNPACKED_WHEEL_BYTES:
            raise ValueError("provider wheel metadata inspection exceeds its unpacked size limit")
        for item in archive.infolist():
            member = PurePosixPath(item.filename)
            if (
                member.is_absolute()
                or ".." in member.parts
                or "\\" in item.filename
                or str(member) in seen
                or stat.S_ISLNK(item.external_attr >> 16)
            ):
                raise ValueError("wheel contains an unsafe or duplicate member")
            seen.add(str(member))
            destination = root.joinpath(*member.parts)
            if item.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(archive.read(item))
        yield root


_read_bounded_zip_member = read_bounded_zip_member


def read_wheel_registration_bytes(wheel_bytes: bytes) -> PackageRegistrationDocumentV1:
    """Inspect a provider wheel's registration descriptors strictly in memory (zero disk writes).

    Reads ONLY ``registration.json``, its pinned manifest file, ``*.dist-info/METADATA``,
    and ``*.dist-info/entry_points.txt`` (when present) from an in-memory ``ZipFile``
    after validating archive entry count, total unpacked size, path safety, duplicates,
    and symlinks. No archive members are extracted to disk and no package code is executed.
    """

    with ZipFile(io.BytesIO(wheel_bytes), "r") as archive:
        info_by_path = index_bounded_wheel_zip(
            archive,
            max_entries=MAX_WHEEL_ZIP_ENTRIES,
            max_unpacked_bytes=MAX_UNPACKED_WHEEL_BYTES,
        )
        dist_info_dirs: set[str] = set()
        registration_infos: list[tuple[PurePosixPath, ZipInfo]] = []

        for normalized, item in info_by_path.items():
            member = PurePosixPath(normalized)
            if member.parts and member.parts[0].endswith(".dist-info"):
                dist_info_dirs.add(member.parts[0])
            if not item.is_dir() and member.name == REGISTRATION_FILE:
                registration_infos.append((member, item))

        if len(dist_info_dirs) != 1:
            raise ValueError("wheel must carry exactly one top-level distribution")
        dist_info_dir = next(iter(dist_info_dirs))

        if len(registration_infos) != 1:
            raise ValueError("provider distribution must contain exactly one registration.json")
        reg_member, reg_info = registration_infos[0]

        reg_raw = _read_bounded_zip_member(archive, reg_info, label=REGISTRATION_FILE)
        try:
            version = json.loads(reg_raw).get("schema_version")
        except (UnicodeDecodeError, ValueError, AttributeError) as exc:
            raise ValueError("registration.json is not a JSON object") from exc
        if version != REGISTRATION_SCHEMA_VERSION:
            raise ValueError(
                f"registration.json schema {version!r} is not read; schema 3 declares the "
                "capabilities each operation serves and carries the shapes it reaches (rebuild "
                "the package with the provider runtime's write_registration)"
            )
        registration = PackageRegistration.model_validate_json(reg_raw)

        manifest_rel = PurePosixPath(registration.manifest.path)
        if (
            manifest_rel.is_absolute()
            or ".." in manifest_rel.parts
            or "\\" in registration.manifest.path
        ):
            raise ValueError(f"resource escapes package: {registration.manifest.path}")
        manifest_zip_path = (reg_member.parent / manifest_rel).as_posix()
        manifest_info = info_by_path.get(manifest_zip_path)
        if manifest_info is None or manifest_info.is_dir():
            raise ValueError(f"resource is missing: {registration.manifest.path}")
        manifest_raw = _read_bounded_zip_member(
            archive, manifest_info, label=registration.manifest.path
        )
        if (
            _SHA256_PREFIX + hashlib.sha256(manifest_raw).hexdigest()
            != registration.manifest.digest
        ):
            raise ValueError(f"resource digest mismatch: {registration.manifest.path}")
        manifest_document = _yaml_document(manifest_raw, label="provider manifest")
        if not isinstance(manifest_document, dict):
            raise ValueError("provider manifest must be a mapping")
        if manifest_document.get("schema_version") != 2:
            raise ValueError(
                f"provider manifest schema {manifest_document.get('schema_version')!r} is not "
                "read; a schema-2 manifest keys implementations by entrypoint"
            )
        document = PackageRegistrationDocumentV1(
            schema_version=3,
            manifest=ProviderRuntimeManifest.model_validate(manifest_document),
            operations=registration.operations,
            declares=registration.declares,
            runtime_requirements=registration.runtime_requirements,
        )

        metadata_path = f"{dist_info_dir}/METADATA"
        metadata_info = info_by_path.get(metadata_path)
        if metadata_info is None or metadata_info.is_dir():
            raise ValueError("wheel distribution is missing METADATA")
        metadata_raw = _read_bounded_zip_member(archive, metadata_info, label=metadata_path)
        parsed_meta = email.parser.BytesParser(policy=email.policy.compat32).parsebytes(
            metadata_raw
        )
        dist_name = parsed_meta.get("Name")
        dist_version = parsed_meta.get("Version")
        if not dist_name or not dist_version:
            raise ValueError("wheel METADATA is missing Name or Version")
        manifest = document.manifest
        if canonicalize_name(dist_name) != canonicalize_name(manifest.distribution.name):
            raise ValueError("distribution name differs from manifest")
        if dist_version != manifest.distribution.version:
            raise ValueError("distribution version differs from manifest")

        expected_eps = {item.name: item.entrypoint for item in document.operations}
        actual_eps: dict[str, str] = {}
        ep_path = f"{dist_info_dir}/entry_points.txt"
        ep_info = info_by_path.get(ep_path)
        if ep_info is not None and not ep_info.is_dir():
            ep_raw = _read_bounded_zip_member(archive, ep_info, label=ep_path)
            try:
                ep_text = ep_raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("wheel entry_points.txt is not valid UTF-8") from exc

            class _CaseSensitiveConfigParser(configparser.ConfigParser):
                def optionxform(self, optionstr: str) -> str:
                    return optionstr

            parser = _CaseSensitiveConfigParser(delimiters=("=",), interpolation=None)
            try:
                parser.read_string(ep_text)
            except configparser.Error as exc:
                raise ValueError(f"wheel entry_points.txt is invalid: {exc}") from exc
            if parser.has_section("cruxible.providers"):
                for ep_name, ep_value in parser.items("cruxible.providers"):
                    actual_eps[ep_name.strip()] = ep_value.strip()
        if actual_eps != expected_eps:
            raise ValueError("distribution entry points differ from the registered operations")

        extras = set(parsed_meta.get_all("Provides-Extra") or ())
        for implementation in manifest.implementations:
            if not set(implementation.requires_extras) <= extras:
                raise ValueError("manifest requires an extra absent from distribution")
        return document


def read_wheel_registration(path: Path) -> PackageRegistrationDocumentV1:
    """Read one wheel's registration; execute no entry point and judge no bucket."""

    with _unpacked(path) as root:
        metadata = tuple(root.glob("*.dist-info"))
        if len(metadata) != 1:
            raise ValueError("wheel must carry exactly one top-level distribution")
        return _distribution_registration(PathDistribution(metadata[0]))


__all__ = [
    "MAX_METADATA_COMPRESSION_RATIO",
    "MAX_METADATA_MEMBER_BYTES",
    "MAX_UNPACKED_WHEEL_BYTES",
    "MAX_WHEEL_ZIP_ENTRIES",
    "read_package_registration",
    "read_wheel_registration",
    "read_wheel_registration_bytes",
]
