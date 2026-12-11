"""Public values for the synchronous Cruxible SDK.

Knowledge is governed state; code is how agents author changes to it.  These
types carry decisions and coordinate assertions, never authority of their own.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, ClassVar, Literal, Protocol, runtime_checkable

from cruxible_client._error_base import CoreError
from cruxible_client.contracts.canonical import CanonicalValue
from cruxible_client.contracts.capture_reads import CaptureRead
from cruxible_client.contracts.errors import CruxibleError
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.shapes import FieldType
from cruxible_client.contracts.temporal import ensure_utc


class RefKind(str, Enum):
    FILE = "file"
    SUBJECT = "subject"
    CLAIM_TYPE = "claim_type"
    CLAIM = "claim"
    PROCEDURE = "procedure"
    QUERY = "query"
    SOURCE = "source"
    DOCUMENT = "document"
    CAPTURE_CONTRACT = "capture_contract"
    PROPOSAL = "proposal"
    LINE = "line"
    CAPTURE = "capture"
    RESOLUTION_CONTRACT = "resolution_contract"
    MANDATE = "mandate"
    PROCEDURE_RUN = "procedure_run"
    TRIGGER = "trigger"
    PRINCIPAL = "principal"
    APPROVAL_POLICY = "approval_policy"
    PROCEDURE_RUNTIME_POLICY = "procedure_runtime_policy"
    PROVIDER = "provider"
    SUBJECT_KIND = "subject_kind"
    CONTRACT = "contract"
    CAPABILITY = "capability"
    RUNBOOK = "runbook"
    NOTE = "note"


@runtime_checkable
class TypedRef(Protocol):
    @property
    def kind(self) -> RefKind: ...

    @property
    def address(self) -> str: ...

    @property
    def coordinate(self) -> AcceptedCoordinate: ...


class _ShortRefRepr:
    """``SubjectRef('sec.package/click' @ 0123456789ab)``: the address, and where it was read.

    A full coordinate is four digests; the git oid's first 12 hex name the
    accepted generation as ``get`` and ``orient`` print it.
    """

    address: str
    coordinate: AcceptedCoordinate

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.address!r} @ {self.coordinate.git_oid[:12]})"


@dataclass(frozen=True, repr=False, eq=False)
class SubjectRef(_ShortRefRepr):
    """One accepted Subject at the coordinate it was read at.

    Pass it as ``subject=``, as a Subject-valued ``value=``, or to
    ``cx.get(ref)``. Next: ``cx.get(ref)`` for its fields and verdict flags.
    """

    address: str
    coordinate: AcceptedCoordinate
    kind: ClassVar[RefKind] = RefKind.SUBJECT

    def __post_init__(self) -> None:
        if isinstance(self, PendingSubjectRef) and self.creation is not None:
            return
        from cruxible_client.contracts.write import subject_reference

        canonical = subject_reference(self.address)
        if isinstance(canonical, str) and canonical != self.address:
            object.__setattr__(self, "address", canonical)

    def __eq__(self, other: object) -> bool:
        if isinstance(self, PendingSubjectRef) or isinstance(other, PendingSubjectRef):
            return (
                isinstance(self, PendingSubjectRef)
                and isinstance(other, PendingSubjectRef)
                and type(self) is type(other)
                and self.address == other.address
                and self.coordinate == other.coordinate
                and self.creation == other.creation
            )
        if type(other) is SubjectRef:
            return self.address == other.address and self.coordinate == other.coordinate
        if isinstance(other, SubjectRef):
            return NotImplemented
        return NotImplemented

    def __hash__(self) -> int:
        if isinstance(self, PendingSubjectRef):
            return hash((self.address, self.coordinate, self.creation))
        return hash((self.address, self.coordinate))


@dataclass(frozen=True, repr=False)
class ClaimTypeRef(_ShortRefRepr):
    """One accepted predicate at the coordinate it was read at.

    Pass it as ``predicate=`` or a write ``field``. Next: ``cx.get(ref)`` for
    its structure and meaning, or ``cx.query(kind, select=[...])`` for its values.
    """

    address: str
    coordinate: AcceptedCoordinate
    kind: ClassVar[RefKind] = RefKind.CLAIM_TYPE


@dataclass(frozen=True, repr=False)
class PendingSubjectRef(SubjectRef):
    """A Subject the same changeset creates or succeeds, referenced before acceptance.

    A `SubjectRef` asserts "this address existed at this coordinate", and
    preflight verifies exactly that. A pending ref mints no such expectation.

    A creation's ref names its creation member (``creation``, the member
    identity), never a predicted id: core resolves it, when the set is lowered,
    to the Subject that member lands on -- the one it creates, or the existing
    one its key names -- whether the ref is a Claim's subject or a
    Subject-valued value. Its ``address`` is that member identity. A ref to an
    existing Subject the set succeeds (to retire it, say) has no ``creation``
    and that Subject's ``kind/id`` address.
    """

    creation: str | None = None


@dataclass(frozen=True, repr=False)
class ClaimRef(_ShortRefRepr):
    """One accepted Claim at the coordinate it was read at.

    Next: ``cx.get(ref)`` for its value and verdict, ``cx.get(ref,
    detail="evidence")`` for what backs it, or ``cx.retire(ref, ...)`` to end it.
    """

    address: str
    coordinate: AcceptedCoordinate
    kind: ClassVar[RefKind] = RefKind.CLAIM


@dataclass(frozen=True, repr=False)
class PendingClaimTypeRef(ClaimTypeRef):
    """A ClaimType the same changeset defines, referenced before acceptance.

    Carries the native value type so a Claim in the same set can
    be lowered without reading a ClaimType that is not accepted yet.
    """

    value_type: FieldType


@dataclass(frozen=True, repr=False)
class ProcedureRef(_ShortRefRepr):
    """One accepted Procedure at the coordinate it was read at.

    Next: ``cx.get(ref)`` for its inputs, readiness and track record, or
    ``cx.accepted_procedure(ref).run(...)`` to run it.
    """

    address: str
    coordinate: AcceptedCoordinate
    kind: ClassVar[RefKind] = RefKind.PROCEDURE


@dataclass(frozen=True, repr=False)
class QueryRef(_ShortRefRepr):
    """One accepted named query at the coordinate it was read at.

    Next: ``cx.query(name=ref, params={...})`` to run it, or ``cx.get(ref)``
    for its parameters.
    """

    address: str
    coordinate: AcceptedCoordinate
    kind: ClassVar[RefKind] = RefKind.QUERY


@dataclass(frozen=True, repr=False)
class SourceRef(_ShortRefRepr):
    """One catalogued workspace source at the coordinate it was read at.

    Next: ``cx.get(ref)`` for its Document's card, or its catalog entry when the
    entry is evidence-only.
    """

    address: str
    coordinate: AcceptedCoordinate
    kind: ClassVar[RefKind] = RefKind.SOURCE


@dataclass(frozen=True)
class CaptureRef:
    """Opaque accepted Capture plus its contract and citation-role provenance.

    Pass it as ``supported_by=`` to cite it. Next: ``cx.get(ref.handle)`` for
    the Capture card, or ``cx.capture(ref.capture_digest)`` for its material.
    """

    capture_digest: str
    contract_address: str
    coordinate: AcceptedCoordinate = field(compare=False, repr=False)
    citation_role: Literal["evidence", "copy", "legacy"]

    @property
    def handle(self) -> str:
        """The ``CAP-<12 hex>`` handle every verb accepts. Next: ``cx.get(ref.handle)``."""

        return "CAP-" + self.capture_digest.partition(":")[2][:12]

    def __repr__(self) -> str:
        return f"CaptureRef({self.handle} {self.citation_role} of {self.contract_address!r})"


@dataclass(frozen=True)
class CaptureView:
    """Verified evidence metadata and explicitly available retained material.

    Matches ``cruxible_provider_runtime.CaptureView`` ergonomics: ``.text`` is a
    UTF-8 property (use ``.decode(encoding)`` for custom encodings), ``.raw_bytes``
    aliases ``.content``, ``.coordinate`` exposes the Capture's source coordinate,
    and ``.path`` extracts its relative/source path when present.
    """

    result: CaptureRead

    @property
    def ref(self) -> CaptureRef:
        if (
            self.result.status != "verified"
            or self.result.contract_address is None
            or self.result.citation_role is None
        ):
            raise ValueError("Capture is unavailable; no verified reference can be issued")
        return CaptureRef(
            capture_digest=self.result.capture_digest,
            contract_address=self.result.contract_address,
            coordinate=self.result.coordinate,
            citation_role=self.result.citation_role,
        )

    @property
    def content(self) -> bytes:
        material = self.result.material
        if (
            material is None
            or material.status != "verified"
            or material.body_access is None
            or material.body_access.body_base64 is None
        ):
            raise ValueError("Capture content is unavailable; inspect result.material for details")
        return base64.b64decode(material.body_access.body_base64, validate=True)

    @property
    def raw_bytes(self) -> bytes:
        """Exact retained bytes (alias of ``.content``, matching provider-runtime)."""

        return self.content

    @property
    def text(self) -> str:
        """Retained bytes decoded as UTF-8 text (matching provider-runtime)."""

        return self.content.decode("utf-8")

    def decode(self, encoding: str = "utf-8") -> str:
        """Decode retained bytes using an explicit text encoding."""

        return self.content.decode(encoding)

    def json(self) -> object:
        return json.loads(self.content)

    @property
    def accepted_coordinate(self) -> AcceptedCoordinate:
        """Accepted ledger coordinate at which this Capture was read."""

        return self.result.coordinate

    @property
    def coordinate(self) -> Any:
        """Source coordinate dict from ``envelope.source.coordinate`` (provider-runtime parity)."""

        envelope = self.result.envelope
        if envelope is None:
            return None
        source = envelope.source
        if source.kind == "external":
            return deepcopy(source.coordinate)
        if source.kind == "ledger":
            return source.coordinate.model_dump(mode="json")
        return None

    @property
    def path(self) -> str | None:
        """Relative or artifact path from ``.coordinate`` when present, else ``None``."""

        coord = self.coordinate
        if isinstance(coord, Mapping):
            for key in ("relative_path", "path"):
                val = coord.get(key)
                if isinstance(val, str) and val:
                    return val
        envelope = self.result.envelope
        if envelope is not None and envelope.source.kind == "ledger":
            return envelope.source.address.artifact_path
        return None

    @property
    def source_identity(self) -> str | None:
        """Logical source identity for external Captures, else ``None``."""

        envelope = self.result.envelope
        if envelope is not None and envelope.source.kind == "external":
            return envelope.source.source_identity
        return None

    @property
    def bytes_digest(self) -> str | None:
        """Content digest committed on the Capture envelope, else ``None``."""

        envelope = self.result.envelope
        return None if envelope is None else envelope.commitment.digest

    @property
    def observed_at(self) -> datetime | None:
        """Observation timestamp recorded on the Capture envelope, else ``None``."""

        envelope = self.result.envelope
        return None if envelope is None else envelope.observed_at


@dataclass(frozen=True)
class RunSourceCapture:
    """One consumed source Capture recorded on a ProcedureRun."""

    capture: str
    digest: str
    contract: str | None = None
    grade: Literal["observed", "derived"] | None = None
    source: str | None = None
    observed_at: datetime | None = None
    byte_length: int | None = None
    path: str | None = None
    fields: tuple[str, ...] = ()
    withheld: bool = False

    @property
    def capture_id(self) -> str:
        """Alias for ``capture`` (the Capture handle, e.g. ``CAP-...``)."""
        return self.capture


@dataclass(frozen=True)
class LiteralValue:
    """One literal object typed to the exact ClaimType that admits it.

    A bare `"high"` is admissible under every string-valued predicate, so the
    SDK cannot tell a severity from a status until the daemon reads it. This
    carries the predicate it was minted under, which is what lets the value be
    refused against the wrong ClaimType before the wire rather than after.
    """

    predicate: str
    value: CanonicalValue
    coordinate: AcceptedCoordinate


@dataclass(frozen=True)
class ExactContent:
    """Retired Claim input, retained only to raise a typed Documents repair."""

    content: bytes

    def __init__(self, content: bytes | str) -> None:
        if isinstance(content, str):
            object.__setattr__(self, "content", content.encode("utf-8"))
        elif isinstance(content, bytes):
            object.__setattr__(self, "content", content)
        else:
            raise TypeError("exact content must be str or bytes")


@dataclass(frozen=True)
class Duration:
    value: int

    def __post_init__(self) -> None:
        if isinstance(self.value, bool) or not isinstance(self.value, int) or self.value < 0:
            raise ValueError("duration must be a nonnegative integer number of microseconds")

    @classmethod
    def days(cls, *, count: int) -> Duration:
        return cls._scaled(count, 86_400_000_000)

    @classmethod
    def hours(cls, *, count: int) -> Duration:
        return cls._scaled(count, 3_600_000_000)

    @classmethod
    def microseconds(cls, *, count: int) -> Duration:
        return cls._scaled(count, 1)

    @classmethod
    def _scaled(cls, count: int, factor: int) -> Duration:
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError("duration count must be a nonnegative integer")
        return cls(value=count * factor)

    def model_dump(self) -> dict[str, object]:
        return {"tag": "playbill-duration-v1", "microseconds": self.value}


class ClaimRole(str, Enum):
    NORMATIVE = "normative"
    OBSERVATION = "observation"
    ENVIRONMENT_BINDING = "environment_binding"
    DERIVATION = "derivation"


class Disposition(str, Enum):
    NOT_TESTED = "not_tested"
    SUPPORT = "support"
    CONTRADICT = "contradict"
    UNSURE = "unsure"


class ActivationPolicy(str, Enum):
    DRAIN = "drain"
    ABORT = "abort"
    SNAPSHOT = "snapshot"
    EPOCH_CHECK = "epoch-check"


class Cardinality(str, Enum):
    ONE = "one"
    MANY = "many"


class ReferentSensitivity(str, Enum):
    IDENTITY = "identity"
    SHELL = "shell"


@dataclass(frozen=True)
class EffectivePeriod:
    starts_at: datetime | None
    ends_at: datetime | None

    def __post_init__(self) -> None:
        if self.starts_at is not None:
            object.__setattr__(self, "starts_at", ensure_utc(self.starts_at))
        if self.ends_at is not None:
            object.__setattr__(self, "ends_at", ensure_utc(self.ends_at))
        if (
            self.starts_at is not None
            and self.ends_at is not None
            and self.ends_at <= self.starts_at
        ):
            raise ValueError("effective period must be increasing")


@dataclass(frozen=True)
class AccessProfile:
    profile_id: str
    permitted_access_classes: tuple[str, ...]
    disclose_restricted_existence: bool

    def __post_init__(self) -> None:
        if not self.profile_id or self.profile_id != self.profile_id.strip():
            raise ValueError("access profile ID must be nonblank canonical text")
        if tuple(sorted(set(self.permitted_access_classes))) != self.permitted_access_classes:
            raise ValueError("access classes must be sorted and unique")

    def model_dump(self) -> dict[str, object]:
        return {
            "tag": "playbill-coverage-access-profile-v1",
            "profile_id": self.profile_id,
            "permitted_access_classes": list(self.permitted_access_classes),
            "disclose_restricted_existence": self.disclose_restricted_existence,
        }


@dataclass(frozen=True)
class CallSite:
    logical_file: str
    line: int
    column: int | None
    expression: str | None


@dataclass(frozen=True)
class SourceMapEntry:
    builder_path: str
    emitted_paths: tuple[str, ...]
    call_site: CallSite


@dataclass(frozen=True)
class Diagnostic:
    code: str
    stage: str
    offending_element: str
    message: str
    repair: tuple[object, ...]
    owner: str | None
    disposition: str | None
    call_site: CallSite | None


class SdkError(CoreError, ValueError):
    code = "cruxible.sdk.refused"

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.code}: {message}")


class AuthoringRefusalError(CruxibleError):
    """Typed refusal raised when fail-closed ``.submit()`` preflights as refused.

    Carries ``error_code`` / ``code``, ``diagnostics``, ``offending_element``,
    ``repair_line``, and the underlying ``intent``; pass ``raise_on_refusal=False``
    to return the refused ``Intent`` instead of raising.
    """

    def __init__(self, intent: Any) -> None:
        self.intent = intent
        diags: tuple[Diagnostic, ...] = tuple(getattr(intent, "diagnostics", ()))
        self.diagnostics = diags
        first = diags[0] if diags else None
        self.error_code = first.code if first is not None else "cruxible.authoring.refused"
        self.offending_element = first.offending_element if first is not None else None
        self.field_path = self.offending_element
        self.detail = first.message if first is not None else "authoring submission was refused"
        repair_line: str | None = None
        if first is not None and first.repair:
            first_repair = first.repair[0]
            if isinstance(first_repair, dict):
                desc = first_repair.get("description")
                if isinstance(desc, str) and desc:
                    repair_line = desc
        self.repair_line = repair_line
        text = f"{self.error_code}: {self.detail}"
        if self.offending_element is not None:
            text += f" (at {self.offending_element})"
        if len(diags) > 1:
            text += f" (+{len(diags) - 1} more diagnostic(s))"
        if repair_line is not None:
            text += f" {repair_line}" if text.endswith(".") else f". {repair_line}"
        super().__init__(text)

    @property
    def code(self) -> str:
        """Canonical ``cruxible.<family>.<name>`` refusal code."""
        return self.error_code

    @property
    def message(self) -> str:
        """Primary refusal message."""
        return self.detail


class CapabilityNotServed(SdkError):
    def __init__(self, *, code: str, capability: str, repair: str) -> None:
        self.code = code
        self.capability = capability
        self.repair = repair
        super().__init__(f"{capability} is not served. Repair: {repair}")


class ReferenceKindError(SdkError):
    code = "cruxible.sdk.reference_kind_mismatch"


class WholeValueUnavailable(SdkError):
    """A preview names no exact whole read: a plain query row cell, or a write's ``after``.

    Query with ``claims=True`` and pass a Claim cell's preview instead; a write's
    ``after`` is the value the write sent. ``read_whole_many`` also raises it
    when a batched read cannot stay where the previews were read: one Claim
    previewed at two generations, or a daemon that cannot pin a batch to a git oid.
    """

    code = "cruxible.sdk.whole_value_unavailable"


class AbsentSubject(SdkError):
    """No Subject of this kind carries this ID at the world's coordinate."""

    code = "cruxible.sdk.subject_absent_in_world"

    def __init__(
        self,
        *,
        subject_kind: str,
        subject_id: str,
        coordinate: AcceptedCoordinate,
    ) -> None:
        self.subject_kind = subject_kind
        self.subject_id = subject_id
        self.coordinate = coordinate
        super().__init__(
            f"no accepted Subject {subject_kind}/{subject_id} exists at coordinate "
            f"{coordinate.git_oid}. Repair: create it by its key, "
            f"w.write(w.{subject_kind}.define(<key>, ...), because=...) (core assigns "
            "the id, and a key a live Subject holds lands on it), or find the id the "
            f"daemon accepted with cx.query({subject_kind!r}, ...)."
        )


class LiteralValueTypeError(SdkError):
    """A typed literal minted under one ClaimType was passed to another."""

    code = "cruxible.sdk.literal_value_claim_type_mismatch"

    def __init__(self, *, minted_under: str, passed_to: str) -> None:
        self.minted_under = minted_under
        self.passed_to = passed_to
        super().__init__(
            f"this value was minted under ClaimType {minted_under!r} and cannot state a "
            f"Claim under ClaimType {passed_to!r}. Repair: take the value from "
            f"the predicate you are stating -- world.{passed_to}."
        )


class ExactContentTypeError(SdkError):
    """Exact-content Claims are retired; prose belongs in Documents."""

    code = "cruxible.sdk.exact_content_retired"

    def __init__(self, *, predicate: str) -> None:
        self.predicate = predicate
        super().__init__(
            f"Exact-content Claim {predicate!r} is retired: prose lives in Documents; "
            "cite a Document section."
        )


class ClaimRoleNotPermittedError(SdkError):
    """A Claim role its ClaimType does not permit, refused before anything is sent."""

    code = "cruxible.sdk.claim_role_not_permitted"

    def __init__(
        self,
        *,
        predicate: str,
        role: str,
        permitted_roles: tuple[str, ...],
        call_site: CallSite | None = None,
    ) -> None:
        self.predicate = predicate
        self.role = role
        self.permitted_roles = permitted_roles
        self.call_site = call_site
        location = (
            "" if call_site is None else f" (role= at {call_site.logical_file}:{call_site.line})"
        )
        super().__init__(
            f"ClaimType {predicate!r} does not permit role {role!r}{location}. "
            f"Repair: pass one of its permitted roles: {', '.join(permitted_roles)}."
        )


class ClaimValueError(SdkError):
    """A value refused by its ClaimType's declared native value type."""

    code = "cruxible.sdk.value_invalid"

    def __init__(self, *, predicate: str, reason: str) -> None:
        self.predicate = predicate
        self.reason = reason
        super().__init__(f"ClaimType {predicate!r} does not admit this value: {reason}")


class SourceSelectionError(SdkError):
    code = "cruxible.sdk.source_selection_refused"


class SourceAnchorNotFound(SourceSelectionError):
    """A ``file:`` anchor that occurs nowhere in the cited file."""

    code = "cruxible.doc.anchor_not_found"


class SourceAnchorNotUnique(SourceSelectionError):
    """A ``file:`` anchor that occurs more than once in the cited file."""

    code = "cruxible.doc.anchor_not_unique"


class IncompatibleDaemonVersion(SdkError):
    code = "cruxible.sdk.daemon_version_incompatible"

    def __init__(
        self,
        *,
        client_version: str,
        daemon_version: str,
        expected_snapshot_digest: str,
        actual_snapshot_digest: str,
        daemon_label: str | None = None,
        reads_compatible: bool = False,
    ) -> None:
        self.client_version = client_version
        self.daemon_version = daemon_version
        self.expected_snapshot_digest = expected_snapshot_digest
        self.actual_snapshot_digest = actual_snapshot_digest
        self.client_snapshot_digest = expected_snapshot_digest
        self.daemon_snapshot_digest = actual_snapshot_digest
        self.daemon_label = daemon_label
        self.reads_compatible = reads_compatible
        where = f" at {daemon_label}" if daemon_label else ""
        scope = (
            "Reads still serve across this patch skew; writes need the same contract. "
            if reads_compatible
            else ""
        )
        # One line: both versions, both contract digests, and the fix.
        super().__init__(
            f"this client is cruxible {client_version}; the daemon{where} is cruxible "
            f"{daemon_version}, and their authoring contracts differ "
            f"(client_version={client_version}, daemon_version={daemon_version}, "
            f"client_snapshot_digest={expected_snapshot_digest}, "
            f"daemon_snapshot_digest={actual_snapshot_digest}). "
            f"{scope}"
            "Repair: upgrade the client or daemon so both use the same authoring "
            "contract snapshot: stop that daemon with `cruxible server stop` and rerun "
            "(a local daemon then starts at this version), or use cruxible "
            f"{daemon_version}."
        )


__all__ = [
    "AbsentSubject",
    "AccessProfile",
    "ActivationPolicy",
    "AuthoringRefusalError",
    "CallSite",
    "CanonicalValue",
    "CapabilityNotServed",
    "Cardinality",
    "ClaimRef",
    "ClaimRole",
    "ClaimTypeRef",
    "Diagnostic",
    "Disposition",
    "Duration",
    "EffectivePeriod",
    "ExactContent",
    "ExactContentTypeError",
    "IncompatibleDaemonVersion",
    "ClaimValueError",
    "LiteralValue",
    "LiteralValueTypeError",
    "PendingClaimTypeRef",
    "PendingSubjectRef",
    "SdkError",
    "ProcedureRef",
    "QueryRef",
    "RefKind",
    "CaptureRef",
    "CaptureView",
    "RunSourceCapture",
    "ReferenceKindError",
    "ReferentSensitivity",
    "SourceMapEntry",
    "SourceAnchorNotFound",
    "SourceAnchorNotUnique",
    "SourceRef",
    "SourceSelectionError",
    "SubjectRef",
    "TypedRef",
    "WholeValueUnavailable",
]
