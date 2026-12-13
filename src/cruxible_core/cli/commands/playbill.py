"""Cruxible Family-1 CLI, including local compilation and client-held signing."""

from __future__ import annotations

import errno
import getpass
import importlib
import json
import os
import secrets
import shlex
import stat
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast

import click

from cruxible_client import contracts
from cruxible_client.contracts._read_limits import (
    AUDIT_BUDGET_DEFAULT_MAX_BYTES,
    AUDIT_BUDGET_DEFAULT_MAX_ROWS,
    AUDIT_BUDGET_MAX_MAX_BYTES,
    AUDIT_BUDGET_MAX_MAX_ROWS,
    AUDIT_BUDGET_MIN_MAX_BYTES,
    AUDIT_BUDGET_MIN_MAX_ROWS,
    DUPLICATES_AUDIT_DEFAULT_LIMIT,
    DUPLICATES_AUDIT_MAX_LIMIT,
    INBOX_LIST_DEFAULT_LIMIT,
    INBOX_LIST_MAX_LIMIT,
    PRINCIPAL_KEY_ENV,
    PROPOSAL_LIST_DEFAULT_LIMIT,
    PROPOSAL_LIST_MAX_LIMIT,
    PROPOSAL_REASON_CODE_HELP,
)
from cruxible_core.cli.commands._common import (
    _activate_server_instance,
    _can_confirm,
    _dispatch_cli,
    _echo_active_write_target,
    _echo_creation_write_target,
    _emit_brief,
    _emit_json,
    _interactive_terminal,
    _remember_principal_settings,
    _require_instance_id,
    _root_ctx_obj,
    _set_aside_folder_identity,
    _transport_target,
    brief_option,
    change_control_options,
    echo_preview_next,
    ensure_cli_daemon,
    json_option,
    no_daemon_message,
)
from cruxible_core.cli.commands._common import (
    _rerun_selectors as _rerun_selectors,
)
from cruxible_core.cli.commands.read_commands import (
    _based_on_context as _based_on_context,
)
from cruxible_core.cli.commands.read_commands import (
    _cursor_page_line as _cursor_page_line,
)
from cruxible_core.cli.commands.read_commands import (
    _dispatch_server_call,
)
from cruxible_core.cli.commands.read_commands import (
    _display_file_paths as _display_file_paths,
)
from cruxible_core.cli.commands.read_commands import (
    _emit_get_text as _emit_get_text,
)
from cruxible_core.cli.commands.read_commands import (
    _emit_git_workspace_note as _emit_git_workspace_note,
)
from cruxible_core.cli.commands.read_commands import (
    _follow_entry as _follow_entry,
)
from cruxible_core.cli.commands.read_commands import (
    _follow_order as _follow_order,
)
from cruxible_core.cli.commands.read_commands import (
    _GitWorkspaceEnvironmentNote as _GitWorkspaceEnvironmentNote,
)
from cruxible_core.cli.commands.read_commands import (
    _inherited_git_workspace_root as _inherited_git_workspace_root,
)
from cruxible_core.cli.commands.read_commands import (
    _local_workspace_root as _local_workspace_root,
)
from cruxible_core.cli.commands.read_commands import (
    _LocalWorkspaceResult as _LocalWorkspaceResult,
)
from cruxible_core.cli.commands.read_commands import (
    _next_proposal_ids as _next_proposal_ids,
)
from cruxible_core.cli.commands.read_commands import (
    _page_bounds as _page_bounds,
)
from cruxible_core.cli.commands.read_commands import (
    _parse_expiring_duration as _parse_expiring_duration,
)
from cruxible_core.cli.commands.read_commands import (
    _profile_flag as _profile_flag,
)
from cruxible_core.cli.commands.read_commands import (
    _query_param_value as _query_param_value,
)
from cruxible_core.cli.commands.read_commands import (
    _query_rows as _query_rows,
)
from cruxible_core.cli.commands.read_commands import (
    _QueryCommand as _QueryCommand,
)
from cruxible_core.cli.commands.read_commands import (
    _read_since_access_profile as _read_since_access_profile,
)
from cruxible_core.cli.commands.read_commands import (
    _split_fields as _split_fields,
)
from cruxible_core.cli.commands.read_commands import (
    _stale_claim_evidence_erased as _stale_claim_evidence_erased,
)
from cruxible_core.cli.commands.read_commands import (
    _validation_problems as _validation_problems,
)
from cruxible_core.cli.commands.read_commands import (
    _without_cursor as _without_cursor,
)
from cruxible_core.cli.commands.read_commands import (
    _workspace_discovery_off as _workspace_discovery_off,
)
from cruxible_core.cli.commands.read_commands import (
    _write_body as _write_body,
)
from cruxible_core.cli.commands.read_commands import (
    backlinks as backlinks,
)
from cruxible_core.cli.commands.read_commands import (
    get_by_ref as get_by_ref,
)
from cruxible_core.cli.commands.read_commands import (
    next_work as next_work,
)
from cruxible_core.cli.commands.read_commands import (
    orient as orient,
)
from cruxible_core.cli.commands.read_commands import (
    query_group as query_group,
)
from cruxible_core.cli.commands.read_commands import (
    since as since,
)
from cruxible_core.cli.context import load_cli_context
from cruxible_core.cli.handles import echo_human, full_ids_option, full_ids_requested
from cruxible_core.cli.inspect_export import inline_option
from cruxible_core.cli.main import handle_errors
from cruxible_core.cli.payloads import (
    PayloadFile,
    payload_label,
    read_payload_bytes,
    read_payload_document,
    read_payload_text,
)
from cruxible_core.cli.payloads import (
    model_field_errors as _model_field_errors,
)
from cruxible_core.cli.payloads import (
    read_mapping as _read_mapping,
)
from cruxible_core.cli.payloads import (
    read_model as _read_model,
)
from cruxible_core.server.config import get_runtime_bearer_token, get_server_state_root

if TYPE_CHECKING:
    from pydantic import (
        TypeAdapter,
        ValidationError,
    )

    from cruxible_client import CruxibleClient
    from cruxible_client._error_base import (
        CoreError,
        printable,
    )
    from cruxible_client.advanced import observe_next_workspace
    from cruxible_client.artifacts import (
        is_layout,
        unpack_artifact,
        write_layout,
    )
    from cruxible_client.authoring.attestations import (
        local_attestation_signer_from_environment,
        principal_records,
    )
    from cruxible_client.authoring.bind import bind_catalogued_selection_input
    from cruxible_client.authoring.blocks import (
        repin_projection_block,
        sync_projection_blocks,
    )
    from cruxible_client.authoring.context import (
        ContextResolutionError,
        resolve_context,
    )
    from cruxible_client.authoring.doc_writes import write_workspace
    from cruxible_client.authoring.examples import (
        AUTHORING_EXAMPLE_FACTORIES,
        AUTHORING_EXAMPLE_NAMES,
        AuthoringExampleName,
        authoring_example,
        authoring_example_note,
        document_example,
    )
    from cruxible_client.authoring.files import (
        compile_client_file_context,
        load_file_catalog,
        root_aliases,
    )
    from cruxible_client.authoring.folder_identity import write_folder_identity
    from cruxible_client.authoring.principal_settings import (
        principal_key,
        principal_key_missing,
    )
    from cruxible_client.authoring.schema_stub import (
        render_schema_stub_for,
        write_schema_stub,
    )
    from cruxible_client.authoring.sdk_types import SourceSelectionError
    from cruxible_client.authoring.selectors import WorkspaceFiles
    from cruxible_client.authoring.signing import (
        LocalEd25519ApprovalSigner,
        sign_runtime_credential_mint,
    )
    from cruxible_client.authoring.vocabulary_file import (
        vocabulary_apply_for,
        vocabulary_export_for,
        vocabulary_plan_for,
    )
    from cruxible_client.authoring.workspace import (
        WorkspaceAttachmentError,
        daemon_floor_delivery,
        floor_export_parts,
        observe_projection_coverage,
        validate_workspace_config_write,
        write_workspace_config,
        write_workspace_floor,
        write_workspace_floor_delta,
    )
    from cruxible_client.authoring.write_evidence import rebind_evidence
    from cruxible_client.compatibility import require_authoring_compatibility
    from cruxible_client.contracts._root import ProposalReview
    from cruxible_client.contracts.artifacts import parse_artifact_identity
    from cruxible_client.contracts.attestations import ApprovalStatement
    from cruxible_client.contracts.authoring.inputs import (
        AuthoringInput,
        ClaimInput,
    )
    from cruxible_client.contracts.authoring.models import BlockSyncResult
    from cruxible_client.contracts.authoring_landing import AuthoringAccept
    from cruxible_client.contracts.builtin_claim_types import (
        BuiltinClaimTypeName,
    )
    from cruxible_client.contracts.canonical import canonical_bytes
    from cruxible_client.contracts.capture_contract_inputs import (
        CaptureContractInputRecord,
        capture_contract_input_template,
    )
    from cruxible_client.contracts.claim_attestations import ClaimStance
    from cruxible_client.contracts.codes import normalize_code
    from cruxible_client.contracts.compiler_upgrade_landing import (
        CompilerUpgradeLanded,
        CompilerUpgradeProposed,
        CompilerUpgradeResult,
        CompilerUpgradeSigningKey,
    )
    from cruxible_client.contracts.documents import DocumentShell
    from cruxible_client.contracts.errors import (
        CanonicalEncodingError,
        ReviewedCandidateChanged,
    )
    from cruxible_client.contracts.file_catalog import (
        FileCatalog,
        FileCompilationBundle,
    )
    from cruxible_client.contracts.get_text import (
        attestation_counts_text as _attestation_counts_text,
    )
    from cruxible_client.contracts.get_text import (
        history_lines,
        proposed_reason_lines,
    )
    from cruxible_client.contracts.get_text import (
        run_node_line as _run_node_line,
    )
    from cruxible_client.contracts.kit_requires import KitRequirement
    from cruxible_client.contracts.kits import (
        InstalledKit,
        KitAddRequest,
        KitAutomationTemplate,
        KitBuildRequest,
        KitBundle,
        KitChangeResult,
        KitFileBytes,
        KitManifest,
        KitRecipeSpec,
        KitRemoveRequest,
        KitRequirementStatus,
        KitScriptSpec,
        kit_version_key,
    )
    from cruxible_client.contracts.line_dispatch import (
        LineDispatchItem,
        LineEvaluateResult,
    )
    from cruxible_client.contracts.line_inbox import compact_inbox_list
    from cruxible_client.contracts.line_run import LineRunRequest
    from cruxible_client.contracts.principals import is_canonical_principal_id
    from cruxible_client.contracts.procedures.results import (
        ProcedureHaltTerminal,
        ProcedureTerminalEgressChild,
    )
    from cruxible_client.contracts.procedures.windows import TriggerEventReference
    from cruxible_client.contracts.proposal_models import canonical_proposal_ref_name
    from cruxible_client.contracts.proposal_review_text import (
        render_approval_summary as render_playbill_approval_summary,
    )
    from cruxible_client.contracts.proposal_review_text import (
        render_proposal_review as render_playbill_proposal_review,
    )
    from cruxible_client.contracts.proposal_review_text import (
        render_proposal_review_pointer as render_playbill_proposal_review_pointer,
    )
    from cruxible_client.contracts.proposal_summary import ReviewDefinition
    from cruxible_client.contracts.provider_installation import (
        ProviderInstallRequest,
        ProviderInstallResult,
        ProviderMoveRequest,
        ProviderRetireRequest,
    )
    from cruxible_client.contracts.public_names import public_name as _public_name
    from cruxible_client.contracts.repair_spelling import render_repair
    from cruxible_client.contracts.repairs import RepairOperation
    from cruxible_client.contracts.resolution_contracts import ResolutionContractReference
    from cruxible_client.contracts.text_display import (
        landing_lines,
        render_review_summary,
        short_oid,
        write_outcome_lines,
    )
    from cruxible_client.contracts.types import (
        PrincipalKind,
        PrincipalRecord,
    )
    from cruxible_client.contracts.validation_messages import validation_summary
    from cruxible_client.contracts.workspace_layout import WorkspaceDirectoryConflict
    from cruxible_client.contracts.write import (
        AddChange,
        AppendSection,
        Change,
        ContractEvidence,
        FileEvidence,
        RetireRequest,
        SetChange,
        SetRequest,
        SnapshotEvidence,
        WriteOutcome,
        WriteRequest,
        as_write_request,
        capture_handle,
    )
    from cruxible_client.errors import DataValidationError
    from cruxible_client.kits import (
        KIT_ARTIFACT,
        add_kit_files,
        check_kit_updates,
        compact_kit_change,
        kit_automation_template,
        read_kit_build_files,
        resolve_kit,
        resolve_kit_image,
        stage_kit_providers,
        with_automation_template,
        write_kit_directory,
    )
    from cruxible_core.adapters.block_detach import detach_projection_pages
    from cruxible_core.claims.claim_type_inputs import (
        ClaimTypeInputRecord,
        claim_type_input_template,
    )
    from cruxible_core.claims.claim_type_migrations import ClaimTypeMigrationRequest
    from cruxible_core.cli.principal_settings import (
        PRINCIPAL_SETTINGS_FILE,
        default_key_dir,
        write_principal_settings,
    )
    from cruxible_core.cli.provider_wheels import (
        install_provider_wheel,
        stage_kit_provider_directory,
    )
    from cruxible_core.coverage.adapter import (
        WorkingPathBindingsV1,
        WorkingSourceObservation,
    )
    from cruxible_core.coverage.contracts import (
        CoverageAccessProfile,
        CoverageResultV3,
    )
    from cruxible_core.coverage.render import render_coverage_manifest
    from cruxible_core.coverage.workspace import (
        bindings_from_mapping,
        observe_workspace,
    )
    from cruxible_core.floor.workspace_advertisement import containing_git_workspace_root
    from cruxible_core.governance.init_custody import (
        init_resume_marker,
        prepare_init_custody,
    )
    from cruxible_core.governance.keys import (
        GeneratedKeyMaterial,
        adopt_client_principal_key,
        generate_client_principal_key,
        preview_client_principal,
        validate_client_principal_key_target,
    )
    from cruxible_core.indexes.projection import AcceptedCoordinate
    from cruxible_core.kits.base_kit import bundled_kit_reference
    from cruxible_core.workspace_root import resolve_workspace_root

ResultT = TypeVar("ResultT")
_server_call = _dispatch_server_call

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "AUTHORING_EXAMPLE_FACTORIES": (
        "cruxible_client.authoring.examples",
        "AUTHORING_EXAMPLE_FACTORIES",
    ),
    "AUTHORING_EXAMPLE_NAMES": ("cruxible_client.authoring.examples", "AUTHORING_EXAMPLE_NAMES"),
    "AcceptedCoordinate": ("cruxible_core.indexes.projection", "AcceptedCoordinate"),
    "AddChange": ("cruxible_client.contracts.write", "AddChange"),
    "AppendSection": ("cruxible_client.contracts.write", "AppendSection"),
    "ApprovalStatement": ("cruxible_client.contracts.attestations", "ApprovalStatement"),
    "AuthoringAccept": ("cruxible_client.contracts.authoring_landing", "AuthoringAccept"),
    "AuthoringExampleName": ("cruxible_client.authoring.examples", "AuthoringExampleName"),
    "AuthoringInput": ("cruxible_client.contracts.authoring.inputs", "AuthoringInput"),
    "BUILTIN_CLAIM_TYPES": ("cruxible_client.contracts.builtin_claim_types", "BUILTIN_CLAIM_TYPES"),
    "BaseModel": ("pydantic", "BaseModel"),
    "BlockSyncResult": ("cruxible_client.contracts.authoring.models", "BlockSyncResult"),
    "BuiltinClaimTypeName": (
        "cruxible_client.contracts.builtin_claim_types",
        "BuiltinClaimTypeName",
    ),
    "CanonicalEncodingError": ("cruxible_client.contracts.errors", "CanonicalEncodingError"),
    "CaptureContractInputRecord": (
        "cruxible_client.contracts.capture_contract_inputs",
        "CaptureContractInputRecord",
    ),
    "Change": ("cruxible_client.contracts.write", "Change"),
    "ClaimInput": ("cruxible_client.contracts.authoring.inputs", "ClaimInput"),
    "ClaimStance": ("cruxible_client.contracts.claim_attestations", "ClaimStance"),
    "ClaimTypeInputRecord": ("cruxible_core.claims.claim_type_inputs", "ClaimTypeInputRecord"),
    "ClaimTypeMigrationRequest": (
        "cruxible_core.claims.claim_type_migrations",
        "ClaimTypeMigrationRequest",
    ),
    "CompilerUpgradeLanded": (
        "cruxible_client.contracts.compiler_upgrade_landing",
        "CompilerUpgradeLanded",
    ),
    "CompilerUpgradeProposed": (
        "cruxible_client.contracts.compiler_upgrade_landing",
        "CompilerUpgradeProposed",
    ),
    "CompilerUpgradeResult": (
        "cruxible_client.contracts.compiler_upgrade_landing",
        "CompilerUpgradeResult",
    ),
    "CompilerUpgradeSigningKey": (
        "cruxible_client.contracts.compiler_upgrade_landing",
        "CompilerUpgradeSigningKey",
    ),
    "ConfigDict": ("pydantic", "ConfigDict"),
    "ContextResolutionError": ("cruxible_client.authoring.context", "ContextResolutionError"),
    "ContractEvidence": ("cruxible_client.contracts.write", "ContractEvidence"),
    "CoreError": ("cruxible_client._error_base", "CoreError"),
    "CoverageAccessProfile": ("cruxible_core.coverage.contracts", "CoverageAccessProfile"),
    "CoverageResultV3": ("cruxible_core.coverage.contracts", "CoverageResultV3"),
    "CruxibleClient": ("cruxible_client", "CruxibleClient"),
    "DataValidationError": ("cruxible_client.errors", "DataValidationError"),
    "DocOp": ("cruxible_client.contracts.write", "DocOp"),
    "DocumentShell": ("cruxible_client.contracts.documents", "DocumentShell"),
    "Field": ("pydantic", "Field"),
    "FileCatalog": ("cruxible_client.contracts.file_catalog", "FileCatalog"),
    "FileCompilationBundle": ("cruxible_client.contracts.file_catalog", "FileCompilationBundle"),
    "FileEvidence": ("cruxible_client.contracts.write", "FileEvidence"),
    "GeneratedKeyMaterial": ("cruxible_core.governance.keys", "GeneratedKeyMaterial"),
    "InstalledKit": ("cruxible_client.contracts.kits", "InstalledKit"),
    "KIT_ARTIFACT": ("cruxible_client.kits", "KIT_ARTIFACT"),
    "KitAddRequest": ("cruxible_client.contracts.kits", "KitAddRequest"),
    "KitAutomationTemplate": ("cruxible_client.contracts.kits", "KitAutomationTemplate"),
    "KitBuildRequest": ("cruxible_client.contracts.kits", "KitBuildRequest"),
    "KitBundle": ("cruxible_client.contracts.kits", "KitBundle"),
    "KitChangeResult": ("cruxible_client.contracts.kits", "KitChangeResult"),
    "KitFileBytes": ("cruxible_client.contracts.kits", "KitFileBytes"),
    "KitManifest": ("cruxible_client.contracts.kits", "KitManifest"),
    "KitRecipeSpec": ("cruxible_client.contracts.kits", "KitRecipeSpec"),
    "KitRemoveRequest": ("cruxible_client.contracts.kits", "KitRemoveRequest"),
    "KitRequirement": ("cruxible_client.contracts.kit_requires", "KitRequirement"),
    "KitRequirementStatus": ("cruxible_client.contracts.kits", "KitRequirementStatus"),
    "KitScriptSpec": ("cruxible_client.contracts.kits", "KitScriptSpec"),
    "LineDispatchItem": ("cruxible_client.contracts.line_dispatch", "LineDispatchItem"),
    "LineEvaluateResult": ("cruxible_client.contracts.line_dispatch", "LineEvaluateResult"),
    "LineRunRequest": ("cruxible_client.contracts.line_run", "LineRunRequest"),
    "LocalEd25519ApprovalSigner": (
        "cruxible_client.authoring.signing",
        "LocalEd25519ApprovalSigner",
    ),
    "PRINCIPAL_SETTINGS_FILE": ("cruxible_core.cli.principal_settings", "PRINCIPAL_SETTINGS_FILE"),
    "PrincipalKind": ("cruxible_client.contracts.types", "PrincipalKind"),
    "PrincipalRecord": ("cruxible_client.contracts.types", "PrincipalRecord"),
    "ProcedureHaltTerminal": (
        "cruxible_client.contracts.procedures.results",
        "ProcedureHaltTerminal",
    ),
    "ProcedureTerminalEgressChild": (
        "cruxible_client.contracts.procedures.results",
        "ProcedureTerminalEgressChild",
    ),
    "ProposalReview": ("cruxible_client.contracts._root", "ProposalReview"),
    "ProviderInstallRequest": (
        "cruxible_client.contracts.provider_installation",
        "ProviderInstallRequest",
    ),
    "ProviderInstallResult": (
        "cruxible_client.contracts.provider_installation",
        "ProviderInstallResult",
    ),
    "ProviderMoveRequest": (
        "cruxible_client.contracts.provider_installation",
        "ProviderMoveRequest",
    ),
    "ProviderRetireRequest": (
        "cruxible_client.contracts.provider_installation",
        "ProviderRetireRequest",
    ),
    "RepairOperation": ("cruxible_client.contracts.repairs", "RepairOperation"),
    "ResolutionContractReference": (
        "cruxible_client.contracts.resolution_contract_ref",
        "ResolutionContractReference",
    ),
    "RetireRequest": ("cruxible_client.contracts.write", "RetireRequest"),
    "ReviewDefinition": ("cruxible_client.contracts.proposal_summary", "ReviewDefinition"),
    "ReviewedCandidateChanged": ("cruxible_client.contracts.errors", "ReviewedCandidateChanged"),
    "SetChange": ("cruxible_client.contracts.write", "SetChange"),
    "SetRequest": ("cruxible_client.contracts.write", "SetRequest"),
    "SnapshotEvidence": ("cruxible_client.contracts.write", "SnapshotEvidence"),
    "SourceSelectionError": ("cruxible_client.authoring.sdk_types", "SourceSelectionError"),
    "SubjectRef": ("cruxible_client.contracts.write", "SubjectRef"),
    "TriggerEventReference": (
        "cruxible_client.contracts.procedures.windows",
        "TriggerEventReference",
    ),
    "TypeAdapter": ("pydantic", "TypeAdapter"),
    "ValidationError": ("pydantic", "ValidationError"),
    "WorkingPathBindingsV1": ("cruxible_core.coverage.adapter", "WorkingPathBindingsV1"),
    "WorkingSourceObservation": ("cruxible_core.coverage.adapter", "WorkingSourceObservation"),
    "WorkspaceAttachmentError": ("cruxible_client.authoring.workspace", "WorkspaceAttachmentError"),
    "WorkspaceDirectoryConflict": (
        "cruxible_client.contracts.workspace_layout",
        "WorkspaceDirectoryConflict",
    ),
    "WorkspaceFiles": ("cruxible_client.authoring.selectors", "WorkspaceFiles"),
    "WriteOutcome": ("cruxible_client.contracts.write", "WriteOutcome"),
    "WriteRequest": ("cruxible_client.contracts.write", "WriteRequest"),
    "WriteSourceRegistration": ("cruxible_client.contracts.write", "WriteSourceRegistration"),
    "_NEXT_STATUS_ATTENTION": ("cruxible_client.contracts.text_display", "NEXT_STATUS_ATTENTION"),
    "_attestation_counts_text": ("cruxible_client.contracts.get_text", "attestation_counts_text"),
    "_awaiting_text": ("cruxible_client.contracts.text_display", "awaiting_text"),
    "_backlink_line": ("cruxible_client.contracts.get_text", "backlink_line"),
    "_get_value_text": ("cruxible_client.contracts.get_text", "get_value_text"),
    "_next_claim_about": ("cruxible_client.contracts.text_display", "next_claim_about"),
    "_next_requirement_hint": ("cruxible_client.contracts.text_display", "next_requirement_hint"),
    "_provider_operation_line": ("cruxible_client.contracts.get_text", "provider_operation_line"),
    "_public_name": ("cruxible_client.contracts.public_names", "public_name"),
    "_render_orient": ("cruxible_core.cli.commands.read_commands", "_render_orient"),
    "_run_node_line": ("cruxible_client.contracts.get_text", "run_node_line"),
    "add_kit_files": ("cruxible_client.kits", "add_kit_files"),
    "as_write_request": ("cruxible_client.contracts.write", "as_write_request"),
    "authoring_example": ("cruxible_client.authoring.examples", "authoring_example"),
    "authoring_example_note": ("cruxible_client.authoring.examples", "authoring_example_note"),
    "awaiting_text": ("cruxible_client.contracts.text_display", "awaiting_text"),
    "bind_catalogued_selection_input": (
        "cruxible_client.authoring.bind",
        "bind_catalogued_selection_input",
    ),
    "bindings_from_mapping": ("cruxible_core.coverage.workspace", "bindings_from_mapping"),
    "bundled_kit_reference": ("cruxible_core.kits.base_kit", "bundled_kit_reference"),
    "canonical_bytes": ("cruxible_client.contracts.canonical", "canonical_bytes"),
    "canonical_proposal_ref_name": (
        "cruxible_client.contracts.proposal_models",
        "canonical_proposal_ref_name",
    ),
    "capture_contract_input_template": (
        "cruxible_client.contracts.capture_contract_inputs",
        "capture_contract_input_template",
    ),
    "capture_handle": ("cruxible_client.contracts.write", "capture_handle"),
    "check_kit_updates": ("cruxible_client.kits", "check_kit_updates"),
    "claim_type_input_template": (
        "cruxible_core.claims.claim_type_inputs",
        "claim_type_input_template",
    ),
    "compact_inbox_list": ("cruxible_client.contracts.line_inbox", "compact_inbox_list"),
    "compact_kit_change": ("cruxible_client.kits", "compact_kit_change"),
    "compile_client_file_context": (
        "cruxible_client.authoring.files",
        "compile_client_file_context",
    ),
    "containing_git_workspace_root": (
        "cruxible_core.floor.workspace_advertisement",
        "containing_git_workspace_root",
    ),
    "daemon_floor_delivery": ("cruxible_client.authoring.workspace", "daemon_floor_delivery"),
    "default_key_dir": ("cruxible_core.cli.principal_settings", "default_key_dir"),
    "detach_projection_pages": ("cruxible_core.adapters.block_detach", "detach_projection_pages"),
    "document_example": ("cruxible_client.authoring.examples", "document_example"),
    "file_ref_shown": ("cruxible_client.contracts.get_text", "file_ref_shown"),
    "floor_export_parts": ("cruxible_client.authoring.workspace", "floor_export_parts"),
    "adopt_client_principal_key": (
        "cruxible_core.governance.keys",
        "adopt_client_principal_key",
    ),
    "generate_client_principal_key": (
        "cruxible_core.governance.keys",
        "generate_client_principal_key",
    ),
    "history_lines": ("cruxible_client.contracts.get_text", "history_lines"),
    "init_resume_marker": ("cruxible_core.governance.init_custody", "init_resume_marker"),
    "install_provider_wheel": ("cruxible_core.cli.provider_wheels", "install_provider_wheel"),
    "is_canonical_principal_id": (
        "cruxible_client.contracts.principals",
        "is_canonical_principal_id",
    ),
    "is_layout": ("cruxible_client.artifacts", "is_layout"),
    "kit_automation_template": ("cruxible_client.kits", "kit_automation_template"),
    "kit_version_key": ("cruxible_client.contracts.kits", "kit_version_key"),
    "landing_lines": ("cruxible_client.contracts.text_display", "landing_lines"),
    "load_file_catalog": ("cruxible_client.authoring.files", "load_file_catalog"),
    "local_attestation_signer_from_environment": (
        "cruxible_client.authoring.attestations",
        "local_attestation_signer_from_environment",
    ),
    "normalize_code": ("cruxible_client.contracts.codes", "normalize_code"),
    "observe_next_workspace": ("cruxible_client.advanced", "observe_next_workspace"),
    "observe_projection_coverage": (
        "cruxible_client.authoring.workspace",
        "observe_projection_coverage",
    ),
    "observe_workspace": ("cruxible_core.coverage.workspace", "observe_workspace"),
    "parse_artifact_identity": ("cruxible_client.contracts.artifacts", "parse_artifact_identity"),
    "prepare_init_custody": ("cruxible_core.governance.init_custody", "prepare_init_custody"),
    "preview_client_principal": ("cruxible_core.governance.keys", "preview_client_principal"),
    "principal_key": ("cruxible_client.authoring.principal_settings", "principal_key"),
    "principal_key_missing": (
        "cruxible_client.authoring.principal_settings",
        "principal_key_missing",
    ),
    "principal_records": ("cruxible_client.authoring.attestations", "principal_records"),
    "printable": ("cruxible_client._error_base", "printable"),
    "proposed_reason_lines": ("cruxible_client.contracts.get_text", "proposed_reason_lines"),
    "read_kit_build_files": ("cruxible_client.kits", "read_kit_build_files"),
    "rebind_evidence": ("cruxible_client.authoring.write_evidence", "rebind_evidence"),
    "render_coverage_manifest": ("cruxible_core.coverage.render", "render_coverage_manifest"),
    "render_playbill_approval_summary": (
        "cruxible_client.contracts.proposal_review_text",
        "render_approval_summary",
    ),
    "render_playbill_proposal_review": (
        "cruxible_client.contracts.proposal_review_text",
        "render_proposal_review",
    ),
    "render_playbill_proposal_review_pointer": (
        "cruxible_client.contracts.proposal_review_text",
        "render_proposal_review_pointer",
    ),
    "render_repair": ("cruxible_client.contracts.repair_spelling", "render_repair"),
    "render_review_summary": ("cruxible_client.contracts.text_display", "render_review_summary"),
    "render_schema_stub_for": (
        "cruxible_client.authoring.schema_stub",
        "render_schema_stub_for",
    ),
    "repin_projection_block": ("cruxible_client.authoring.blocks", "repin_projection_block"),
    "require_authoring_compatibility": (
        "cruxible_client.compatibility",
        "require_authoring_compatibility",
    ),
    "resolve_context": ("cruxible_client.authoring.context", "resolve_context"),
    "resolve_kit": ("cruxible_client.kits", "resolve_kit"),
    "resolve_kit_image": ("cruxible_client.kits", "resolve_kit_image"),
    "resolve_workspace_root": ("cruxible_core.workspace_root", "resolve_workspace_root"),
    "root_aliases": ("cruxible_client.authoring.files", "root_aliases"),
    "short_oid": ("cruxible_client.contracts.text_display", "short_oid"),
    "sign_runtime_credential_mint": (
        "cruxible_client.authoring.signing",
        "sign_runtime_credential_mint",
    ),
    "stage_kit_provider_directory": (
        "cruxible_core.cli.provider_wheels",
        "stage_kit_provider_directory",
    ),
    "stage_kit_providers": ("cruxible_client.kits", "stage_kit_providers"),
    "sync_projection_blocks": ("cruxible_client.authoring.blocks", "sync_projection_blocks"),
    "unpack_artifact": ("cruxible_client.artifacts", "unpack_artifact"),
    "validate_client_principal_key_target": (
        "cruxible_core.governance.keys",
        "validate_client_principal_key_target",
    ),
    "validate_workspace_config_write": (
        "cruxible_client.authoring.workspace",
        "validate_workspace_config_write",
    ),
    "validation_summary": ("cruxible_client.contracts.validation_messages", "validation_summary"),
    "vocabulary_apply_for": ("cruxible_client.authoring.vocabulary_file", "vocabulary_apply_for"),
    "vocabulary_export_for": ("cruxible_client.authoring.vocabulary_file", "vocabulary_export_for"),
    "vocabulary_plan_for": ("cruxible_client.authoring.vocabulary_file", "vocabulary_plan_for"),
    "with_automation_template": ("cruxible_client.kits", "with_automation_template"),
    "write_folder_identity": ("cruxible_client.authoring.folder_identity", "write_folder_identity"),
    "write_kit_directory": ("cruxible_client.kits", "write_kit_directory"),
    "write_layout": ("cruxible_client.artifacts", "write_layout"),
    "write_outcome_lines": ("cruxible_client.contracts.text_display", "write_outcome_lines"),
    "write_principal_settings": (
        "cruxible_core.cli.principal_settings",
        "write_principal_settings",
    ),
    "write_workspace": ("cruxible_client.authoring.doc_writes", "write_workspace"),
    "write_workspace_config": ("cruxible_client.authoring.workspace", "write_workspace_config"),
    "write_workspace_floor": ("cruxible_client.authoring.workspace", "write_workspace_floor"),
    "write_workspace_floor_delta": (
        "cruxible_client.authoring.workspace",
        "write_workspace_floor_delta",
    ),
    "write_schema_stub": ("cruxible_client.authoring.schema_stub", "write_schema_stub"),
}


def _lazy(name: str) -> Any:
    """Resolve one deferred import, caching it in module globals (preserving monkeypatches)."""

    g = globals()
    if name in g:
        return g[name]
    mod_name, attr = _LAZY_IMPORTS[name]
    value = getattr(importlib.import_module(mod_name), attr)
    g[name] = value
    return value


def _ensure(*names: str) -> None:
    """Populate module globals for ``names`` on first call (respects existing monkeypatches)."""

    g = globals()
    for name in names:
        if name not in g:
            mod_name, attr = _LAZY_IMPORTS[name]
            g[name] = getattr(importlib.import_module(mod_name), attr)


if TYPE_CHECKING:
    _ChoiceBase = click.Choice[str]
else:
    _ChoiceBase = click.Choice


class _LazyChoice(_ChoiceBase):
    """Click Choice whose choices load only when the command parses or renders help."""

    def __init__(self, loader: Callable[[], Sequence[str]]) -> None:
        self._loader = loader
        self._loaded: tuple[str, ...] | None = None
        super().__init__(())

    @property
    def choices(self) -> Sequence[str]:
        if self._loaded is None:
            self._loaded = tuple(self._loader())
        return self._loaded

    @choices.setter
    def choices(self, value: Sequence[str]) -> None:
        if value:
            self._loaded = tuple(value)


class _AuthoringExampleChoice(_LazyChoice):
    """Click Choice accepting snake_case kind names (e.g. procedure_mandate) beside kebab-case."""

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> Any:
        if isinstance(value, str):
            choices = self.choices
            if value not in choices:
                dashed = value.replace("_", "-")
                if dashed in choices:
                    value = dashed
        return super().convert(value, param, ctx)


class _AlwaysJsonCommand(click.Command):
    """Command that always outputs JSON; guide callers who pass ``--json``."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        raw_args = list(args)
        try:
            return super().parse_args(ctx, args)
        except click.NoSuchOption as exc:
            if exc.option_name == "--json":
                names: list[str] = []
                current: click.Context | None = ctx
                while current is not None and current.parent is not None:
                    if current.command.name:
                        names.append(current.command.name)
                    current = current.parent
                command = " ".join(("cruxible", *reversed(names)))
                cleaned = [arg for arg in raw_args if arg != "--json"]
                rerun = " ".join((command, *cleaned)).strip()
                ctx.fail(
                    f"No such option: --json. `{command}` always outputs JSON; omit --json.\n"
                    f"Repair: {rerun}"
                )
            raise


class _HintedGroup(click.Group):
    """Click group with repair hints for missing subcommands and optional command aliases."""

    def __init__(
        self,
        *args: Any,
        missing_command_hints: Mapping[str, str] | None = None,
        command_aliases: Mapping[str, click.Command | Callable[[], click.Command]] | None = None,
        **kwargs: Any,
    ) -> None:
        self._missing_command_hints = dict(missing_command_hints or {})
        self._command_aliases = dict(command_aliases or {})
        super().__init__(*args, **kwargs)

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        if args and args[0] in self._command_aliases:
            target = self._command_aliases[args[0]]
            cmd = target() if callable(target) and not isinstance(target, click.Command) else target
            return args[0], cmd, args[1:]
        try:
            return super().resolve_command(ctx, args)
        except click.UsageError:
            if args and args[0] in self._missing_command_hints:
                ctx.fail(self._missing_command_hints[args[0]])
            raise


def _path_exists(raw: str) -> bool:
    try:
        return Path(raw).expanduser().exists()
    except OSError:
        return False


class _InlineJsonOrPayloadFile(PayloadFile):
    """PayloadFile that also accepts an inline JSON object starting with '{'."""

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> Any:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped.startswith("{") and not _path_exists(value):
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    self.fail(f"Inline JSON input is not valid JSON: {exc}", param, ctx)
                if not isinstance(parsed, dict):
                    self.fail("Inline JSON input must be a JSON object.", param, ctx)
                return stripped
        return super().convert(value, param, ctx)


def _read_mapping_or_inline(value: str) -> dict[str, Any]:
    stripped = value.strip()
    if stripped.startswith("{") and not _path_exists(value):
        parsed = json.loads(stripped)
        if not isinstance(parsed, dict):
            raise click.ClickException("Inline JSON input must contain one mapping")
        return cast(dict[str, Any], parsed)
    return _read_mapping(value)


_AUTHORING_INPUT_ADAPTER_CACHE: TypeAdapter[AuthoringInput] | None = None
_CLAIM_TYPE_MIGRATION_ADAPTER_CACHE: TypeAdapter[ClaimTypeMigrationRequest] | None = None


def _authoring_input_adapter() -> TypeAdapter[AuthoringInput]:
    global _AUTHORING_INPUT_ADAPTER_CACHE
    if _AUTHORING_INPUT_ADAPTER_CACHE is None:
        _ensure("AuthoringInput", "TypeAdapter")
        _AUTHORING_INPUT_ADAPTER_CACHE = TypeAdapter(AuthoringInput)
    return _AUTHORING_INPUT_ADAPTER_CACHE


def _claim_type_migration_adapter() -> TypeAdapter[ClaimTypeMigrationRequest]:
    global _CLAIM_TYPE_MIGRATION_ADAPTER_CACHE
    if _CLAIM_TYPE_MIGRATION_ADAPTER_CACHE is None:
        _ensure("ClaimTypeMigrationRequest", "TypeAdapter")
        _CLAIM_TYPE_MIGRATION_ADAPTER_CACHE = TypeAdapter(ClaimTypeMigrationRequest)
    return _CLAIM_TYPE_MIGRATION_ADAPTER_CACHE


def __getattr__(name: str) -> Any:
    if name in _LAZY_IMPORTS:
        return _lazy(name)
    if name == "_WriteFileV1":
        return _write_file_v1_cls()
    if name == "_LineEvaluateDispatched":
        return _line_evaluate_dispatched_cls()
    if name == "_AUTHORING_INPUT_ADAPTER":
        return _authoring_input_adapter()
    if name == "_CLAIM_TYPE_MIGRATION_ADAPTER":
        return _claim_type_migration_adapter()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _authoring_examples_for(payload: Mapping[str, Any]) -> tuple[str, ...]:
    _ensure("AUTHORING_EXAMPLE_FACTORIES")
    kind = payload.get("kind")
    if kind == "procedure":
        return ("procedure",)
    if kind == "query_definition":
        return ("query-definition", "query-claims-by-type")
    if kind != "claim":
        return tuple(AUTHORING_EXAMPLE_FACTORIES)
    source = payload.get("source")
    if isinstance(source, Mapping):
        if source.get("kind") == "working_selection":
            return ("claim-flow-a",)
        if source.get("kind") == "self_source":
            return ("claim-self-source",)
    return ("claim-flow-a", "claim-self-source")


def _validation_path(location: tuple[object, ...]) -> str:
    rendered = "$"
    for item in location:
        if isinstance(item, int):
            rendered += f"[{item}]"
        elif isinstance(item, str) and not item.startswith("playbill-"):
            rendered += f".{item}"
    return rendered


def _read_authoring_input(path: str) -> AuthoringInput:
    _ensure("ValidationError")
    payload = _read_mapping(path)
    try:
        return _authoring_input_adapter().validate_python(payload)
    except ValidationError as exc:
        examples = ", ".join(
            f"cruxible authoring example {name}" for name in _authoring_examples_for(payload)
        )
        errors = "; ".join(
            f"{_validation_path(tuple(item['loc']))}: {item['msg']}"
            for item in exc.errors(include_url=False)
        )
        raise click.ClickException(
            f"Invalid authoring input: {errors}. Matching example: {examples}"
        ) from exc


def _explicit_workspace_root(value: str) -> Path:
    """``--workspace PATH``: the workspace root PATH resolves to; any folder, Git or not."""
    _ensure("WorkspaceDirectoryConflict", "resolve_workspace_root")

    try:
        selected = Path(value).expanduser().resolve(strict=True)
    except OSError as exc:
        raise click.UsageError(f"--workspace is not an accessible directory: {value}") from exc
    try:
        found = resolve_workspace_root(selected)
    except WorkspaceDirectoryConflict as exc:
        raise click.UsageError(f"--workspace {value}: {exc}") from exc
    assert found is not None
    return found.root


def _workspace_config_transport() -> dict[str, str]:
    ensure_cli_daemon()
    obj = _root_ctx_obj()
    if obj.get("server_socket"):
        return {"server_socket": str(obj["server_socket"])}
    if obj.get("server_url"):
        return {"server_url": str(obj["server_url"])}
    raise click.UsageError("Server mode is required to attach a workspace")


def _existing_workspace_root() -> Path | None:
    """An existing workspace root around the CWD (``.cruxible/`` or Git), quietly."""

    resolution = _local_workspace_root(fallback_to_start=False, custody=True)
    return resolution.workspace_root or resolution.git_root


def _custody_workspace_root() -> Path | None:
    """Resolve the one workspace boundary shared by every custody operation.

    An existing workspace (a folder holding ``.cruxible/``, or a Git worktree);
    a plain folder becomes one when init or attach writes its ``.cruxible/``.
    """

    resolution = _local_workspace_root(fallback_to_start=False, custody=True)
    _emit_git_workspace_note(resolution)
    return resolution.workspace_root or resolution.git_root


def _with_git_workspace_note(result: Any) -> Any:
    note = _root_ctx_obj().get("git_workspace_note")
    if note is None:
        return result
    return result.model_copy(update={"git_workspace_note": note})


def _json_receipt(result: Any) -> dict[str, Any]:
    """Elide only an absent client advisory while preserving nested null fields."""

    payload = result.model_dump(mode="json")
    if payload.get("git_workspace_note") is None:
        payload.pop("git_workspace_note", None)
    return cast(dict[str, Any], payload)


def _forbidden_roots_for(workspace_root: Path | None) -> tuple[Path, ...]:
    """Where client keys never live: the workspace and the local daemon state root."""
    _ensure("CoreError")

    roots: list[Path] = [] if workspace_root is None else [workspace_root]
    try:
        roots.append(get_server_state_root())
    except CoreError:  # pragma: no cover - no resolvable local state root
        pass
    return tuple(root.expanduser().resolve() for root in roots)


def _custody_forbidden_roots() -> tuple[Path, ...]:
    return _forbidden_roots_for(_custody_workspace_root())


def _refuse_tcp_workspace_operation(git_workspace: Path | None) -> None:
    if git_workspace is not None and _root_ctx_obj().get("server_url"):
        raise click.UsageError(
            f"This command is running in Git worktree {str(git_workspace)!r}, but TCP cannot "
            "attach a daemon-local workspace. Use --server-socket for local attachment, or "
            "run from outside the worktree for an intentionally unattached remote host."
        )


def _creation_workspace(
    workspace_path: str | None, *, fallback_to_start: bool
) -> _LocalWorkspaceResult:
    """The workspace a host create or init attaches, and the TCP refusal it needs.

    ``--workspace PATH`` is taken as given (a remote host keeps it client-local).
    Otherwise it is found from the CWD; over TCP a Git worktree refuses (a remote
    daemon cannot attach it) and a plain folder stays unattached.
    """

    if workspace_path is not None:
        return _LocalWorkspaceResult(
            workspace_root=_explicit_workspace_root(workspace_path), note=None
        )
    tcp = bool(_root_ctx_obj().get("server_url"))
    resolution = _local_workspace_root(
        fallback_to_start=fallback_to_start and not tcp,
        required=(
            None if tcp or not fallback_to_start or _workspace_discovery_off() else "cruxible init"
        ),
    )
    _emit_git_workspace_note(resolution)
    _refuse_tcp_workspace_operation(resolution.git_root)
    if tcp:
        return _LocalWorkspaceResult(workspace_root=None, note=resolution.note)
    return resolution


def _write_bundle(path: str, bundle: FileCompilationBundle) -> None:
    _ensure("canonical_bytes")
    output = Path(path).expanduser()
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        with output.open("xb") as handle:
            handle.write(canonical_bytes(bundle.model_dump(mode="json")) + b"\n")
    except FileExistsError as exc:
        raise click.ClickException(f"Refusing to overwrite existing bundle: {output}") from exc


def _root_aliases(values: tuple[str, ...]) -> dict[str, Path]:
    _ensure("root_aliases")
    return root_aliases(values)


def _catalog(portable_path: str, local_path: str | None) -> FileCatalog:
    _ensure("load_file_catalog")
    return load_file_catalog(
        Path(portable_path).expanduser(),
        None if local_path is None else Path(local_path).expanduser(),
    )


def _compile_remote_context(
    client: CruxibleClient,
    instance_id: str,
    *,
    catalog: FileCatalog,
    repository_root: Path,
    aliases: dict[str, Path],
) -> FileCompilationBundle:
    _ensure("compile_client_file_context")
    from cruxible_client.authoring.source_file import load_local_root_aliases

    merged_aliases = {
        name: path
        for name, path in load_local_root_aliases(repository_root).items()
        if name != "default"
    }
    merged_aliases.update(aliases)
    return compile_client_file_context(
        client,
        instance_id,
        catalog=catalog,
        repository_root=repository_root,
        aliases=merged_aliases,
    )


@click.group("playbill")
def playbill_group() -> None:
    """Govern Documents through Cruxible's proposal and acceptance ledger."""


for _read_command in (backlinks, get_by_ref, next_work, orient, query_group, since):
    playbill_group.add_command(_read_command)


@playbill_group.group("host")
def host_group() -> None:
    """Allocate daemon-owned hosts without adopting config or semantic state."""


@playbill_group.group("workspace")
def workspace_group() -> None:
    """Bind local client configuration to an existing registered host."""


@workspace_group.command("attach")
@click.option("--instance-id", default=None, help="Existing registered daemon host ID.")
@click.option("--replace", is_flag=True, help="Replace a differing workspace config.")
@change_control_options
@click.option("--no-floor-delivery", is_flag=True, help="Opt out of daemon floor delivery.")
@json_option
@handle_errors
def attach_workspace(
    instance_id: str | None,
    no_floor_delivery: bool,
    replace: bool,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Attach this folder (Git or not) to a daemon host, initialized or not.

    The folder is the nearest one holding .cruxible/, else the enclosing Git
    worktree, else the current directory. A host with no workspace registers
    this one (an initialized host included, as long as a Git worktree is in its
    ledger's Git object format); a host registered to this folder gets the
    client config, and its ledger mirror is rebound: after `git init` in a plain
    folder, attaching again turns the mirror on. An uninitialized host attaches
    the same way; `cruxible init` in the folder then creates its ledger and the
    world stub.
    """
    _ensure("WorkspaceAttachmentError", "write_workspace_config")

    resolution = _local_workspace_root(required="cruxible workspace attach")
    _emit_git_workspace_note(resolution)
    workspace = resolution.workspace_root
    assert workspace is not None
    ensure_cli_daemon()
    if not _root_ctx_obj().get("server_socket"):
        raise click.UsageError(
            "cruxible workspace attach requires a local --server-socket so the daemon can "
            "prove its registered workspace path"
        )
    selected = instance_id or _require_instance_id()
    registration = _dispatch_cli(
        lambda client: client.host_workspace_registration(selected),
        lambda: None,
        allow_local=False,
        command_name="cruxible workspace attach",
    )
    assert isinstance(registration, contracts.HostWorkspaceRegistration)
    registered = registration.workspace_path
    attached: contracts.HostWorkspaceAttachResult | None = None
    if registration.status != "registered" or (
        registered is not None and Path(registered).resolve(strict=False) == workspace
    ):
        # Attaching the folder a host already has registers nothing and rebinds
        # its ledger mirror (a folder that became a Git repository turns it on).
        attached = _dispatch_cli(
            lambda client: client.host_workspace_attach(
                selected, workspace_root=str(workspace), dry_run=dry_run, at=at
            ),
            lambda: None,
            allow_local=False,
            command_name="cruxible workspace attach",
        )
        assert isinstance(attached, contracts.HostWorkspaceAttachResult)
        if attached.status == "would_attach":
            if output_json:
                _emit_json(attached.model_dump(mode="json"))
            else:
                click.echo(
                    f"Would attach {workspace} to Cruxible host {selected}; nothing was "
                    "registered or written"
                )
                echo_preview_next(attached.status, attached.coordinate)
            return
        registered = attached.workspace_root
    if registered is None or Path(registered).resolve(strict=False) != workspace:
        raise WorkspaceAttachmentError(
            instance_id=selected,
            requested_workspace=str(workspace),
            registered_workspace=registered,
        )
    # Every road that reaches here attached the folder (a host registered to
    # another folder refused above).
    assert attached is not None
    if dry_run:
        click.echo(f"{workspace} is already attached to Cruxible host {selected}; nothing changes")
        return
    mirror = _ledger_mirror_off_line(workspace)
    transport_values = _workspace_config_transport()
    transport = str(next(iter(transport_values.values())))
    _echo_active_write_target(
        instance_id=selected,
        instance_source="explicit" if instance_id is not None else None,
    )
    config_path = write_workspace_config(
        workspace,
        instance_id=selected,
        replace=replace,
        **transport_values,
    )
    _dispatch_cli(
        lambda client: client.set_floor_delivery(selected, enabled=not no_floor_delivery),
        lambda: None,
        allow_local=False,
        command_name="cruxible workspace attach",
    )
    # An uninitialized host has no accepted world to stub yet; `cruxible init`
    # in this folder creates its ledger and writes the stub.
    if attached.initialized:
        _write_world_stub(workspace, selected)
    acting = _acting_principal_key_dir()
    identity_path = (
        None
        if acting is None
        else _record_folder_identity(
            workspace,
            instance_id=selected,
            principal_id=acting[0],
            key_dir=acting[1],
            token=get_runtime_bearer_token(),
            replace=replace,
        )
    )
    result = contracts.WorkspaceAttachResult(
        instance_id=selected,
        workspace_root=str(workspace),
        config_path=str(config_path),
        transport=transport,
    )
    result = _with_git_workspace_note(result)
    if output_json:
        _emit_json(
            {
                **_json_receipt(result),
                **({} if identity_path is None else {"folder_identity_path": str(identity_path)}),
            }
        )
        return
    click.echo(f"Attached workspace {workspace} to Cruxible host {selected}")
    click.echo(f"Config: {config_path}")
    if identity_path is not None and acting is not None:
        click.echo(f"Folder identity: {identity_path} (agents started here act as {acting[0]})")
    if mirror is not None:
        click.echo(mirror)
    if not attached.initialized:
        click.echo(f"Host {selected} is not initialized yet; next: cruxible init")


@workspace_group.command("detach")
@click.option("--instance-id", default=None, help="Existing registered daemon host ID.")
@change_control_options
@json_option
@handle_errors
def detach_workspace(
    instance_id: str | None, dry_run: bool | None, at: str | None, output_json: bool
) -> None:
    """Release a daemon host from the folder it is registered against.

    The registry allows one host per folder, so re-binding a folder to a second
    host needs the first one released. Nothing governed changes: the host keeps
    its ledger and every read it has ever served, and stops being the host of
    this directory. Attach the folder to the new host afterwards.
    """

    selected = instance_id or _require_instance_id()
    _echo_active_write_target(
        instance_id=selected,
        instance_source="explicit" if instance_id is not None else None,
    )
    result = _dispatch_cli(
        lambda client: client.host_workspace_detach(selected, dry_run=dry_run, at=at),
        lambda: None,
        allow_local=False,
        command_name="cruxible workspace detach",
    )
    assert isinstance(result, contracts.WorkspaceDetachResult)
    if output_json:
        _emit_json(_json_receipt(result))
        return
    if result.status == "not_registered":
        click.echo(f"Cruxible host {selected} registers no workspace")
        return
    if result.status == "would_detach":
        click.echo(f"Would detach {result.workspace_root} from Cruxible host {selected}")
        echo_preview_next(result.status, result.coordinate)
        return
    click.echo(f"Detached {result.workspace_root} from Cruxible host {selected}")


#: What init and attach print when the attached folder is no Git repository.
LEDGER_MIRROR_OFF = (
    "Ledger mirror: off, because this folder is not a Git repository (Cruxible works "
    "the same without one). To turn it on, run `git init` here, then "
    "`cruxible workspace attach`."
)


def _ledger_mirror_off_line(workspace: Path) -> str | None:
    """The plain line saying the ledger mirror is off, when the folder is not Git."""
    _ensure("containing_git_workspace_root")

    return None if containing_git_workspace_root(workspace) == workspace else LEDGER_MIRROR_OFF


def _write_world_stub(workspace: Path, instance_id: str) -> None:
    """Write the world stub into a workspace the first time it is bound to a host.

    With floor delivery on, the daemon keeps it current from then on; `cruxible
    stub` writes it explicitly.
    """
    _ensure("render_schema_stub_for", "write_schema_stub")

    rendered = _dispatch_cli(
        lambda client: render_schema_stub_for(client, instance_id, workspace=workspace),
        lambda: None,
        allow_local=False,
        command_name="cruxible stub",
    )
    if rendered is not None:
        write_schema_stub(workspace, rendered)


def _active_server_transport() -> str:
    obj = _root_ctx_obj()
    if obj.get("server_url"):
        return str(obj["server_url"])
    if obj.get("server_socket"):
        return f"unix socket {obj['server_socket']}"
    return "configured Cruxible server"


@host_group.command("show")
@click.argument("instance_id")
@json_option
@handle_errors
def show_host(instance_id: str, output_json: bool) -> None:
    """Show one existing daemon host and its write compatibility."""

    result = _dispatch_cli(
        lambda client: client.show_host(instance_id),
        lambda: None,
        allow_local=False,
        command_name="cruxible host show",
    )
    assert isinstance(result, contracts.HostInspection)
    transport = _active_server_transport()
    if output_json:
        payload = result.model_dump(mode="json")
        payload["transport"] = transport
        _emit_json(payload)
        return
    click.echo(f"Cruxible host: {result.instance_id}")
    click.echo(f"Transport: {transport}")
    click.echo(f"Managed root: {result.managed_root or '-'}")
    click.echo(f"Workspace root: {result.workspace_root or '-'}")
    click.echo(f"Floor delivery: {'on (default)' if result.floor_delivery else 'off (opted out)'}")
    click.echo(f"Compiler coordinate: {result.compiler_coordinate or '-'}")
    click.echo(f"Compiler revision: {result.compiler_revision or '-'}")
    click.echo(f"Compatibility: {result.compatibility}")
    if result.reason is not None:
        click.echo(f"Reason: {result.reason.code}: {result.reason.detail}")
        for repair in result.reason.repair_commands:
            click.echo(f"Repair: {repair}")


@host_group.command("create")
@click.option("--instance-id", default=None, help="Optional caller-selected opaque ID.")
@click.option(
    "--workspace",
    "workspace_path",
    default=None,
    type=click.Path(exists=True, file_okay=False),
    help="Explicit workspace folder (Git or not) to configure; remote paths stay client-local.",
)
@click.option("--replace", is_flag=True, help="Replace a differing workspace config.")
@change_control_options
@json_option
@handle_errors
def create_host(
    instance_id: str | None,
    workspace_path: str | None,
    replace: bool,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Allocate an empty host and remember it as the active instance."""
    _ensure("validate_workspace_config_write", "write_workspace_config")

    git_workspace = _creation_workspace(workspace_path, fallback_to_start=False).workspace_root
    workspace_root = (
        str(git_workspace)
        if git_workspace is not None and _root_ctx_obj().get("server_socket")
        else None
    )
    config_transport = _workspace_config_transport() if git_workspace is not None else {}
    if git_workspace is not None:
        validate_workspace_config_write(
            git_workspace,
            instance_id=instance_id,
            replace=replace,
            **config_transport,
        )
    result = _dispatch_cli(
        lambda client: client.create_host(
            instance_id=instance_id, workspace_root=workspace_root, dry_run=dry_run, at=at
        ),
        lambda: None,
        allow_local=False,
        command_name="cruxible host create",
    )
    assert isinstance(result, contracts.HostResult)
    result = _with_git_workspace_note(result)
    if dry_run:
        if output_json:
            _emit_json(_json_receipt(result))
        else:
            click.echo(f"Cruxible host: {result.instance_id} ({result.status}); nothing written")
            echo_preview_next(result.status, result.coordinate)
        return
    if git_workspace is not None:
        write_workspace_config(
            git_workspace,
            instance_id=result.instance_id,
            replace=replace,
            **config_transport,
        )
    _activate_server_instance(result.instance_id)
    if output_json:
        _emit_json(_json_receipt(result))
        return
    click.echo(f"Cruxible host: {result.instance_id} ({result.status})")


@playbill_group.command("init")
@click.option(
    "--key-dir",
    default=None,
    help=(
        "Client custody directory outside the workspace and the daemon state root "
        "(default: $XDG_CONFIG_HOME/cruxible/keys/INSTANCE/PRINCIPAL, else under ~/.config)."
    ),
)
@click.option(
    "--principal-id",
    default=None,
    help=(
        "Owner principal ID this init makes you (default: CRUXIBLE_PRINCIPAL_ID, the "
        "global --principal-id, else your OS username)."
    ),
)
@click.option(
    "--reviewer-key-dir",
    default=None,
    help=(
        "Custody directory for a second ordinary principal, `reviewer`, outside the "
        "workspace and the daemon state root (default with --require-independent-approval: "
        "$XDG_CONFIG_HOME/cruxible/keys/INSTANCE/reviewer, else under ~/.config)."
    ),
)
@click.option(
    "--require-independent-approval",
    is_flag=True,
    help=(
        "Require one non-creator ordinary approval for governed changes; also creates "
        "the `reviewer` principal that gives it."
    ),
)
@click.option("--recovery-key-dir", default=None, help="Optional offline recovery custody dir.")
@click.option("--recovery-principal-id", default="recovery", show_default=True)
@click.option("--profile", type=click.Choice(["local", "cloud"]), default="local")
@click.option(
    "--workspace",
    "workspace_path",
    default=None,
    type=click.Path(exists=True, file_okay=False),
    help="Explicit workspace folder (Git or not) to configure; remote paths stay client-local.",
)
@click.option("--replace", is_flag=True, help="Replace a differing workspace config.")
@click.option(
    "--object-format",
    "object_format",
    type=click.Choice(["sha1", "sha256"]),
    default=None,
    help=(
        "Ledger Git object format. Default: inherit an attached workspace, else sha1. "
        "A value that contradicts the attached workspace is refused."
    ),
)
@click.option(
    "--mirror-url",
    "mirror_url",
    default=None,
    help=(
        "Remote this ledger publishes to after every write. Never a URL carrying a "
        "credential; bind one later with 'cruxible ledger set-mirror'."
    ),
)
@click.option(
    "--verbose",
    is_flag=True,
    help="Also print the public keys, settings files, workspace refs and folder identity.",
)
@full_ids_option
@json_option
@handle_errors
def init_playbill(
    key_dir: str | None,
    principal_id: str | None,
    reviewer_key_dir: str | None,
    require_independent_approval: bool,
    recovery_key_dir: str | None,
    recovery_principal_id: str,
    profile: str,
    workspace_path: str | None,
    replace: bool,
    object_format: str | None,
    mirror_url: str | None,
    verbose: bool,
    output_json: bool,
) -> None:
    """Make you the owner: create client custody and bootstrap the approval policy.

    With no instance selected, init first creates the host (as `cruxible host
    create` does) and selects it, so a new project is one bare `cruxible init`.
    The owner principal ID defaults to your OS username and the key directory to
    a per-user config path outside the workspace and the daemon state root. The
    CLI remembers the owner's settings and acts as the owner from then on
    (`cruxible context use --principal ID` switches). With
    --require-independent-approval (or --reviewer-key-dir) init also creates a
    second ordinary principal, `reviewer`, whose key defaults to the sibling
    per-user config path; `cruxible context use --principal reviewer` acts as it.

    With daemon auth off, the owner principal ID is the identity this process
    claims for the init request; no bootstrap secret is needed.

    The folder is the workspace, Git or not: over the local socket init attaches
    the nearest folder holding .cruxible/, else the enclosing Git worktree, else
    the current directory, and writes .cruxible/coverage.json there. Safe to run
    again: in a folder whose instance is already initialized it reports that
    instance and changes nothing. The host a remembered context names belongs to
    another folder, so it is never initialized here and never replaced.
    """
    _ensure(
        "default_key_dir",
        "prepare_init_custody",
        "require_authoring_compatibility",
        "short_oid",
        "validate_workspace_config_write",
        "write_principal_settings",
        "write_workspace_config",
    )

    # Independent approval needs a non-creator approver: init creates `reviewer`,
    # in its own custody directory (the default one sits beside the owner's).
    with_reviewer = require_independent_approval or reviewer_key_dir is not None
    if with_reviewer:
        # A named owner is checked before anything is resolved; a defaulted one below.
        _refuse_owner_named_reviewer(
            principal_id if principal_id is not None else _root_ctx_obj().get("principal_id")
        )
    if not ensure_cli_daemon():
        raise click.UsageError(no_daemon_message("cruxible init"))
    git_workspace = _creation_workspace(workspace_path, fallback_to_start=True).workspace_root
    transport = _transport_target(_root_ctx_obj())
    if transport is None:  # pragma: no cover - guarded by _get_client above
        raise click.UsageError("Server mode is required for cruxible init")
    if git_workspace is not None:
        transport = _target_init_folder(git_workspace) or transport
    # Only once the target folder is resolved (retargeting drops another folder's
    # record): init repairs a folder, so its record's refusal is reported, not raised.
    folder_refusal = _set_aside_folder_identity()
    selected_instance = _root_ctx_obj().get("instance_id")
    instance_source = str(_root_ctx_obj().get("target_instance_source") or "")
    if selected_instance is not None and instance_source == "workspace":
        initialized_here = _initialized_host(str(selected_instance))
        if initialized_here is not None:
            if folder_refusal is not None:
                click.echo(f"warning: {folder_refusal}", err=True)
            _echo_already_initialized(
                initialized_here,
                workspace=git_workspace,
                transport=transport,
                output_json=output_json,
            )
            return
    configured = _root_ctx_obj().get("principal_id")
    if principal_id is None:
        principal_id = configured if configured is not None else _os_principal_id()
    config_transport = _workspace_config_transport() if git_workspace is not None else {}
    if git_workspace is not None:
        validate_workspace_config_write(
            git_workspace,
            instance_id=selected_instance,
            replace=replace,
            **config_transport,
        )
    if configured is not None and configured != principal_id:
        raise click.UsageError(
            f"--principal-id {principal_id} disagrees with the configured principal "
            f"{configured} (CRUXIBLE_PRINCIPAL_ID or the global --principal-id); repair: "
            "pass one principal ID"
        )
    if with_reviewer:
        _refuse_owner_named_reviewer(principal_id)
    if get_runtime_bearer_token() is None:
        # Auth off: the init request claims the owner it creates. With a bearer
        # credential the credential decides who acts, so no claim is sent.
        _root_ctx_obj()["principal_id"] = principal_id
    workspace = git_workspace
    # Keys stay out of every workspace, attached or not: over TCP an enclosing
    # Git worktree (or .cruxible folder) is still forbidden custody.
    custody_roots = _init_custody_roots(
        workspace if workspace is not None else _existing_workspace_root()
    )
    # Every explicit custody directory is checked before a host is allocated or
    # a key generated; the default one as soon as the host names it.
    for role, flag, explicit in (
        ("owner", "--key-dir", key_dir),
        ("reviewer", "--reviewer-key-dir", reviewer_key_dir),
        ("recovery", "--recovery-key-dir", recovery_key_dir),
    ):
        if explicit is not None:
            _refuse_custody_inside(role, Path(explicit), custody_roots, flag=flag)
    if selected_instance is None and get_runtime_bearer_token() is not None:
        # Allocating a host takes the daemon's bootstrap secret, and init takes
        # the new host's own admin credential: no one bearer token does both.
        # CRUXIBLE_SERVER_BEARER_TOKEN being set in this process's environment
        # says nothing about whether the daemon actually requires auth -- it
        # may be inherited from an earlier session against a different host.
        # Report the configured value and its source, not a guess about the
        # daemon's posture.
        raise click.UsageError(
            "CRUXIBLE_SERVER_BEARER_TOKEN is set in this environment, and no instance is "
            "selected; init cannot tell whether that token is a host's bootstrap secret "
            "or an already-claimed admin credential, so nothing was created. If the "
            "daemon requires auth, repair: `CRUXIBLE_SERVER_BEARER_TOKEN=<bootstrap "
            "secret> cruxible host create`, then `cruxible credential claim-bootstrap "
            "--secret-file <secret file>`, then `CRUXIBLE_SERVER_BEARER_TOKEN=<the admin "
            "token it printed> cruxible init` (or select an allocated host with "
            "--instance-id). If this token is stale and the daemon does not require "
            "auth, unset CRUXIBLE_SERVER_BEARER_TOKEN and rerun."
        )
    if selected_instance is not None:
        _refuse_reinit(
            str(selected_instance),
            principal_id=principal_id,
            key_dir=(
                Path(key_dir).expanduser()
                if key_dir is not None
                else default_key_dir(str(selected_instance), principal_id)
            ),
            custody_roots=custody_roots,
        )
    selected = (
        str(selected_instance)
        if selected_instance
        else _create_host_for_init(
            transport,
            workspace_root=(
                str(git_workspace)
                if git_workspace is not None and _root_ctx_obj().get("server_socket")
                else None
            ),
            workspace=git_workspace,
            replace=replace,
            config_transport=config_transport,
        )
    )
    owner_key_dir = (
        Path(key_dir).expanduser()
        if key_dir is not None
        else _refuse_custody_inside(
            "owner",
            default_key_dir(selected, principal_id),
            custody_roots,
            flag="--key-dir",
        )
    )
    reviewer_dir = (
        None
        if not with_reviewer
        else Path(reviewer_key_dir).expanduser()
        if reviewer_key_dir is not None
        else _refuse_custody_inside(
            "reviewer",
            default_key_dir(selected, _INIT_REVIEWER_ID),
            custody_roots,
            flag="--reviewer-key-dir",
        )
    )
    specifications: list[tuple[Path, str, PrincipalKind]] = [
        (owner_key_dir, principal_id, "ordinary")
    ]
    if reviewer_dir is not None:
        specifications.append((reviewer_dir, _INIT_REVIEWER_ID, "ordinary"))
    if recovery_key_dir is not None:
        specifications.append(
            (Path(recovery_key_dir).expanduser(), recovery_principal_id, "recovery")
        )
    # Refuse a write-incompatible daemon before keys are generated, not after.
    from cruxible_core.cli.commands import _common

    require_authoring_compatibility(_common._get_client())
    materials, markers = prepare_init_custody(
        transport=transport,
        instance_id=selected,
        specifications=tuple(specifications),
        forbidden_roots=custody_roots,
    )
    owner = materials[0]
    reviewer = materials[1] if reviewer_dir is not None else None
    result = _server_call(
        lambda client, active: client.init(
            active,
            principals=[item.principal.model_dump(mode="json") for item in materials],
            operating_profile=cast(Any, profile),
            require_independent_approval=require_independent_approval,
            git_object_format=cast(Any, object_format),
            mirror_url=mirror_url,
            **(
                {"workspace_root": str(git_workspace)}
                if git_workspace is not None and _root_ctx_obj().get("server_socket")
                else {}
            ),
        ),
        command_name="cruxible init",
    )
    result = _with_git_workspace_note(result)
    if git_workspace is not None:
        write_workspace_config(
            git_workspace,
            instance_id=result.instance_id,
            replace=replace,
            **config_transport,
        )
    for marker in markers:
        marker.unlink()
    _remember_initialized_host(result.instance_id, workspace=git_workspace)
    owner_token = _mint_owner_credential(owner, principal_id=principal_id)
    # The reviewer gets what `principal add` gives a principal: a settings file
    # and, with auth on, its own graph_write credential, so `context use
    # --principal reviewer` works without --signer-id or a hand-set identity.
    reviewer_token = (
        None
        if reviewer is None
        else _mint_owner_credential(reviewer, principal_id=_INIT_REVIEWER_ID, mode="graph_write")
    )
    settings = write_principal_settings(
        owner_key_dir,
        ctx_obj=_root_ctx_obj(),
        instance_id=result.instance_id,
        principal_id=principal_id,
        private_key_path=owner.private_key_path,
        token=owner_token,
        written_by="cruxible init",
    )
    _remember_principal_settings(result.instance_id, principal_id, settings, activate=True)
    reviewer_settings = None
    if reviewer is not None and reviewer_dir is not None:
        reviewer_settings = write_principal_settings(
            reviewer_dir,
            ctx_obj=_root_ctx_obj(),
            instance_id=result.instance_id,
            principal_id=_INIT_REVIEWER_ID,
            private_key_path=reviewer.private_key_path,
            token=reviewer_token,
            written_by="cruxible init",
        )
        _remember_principal_settings(
            result.instance_id, _INIT_REVIEWER_ID, reviewer_settings, activate=False
        )
    if git_workspace is not None:
        _write_world_stub(git_workspace, result.instance_id)
    identity_path = _record_folder_identity(
        git_workspace,
        instance_id=result.instance_id,
        principal_id=principal_id,
        key_dir=owner_key_dir,
        token=owner_token,
        replace=replace,
    )
    if output_json:
        _emit_json(
            {
                **_json_receipt(result),
                "owner_settings_path": str(settings),
                **(
                    {}
                    if reviewer is None or reviewer_settings is None
                    else {
                        "reviewer_principal_id": _INIT_REVIEWER_ID,
                        "reviewer_private_key_path": str(reviewer.private_key_path),
                        "reviewer_settings_path": str(reviewer_settings),
                    }
                ),
                **({} if identity_path is None else {"folder_identity_path": str(identity_path)}),
            }
        )
        return
    # What matters: the instance, who owns it and where the key is, the policy and
    # the base kit. The rest is behind --verbose and `cruxible context show`.
    click.echo(
        f"Cruxible initialized: {result.instance_id} at {short_oid(result.coordinate.git_oid)}"
    )
    click.echo(f"Owner: {principal_id}, private key {owner.private_key_path}")
    click.echo(
        "The owner key signs approvals; it is separate from daemon auth ("
        + (
            "your bearer credential)."
            if owner_token is not None
            else "off: any process of this OS user may call the daemon)."
        )
    )
    click.echo(f"Approval policy: {result.approval_policy_mode}")
    if result.base_kit is not None:
        kit = result.base_kit
        if kit.status == "accepted":
            click.echo(f"Base kit: {kit.kit_id} {kit.version} installed")
        else:
            approver = (
                _INIT_REVIEWER_ID if reviewer is not None else _INDEPENDENT_SIGNER_PLACEHOLDER
            )
            echo_human(
                f"Base kit: {kit.kit_id} {kit.version} awaits approval, proposal "
                f"{kit.proposal_id} (cruxible proposal approve {kit.proposal_id} "
                f"--signer-id {approver}, as a second principal)",
                digests=(kit.proposal_id,),
            )
    if result.workspace_advertisement.failure_code is not None:
        click.echo(f"Workspace ref failure: {result.workspace_advertisement.failure_code}")
    if reviewer is not None:
        click.echo(
            f"Reviewer: {_INIT_REVIEWER_ID}, private key {reviewer.private_key_path} "
            f"(cruxible context use --principal {_INIT_REVIEWER_ID}; another process: "
            f"CRUXIBLE_ENV_FILE={shlex.quote(str(reviewer_settings))})"
        )
    if not verbose:
        click.echo("More: cruxible context show")
        return
    click.echo(f"Workspace refs: {result.workspace_advertisement.status}")
    if result.workspace_advertisement.status == "not_git":
        click.echo(LEDGER_MIRROR_OFF)
    click.echo(f"Owner public key: {owner.principal.public_key}")
    click.echo(f"Owner settings: {settings}")
    click.echo(
        f"The CLI now acts as {principal_id} on this host (remembered in its context; "
        "`cruxible context use --principal ID` switches). Another process loads the "
        f"settings with: set -a; . {settings}; set +a"
        + (
            "."
            if owner_token is not None
            else ". With daemon auth off the principal ID is a claim of identity, not "
            "authentication: every process of this OS user is equally trusted."
        )
    )
    if identity_path is not None:
        click.echo(
            f"Folder identity: {identity_path} (an MCP server or CLI started in this folder "
            f"acts as {principal_id} unless its environment names another principal)"
        )
    if reviewer is not None:
        click.echo(f"Reviewer public key: {reviewer.principal.public_key}")
        click.echo(f"Reviewer settings: {reviewer_settings}")


#: The principal ID `cruxible init` gives the second (reviewer) principal.
_INIT_REVIEWER_ID = "reviewer"


def _refuse_owner_named_reviewer(owner: object) -> None:
    """Refuse an owner whose ID is the one init gives the reviewer it creates."""

    if owner == _INIT_REVIEWER_ID:
        raise click.UsageError(
            f"the owner principal ID {_INIT_REVIEWER_ID!r} is the ID init gives the second "
            "principal (--require-independent-approval or --reviewer-key-dir); nothing was "
            "written. Repair: pass another --principal-id"
        )


def _record_folder_identity(
    workspace: Path | None,
    *,
    instance_id: str,
    principal_id: str,
    key_dir: Path,
    token: str | None,
    replace: bool,
) -> Path | None:
    """Record the folder's default principal (`.cruxible/identity.json`), local socket only.

    Only over a local socket with daemon auth off: with a bearer credential the
    credential decides who acts, and a TCP daemon's folder is not this one. The
    record names a principal ID and its key directory, never a key or a token.
    """
    _ensure("write_folder_identity")

    if workspace is None or token is not None or not _root_ctx_obj().get("server_socket"):
        return None
    path, status = write_folder_identity(
        workspace,
        instance_id=instance_id,
        principal_id=principal_id,
        key_dir=key_dir,
        replace=replace,
    )
    if status == "kept":
        click.echo(
            f"note: {path} keeps naming another principal of {instance_id} as this "
            "folder's default; rerun with --replace to make it "
            f"{principal_id}",
            err=True,
        )
        return None
    return path


def _acting_principal_key_dir() -> tuple[str, Path] | None:
    """The principal this process acts as and its key directory, when both are known.

    Known when the CLI acts as a principal and its key is ``<id>.ed25519`` in a
    directory: the remembered settings' (or the folder record's) key, or one
    named by CRUXIBLE_PRINCIPAL_KEY.
    """

    principal_id = _root_ctx_obj().get("principal_id")
    raw_key = os.environ.get(PRINCIPAL_KEY_ENV)
    if not isinstance(principal_id, str) or not raw_key:
        return None
    key = Path(raw_key).expanduser()
    if not key.is_absolute() or key.name != f"{principal_id}.ed25519" or not key.is_file():
        return None
    return principal_id, key.parent


def _os_principal_id() -> str:
    """The owner principal ID a bare init defaults to: the OS username, lowercased."""
    _ensure("is_canonical_principal_id")

    try:
        name = getpass.getuser().strip().lower()
    except (KeyError, OSError):  # pragma: no cover - no passwd entry and no LOGNAME/USER
        name = ""
    if not is_canonical_principal_id(name):
        raise click.UsageError(
            f"your OS username {name!r} is not a principal ID (lowercase letter first, then "
            "letters, digits, '_', '.' or '-'); repair: `cruxible init --principal-id ID`"
        )
    return name


def _create_host_for_init(
    transport: str,
    *,
    workspace_root: str | None,
    workspace: Path | None = None,
    replace: bool = False,
    config_transport: Mapping[str, str] | None = None,
) -> str:
    """Allocate the host a bare init initializes, and select it before anything else.

    Selecting it first means a retry after a failed init initializes this same
    host instead of allocating another: the folder's .cruxible/coverage.json
    names it at once (and with no folder, the remembered context does). The
    host is created attached to the folder init will attach (on a local
    socket), so a folder already attached to another host refuses here, before
    any host exists.
    """
    _ensure("write_workspace_config")

    _echo_creation_write_target({})
    created = _dispatch_cli(
        lambda client: client.create_host(workspace_root=workspace_root, dry_run=False),
        lambda: None,
        allow_local=False,
        command_name="cruxible init",
    )
    assert isinstance(created, contracts.HostResult)
    if workspace is not None:
        write_workspace_config(
            workspace,
            instance_id=created.instance_id,
            replace=replace,
            **dict(config_transport or {}),
        )
    _remember_initialized_host(created.instance_id, workspace=workspace)
    click.echo(f"Created Cruxible host {created.instance_id} @ {transport}", err=True)
    return created.instance_id


def _target_init_folder(folder: Path) -> str | None:
    """Make init act on ``folder``'s own instance, or on none; the new transport, if moved.

    The root resolution chose for the current directory: another folder's
    binding (``init --workspace B`` run from A), the remembered context (another
    folder's), or nothing. None of that is this folder's, so init drops it and
    the remembered principal loaded with it, and takes ``folder``'s own binding
    when it has one (its transport too, unless the transport was named
    explicitly). An instance named explicitly or by the environment keeps its
    precedence.
    """
    _ensure("ContextResolutionError", "WorkspaceDirectoryConflict", "resolve_context")

    obj = _root_ctx_obj()
    source = str(obj.get("target_instance_source") or "")
    if obj.get("instance_id") is not None and source in {"explicit", "environment"}:
        return None
    current = obj.get("playbill_workspace")
    if source == "workspace" and current is not None and Path(current) == folder:
        return None
    forget = obj.pop("forget_remembered_principal", None)
    if callable(forget):
        forget()
    obj["instance_id"] = None
    obj["target_instance_source"] = "local"
    obj["workspace_binding_path"] = None
    try:
        own = resolve_context(workspace=folder, environ={}, remembered={})
    except (ContextResolutionError, WorkspaceDirectoryConflict) as exc:
        raise click.UsageError(f"cruxible init: the workspace binding of {folder}: {exc}") from exc
    if not own.workspace_attached:
        return None
    obj["instance_id"] = own.instance_id
    obj["target_instance_source"] = "workspace"
    obj["workspace_binding_path"] = (
        None if own.workspace_binding_path is None else str(own.workspace_binding_path)
    )
    if obj.get("target_transport_source") in {"explicit", "environment"}:
        return None
    obj["server_url"], obj["server_socket"] = own.server_url, own.server_socket
    obj["target_transport_source"] = "workspace"
    obj.pop("_client", None)
    return _transport_target(obj)


def _remember_initialized_host(instance_id: str, *, workspace: Path | None) -> None:
    """Add the host init made to the remembered context, never replacing another.

    An empty context (or one naming this host) remembers it as the active
    instance. A context naming another host keeps it: in a bound folder the
    folder's .cruxible/coverage.json selects the new host; elsewhere the
    command says how to select it. Remembered principals are always kept.
    """

    remembered = load_cli_context().instance_id
    if remembered is None or remembered == instance_id:
        _activate_server_instance(instance_id)
        return
    _root_ctx_obj()["instance_id"] = instance_id
    if _root_ctx_obj().get("cruxible_kept_context_note") == instance_id:
        return
    _root_ctx_obj()["cruxible_kept_context_note"] = instance_id
    where = (
        "this folder's .cruxible/coverage.json selects it here"
        if workspace is not None
        else f"select it with --instance-id {instance_id} or `cruxible context use {instance_id}`"
    )
    click.echo(
        f"note: the CLI context still remembers host {remembered}; host {instance_id} was "
        f"added beside it ({where})",
        err=True,
    )


def _initialized_host(instance_id: str) -> contracts.HostInspection | None:
    """The host's inspection when the daemon reports it initialized, else None."""
    _ensure("CoreError")

    try:
        inspection = _dispatch_cli(
            lambda client: client.show_host(instance_id),
            lambda: None,
            allow_local=False,
            command_name="cruxible init",
        )
    except (CoreError, click.ClickException):
        return None
    if (
        isinstance(inspection, contracts.HostInspection)
        and inspection.compatibility != "uninitialized"
    ):
        return inspection
    return None


def _echo_already_initialized(
    inspection: contracts.HostInspection,
    *,
    workspace: Path | None,
    transport: str,
    output_json: bool,
) -> None:
    """Report the instance a folder already has; init changes nothing there."""

    binding = _root_ctx_obj().get("workspace_binding_path")
    if output_json:
        _emit_json(
            {
                "tag": "cruxible-init-already-initialized-v1",
                "status": "already_initialized",
                "instance_id": inspection.instance_id,
                "transport": transport,
                "workspace_root": None if workspace is None else str(workspace),
                "workspace_binding_path": binding,
                "compatibility": inspection.compatibility,
            }
        )
        return
    click.echo(
        f"Cruxible is already initialized here: host {inspection.instance_id} @ {transport} "
        f"(selected by {binding or '.cruxible/coverage.json'}); nothing changed."
    )
    click.echo("Next: `cruxible orient` maps it; `cruxible whoami` shows who you act as.")


def _refuse_reinit(
    instance_id: str, *, principal_id: str, key_dir: Path, custody_roots: tuple[Path, ...]
) -> None:
    """Refuse, before anything is written, an init of a host that init already ran for.

    A retry of an interrupted init carries its resume marker and goes on. Without
    one, an owner key already in custody, or a host the daemon reports
    initialized, means this init would only fail later: name the host, how it
    was selected, and the ways forward.
    """
    _ensure("CoreError", "init_resume_marker", "validate_client_principal_key_target")

    source = str(_root_ctx_obj().get("target_instance_source") or "context")
    repair = (
        "Repair: to start a new project, run `cruxible init` in that project's folder over "
        "the local socket (its .cruxible/coverage.json then selects the new host, and "
        "nothing the CLI remembers is replaced), or allocate one first with `cruxible host "
        f"create`; to act on {instance_id}, use its settings "
        f"(`cruxible context use --principal ID`)"
    )
    target = validate_client_principal_key_target(
        key_dir, principal_id=principal_id, kind="ordinary", forbidden_roots=custody_roots
    )
    if init_resume_marker(target).exists():
        return
    if target.private_key_path.exists():
        raise click.UsageError(
            f"Cruxible host {instance_id} (selected by {source}) already has {principal_id}'s "
            f"init key at {target.directory}, so init already ran for it; nothing was written. "
            f"{repair}, or pass --key-dir DIR for a key of its own"
        )
    try:
        inspection = _dispatch_cli(
            lambda client: client.show_host(instance_id),
            lambda: None,
            allow_local=False,
            command_name="cruxible init",
        )
    except (CoreError, click.ClickException):
        # An uninitialized host is shown only to an unscoped operator, so a
        # refusal here is no evidence that it is initialized.
        return
    if (
        isinstance(inspection, contracts.HostInspection)
        and inspection.compatibility != "uninitialized"
    ):
        raise click.UsageError(
            f"Cruxible host {instance_id} (selected by {source}) is already initialized; init "
            f"runs once per host and nothing was written. {repair}"
        )


def _init_custody_roots(workspace: Path | None) -> tuple[Path, ...]:
    """Where init never puts a key: the workspace and the local daemon state root."""
    return _forbidden_roots_for(workspace)


def _within_real_name(candidate: Path, root: Path) -> bool:
    """Containment on resolved names, case-insensitively (macOS volumes ignore case)."""

    inner = tuple(part.casefold() for part in candidate.parts)
    outer = tuple(part.casefold() for part in root.parts)
    return inner[: len(outer)] == outer


def _refuse_custody_inside(
    role: str, directory: Path, roots: tuple[Path, ...], *, flag: str
) -> Path:
    """``directory`` (symlinks resolved) if it is outside every root; else a refusal."""

    resolved = directory.expanduser().resolve()
    for root in roots:
        if _within_real_name(resolved, root):
            raise click.UsageError(
                f"the {role} key directory lies inside {root}; keys stay outside every "
                f"workspace and the daemon state root (custody path={str(resolved)!r}, "
                f"forbidden root={str(root)!r}). Repair: `cruxible init {flag} DIR` with DIR "
                "outside both"
            )
    return resolved


def _mint_owner_credential(
    owner: GeneratedKeyMaterial, *, principal_id: str, mode: str = "admin"
) -> str | None:
    """With daemon auth on, mint an init principal its own credential; return its token.

    The operator credential that ran init acts as no principal, so the owner
    (admin) and the reviewer (graph_write) each need one that acts as them. The
    principal's fresh key signs its consent. With auth off nothing is minted:
    the configured principal ID is the identity.
    """
    _ensure("sign_runtime_credential_mint")

    if get_runtime_bearer_token() is None:
        # An auth-on daemon answers nothing without a bearer credential.
        return None
    identity = _server_call(
        lambda client, instance_id: client.whoami(instance_id),
        command_name="cruxible init",
    )
    if not identity.authenticated or identity.actor_id == principal_id:
        return None
    minted = _server_call(
        lambda client, instance_id: client.create_runtime_credential(
            instance_id,
            principal_id=principal_id,
            permission_mode=cast(Any, mode),
            principal_proof=sign_runtime_credential_mint(
                instance_id=instance_id,
                principal_id=principal_id,
                permission_mode=cast(Any, mode),
                label=principal_id,
                private_key_path=owner.private_key_path,
                forbidden_roots=_custody_forbidden_roots(),
            ),
        ),
        command_name="cruxible init",
    )
    return minted.token


@playbill_group.group("body")
def body_group() -> None:
    """Store inert Document body bytes."""


@body_group.command("store")
@click.argument("path", type=PayloadFile())
@json_option
@handle_errors
def store_body(path: str, output_json: bool) -> None:
    """Store PATH's bytes (`-` reads stdin) as an inert body and print its digest.

    The bytes are stored, never interpreted; a Document proposal names the
    digest as its body.
    """

    content = read_payload_bytes(path)
    result = _server_call(
        lambda client, instance_id: client.store_body(instance_id, content),
        command_name="cruxible body store",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    else:
        click.echo(result.digest)


@playbill_group.group("instance")
def instance_group() -> None:
    """Read and end the lifecycle of one governed instance."""


@instance_group.command("decommission")
@click.option("--reason", required=True, help="Why this instance stops accepting writes.")
@change_control_options
@json_option
@handle_errors
def decommission_instance(
    reason: str, dry_run: bool | None, at: str | None, output_json: bool
) -> None:
    """End this instance's governed writes without deleting anything.

    Reads keep serving at the accepted coordinate and every byte stays on disk.
    Archiving or erasing the directory afterwards is your own step; no verb here
    performs it, and the state cannot be reversed. So it previews first; the
    confirmation is that preview's coordinate: ``--commit --at OID``.
    """
    _ensure("printable")

    result = _server_call(
        lambda client, instance_id: client.decommission_instance(
            instance_id, reason=reason, dry_run=dry_run, at=at
        ),
        command_name="cruxible instance decommission",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    if result.status == "would_decommission":
        click.echo(f"Would decommission instance {result.instance_id}; nothing changed.")
        click.echo(f"Reason: {printable(result.reason)}")
        echo_preview_next(result.status, result.coordinate)
        return
    click.echo(f"Instance {result.instance_id} decommissioned at {result.decommissioned_at}.")
    # Operator prose reaches the terminal here; escape it so a control
    # character in the reason cannot forge a line of daemon output.
    click.echo(f"Reason: {printable(result.reason)}")
    click.echo(f"By: {printable(result.decommissioned_by)}")
    click.echo(f"Coordinate: {result.coordinate.git_oid}")
    click.echo("Reads keep serving; nothing was deleted. Archive the directory yourself.")


@instance_group.command("rebuild-next")
@json_option
@handle_errors
def rebuild_next(output_json: bool) -> None:
    """Drop the next worker's facts and rows and derive them again from nothing.

    The repair when the worker cannot follow its logs forward (a stalled
    `next` consumer names it). It changes no accepted state and no evidence;
    reads fold every Claim until it finishes.
    """

    result = _server_call(
        lambda client, instance_id: client.rebuild_next(instance_id),
        command_name="cruxible instance rebuild-next",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    click.echo(
        f"Rebuilt next for {result.instance_id} at {result.coordinate.git_oid} "
        f"(format {result.format}): {result.claims} Claims, {result.keys} row keys, "
        f"{result.rows} rows."
    )


@playbill_group.group("ledger")
def ledger_group() -> None:
    """Publish this instance's ledger to a mirror reviewers can clone."""


@ledger_group.command("set-mirror")
@click.argument("url", required=False)
@click.option(
    "--clear",
    is_flag=True,
    help="Unbind the mirror so nothing more is published (what was sent stays sent).",
)
@change_control_options
@json_option
@handle_errors
def set_ledger_mirror(
    url: str | None, clear: bool, dry_run: bool | None, at: str | None, output_json: bool
) -> None:
    """Bind the remote and wait boundedly for its initial publication attempt.

    The URL must carry no credential: the daemon reads its token from its own
    environment, and `orient` shows this string to anyone who may read the
    instance at all. Every accepted byte is sent there at once and cannot be
    called back, so it previews first; commit that preview with
    ``--commit --at OID``. ``--clear`` (no URL) unbinds the mirror and commits
    by default; preview it with ``--dry-run``.
    """

    if clear == (url is not None):
        raise click.UsageError("pass either URL or --clear")
    if clear:
        cleared = _server_call(
            lambda client, instance_id: client.clear_ledger_mirror(
                instance_id, dry_run=dry_run, at=at
            ),
            command_name="cruxible ledger set-mirror",
        )
        if output_json:
            _emit_json(cleared.model_dump(mode="json"))
            return
        if cleared.status == "already_clear":
            click.echo("No ledger mirror is bound.")
            return
        verb = "Would stop" if cleared.status == "would_clear" else "Stopped"
        click.echo(f"{verb} publishing to {cleared.previous_mirror_url}.")
        echo_preview_next(cleared.status, cleared.coordinate)
        return
    assert url is not None
    result = _server_call(
        lambda client, instance_id: client.set_ledger_mirror(
            instance_id, url=url, dry_run=dry_run, at=at
        ),
        command_name="cruxible ledger set-mirror",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    click.echo(f"Ledger mirror: {result.mirror_url}")
    click.echo(f"Publication: {result.status}")
    _echo_publication_detail(result.detail)
    echo_preview_next(result.status, result.coordinate)


def _echo_publication_detail(detail: str | None) -> None:
    """Print a publication detail (git's own error text) with its real line breaks.

    Each line is indented under ``Detail:`` and escaped, so a remote's message
    keeps its shape but cannot pass for a line of this command's own output.
    """
    _ensure("printable")

    if detail is None:
        return
    lines = [line for line in detail.splitlines() if line.strip()]
    if len(lines) <= 1:
        click.echo(f"Detail: {printable(lines[0] if lines else detail)}")
        return
    click.echo("Detail:")
    for line in lines:
        click.echo(f"  {printable(line)}")


@ledger_group.command("publish")
@click.option("--timeout", type=click.FloatRange(0, 60), default=60.0, show_default=True)
@change_control_options
@json_option
@handle_errors
def ledger_publish(timeout: float, dry_run: bool | None, at: str | None, output_json: bool) -> None:
    """Wait for publication to the configured mirror; timeout 0 only requests it.

    Exits 1 when publication ends behind (the attempt failed): the mirror does
    not hold the accepted ledger.
    """

    result = _server_call(
        lambda client, instance_id: client.publish_ledger(
            instance_id, timeout=timeout, dry_run=dry_run, at=at
        ),
        command_name="cruxible ledger publish",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    else:
        click.echo(f"Publication: {result.status}")
        if result.wait_sequence is not None:
            acknowledged = result.published_sequence >= result.wait_sequence
            click.echo(
                f"Request {result.wait_sequence}: "
                f"{'acknowledged' if acknowledged else 'awaiting acknowledgment'}"
            )
        _echo_publication_detail(result.detail)
        echo_preview_next(result.status, result.coordinate)
    if result.status == "behind":
        raise SystemExit(1)


@playbill_group.group("provider")
def provider_group() -> None:
    """Manage governed Provider artifacts."""


@provider_group.command("list")
@json_option
@handle_errors
def list_provider_packages(output_json: bool) -> None:
    """List the Providers installed here, then the configured repository's packages."""
    result = _server_call(
        lambda client, instance_id: client.list_provider_packages(instance_id),
        command_name="cruxible provider list",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    click.echo("Installed:" if result.installed else "Installed: none")
    for installed in result.installed:
        runs = "" if installed.package is None else f" ({installed.package} {installed.version})"
        marker = " [newest]" if installed.newest else ""
        operations = ", ".join(installed.operations) or "-"
        click.echo(f"  {installed.build}{runs}{marker}: {operations}")
    if result.packages:
        click.echo("Provider repository:")
    for package in result.packages:
        click.echo(f"  {package.name} {package.version}: {', '.join(package.operations)}")
    if result.detail:
        click.echo(result.detail)


def _only_line_ref(value: str) -> str:
    if ":" not in value and value:
        return f"Line:{value}"
    if not value.startswith("Line:") or not value.removeprefix("Line:"):
        raise click.BadParameter("--only names Lines as NAME or Line:NAME")
    return value


def _provider_move_options(fn: Callable[..., Any]) -> Callable[..., Any]:
    """``--move`` and ``--only LINE``: move Lines to the installed build, in one proposal."""

    command = click.option(
        "--only",
        "only",
        type=_only_line_ref,
        multiple=True,
        help="With --move, move only this Line (NAME or Line:NAME, repeatable).",
    )(fn)
    return click.option(
        "--move",
        is_flag=True,
        help=(
            "Also move the live Lines binding other builds of this provider to the new "
            "build, in the same proposal as its registration."
        ),
    )(command)


@provider_group.command("install")
@click.argument("package_or_wheel")
@click.option(
    "--lock",
    "lock_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="The lock file a local wheel was built with (required with a wheel).",
)
@click.option(
    "--dependency",
    "dependencies",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="A locked dependency wheel to transfer with a local wheel (repeatable).",
)
@click.option("--extra", "extras", multiple=True, help="A package extra to install (repeatable).")
@click.option(
    "--control-domain",
    default="operator",
    show_default=True,
    help="The control domain the Provider definition records for this package.",
)
@click.option("--reverify", is_flag=True, help="Recheck a retained installation explicitly.")
@click.option(
    "--offline",
    is_flag=True,
    help="Refuse daemon network fetches; require local wheels, file indexes, or retained cache.",
)
@_provider_move_options
@change_control_options
@json_option
@handle_errors
def install_provider(
    package_or_wheel: str,
    lock_path: Path | None,
    dependencies: tuple[Path, ...],
    extras: tuple[str, ...],
    control_domain: str,
    reverify: bool,
    offline: bool,
    move: bool,
    only: tuple[str, ...],
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Install a package by name (NAME or NAME==VERSION) or transfer a local wheel.

    By name, the package comes from the configured provider repository, or else
    from the provider index (PyPI unless the operator configured indexes). The
    install proposes the package's registration, which lands at once when the
    approval policy requires no approval; otherwise it stops at proposed
    (awaiting_approval) for the ordinary review and activation. ``--dry-run`` is
    a validation-only preview by name: it resolves the package and, if it is
    already prepared here, evaluates the registration it would propose; it
    fetches, builds, registers and proposes nothing. ``--move`` also moves the
    live Lines binding other builds of the provider to this build, in the same
    proposal (``provider move --to`` it, as one review).
    """
    _ensure("ProviderInstallRequest", "install_provider_wheel")
    if only and not move:
        raise click.UsageError("--only names Lines to move; it requires --move")
    if package_or_wheel.endswith(".whl"):
        if lock_path is None:
            raise click.UsageError("a local wheel requires --lock")
        if dry_run:
            raise click.UsageError(
                "--dry-run previews an install by name; a local wheel is transferred to the "
                "daemon before anything can be evaluated"
            )
        result = _server_call(
            lambda client, instance_id: install_provider_wheel(
                client,
                instance_id,
                wheel=Path(package_or_wheel),
                lock=lock_path,
                dependency_wheels=dependencies,
                extras=extras,
                control_domain=control_domain,
                reverify=reverify,
                move=move,
                move_only=only,
                offline=offline,
                at=at,
            ),
            command_name="cruxible provider install",
        )
    else:
        if lock_path is not None or dependencies:
            raise click.UsageError("--lock and --dependency apply to a local wheel")
        package, pinned, version = package_or_wheel.partition("==")
        request = ProviderInstallRequest(
            package=package,
            version=version if pinned else None,
            extras=tuple(sorted(set(extras))),
            control_domain=control_domain,
            reverify=reverify,
            move=move,
            move_only=tuple(sorted(set(only))),
            offline=offline,
            dry_run=dry_run,
            at=at,
        )
        result = _server_call(
            lambda client, instance_id: client.install_provider(instance_id, request),
            command_name="cruxible provider install",
        )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    else:
        _echo_provider_install(result)


def _echo_provider_install(result: ProviderInstallResult) -> None:
    click.echo(f"{result.build or result.provider_id}: {result.status}")
    _echo_provider_repins(result.moved, result.stops, result.automation_carries)
    if result.detail:
        click.echo(result.detail)
    if result.preview_scope == "validation_only":
        click.echo(
            "Validation-only preview; it did not run: "
            + ", ".join(step.replace("_", " ") for step in result.not_run)
        )
        echo_preview_next(result.status, result.coordinate)
    if result.proposal_id:
        click.echo(f"Proposal: {result.proposal_id}")
    for operation in result.operations:
        if operation.missing_requirements:
            click.echo(f"{operation.operation}: {', '.join(operation.missing_requirements)}")


@provider_group.command("publish")
@click.argument(
    "file", type=click.Path(exists=True, dir_okay=False, path_type=Path), metavar="FILE"
)
@click.option("--name", default=None, help="Distribution and provider name (default: FILE's stem).")
@click.option(
    "--version",
    "version",
    default=None,
    help="Normalized version (default: 0.0.0.devN from the file and the shapes it carries).",
)
@_provider_move_options
@click.option(
    "--control-domain",
    default="operator",
    show_default=True,
    help="The control domain the Provider definition records for this package.",
)
@click.option(
    "--wheelhouse",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    metavar="DIR",
    help="Lock, build, and install offline from this directory of wheels.",
)
@click.option(
    "--runtime-wheel",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="A cruxible-provider-runtime wheel to build with and transfer (else the published one).",
)
@click.option(
    "--dependency",
    "dependencies",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="A dependency wheel to lock against and transfer (repeatable).",
)
@click.option(
    "--build-dependency",
    "build_dependencies",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help=(
        "A build-backend wheel for offline wheel building when its version differs from "
        "runtime dependencies (repeatable)."
    ),
)
@click.option(
    "--declares",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="A declares block of Contracts and CaptureKinds the instance does not hold.",
)
@click.option(
    "--offline",
    is_flag=True,
    help=(
        "Lock, build, and install offline from local wheels and cache; "
        "refuse daemon network fetches."
    ),
)
@click.option(
    "--pipeline",
    default=None,
    help=(
        "Bind a plain reducer file to an accepted pipeline Procedure (synthesizes the "
        "@derive wrapper against its pure slot Contracts at one accepted coordinate)."
    ),
)
@click.option(
    "--capability",
    metavar="NAME@N",
    help="Publish for this accepted version of the pipeline reducer Capability.",
)
@click.option(
    "--fn",
    default=None,
    help=(
        "Top-level reducer function name in FILE when using --pipeline (default: sole public def)."
    ),
)
@change_control_options
@json_option
@handle_errors
def publish_provider(  # noqa: PLR0913
    file: Path,
    name: str | None,
    version: str | None,
    move: bool,
    only: tuple[str, ...],
    control_domain: str,
    runtime_wheel: Path | None,
    wheelhouse: Path | None,
    dependencies: tuple[Path, ...],
    build_dependencies: tuple[Path, ...],
    declares: Path | None,
    offline: bool,
    pipeline: str | None,
    capability: str | None,
    fn: str | None,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Build FILE's @derive operations or a --pipeline reducer into a provider and install it.

    The Contracts and CaptureKinds the operations reach come from this instance
    (and --declares); the wheel is locked and built here, then installed as
    `provider install WHEEL --lock` would. Without --version the version derives
    from the file, so an edit is a new build and an unchanged file the same one.
    With --pipeline NAME a plain Python reducer function is bound to NAME's pure
    slot at one accepted coordinate without writing @derive boilerplate.
    With --move the build's registration and the Lines moved to it are one
    proposal: an observation-only settle grant across a pure build keeps settle.
    """

    from cruxible_core.cli.provider_publish import publish_provider_file

    if only and not move:
        raise click.UsageError("--only names Lines to move; it requires --move")
    if capability is not None and pipeline is None:
        raise click.UsageError("--capability requires --pipeline")
    if fn is not None and pipeline is None:
        raise click.UsageError("--fn selects a reducer function; it requires --pipeline")
    result = _server_call(
        lambda client, instance_id: publish_provider_file(
            client,
            instance_id,
            file,
            name=name,
            version=version,
            move=move,
            only=tuple(sorted(set(only))),
            control_domain=control_domain,
            runtime_wheel=runtime_wheel,
            wheelhouse=wheelhouse,
            dependency_wheels=dependencies,
            build_dependency_wheels=build_dependencies,
            declares=declares,
            offline=offline,
            dry_run=dry_run,
            at=at,
            pipeline=pipeline,
            capability=capability,
            fn=fn,
        ),
        command_name="cruxible provider publish",
    )
    if output_json:
        _emit_json(result.as_json())
        return
    package = result.package
    click.echo(
        f"Built {package.distribution} {package.version} ({Path(package.file).name}): "
        + ", ".join(package.operations)
    )
    _echo_provider_install(result.install)


@provider_group.command("retire")
@click.argument("build")
@change_control_options
@json_option
@handle_errors
def retire_provider(build: str, dry_run: bool | None, at: str | None, output_json: bool) -> None:
    """Retire NAME/BUILD when no live definition pins it; keep its runtime environment."""
    _ensure("ProviderRetireRequest", "printable")
    request = ProviderRetireRequest(build=build, dry_run=dry_run, at=at)
    result = _server_call(
        lambda client, instance_id: client.retire_provider(instance_id, request),
        command_name="cruxible provider retire",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    else:
        click.echo(f"{result.build}: {result.status}")
        for identity in result.pinned_by:
            click.echo(f"  pinned by {identity}")
        for warning in result.warnings:
            click.echo(f"warning: {printable(warning)}", err=True)
        if result.detail:
            click.echo(result.detail)
        if result.proposal_id:
            click.echo(f"Proposal: {result.proposal_id}")
        echo_preview_next(result.status, result.coordinate)


@provider_group.command("move")
@click.argument("provider")
@click.option(
    "--to", required=True, help="newest (most recently registered) or an exact build key."
)
@click.option(
    "--only",
    type=_only_line_ref,
    multiple=True,
    help="Move only this Line (NAME or Line:NAME, repeatable).",
)
@change_control_options
@json_option
@handle_errors
def move_provider(
    provider: str,
    to: str,
    only: tuple[str, ...],
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Move Lines to NAME's build; carry Lines disabled and Mandates propose-only.

    Under compiler revision 74 an observation-only settle grant the move leaves
    pure and non-widening keeps settle, and its enabled Line stays enabled.
    """
    _ensure("ProviderMoveRequest")
    request = ProviderMoveRequest(
        provider=provider, to=to, only=tuple(sorted(set(only))), dry_run=dry_run, at=at
    )
    result = _server_call(
        lambda client, instance_id: client.move_provider(instance_id, request),
        command_name="cruxible provider move",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    else:
        click.echo(f"{result.provider} -> {result.to.resolved}: {result.status}")
        _echo_provider_repins(result.moved, result.stops, result.automation_carries)
        if result.detail:
            click.echo(result.detail)
        if result.proposal_id:
            click.echo(f"Proposal: {result.proposal_id}")
        echo_preview_next(result.status, result.coordinate)


def _echo_provider_repins(repins: Any, stops: Any, carries: Any = ()) -> None:
    for item in repins:
        click.echo(
            f"  {item.action}: {item.identity}: {item.from_build} -> {item.to_build}"
            + (f" ({item.reason})" if item.reason else "")
        )
    for item in carries:
        phase = "planned " if item.phase == "planned" else ""
        if item.kind == "line":
            click.echo(
                f"  {phase}carry: {item.identity}: disabled by upgrade to "
                f"{item.new_procedure_digest or 'pending Procedure version'}; line enable to resume"
            )
        elif item.new_grant == "settle":
            click.echo(
                f"  {phase}carry: {item.identity}: retains observation settle on "
                f"{', '.join(item.retained_scope)}; retains Line enablement"
            )
        else:
            click.echo(
                f"  {phase}carry: {item.identity}: {item.old_grant} -> propose"
                + (f" ({item.demotion.replace('_', ' ')})" if item.demotion else "")
                + ("; settle re-grant required" if item.loses_settle else "")
            )
            if item.subject_creation_namespace_limitation:
                click.echo(
                    "    Subject creation needs explicit propose namespace authoring; "
                    "namespace preserved."
                )
    for item in stops:
        click.echo(f"  stop {item.kind}: {item.identity} (over {item.stopped_by})")


@playbill_group.group("kit")
def kit_group() -> None:
    """Export and import definition kits."""


_KIT_CONSEQUENCE_TEXT = {
    "overwrites_your_edit": "overwrites your edit",
    "re_adds_retired": "re-adds a retired definition",
    "consumer_retired": "keeps your retirement",
    "takes_over_outside_definition": "takes over a definition you defined outside the kit",
    "replaces_carried_definition": "replaces a definition the kit depends on",
    "release_dropped": "the release dropped it",
}
#: A divergence this instance keeps, said from the kept side: on a `keep` plan
#: line, then as `kit status` lists it afterwards.
_KIT_KEEP_TEXT = {
    "overwrites_your_edit": ("keeps your edit", "your edit"),
    "re_adds_retired": ("keeps it retired", "retired here"),
    "consumer_retired": ("kept retired", "you retired it"),
    "takes_over_outside_definition": (
        "keeps your definition from outside the kit",
        "your definition from outside the kit",
    ),
    "replaces_carried_definition": (
        "keeps your version of a definition the kit depends on",
        "your version of a definition the kit depends on",
    ),
    "release_dropped": ("keeps it; the release dropped it", "the release dropped it"),
}


def _echo_automation_template(
    path: str | None, *, on_disk: Path | None = None, reference: str | None = None
) -> None:
    """One line naming the automation template: where it is on disk, or how to get it."""

    if path is None:
        return
    name = Path(path).name
    if on_disk is not None:
        # The kit's own copy is the release's, kept as shipped: the adopter
        # tailors a copy in the workspace and submits that.
        click.echo(
            f"automation template: {on_disk} (never installed: copy it into your "
            f"workspace, tailor the copy, then cruxible authoring submit {shlex.quote(name)})"
        )
    else:
        click.echo(
            f"automation template: {path} (never installed: cruxible kit pull {reference} "
            f"--out DIR writes it, and --json output carries its content; copy it into your "
            f"workspace, tailor the copy, then cruxible authoring submit {shlex.quote(name)})"
        )


def _pull_reference(source: str, origin: str) -> str:
    """What ``kit pull`` takes for this kit: the pinned reference a registry answered,
    or the local path as given (a layout's origin names its digest, not a path)."""

    return source if Path(source).expanduser().exists() else origin


def _kit_directory_file(source: str, path: str | None) -> Path | None:
    """Where a kit file is on disk when ``source`` is a kit directory (not a layout)."""
    _ensure("is_layout")

    directory = Path(source).expanduser()
    if path is None or not directory.is_dir() or is_layout(directory):
        return None
    return (directory / path).absolute()


def _echo_kit_requires(requires: tuple[KitRequirement, ...]) -> None:
    """The kits a release requires: kit build leaves out what they own."""

    if requires:
        click.echo(
            "  requires: " + ", ".join(f"{item.kit_id} >= {item.min_version}" for item in requires)
        )


def _echo_kit_requirements(requires: Sequence[KitRequirementStatus]) -> None:
    """Each kit a release requires and whether this instance meets it (add and status)."""

    for required in requires:
        held = (
            "not installed"
            if required.installed_version is None
            else f"installed {required.installed_version}"
        )
        click.echo(
            f"  requires {required.kit_id} >= {required.min_version}: "
            f"{'met' if required.met else 'not met'} ({held})"
        )


def _kit_plan_heading(kind: str) -> str:
    """A kit plan group's heading: every identity kind capitalized (``document`` too)."""

    return kind[:1].upper() + kind[1:]


def _exit_if_kit_blocked(result: KitChangeResult) -> None:
    """A commit that was blocked changed nothing: exit 1 (a blocked preview is an answer)."""

    if result.status == "blocked":
        raise SystemExit(1)


def _echo_kit_refusals(result: KitChangeResult) -> None:
    _ensure("printable")
    if result.detail:
        click.echo(printable(result.detail))
    for refusal in result.refusals:
        click.echo(refusal.code)
        click.echo(f"Next: {printable(refusal.repair)}")


def _kit_plan_counts(result: KitChangeResult) -> list[str]:
    """One line per plan action: how many paths of each kind (``retire: 120 (...)``)."""

    counts: dict[str, dict[str, int]] = {}
    for item in result.plan:
        if item.action == "unchanged":
            continue
        kind = _kit_plan_heading((item.identity or item.path).partition(":")[0])
        by_kind = counts.setdefault(item.action, {})
        by_kind[kind] = by_kind.get(kind, 0) + 1
    return [
        f"  {action}: {sum(by_kind.values()):,} ("
        + ", ".join(f"{kind} {count:,}" for kind, count in sorted(by_kind.items()))
        + ")"
        for action, by_kind in sorted(counts.items())
    ]


def _echo_kit_change(
    result: KitChangeResult,
    *,
    template_on_disk: Path | None = None,
    source: str | None = None,
    blocked_plan: Literal["list", "counts"] | None = None,
) -> None:
    """One kit change. ``blocked_plan`` (kit remove) puts a blocked change's refusal
    and repair first, then its plan as counts per kind, or listed after them."""
    _ensure("_public_name", "printable")

    refusal_first = blocked_plan is not None and result.status in {"blocked", "would_block"}
    version = "" if result.version is None else f" {result.version}"
    transition = ""
    if result.transition is not None:
        transition = f" ({result.transition}"
        if result.installed_version is not None:
            transition += f" from {result.installed_version}"
        transition += ")"
    click.echo(f"{result.kit_id}{version}: {result.status}{transition}")
    for step in result.providers:
        line = f"  provider {step.provider_id} ({step.package} {step.version}): "
        line += step.action.replace("_", " ")
        if step.proposal_id is not None:
            line += f", proposal {_short_proposal_id(step.proposal_id)}"
        if step.detail is not None:
            line += f" ({printable(step.detail)})"
        click.echo(line)
    _echo_kit_requirements(result.requires)
    _echo_provider_repins(result.repins, result.stops, result.automation_carries)
    if result.provenance is not None:
        provenance = result.provenance
        click.echo(
            f"Built by {provenance.principal_id or 'an unattributed principal'} on "
            f"{provenance.instance_id} at {provenance.coordinate.git_oid[:12]} (claimed)"
        )
    if refusal_first:
        _echo_kit_refusals(result)
        counts = _kit_plan_counts(result)
        if counts:
            click.echo("Plan:")
            for line in counts:
                click.echo(line)
            if blocked_plan == "counts":
                click.echo("(--detail lists each path)")
    groups: dict[str, list[str]] = {}
    shows_unchanged = result.unchanged is None
    for item in result.plan:
        if item.action == "unchanged" and not shows_unchanged:
            continue
        kind = _kit_plan_heading((item.identity or item.path).partition(":")[0])
        named = _public_name(item.identity) if item.identity else item.path
        if item.consequence == "consumer_retired":
            # S7: your retirement stands; nothing to decide.
            groups.setdefault(kind, []).append(f"  kept retired: {named}")
            continue
        line = f"  {item.action}: {named}"
        notes = []
        if item.consequence is not None:
            notes.append(
                _KIT_KEEP_TEXT[item.consequence][0]
                if item.action == "keep"
                else _KIT_CONSEQUENCE_TEXT[item.consequence]
            )
        if item.dependent_count:
            notes.append(f"{item.dependent_count} dependent(s)")
        if item.detail is not None:
            notes.append(printable(item.detail))
        if notes:
            line += f" ({'; '.join(notes)})"
        groups.setdefault(kind, []).append(line)
    if not refusal_first or blocked_plan == "list":
        for kind in sorted(groups):
            click.echo(f"{kind}:")
            for line in groups[kind]:
                click.echo(line)
    if result.unchanged:
        click.echo(f"unchanged: {result.unchanged:,} (--detail lists each)")
    if not refusal_first:
        _echo_kit_refusals(result)
    _echo_automation_template(
        result.automation_template, on_disk=template_on_disk, reference=source
    )
    for item in result.plan:
        if (
            result.status in {"would_propose", "would_block"}
            and item.action == "replace"
            and item.consequence == "takes_over_outside_definition"
        ):
            click.echo(f"Next: rerun cruxible kit add with --keep {item.identity} to keep yours.")
    short_id = None if result.proposal_id is None else _short_proposal_id(result.proposal_id)
    if result.proposal_id and result.status == "blocked" and result.proposal_open:
        # Admitted, then accepted state moved before it could land: it stays open.
        click.echo(
            f"Proposal: {short_id} (open; withdraw it: cruxible proposal withdraw "
            f"{short_id} --reason '<TEXT>')"
        )
    elif result.proposal_id and result.status != "blocked":
        # A refused change leaves nothing to act on (--json keeps the refused record's id).
        click.echo(f"Proposal: {short_id}")
        if result.status == "proposed":
            if result.approval_required:
                click.echo(
                    f"Next: cruxible proposal approve {short_id} "
                    f"--signer-id {_SIGNER_PLACEHOLDER} (the approval that completes it "
                    "activates it)"
                )
            elif result.detail is None:
                # Otherwise the detail already names who activates it.
                click.echo(f"Next: cruxible proposal activate {short_id}")
    echo_preview_next(result.status, result.coordinate)


@kit_group.command("build")
@click.option("--id", "kit_id", required=True, help="Kit id, lowercase with hyphens.")
@click.option("--version", "version", required=True, help="Release version, MAJOR.MINOR.PATCH.")
@click.option(
    "--owns",
    "owns",
    multiple=True,
    required=True,
    help="Identity prefix the kit defines, ending in '.' (repeatable).",
)
@click.option(
    "--out", "out", required=True, type=click.Path(path_type=Path), help="New kit directory."
)
@click.option(
    "--provider",
    "providers",
    multiple=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help=(
        "A provider package directory to bundle (repeatable): its pyproject.toml, its "
        "uv.lock, and in dist/ its built wheel plus the wheel of each dependency the lock "
        "names by path. The kit carries the wheels and lock, never source."
    ),
)
@click.option(
    "--default-provider",
    "default_providers",
    multiple=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help=(
        "A published provider package directory the kit names as the default provider "
        "for its Procedures' slots (repeatable): pyproject.toml, uv.lock and the "
        "published wheel in dist/ (path dependencies' wheels are not needed). The kit "
        "carries none of its files. kit add installs it by name at exactly this version "
        "from the provider index, refusing any other build, unless live operations of "
        "other providers already installed serve every slot's capability and fit it; "
        "a daemon with provider_repository configured refuses that install (install "
        "the repository's build first with provider install)."
    ),
)
@click.option(
    "--automation-template",
    "automation_template",
    default=None,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help=(
        "The kit's automation template: one change set of Lines, Triggers, Mandates and "
        "Runbooks, at the kit's root under its own file name. The build refuses unless it "
        "authors cleanly against this instance's accepted definitions (a preview: nothing "
        "is stored); kit add never installs or submits it."
    ),
)
@click.option(
    "--file",
    "kit_files",
    multiple=True,
    metavar="PATH",
    help=(
        "A plain file the kit carries for its reader, such as README.md or a reference "
        "page (repeatable). It keeps its path relative to the workspace root and is "
        "listed in the manifest's files with its sha256; it is never a definition."
    ),
)
@click.option(
    "--recipes",
    "recipes_file",
    default=None,
    type=PayloadFile(),
    help=(
        "A JSON list of the kit's recipes (name, path, description, params), or - for "
        "stdin: each path is a change set under recipes/, relative to the workspace root, "
        "with {{param}} placeholders. The build renders each with its defaults and "
        "examples and refuses unless it authors cleanly against this kit's definitions; "
        "kit adopt KIT:NAME renders and submits it."
    ),
)
@click.option(
    "--scripts",
    "scripts_file",
    default=None,
    type=PayloadFile(),
    help=(
        "A JSON list of the kit's scripts (name, path, description, mode: read_only), or "
        "- for stdin: each path is a Python file under scripts/, relative to the workspace "
        "root, which kit run KIT:NAME verifies and runs client-side (never in the daemon). "
        "mode is the publisher's declaration: a script runs with the caller's CLI session."
    ),
)
@json_option
@handle_errors
def build_kit(
    kit_id: str,
    version: str,
    owns: tuple[str, ...],
    out: Path,
    providers: tuple[Path, ...],
    default_providers: tuple[Path, ...],
    automation_template: Path | None,
    kit_files: tuple[str, ...],
    recipes_file: str | None,
    scripts_file: str | None,
    output_json: bool,
) -> None:
    """Export this instance's owned definitions as one self-contained kit release.

    Provider packages are named with --provider or --default-provider (the same
    build this instance installed); kit add installs the providers before the
    definitions, a default one only when no installed build already serves
    every slot the kit's Procedures declare. --automation-template names and
    checks the automation template adopters tailor and submit.
    """
    _ensure(
        "KitAutomationTemplate",
        "KitBuildRequest",
        "add_kit_files",
        "read_kit_build_files",
        "stage_kit_provider_directory",
        "write_kit_directory",
    )
    if out.exists():
        raise click.UsageError(f"{out} already exists")
    recipes, scripts, adoption_files = _read_kit_adoption_specs(recipes_file, scripts_file)
    template = (
        None
        if automation_template is None
        else KitAutomationTemplate(
            path=automation_template.name,
            content=automation_template.read_text(encoding="utf-8"),
        )
    )

    def build(client: Any, instance_id: str) -> Any:
        request = KitBuildRequest(
            kit_id=kit_id,
            version=version,
            owns=tuple(sorted(set(owns))),
            providers=tuple(
                stage_kit_provider_directory(client, instance_id, directory)
                for directory in providers
            )
            + tuple(
                stage_kit_provider_directory(client, instance_id, directory, delivery="index")
                for directory in default_providers
            ),
            automation_template=template,
            recipes=recipes,
            scripts=scripts,
            files=adoption_files,
        )
        return client.build_kit(instance_id, request)

    carried: tuple[tuple[str, bytes], ...] = ()
    if kit_files:
        workspace = _existing_workspace_root() or Path.cwd()
        # Read before the build, so a missing or outside path refuses first.
        carried = read_kit_build_files(kit_files, workspace=workspace)
    bundle = add_kit_files(_server_call(build, command_name="cruxible kit build").bundle, carried)
    write_kit_directory(bundle, out)
    if output_json:
        _emit_json(bundle.manifest.model_dump(mode="json"))
    else:
        click.echo(
            f"{kit_id} {version}: {len(bundle.artifacts)} artifacts, "
            f"{len(bundle.manifest.providers)} provider package(s), "
            f"content {bundle.manifest.content_digest}"
        )
        _echo_kit_requires(bundle.manifest.requires)
        template_path = bundle.manifest.automation_template
        _echo_automation_template(
            template_path, on_disk=_kit_directory_file(str(out), template_path)
        )
        _echo_kit_adoption_counts(bundle.manifest)


def _read_kit_adoption_specs(
    recipes_file: str | None, scripts_file: str | None
) -> tuple[tuple[KitRecipeSpec, ...], tuple[KitScriptSpec, ...], tuple[KitFileBytes, ...]]:
    """The recipes and scripts ``kit build`` declares, and their files' bytes.

    Each spec payload (a file, or ``-`` for stdin) is a JSON list; each spec's
    ``path`` is its path in the kit, read relative to the workspace root (never
    the caller's current directory) and refused outside it, as ``--file`` is.
    """
    _ensure(
        "KitFileBytes",
        "KitRecipeSpec",
        "KitScriptSpec",
        "ValidationError",
        "read_kit_build_files",
        "validation_summary",
    )

    def specs(path: str | None, model: Any, label: str) -> tuple[Any, ...]:
        if path is None:
            return ()
        try:
            raw = json.loads(read_payload_text(path))
        except ValueError as exc:
            raise click.UsageError(
                f"--{label} {payload_label(path)}: not a JSON list ({exc})"
            ) from exc
        if not isinstance(raw, list):
            raise click.UsageError(f"--{label} {payload_label(path)}: a JSON list of {label}")
        try:
            return tuple(model.model_validate(item) for item in raw)
        except ValidationError as exc:
            raise click.UsageError(
                f"--{label} {payload_label(path)}: {validation_summary(exc)}"
            ) from exc

    recipes = specs(recipes_file, KitRecipeSpec, "recipes")
    scripts = specs(scripts_file, KitScriptSpec, "scripts")
    paths = [item.path for item in (*recipes, *scripts)]
    if not paths:
        return recipes, scripts, ()
    workspace = (_existing_workspace_root() or Path.cwd()).resolve()
    carried = read_kit_build_files([workspace / path for path in paths], workspace=workspace)
    found = {path for path, _content in carried}
    moved = sorted(set(paths) - found)
    if moved:
        raise click.UsageError(
            f"{moved[0]} does not sit at that path under the workspace root {workspace} "
            "(a symbolic link to elsewhere?); name the file by its own path"
        )
    return (
        recipes,
        scripts,
        tuple(KitFileBytes.of(path, content) for path, content in carried),
    )


def _echo_kit_adoption_counts(manifest: KitManifest, *, indent: str = "") -> None:
    """``recipes: N, scripts: M`` with the listing commands; nothing when neither."""

    if not manifest.recipes and not manifest.scripts:
        return
    parts = []
    if manifest.recipes:
        parts.append(f"recipes {len(manifest.recipes)} (kit adopt {manifest.kit_id} --list)")
    if manifest.scripts:
        parts.append(f"scripts {len(manifest.scripts)} (kit run {manifest.kit_id} --list)")
    click.echo(f"{indent}{', '.join(parts)}")
    if manifest.scripts:
        click.echo(f"{indent}{KIT_SCRIPT_AUTHORITY_NOTE}")


#: What a script's ``mode`` is and is not, said wherever scripts are listed.
KIT_SCRIPT_AUTHORITY_NOTE = (
    "scripts: mode read_only is the publisher's declaration, not a sandbox; each runs "
    "here as a local Python process with your CLI session and environment, and the "
    "daemon governs (approval policy) any proposal it submits"
)


def _cache_kit_files(bundle: KitBundle) -> None:
    """Keep the verified copy kit adopt and kit run read; a failure only warns."""

    from cruxible_core.cli.kit_cache import KitCacheError, write_kit_cache

    try:
        write_kit_cache(bundle)
    except (OSError, KitCacheError) as exc:
        click.echo(f"warning: kit files not cached ({exc})", err=True)


@kit_group.command("add")
@click.argument("kit")
@click.option(
    "--source", "source", default=None, help="Recorded origin; defaults to where KIT came from."
)
@click.option(
    "--keep",
    "keep",
    multiple=True,
    metavar="IDENTITY",
    help=(
        "Keep this instance's version of a definition (ClaimType:acme.account.seats) "
        "instead of the release's, or keep one the release dropped (repeatable)."
    ),
)
@click.option(
    "--keep-local-edits",
    is_flag=True,
    help="Keep every definition edited here since the kit installed it.",
)
@click.option(
    "--retire-dependents",
    "retire_dependents",
    multiple=True,
    metavar="IDENTITY",
    help="Retire a definition the release dropped together with its live dependents.",
)
@click.option(
    "--keep-build",
    multiple=True,
    metavar="Line:NAME",
    help="Keep this Line on its current provider builds (repeatable).",
)
@click.option(
    "--allow-downgrade", is_flag=True, help="Install a release older than the installed one."
)
@click.option(
    "--detail",
    "show_unchanged",
    is_flag=True,
    help="List every path, the unchanged ones too (by default they are counted).",
)
@change_control_options
@json_option
@handle_errors
def add_kit(
    kit: str,
    source: str | None,
    keep: tuple[str, ...],
    keep_local_edits: bool,
    retire_dependents: tuple[str, ...],
    keep_build: tuple[str, ...],
    allow_downgrade: bool,
    show_unchanged: bool,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Install or upgrade KIT as one change set; it always proposes.

    KIT is ``base`` (the base kit this core bundles: installs or upgrades it, offline),
    a kit directory, an OCI image layout, or a registry reference such as
    ``security`` (resolves to the highest published semver release), ``security:1.4.0``,
    or ``ghcr.io/acme/kits/foo@sha256:...``. A definition
    this instance holds differently takes the release's version (the preview
    says what that does: overwrites your edit, re-adds a retired definition,
    takes over one defined outside the kit) unless --keep or --keep-local-edits
    keeps yours. Every Line bound to a shipped provider moves to its exact build;
    --keep-build Line:NAME keeps its current builds. The preview names each
    re-pin, each carried disabled Line, and every Mandate downgraded to propose.
    Triggers stay unchanged; use line enable to resume and re-grant settle explicitly.
    Replaced definitions' other dependents are carried along. The change
    lands at once when the approval policy requires no approval, otherwise it
    stops at proposed. A kit that bundles provider packages prepares each missing
    one first (admin permission; registry dependencies resolve from the daemon's
    provider index, PyPI unless configured; nothing is registered or proposed
    yet), as it does a default provider named from that index unless live
    operations of installed providers already serve every slot's capability
    (satisfied). It then proposes every missing provider build, the definitions,
    the Lines moved to the kit's builds and the kit receipt as ONE change: one
    review lists each provider's operations and reach beside the definitions,
    and one approval lands them all in one generation. A provider that cannot be
    prepared refuses the add before anything is proposed.
    It previews by default; commit with ``--commit --at OID``.
    """
    _ensure(
        "KitAddRequest",
        "bundled_kit_reference",
        "compact_kit_change",
        "kit_automation_template",
        "resolve_kit",
        "stage_kit_providers",
        "with_automation_template",
    )
    # ``base`` is the base kit this core bundles, read before any directory or registry.
    bundle, origin = bundled_kit_reference(kit) or resolve_kit(kit)
    # Checked before the daemon, so a bad template refuses before anything is proposed.
    template = kit_automation_template(bundle)

    def add(client: Any, instance_id: str) -> Any:
        # A commit installs the bundled providers, so it stages their files;
        # a preview installs nothing and sends none.
        staged = (
            stage_kit_providers(client, instance_id, bundle)
            if dry_run is False
            else bundle.model_copy(update={"provider_files": ()})
        )
        request = KitAddRequest(
            bundle=staged,
            source=source or origin,
            keep=tuple(sorted(set(keep))),
            keep_local_edits=keep_local_edits,
            retire_dependents=tuple(sorted(set(retire_dependents))),
            keep_build=tuple(sorted(set(keep_build))),
            allow_downgrade=allow_downgrade,
            dry_run=dry_run,
            at=at,
        )
        return client.add_kit(instance_id, request)

    result = with_automation_template(_server_call(add, command_name="cruxible kit add"), template)
    if dry_run is False and result.status in {
        "proposed",
        "accepted",
        "unchanged",
        "awaiting_providers",
    }:
        # The recipes and scripts kit adopt / kit run read, verified, out of the workspace.
        _cache_kit_files(bundle)
    if not show_unchanged:
        result = compact_kit_change(result)
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    else:
        _echo_kit_change(
            result,
            template_on_disk=_kit_directory_file(kit, result.automation_template),
            source=_pull_reference(kit, origin),
        )
    _exit_if_kit_blocked(result)


@kit_group.command("pull")
@click.argument("reference")
@click.option("--out", "out", required=True, type=click.Path(path_type=Path))
@click.option(
    "--layout", is_flag=True, help="Write an OCI image layout instead of a kit directory."
)
@json_option
@handle_errors
def pull_kit(reference: str, out: Path, layout: bool, output_json: bool) -> None:
    """Fetch and verify a kit into OUT, without installing it.

    REFERENCE is what ``kit add`` takes: a kit directory, an OCI image layout, or a
    registry reference such as ``security`` (highest published semver release) or
    ``security:1.4.0``.
    """
    _ensure(
        "KIT_ARTIFACT",
        "resolve_kit_image",
        "unpack_artifact",
        "write_kit_directory",
        "write_layout",
    )
    if out.exists():
        raise click.UsageError(f"{out} already exists")
    # The layout keeps the published bytes exactly, so it carries the same digest.
    image, origin = resolve_kit_image(reference)
    bundle = unpack_artifact(KIT_ARTIFACT, image)
    if layout:
        write_layout(image, out, ref=origin)
    else:
        write_kit_directory(bundle, out)
    _cache_kit_files(bundle)
    template = bundle.manifest.automation_template
    if output_json:
        _emit_json(
            {
                "source": origin,
                "content_digest": bundle.manifest.content_digest,
                **({} if template is None else {"automation_template": template}),
            }
        )
    else:
        click.echo(f"{origin}: {len(bundle.artifacts)} artifacts")
        _echo_automation_template(
            template,
            on_disk=None if layout else _kit_directory_file(str(out), template),
            reference=_pull_reference(reference, origin),
        )


@kit_group.command("status")
@click.option(
    "--offline", is_flag=True, help="Skip looking up newer releases in the kit's registry."
)
@full_ids_option
@json_option
@handle_errors
def kit_status(offline: bool, output_json: bool) -> None:
    """List installed kits, paths edited since install, and newer releases available.

    For a kit installed from a registry the client lists the repository's tags
    (short timeout) to show the latest available version; installing it stays
    explicit (kit add REFERENCE or kit add REFERENCE:VERSION).
    """
    _ensure("_public_name", "check_kit_updates", "kit_version_key", "printable")
    result = check_kit_updates(
        _server_call(
            lambda client, instance_id: client.kit_status(instance_id),
            command_name="cruxible kit status",
        ),
        offline=offline,
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    if not result.kits and not result.resumes:
        click.echo("No kits installed.")
    for resume in result.resumes:
        line = f"{resume.kit_id} {resume.version}: kit add {resume.state} (as {resume.actor_id})"
        if resume.waiting_on:
            line += f"; waiting on provider install {', '.join(resume.waiting_on)}"
        if resume.proposal_id is not None:
            line += f"; proposal {resume.proposal_id}"
        echo_human(line, digests=(resume.proposal_id,))
        if resume.detail:
            click.echo(f"  {printable(resume.detail)}")
        if resume.proposal_open and resume.proposal_id is not None:
            echo_human(
                f"  next: cruxible proposal approve {resume.proposal_id} --signer-id "
                f"{_SIGNER_PLACEHOLDER} (the approval that completes it activates it)",
                digests=(resume.proposal_id,),
            )
        elif resume.proposal_awaiting_readmit:
            from cruxible_core.kits.base_kit_pin import BASE_KIT_PIN

            # The head changed what it touches: the add is planned again at the head.
            # `base` names the bundled base kit, so it is printed only for that exact
            # release (id and content digest); another origin label could name any kit.
            if (resume.kit_id, resume.content_digest) == (
                BASE_KIT_PIN.kit_id,
                BASE_KIT_PIN.content_digest,
            ):
                rerun = "cruxible kit add base"
            else:
                rerun = "cruxible kit add '<KIT>'"
                if resume.source is not None:
                    rerun += f" (recorded origin: {printable(resume.source)})"
            click.echo(f"  awaiting readmit: accepted state changed what it touches; next: {rerun}")
    for kit in result.kits:
        available = ""
        if kit.update_check == "checked" and kit.latest_available is not None:
            newer = kit_version_key(kit.latest_available) > kit_version_key(kit.version)
            differs = (
                kit.latest_available == kit.version
                and kit.latest_content_digest is not None
                and kit.latest_content_digest != kit.content_digest
            )
            if newer:
                available = f"; latest {kit.latest_available} available"
            elif differs:
                # Same version, other content: not up to date, whatever the version says.
                available = (
                    f"; differs from the available {kit.latest_available}, content "
                    f"{kit.latest_content_digest}"
                )
            else:
                available = "; up to date"
        elif kit.update_check != "checked":
            available = f"; update check {kit.update_check.replace('_', ' ')}"
        # The content digest (what kit add pins), not an OCI image digest; by its
        # handle, whole under --full-ids.
        echo_human(
            f"{kit.kit_id} {kit.version} content {kit.content_digest}{available}",
            digests=(kit.content_digest, kit.latest_content_digest),
        )
        if kit.source is not None:
            click.echo(f"  source: {kit.source}")
        if kit.provenance is not None:
            click.echo(
                f"  built by {kit.provenance.principal_id or 'an unattributed principal'} on "
                f"{kit.provenance.instance_id} at {kit.provenance.coordinate.git_oid[:12]} "
                "(claimed)"
            )
        for provider in kit.providers:
            state: str = provider.state
            if provider.state == "differs" and provider.installed_version is not None:
                state += f" (installed: {provider.installed_version})"
            click.echo(
                f"  provider {provider.provider_id} ({provider.package} {provider.version}): "
                f"{state}"
            )
        _echo_kit_requirements(kit.requires)
        for path in kit.drifted:
            click.echo(f"  edited locally: {path}")
        for kept in kit.kept:
            click.echo(
                f"  kept: {_public_name(kept.identity)} ({_KIT_KEEP_TEXT[kept.consequence][1]})"
            )
        _echo_cached_adoption_counts(kit)


def _echo_cached_adoption_counts(kit: InstalledKit) -> None:
    """The installed release's recipe and script counts, when its verified copy is
    cached here (never fetched for a status line)."""

    from cruxible_core.cli.kit_cache import KitCacheError, load_installed_kit

    try:
        directory_manifest = load_installed_kit(kit, offline=True, verify_files=False).manifest
    except (KitCacheError, OSError):
        return
    _echo_kit_adoption_counts(directory_manifest, indent="  ")


@kit_group.command("remove")
@click.argument("kit_id")
@click.option(
    "--detail",
    "show_plan",
    is_flag=True,
    help="On a blocked removal, also list each path it would retire or keep.",
)
@change_control_options
@json_option
@handle_errors
def remove_kit(
    kit_id: str, show_plan: bool, dry_run: bool | None, at: str | None, output_json: bool
) -> None:
    """Retire every artifact KIT_ID installed (previews by default).

    Lands at once when the approval policy requires no approval, otherwise it
    stops at proposed. Removal retires the kit's definitions that are still live,
    and a retired definition cannot be added back in this release.
    Live Claims under its definitions block it until they are retired;
    automation you authored over the kit is never retired by it. A blocked
    removal prints the refusal and its repair first, then counts per kind;
    --detail lists each path.
    """
    _ensure("KitRemoveRequest")
    request = KitRemoveRequest(kit_id=kit_id, dry_run=dry_run, at=at)
    result = _server_call(
        lambda client, instance_id: client.remove_kit(instance_id, request),
        command_name="cruxible kit remove",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    else:
        _echo_kit_change(result, blocked_plan="list" if show_plan else "counts")
    _exit_if_kit_blocked(result)


def _kit_target(target: str) -> tuple[str, str | None]:
    """``KIT`` or ``KIT:NAME`` as (kit id, name or None)."""

    kit_id, sep, name = target.partition(":")
    if not kit_id or (sep and not name):
        raise click.UsageError(f"TARGET is KIT or KIT:NAME, not {target!r}")
    return kit_id, (name if sep else None)


def _verified_installed_kit(
    kit_id: str, from_path: str | None, *, command_name: str
) -> tuple[InstalledKit, Any]:
    """The installed release ``kit_id`` (its one receipt, looked up directly) and its
    verified cached copy."""

    from cruxible_core.cli.kit_cache import installed_kit, load_installed_kit

    status = _server_call(
        lambda client, instance_id: client.kit_status(instance_id, kit_id=kit_id),
        command_name=command_name,
    )
    kit = installed_kit(status.kits, kit_id)
    return kit, load_installed_kit(kit, from_path=from_path)


#: Root options that select where a command goes (never a secret), kept in the
#: rerun command ``kit adopt`` prints.
def _adopt_target_line() -> str:
    """Where the change goes: the instance and the daemon transport."""

    obj = _root_ctx_obj()
    transport = obj.get("server_url") or (
        f"unix socket {obj['server_socket']}" if obj.get("server_socket") else "the local daemon"
    )
    return f"target: instance {obj.get('instance_id') or '(default)'} at {transport}"


def _compact_json(value: object) -> str:
    from cruxible_client.contracts.primitives import canonical_json

    return canonical_json(value, default=str)


def _adopt_member_details(member: Mapping[str, Any]) -> list[str]:
    """The authority and egress a member carries, terse: Mandate grants (scope,
    subject scope, condition, expiry), Line bindings (explicit and fitted) and
    network origins per capture output, Trigger schedules, Runbook steps."""

    kind = member.get("kind")
    rows: list[str] = []
    if kind == "procedure_mandate":
        rows.append(f"grants {member.get('grants')} on Line:{member.get('line_name')}")
        scope = member.get("scope")
        if scope == "observations":
            derived = " (with derived)" if member.get("include_derived") else ""
            rows.append(f"scope: observations{derived}")
        elif scope:
            rows.append(f"scope: {_compact_json(scope)}")
        if member.get("namespace"):
            rows.append(f"namespace: {', '.join(str(item) for item in member['namespace'])}")
        if member.get("subjects"):
            rows.append(f"subjects: {member['subjects']}")
        if member.get("subject_scope") is not None:
            rows.append(f"subject scope: {_compact_json(member['subject_scope'])}")
        if member.get("condition") is not None:
            rows.append(f"condition: {_compact_json(member['condition'])}")
        if member.get("subject_creation"):
            rows.append(f"creates Subjects: {', '.join(member['subject_creation'])}")
        if member.get("valid_from"):
            rows.append(f"valid from: {member['valid_from']}")
        expiry = member.get("expires_at") or member.get("expires")
        rows.append(f"expires: {expiry if expiry else 'policy default'}")
        if member.get("suspended"):
            rows.append("suspended")
    elif kind == "line":
        rows.append(f"procedure: {member.get('procedure_name')}")
        bindings = member.get("bindings") or {}
        if bindings:
            rows.append(
                "providers: "
                + ", ".join(f"{slot}={target}" for slot, target in sorted(bindings.items()))
            )
            rows.append("other slots: fitted (each slot's one live operation)")
        else:
            rows.append("providers: fitted (each slot's one live operation)")
        acquisition = member.get("acquisition") or {}
        for output in sorted(acquisition):
            rule = acquisition[output]
            origins = rule.get("origins") if isinstance(rule, Mapping) else None
            allowed = ", ".join(sorted(str(item) for item in origins)) if origins else "any origin"
            rows.append(f"egress {output}: {allowed}")
        # A capture output the Line names no rule for, or names one without
        # ``origins``, runs under the core default: any origin.
        rows.append(
            "egress other capture outputs: any origin (core default)"
            if acquisition
            else "egress: any origin (no origin rules; core default)"
        )
    elif kind == "trigger":
        schedule = member.get("schedule") or {}
        detail = ", ".join(
            f"{key} {value}" for key, value in sorted(schedule.items()) if key != "kind"
        )
        rows.append(f"schedule: {schedule.get('kind')}" + (f" ({detail})" if detail else ""))
        target = (
            f"Line:{member['line_name']}"
            if member.get("line_name")
            else (
                f"Runbook:{member['runbook_name']}"
                if member.get("runbook_name")
                else f"action:{member.get('action')}"
            )
        )
        rows.append(f"runs: {target}")
    elif kind == "runbook":
        steps: list[str] = []
        for step in member.get("steps") or ():
            if isinstance(step, Mapping):
                steps.extend(f"{key}:{value}" for key, value in sorted(step.items()))
        rows.append("steps: " + (" -> ".join(steps) if steps else "none"))
    if member.get("retire"):
        rows.append("retires it")
    return rows


def _member_label(member: Mapping[str, Any]) -> str:
    kind = str(member.get("kind", "member"))
    heading = "".join(part.capitalize() for part in kind.split("_"))
    name = member.get("name")
    return f"{heading}:{name}" if name else heading


@kit_group.command("adopt")
@click.argument("target")
@click.option(
    "--list", "list_recipes", is_flag=True, help="List the kit's recipes and their parameters."
)
@click.option(
    "--param",
    "params",
    multiple=True,
    metavar="NAME=VALUE",
    help="Set one recipe parameter (repeatable); kit adopt KIT --list names them.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Render the recipe and run its authoring preflight here; submit nothing.",
)
@click.option(
    "--render",
    is_flag=True,
    help="Print the rendered change set as JSON; contact the daemon only to verify the kit.",
)
@click.option("--yes", is_flag=True, help="Submit without asking.")
@click.option("--no-accept", is_flag=True, help="Submit a proposal without activating it.")
@click.option(
    "--from",
    "from_path",
    default=None,
    metavar="KIT",
    help="Read the installed release from this kit directory, layout or reference "
    "(when this machine has no cached copy).",
)
@json_option
@handle_errors
def adopt_kit(
    target: str,
    list_recipes: bool,
    params: tuple[str, ...],
    dry_run: bool,
    render: bool,
    yes: bool,
    no_accept: bool,
    from_path: str | None,
    output_json: bool,
) -> None:
    """Render one of an installed kit's recipes and submit it as your own change.

    \b
    kit adopt KIT --list                      the recipes, their parameters and defaults
    kit adopt KIT[:RECIPE] --param K=V --dry-run   render, preflight, print a summary
    kit adopt KIT[:RECIPE] --param K=V --yes  render and submit (one governed proposal)
    kit adopt KIT[:RECIPE] --param K=V --render    print the rendered change set JSON

    KIT alone names its ``default`` recipe. A recipe is a change set of Lines,
    Mandates, Triggers and Runbooks with {{param}} placeholders, shipped with the
    release and verified against it before use: the kit must be installed, the
    cached copy must be the installed release, and the recipe file must have the
    manifest's sha256. Adopt a recipe again with other --param values to add
    another instance (a second SBOM). The change goes through the ordinary
    authoring submit and approval policy. The preview names the target
    instance, each Mandate's grant, scope and expiry, each Line's providers and
    network origins, and each Trigger's schedule. At a terminal it previews and
    asks; elsewhere it previews unless --yes or --no-accept submits.
    """
    _ensure("printable")

    from cruxible_client.contracts.kit_recipes import (
        KitRecipeError,
        parse_param_pairs,
        recipe_param_table,
        recipe_usage,
        render_recipe,
        resolve_params,
        validate_rendered_recipe,
    )

    kit_id, name = _kit_target(target)
    modes = sum((list_recipes, render, dry_run, yes or no_accept))
    if modes > 1:
        raise click.UsageError("choose one of --list, --render, --dry-run, or --yes/--no-accept")
    if list_recipes and params:
        raise click.UsageError("--list takes no --param")
    kit, cached = _verified_installed_kit(kit_id, from_path, command_name="cruxible kit adopt")
    manifest = cached.manifest
    if list_recipes:
        chosen = manifest.recipes if name is None else (cached.recipe(name),)
        if output_json:
            _emit_json(
                {
                    "kit_id": kit.kit_id,
                    "version": kit.version,
                    "content_digest": kit.content_digest,
                    "recipes": [item.model_dump(mode="json") for item in chosen],
                }
            )
            return
        click.echo(f"{kit.kit_id} {kit.version}: {len(chosen)} recipe(s)")
        for item in chosen:
            after = f" (after {', '.join(item.depends_on)})" if item.depends_on else ""
            click.echo(f"{item.name}: {printable(item.description)}{after}")
            for row in recipe_param_table(item):
                click.echo(f"  {printable(row)}")
            click.echo(f"  usage: {recipe_usage(kit.kit_id, item)}")
        return
    recipe = cached.recipe(name or "default")
    content = cached.verified_bytes(recipe.path)
    try:
        given = parse_param_pairs(params)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    rendered = render_recipe(recipe, content, resolve_params(kit.kit_id, recipe, given))
    if rendered.get("rationale") is None:
        rendered["rationale"] = f"kit adopt {kit.kit_id}:{recipe.name} ({kit.kit_id} {kit.version})"
    try:
        # The validation kit build applies to each recipe on its own.
        parsed = validate_rendered_recipe(recipe.name, rendered)
    except KitRecipeError as exc:
        raise click.ClickException(str(exc)) from exc
    payload = parsed.model_dump(mode="json")
    if render:
        _emit_json(payload)
        return
    from cruxible_client.contracts.authoring_landing import landing_from_write_outcome
    from cruxible_client.contracts.write import WriteRequest

    label = f"{kit.kit_id}:{recipe.name}"
    members = [member for member in payload["members"] if isinstance(member, Mapping)]
    rationale = parsed.rationale or f"kit adopt {label} ({kit.kit_id} {kit.version})"
    submit = yes or no_accept
    if not submit:
        preview = _server_call(
            lambda client, instance_id: client.write(
                instance_id,
                request=WriteRequest(
                    because=rationale,
                    definitions=parsed.members,
                    dry_run=True,
                    surface="cli",
                    full_coordinate=True,
                ),
            ),
            command_name="cruxible kit adopt",
        )
        if output_json:
            _emit_json(preview.model_dump(mode="json"))
            if preview.refused:
                raise click.exceptions.Exit(1)
            return
        click.echo(
            f"{label} ({kit.version}): would "
            f"{'refuse' if preview.refused else 'submit'}"
            + (" (unchanged: matches accepted state)" if preview.status == "unchanged" else "")
        )
        click.echo(f"  {printable(_adopt_target_line())}")
        groups: dict[str, list[str]] = {}
        for member in members:
            labelled = _member_label(member)
            heading, _, member_name = labelled.partition(":")
            groups.setdefault(heading, []).append(member_name or heading)
        for heading in sorted(groups):
            click.echo(f"  {heading}: {', '.join(printable(item) for item in groups[heading])}")
        for member in members:
            details = _adopt_member_details(member)
            if details:
                click.echo(f"  {printable(_member_label(member))}")
                for row in details:
                    click.echo(f"    {printable(row)}")
        if preview.frontier is not None and preview.frontier.diagnostics:
            for diagnostic in preview.frontier.diagnostics:
                click.echo(
                    f"  {diagnostic.code} at {printable(diagnostic.offending_element)}: "
                    f"{printable(diagnostic.message)}"
                )
        elif preview.refusal is not None:
            click.echo(f"  {preview.refusal.code}: {printable(preview.refusal.message)}")
        if preview.refused:
            raise click.exceptions.Exit(1)
        if preview.status == "unchanged":
            return
        rerun = " ".join(
            shlex.quote(part)
            for part in (
                "cruxible",
                *_rerun_selectors(),
                "kit",
                "adopt",
                target,
                *(f"--param={p}" for p in params),
                *(("--from", from_path) if from_path is not None else ()),
            )
        )
        if dry_run or not _interactive_terminal():
            click.echo(f"Next: {rerun} --yes")
            return
        if not click.confirm("Submit this change?", default=False):
            click.echo(f"Not submitted. Submit it later: {rerun} --yes")
            return

    def call(client: CruxibleClient, instance_id: str) -> WriteOutcome:
        accept: AuthoringAccept = "never" if no_accept else "if_allowed"
        return client.write(
            instance_id,
            request=WriteRequest(
                because=rationale,
                definitions=parsed.members,
                accept=accept,
                surface="cli",
                full_coordinate=True,
            ),
        )

    submitted = _server_call(call, command_name="cruxible kit adopt")
    if output_json:
        _emit_json(submitted.model_dump(mode="json"))
    else:
        click.echo(f"{label} ({kit.version}): {len(members)} member(s)")
        if submitted.refused:
            if submitted.refusal is not None:
                click.echo(
                    f"refused: {submitted.refusal.code}: {printable(submitted.refusal.message)}",
                    err=True,
                )
                if submitted.refusal.repair:
                    click.echo(f"repair: {printable(submitted.refusal.repair)}", err=True)
            else:
                click.echo("refused", err=True)
        else:
            landing = landing_from_write_outcome(submitted)
            if landing.status == "landed":
                click.echo(
                    f"outcome: accepted at {landing.accepted_coordinate.git_oid[:12]}"
                    + (" (unchanged)" if landing.unchanged else "")
                )
                if landing.proposal_id:
                    click.echo(f"proposal: {landing.proposal_id}")
            elif landing.status == "proposed":
                click.echo(f"outcome: proposed ({landing.reason})")
                if landing.proposal_id:
                    click.echo(f"proposal: {landing.proposal_id}")
                if landing.next:
                    click.echo(f"next: {printable(landing.next)}")
    if submitted.refused:
        raise click.exceptions.Exit(1)


@kit_group.command("run")
@click.argument("target")
@click.option("--list", "list_scripts", is_flag=True, help="List the kit's scripts.")
@click.option(
    "--from",
    "from_path",
    default=None,
    metavar="KIT",
    help="Read the installed release from this kit directory, layout or reference "
    "(when this machine has no cached copy).",
)
@json_option
@click.argument("script_args", nargs=-1, type=click.UNPROCESSED)
@handle_errors
def run_kit_script(
    target: str,
    list_scripts: bool,
    from_path: str | None,
    output_json: bool,
    script_args: tuple[str, ...],
) -> None:
    """Run one of an installed kit's read-only scripts, here, never in the daemon.

    \b
    kit run KIT --list                     the scripts and what each does
    kit run KIT:SCRIPT -- [ARGS]...        verify, then run with ARGS

    The script must be the installed release's: the kit installed, the cached
    copy that release (its content and the receipt's bundle digest), and every
    file's sha256 the manifest's. It runs with this CLI's interpreter and
    connection, as cruxible python runs a script (Cruxible.connect() finds this
    daemon, instance and principal), from the current directory;
    CRUXIBLE_KIT_ID, CRUXIBLE_KIT_VERSION and CRUXIBLE_KIT_FILES (a private,
    verified snapshot of the kit files, removed on exit) are set. The exit
    status is the script's.

    A script's mode (read_only) is the publisher's declaration, not a sandbox:
    the script is a local Python process with your CLI session and environment.
    The daemon governs any proposal it submits, under the approval policy.
    """
    _ensure("printable")

    from cruxible_core.cli.commands.python_runner import _run, child_environment

    kit_id, name = _kit_target(target)
    if list_scripts and script_args:
        raise click.UsageError("--list takes no script arguments")
    if not list_scripts and name is None:
        raise click.UsageError(
            f"name the script: kit run {kit_id}:SCRIPT (kit run {kit_id} --list)"
        )
    kit, cached = _verified_installed_kit(kit_id, from_path, command_name="cruxible kit run")
    if list_scripts:
        chosen = cached.manifest.scripts if name is None else (cached.script(name),)
        if output_json:
            _emit_json(
                {
                    "kit_id": kit.kit_id,
                    "version": kit.version,
                    "content_digest": kit.content_digest,
                    "bundle_digest": kit.bundle_digest,
                    "scripts": [item.model_dump(mode="json") for item in chosen],
                    "authority": KIT_SCRIPT_AUTHORITY_NOTE,
                }
            )
            return
        click.echo(f"{kit.kit_id} {kit.version}: {len(chosen)} script(s)")
        for item in chosen:
            click.echo(f"{item.name} ({item.mode}): {printable(item.description)}")
        if chosen:
            click.echo(KIT_SCRIPT_AUTHORITY_NOTE)
        return
    if output_json:
        raise click.UsageError("--json applies to --list; pass the script's own flags after --")
    assert name is not None
    script = cached.script(name)
    env = child_environment(_root_ctx_obj())
    # Run exactly the verified bytes: a private snapshot of the release's files
    # (CRUXIBLE_KIT_FILES), so nothing the script runs or reads can change between
    # the check and the run; removed when the script exits.
    with tempfile.TemporaryDirectory(prefix="cruxible-kit-run-") as scratch:
        files = cached.stage(Path(scratch) / "kit")
        env.update(
            {
                "CRUXIBLE_KIT_ID": kit.kit_id,
                "CRUXIBLE_KIT_VERSION": kit.version,
                "CRUXIBLE_KIT_FILES": str(files),
                "CRUXIBLE_KIT_SCRIPT_MODE": script.mode,
            }
        )
        exit_status = _run([sys.executable, str(files / script.path), *script_args], env)
    sys.exit(exit_status)


@playbill_group.group("document")
def document_group() -> None:
    """Propose and read governed Documents."""


@document_group.command("propose")
@click.option("--envelope", type=PayloadFile())
@click.option("--template", is_flag=True, help="Print a Document proposal template.")
@click.option("--name", "proposal_name")
@click.option("--no-accept", is_flag=True, help="Propose only; do not land the change.")
@change_control_options
@json_option
@handle_errors
def propose_document(
    envelope: str | None,
    template: bool,
    proposal_name: str | None,
    no_accept: bool,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Propose one Document; it lands when policy and your tier allow.

    --no-accept keeps the proposal for someone to activate.
    """
    _ensure("DocumentShell", "document_example")

    if (envelope is None) == (not template):
        raise click.UsageError("choose exactly one of --envelope or --template")
    if template:
        if proposal_name is not None:
            raise click.UsageError("--name applies only when --envelope is supplied")
        _emit_json(document_example().model_dump(mode="json"))
        return
    if proposal_name is None:
        raise click.UsageError("--name is required with --envelope")
    assert envelope is not None
    shell = _read_model(envelope, DocumentShell)
    result = _server_call(
        lambda client, instance_id: client.propose_document(
            instance_id,
            shell=shell.model_dump(mode="json"),
            proposal_name=proposal_name,
            dry_run=dry_run,
            at=at,
            accept="never" if no_accept else "if_allowed",
        ),
        command_name="cruxible document propose",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    else:
        _echo_proposal(result, result.lint)


@playbill_group.group("capture")
def capture_group() -> None:
    """Read retained evidence from completed observations and Procedures, or erase a body."""


@capture_group.command("read")
@click.argument("capture_digest")
@click.option(
    "--max-bytes",
    type=click.IntRange(min=0),
    default=4 * 1024 * 1024,
    show_default=True,
    help="The most body bytes returned.",
)
@click.option(
    "--metadata-only",
    "metadata_only",
    is_flag=True,
    default=False,
    help="Return envelope and verification metadata without body bytes.",
)
@click.option(
    "--inline",
    "output_inline",
    is_flag=True,
    default=False,
    help="Print full base64/material JSON inline instead of decoding into .cruxible/inspect/.",
)
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    default=False,
    help="Emit JSON output (default for `capture read`; accepted as a no-op).",
)
@handle_errors
def read_capture(
    capture_digest: str,
    max_bytes: int,
    metadata_only: bool,
    output_inline: bool,
    output_json: bool,
) -> None:
    """Verify and read one retained Capture: its envelope and decoded body.

    CAPTURE_DIGEST is the Capture's digest or CAP-<12+ hex> handle. When a workspace is
    present, verified bodies decode to `.cruxible/inspect/captures/CAP-...` alongside a
    `.meta.json` sidecar and stdout prints a compact JSON receipt. Pass `--inline` to
    stream the full JSON payload to stdout, or `--metadata-only` to omit body bytes.
    """

    del output_json  # always emits JSON
    from cruxible_client.contracts.capture_reads import CaptureReadRequest
    from cruxible_core.cli.inspect_export import (
        capture_metadata_only,
        export_capture_read,
        inline_output_enabled,
        inspect_workspace_root,
    )

    result = _server_call(
        lambda client, instance_id: client.read_capture(
            instance_id, CaptureReadRequest(capture_digest=capture_digest, max_bytes=max_bytes)
        ),
        command_name="cruxible capture read",
    )
    if metadata_only:
        _emit_json(capture_metadata_only(result), inline=True)
        return
    if not inline_output_enabled(flag=output_inline):
        workspace = inspect_workspace_root()
        if workspace is not None:
            try:
                receipt = export_capture_read(result, workspace=workspace)
            except OSError as exc:
                raise click.ClickException(
                    f"refusing to write inspect export under .cruxible/inspect/: {exc}"
                ) from exc
            if receipt is not None:
                _emit_json(receipt, inline=True)
                return
    _emit_json(
        result.model_dump(mode="json"),
        category="captures",
        slug="CAP-" + result.capture_digest.removeprefix("sha256:")[:12],
        inline=output_inline,
        allow_export=True,
    )


@capture_group.command("erase")
@click.argument("capture")
@click.option(
    "--because",
    required=True,
    help="Why the body is erased; recorded and shown wherever the Capture is read, so "
    "never repeat the erased bytes.",
)
@change_control_options
@json_option
@handle_errors
def erase_capture(
    capture: str, because: str, dry_run: bool | None, at: str | None, output_json: bool
) -> None:
    """Erase one Capture's retained body: the bytes are destroyed, the record stays.

    CAPTURE is a digest or the CAP- handle a get card prints. Only a Capture
    whose CaptureContract authorizes erasure (erasure: authorized_by_rule) can
    be erased. The envelope, its contract, its landing records and an erasure
    record (who, when, why) stay; Claims citing it keep their history and read
    the evidence as erased, no longer replayable. A live Claim citing it can
    still be revised or retired; `rebind --from-capture CAPTURE --capture NEW`
    moves every Claim citing it onto a fresh observation under the same
    contract. Requires graph_write. It cannot be undone, so it previews first;
    commit that preview with --commit --at DIGEST. A refusal prints its
    repair.
    """
    _ensure("ValidationError", "_public_name", "capture_handle", "printable", "validation_summary")

    from cruxible_client.contracts.capture_erasure import CaptureEraseRequest

    try:
        request = CaptureEraseRequest(
            capture_digest=capture, because=because, dry_run=dry_run, at=at
        )
    except ValidationError as exc:
        raise click.ClickException(validation_summary(exc)) from exc
    result = _server_call(
        lambda client, instance_id: client.erase_capture(instance_id, request),
        command_name="cruxible capture erase",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    record = result.erasure
    handle = capture_handle(record.capture_digest)
    verb = {
        "would_erase": "Would erase",
        "erased": "Erased",
        "already_erased": "Already erased",
    }[result.status]
    count = len(record.body_digests)
    click.echo(
        f"{verb} the retained body of {handle} ({count} object{'s' if count != 1 else ''}) "
        f"under {_public_name(record.capture_contract)}"
    )
    if result.status != "would_erase":
        click.echo(f"By: {printable(record.erased_by)} at {record.erased_at.isoformat()}")
    click.echo(f"Because: {printable(record.because)}")
    if result.citing_claim_count:
        listed = ", ".join(result.citing_claims)
        more = result.citing_claim_count - len(result.citing_claims)
        click.echo(
            f"Cited by {result.citing_claim_count} live Claim"
            f"{'s' if result.citing_claim_count != 1 else ''}: {listed}"
            + (f" (+{more} more)" if more > 0 else "")
        )
    if result.left_without_evidence:
        click.echo(
            "Left with no retained evidence (next lists them as claim_evidence_erased): "
            + ", ".join(result.left_without_evidence)
        )
    if result.status == "would_erase":
        click.echo(
            "Verdicts will read it as no longer replayable; each field's rules decide the rest."
        )
        echo_preview_next(result.status, result.coordinate)


@playbill_group.group("proposal")
def proposal_group() -> None:
    """Inspect, review, approve, and activate candidates."""


@proposal_group.command("list")
@click.option(
    "--status",
    type=click.Choice(["open", "proposed", "awaiting_readmit", "settled", "incomplete", "all"]),
    default=None,
    help=(
        "Filter by status (default: open). 'proposed' is an alias for 'open'; 'all' includes "
        "every status (same as --all). awaiting_readmit: the head changed what it touches since "
        "its base (named under the row); it waits for its author's readmit."
    ),
)
@click.option(
    "--all",
    "show_all",
    is_flag=True,
    default=False,
    help="Include settled, awaiting_readmit, and incomplete proposals (all statuses).",
)
@click.option(
    "--limit",
    default=PROPOSAL_LIST_DEFAULT_LIMIT,
    show_default=True,
    type=click.IntRange(1, PROPOSAL_LIST_MAX_LIMIT),
    help="Proposals per page.",
)
@click.option("--cursor", default=None, help="Continue a previous page of the same listing.")
@full_ids_option
@json_option
@handle_errors
def list_proposals(
    status: str | None,
    show_all: bool,
    limit: int,
    cursor: str | None,
    output_json: bool,
) -> None:
    if show_all and status is not None:
        raise click.UsageError("pass --status or --all, not both")
    effective_status: str | None
    if show_all or status == "all":
        effective_status = None
    elif status is None or status == "proposed":
        effective_status = "open"
    else:
        effective_status = status
    result = _server_call(
        lambda client, instance_id: client.list_proposals(
            instance_id,
            status=cast(Any, effective_status),
            limit=limit,
            cursor=cursor,
        ),
        command_name="cruxible proposal list",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    from cruxible_client.contracts.text_display import proposal_list_lines

    # 12-character handles, which every proposal command resolves back.
    digests = [entry.proposal_id for entry in result.entries] + [
        entry.superseded_by for entry in result.entries
    ]
    for line in proposal_list_lines(result):
        echo_human(line, digests=digests)
    if effective_status == "open" and not result.entries:
        click.echo("No open proposals. Pass --all to include settled proposals.")
    elif effective_status == "open" and status is None:
        click.echo("Showing open proposals only. Pass --all to include settled proposals.")
    _echo_list_continuation(result.next_cursor)


def _compact_readmit_json(result: Any) -> dict[str, Any]:
    """Compact JSON summary for ``proposal readmit --json`` (pass ``--full`` for full candidate)."""

    assert result.proposal is not None
    proposal_doc = result.proposal.proposal
    admission = proposal_doc.get("admission") if isinstance(proposal_doc, dict) else None
    evaluation = proposal_doc.get("evaluation") if isinstance(proposal_doc, dict) else None
    candidate = proposal_doc.get("candidate") if isinstance(proposal_doc, dict) else None
    admitted_id = admission.get("proposal_id") if isinstance(admission, dict) else None
    target_ref = admission.get("target_ref") if isinstance(admission, dict) else None
    verdict = evaluation.get("verdict") if isinstance(evaluation, dict) else None
    candidate_digest = (
        evaluation.get("candidate_digest")
        if isinstance(evaluation, dict) and evaluation.get("candidate_digest") is not None
        else (candidate.get("candidate_digest") if isinstance(candidate, dict) else None)
    )
    member_count: int | None = None
    if isinstance(candidate, dict) and isinstance(candidate.get("members"), list):
        member_count = len(candidate["members"])
    payload: dict[str, Any] = {
        "tag": result.tag,
        "status": result.status,
        "proposal_status": result.proposal.status,
        "source_proposal_id": result.source_proposal_id,
        "operation_digest": result.operation_digest,
        "proposal_id": admitted_id,
        "verdict": verdict,
        "candidate_digest": candidate_digest,
        "accepted_coordinate": result.proposal.accepted_coordinate.model_dump(mode="json"),
    }
    if target_ref is not None:
        payload["target_ref"] = target_ref
    if member_count is not None:
        payload["member_count"] = member_count
    diagnostics = evaluation.get("diagnostics") if isinstance(evaluation, dict) else None
    if isinstance(diagnostics, list) and diagnostics:
        payload["diagnostics"] = [
            {"code": item.get("code"), "message": item.get("message")}
            if isinstance(item, dict)
            else item
            for item in diagnostics[:10]
        ]
    if result.reobservations_refused:
        payload["reobservations_refused"] = dict(result.reobservations_refused)
    return payload


@proposal_group.command("readmit")
@click.argument("proposal_id")
@click.option(
    "--full",
    "full_output",
    is_flag=True,
    default=False,
    help="Include the full proposal and candidate payload in --json output.",
)
@change_control_options
@full_ids_option
@json_option
@handle_errors
def readmit_proposal(
    proposal_id: str,
    full_output: bool,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Re-admit a stale proposal at the current head.

    ``--json`` emits a compact summary (new proposal id, verdict, candidate
    digest, and accepted coordinate) without the full candidate blob; pass
    ``--full`` with ``--json`` for the complete wire result.
    """

    result = _server_call(
        lambda client, instance_id: client.readmit_proposal(
            instance_id,
            client.resolve_proposal_selector(instance_id, proposal_id).proposal_id,
            dry_run=dry_run,
            at=at,
        ),
        command_name="cruxible proposal readmit",
    )
    if output_json:
        if full_output or result.proposal is None:
            _emit_json(result.model_dump(mode="json"))
        else:
            _emit_json(_compact_readmit_json(result))
        return
    if result.proposal is None:
        echo_human(
            _already_live_line(result.source_proposal_id), digests=(result.source_proposal_id,)
        )
        return
    proposal = result.proposal.proposal
    evaluation = proposal.get("evaluation", {})
    admission = proposal.get("admission", {})
    if result.proposal.status != "admitted":
        echo_human(
            f"{result.proposal.status}  from {result.source_proposal_id}",
            digests=(result.source_proposal_id,),
        )
        echo_preview_next(result.proposal.status, result.proposal.accepted_coordinate)
        return
    admitted_id = admission.get("proposal_id")
    echo_human(
        f"{evaluation.get('verdict')}  {admitted_id}  from {result.source_proposal_id}",
        digests=(result.source_proposal_id, admitted_id if isinstance(admitted_id, str) else None),
    )


@proposal_group.command("withdraw")
@click.argument("proposal_id")
@click.option(
    "--reason",
    required=True,
    help="Why this proposal will never be settled. Recorded verbatim.",
)
@click.option("--reason-code", help=PROPOSAL_REASON_CODE_HELP)
@change_control_options
@full_ids_option
@json_option
@handle_errors
def withdraw_proposal(
    proposal_id: str,
    reason: str,
    reason_code: str | None,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Retire an open proposal that will never be activated."""

    result = _server_call(
        lambda client, instance_id: client.withdraw_proposal(
            instance_id,
            client.resolve_proposal_selector(instance_id, proposal_id).proposal_id,
            reason=reason,
            reason_code=reason_code,
            dry_run=dry_run,
            at=at,
        ),
        command_name="cruxible proposal withdraw",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    already = " (already withdrawn)" if result.already_withdrawn else ""
    echo_human(
        f"{result.status}  {result.proposal_id}  {result.withdrawn_at}{already}",
        digests=(result.proposal_id,),
    )
    click.echo(f"Reason: {result.reason}")
    if result.reason_code is not None:
        click.echo(f"Reason code: {result.reason_code}")
    echo_preview_next(result.status, result.coordinate)


@proposal_group.command("reject")
@click.argument("proposal_id")
@click.option(
    "--reason",
    required=True,
    help="Why this proposal should not be accepted. Recorded verbatim.",
)
@click.option("--reason-code", help=PROPOSAL_REASON_CODE_HELP)
@change_control_options
@full_ids_option
@json_option
@handle_errors
def reject_proposal(
    proposal_id: str,
    reason: str,
    reason_code: str | None,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Reject another actor's open proposal as its reviewer."""

    result = _server_call(
        lambda client, instance_id: client.reject_proposal(
            instance_id,
            client.resolve_proposal_selector(instance_id, proposal_id).proposal_id,
            reason=reason,
            reason_code=reason_code,
            dry_run=dry_run,
            at=at,
        ),
        command_name="cruxible proposal reject",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    already = " (already rejected)" if result.already_rejected else ""
    echo_human(
        f"{result.status}  {result.proposal_id}  {result.rejected_at}{already}",
        digests=(result.proposal_id,),
    )
    click.echo(f"Reason: {result.reason}")
    if result.reason_code is not None:
        click.echo(f"Reason code: {result.reason_code}")
    echo_preview_next(result.status, result.coordinate)


@proposal_group.command("review")
@click.argument("proposal_id")
@click.option("--include-body/--redacted", default=None)
@click.option(
    "--workspace-root",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False),
    help="Workspace whose projection catalog and markers are observed locally.",
)
@click.option(
    "--item-reasons-after",
    default=None,
    help="Page a Procedure proposal's item reasons after this cursor (the last page's More:).",
)
@click.option(
    "--item-reasons-limit",
    default=None,
    type=click.IntRange(1, 500),
    help="Item reasons per page (default 50).",
)
@click.option(
    "--detail",
    is_flag=True,
    help="The full candidate review: every member's artifact and semantic delta, "
    "governance and attestation coverage.",
)
@click.option(
    "--changes-from",
    default=None,
    type=click.IntRange(0),
    help=(
        "Show value changes from this position "
        "(the last page's More values:; implies --include-changes)."
    ),
)
@click.option(
    "--changes-limit",
    default=None,
    type=click.IntRange(1, 200),
    help="Value changes per page (default 50, max 200; implies --include-changes).",
)
@click.option(
    "--definitions-from",
    default=0,
    type=click.IntRange(0),
    help="Show definitions from this position (the last page's More definitions:).",
)
@click.option("--summary-after", default=None, help="Next group page cursor (grouped rows).")
@click.option("--summary-group", default=None, help="Page the stored rows of this exact group.")
@click.option("--rows-after", default=None, help="Next row page cursor.")
@click.option("--rows-limit", default=5, type=click.IntRange(1, 10))
@click.option("--groups-limit", default=5, type=click.IntRange(1, 10))
@click.option("--findings-after", default=None, help="Next findings page cursor.")
@click.option(
    "--include-changes",
    is_flag=True,
    default=False,
    help="Include the value changes page (changes and citations) in --json output.",
)
@click.option(
    "--include-groups",
    is_flag=True,
    default=False,
    help="Include stored fields grouped by kind (groups) in the review summary.",
)
@click.option(
    "--include-blast-radius",
    is_flag=True,
    default=False,
    help="Include full blast_radius root/dependent/subject lists in --json output.",
)
@click.option(
    "--expand",
    multiple=True,
    type=click.Choice(["changes", "groups", "blast-radius", "all"]),
    help=(
        "Expand omitted sections in --json output (repeatable: changes, groups, blast-radius, all)."
    ),
)
@full_ids_option
@json_option
@handle_errors
def review_proposal(
    proposal_id: str,
    include_body: bool | None,
    workspace_root: str,
    item_reasons_after: str | None,
    item_reasons_limit: int | None,
    output_json: bool,
    detail: bool,
    summary_after: str | None,
    summary_group: str | None,
    rows_after: str | None,
    rows_limit: int,
    groups_limit: int,
    findings_after: str | None,
    changes_from: int | None,
    changes_limit: int | None,
    definitions_from: int,
    include_changes: bool,
    include_groups: bool,
    include_blast_radius: bool,
    expand: tuple[str, ...],
) -> None:
    """Read a proposal before approving it: its value changes and what each cites, and its
    definitions. ``--json`` emits a compact summary (counts, candidate digest, definitions,
    governance, and blast-radius counts); add ``--include-changes``, ``--include-groups``,
    ``--include-blast-radius``, or ``--expand all`` to expand omitted lists, or ``--detail``
    for the full candidate review."""
    _ensure(
        "ProposalReview",
        "observe_next_workspace",
        "observe_projection_coverage",
        "render_playbill_proposal_review_pointer",
        "render_review_summary",
    )

    workspace = Path(workspace_root)
    expanded = set(expand)
    expand_all = "all" in expanded
    grouped = (
        include_groups
        or expand_all
        or "groups" in expanded
        or any(item is not None for item in (summary_after, summary_group))
    )
    want_changes = (
        (not output_json)
        or include_changes
        or expand_all
        or "changes" in expanded
        or changes_from is not None
        or changes_limit is not None
    )
    want_blast_radius = (
        (not output_json) or include_blast_radius or expand_all or "blast-radius" in expanded
    )
    effective_changes_from = 0 if changes_from is None else changes_from

    def _review_at_observed_coordinate(
        client: CruxibleClient, instance_id: str
    ) -> contracts.ProposalReview | contracts.ProposalReviewSummary:
        observation: dict[str, object] | None = None
        if detail:
            head = client.head(instance_id)
            next_observation = observe_next_workspace(workspace)
            observation = {
                "tag": "playbill-review-workspace-observation-v1",
                "presentation_policy": next_observation.get("presentation_policy"),
                "presentation_policy_notes": next_observation.get("presentation_policy_notes", []),
                "projection_coverage": None,
            }
            projection = observe_projection_coverage(
                workspace,
                coordinate=contracts.AcceptedCoordinate.model_validate(
                    head.coordinate.model_dump(mode="json")
                ),
            )
            if projection is not None:
                observation["projection_coverage"] = projection
        resolved_id = client.resolve_proposal_selector(instance_id, proposal_id).proposal_id
        extra_kwargs: dict[str, Any] = {}
        if changes_limit is not None:
            extra_kwargs["changes_limit"] = changes_limit
        if not (detail or want_changes):
            extra_kwargs["include_changes"] = False
        if not (detail or want_blast_radius):
            extra_kwargs["include_blast_radius"] = False
        return client.review_proposal(
            instance_id,
            resolved_id,
            include_body=(True if include_body is None else include_body)
            if detail
            else include_body,
            detail=detail,
            summary_after=summary_after,
            summary_group=summary_group,
            rows_after=rows_after,
            rows_limit=rows_limit,
            groups_limit=groups_limit,
            findings_after=findings_after,
            workspace_observation=observation,
            item_reasons_after=item_reasons_after,
            item_reasons_limit=item_reasons_limit,
            changes_from=effective_changes_from,
            definitions_from=definitions_from,
            groups=grouped,
            **extra_kwargs,
        )

    result = _server_call(
        _review_at_observed_coordinate,
        command_name="cruxible proposal review",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    elif isinstance(result, contracts.ProposalReviewSummary):
        # The proposal by its handle; `Candidate:` stays whole, the exact pin
        # `proposal approve --candidate-digest` compares.
        echo_human(
            render_review_summary(result, file_paths=_display_file_paths(workspace)),
            digests=(result.proposal_id,),
        )
    else:
        review = ProposalReview.model_validate(result.model_dump(mode="json"))
        echo_human(
            render_playbill_proposal_review_pointer(review),
            digests=(review.proposal_id,),
            nl=False,
        )


@proposal_group.command("approve")
@click.argument("proposal_ids", nargs=-1, required=True, metavar="PROPOSAL_ID...")
@click.option(
    "--signer-id",
    default=None,
    help="Signing principal (default: CRUXIBLE_PRINCIPAL_ID or the global --principal-id).",
)
@click.option(
    "--key",
    "private_key_path",
    default=None,
    envvar=PRINCIPAL_KEY_ENV,
    type=click.Path(dir_okay=False),
    help=(
        "The signer's private key (also CRUXIBLE_PRINCIPAL_KEY; default: the key the "
        "signer's remembered settings or `cruxible init` keep)."
    ),
)
@click.option(
    "--yes",
    is_flag=True,
    help="Sign without the prompt, printing one counts line and any earlier refusals; "
    "needed where no one is at the terminal.",
)
@click.option(
    "--candidate-digest",
    "candidate_digest",
    default=None,
    metavar="DIGEST",
    help="The candidate digest you reviewed (`proposal review` prints it): sign that "
    "candidate or refuse. If accepted state moved and the proposal was proposed again "
    "at the head, the refusal names the new proposal and says whether its members are "
    "identical. Without it, one proposed again with identical members is signed. "
    "One PROPOSAL_ID only.",
)
@click.option(
    "--hold",
    is_flag=True,
    help="Sign only: leave activating a candidate this approval completes to someone else.",
)
@click.option(
    "--full",
    is_flag=True,
    help="Render every member's artifact and semantic delta, not the change summary.",
)
@full_ids_option
@json_option
@handle_errors
def approve_proposal(
    proposal_ids: tuple[str, ...],
    signer_id: str | None,
    private_key_path: str | None,
    yes: bool,
    candidate_digest: str | None,
    hold: bool,
    full: bool,
    output_json: bool,
) -> None:
    """Sign one reviewed candidate; the approval that completes it activates it.

    Activation runs in the same command when no approval is still required and
    your tier may activate (graph_write). `--hold` signs only, for a reviewer
    leaving activation timing to someone else, who runs `proposal activate`.
    Otherwise the result says what remains. Without a terminal to prompt at,
    it refuses unless --yes is passed.

    When accepted state moved since the proposal was made and nothing it
    touches changed, the same change set is proposed again at the head as a new
    proposal, and that one is signed. `--candidate-digest` binds the approval
    to the candidate you reviewed instead: it then refuses, naming the new
    proposal to review.

    Several PROPOSAL_IDs are approved, and activated, one after another in the
    order given, after one prompt over all of them. Each later one lands at the
    head the earlier ones moved, as above. The first that refuses or does not
    activate stops the rest; the ones before it stay accepted.
    """

    if len(proposal_ids) > 1 and candidate_digest is not None:
        raise click.UsageError(
            "--candidate-digest pins the one candidate you reviewed; pass a single "
            "PROPOSAL_ID with it, or approve several proposals without it"
        )
    if not yes and not _can_confirm():
        target = proposal_ids[0] if len(proposal_ids) == 1 else "ID"
        what = "it" if len(proposal_ids) == 1 else "each"
        raise click.UsageError(
            f"proposal approve asks before signing and no one is at this terminal; review {what} "
            f"with `cruxible proposal review {target}`, then rerun with --yes"
        )
    configured = _root_ctx_obj().get("principal_id")
    if signer_id is None:
        signer_id = str(configured) if configured is not None else _signer_from_daemon()
    resolved_signer: str = signer_id

    if len(proposal_ids) == 1:
        _approve_one(
            proposal_ids[0],
            resolved_signer=resolved_signer,
            private_key_path=private_key_path,
            yes=yes,
            candidate_digest=candidate_digest,
            hold=hold,
            full=full,
            output_json=output_json,
        )
        return
    _approve_in_order(
        proposal_ids,
        resolved_signer=resolved_signer,
        private_key_path=private_key_path,
        yes=yes,
        hold=hold,
        full=full,
        output_json=output_json,
    )


def _approve_one(
    proposal_id: str,
    *,
    resolved_signer: str,
    private_key_path: str | None,
    yes: bool,
    candidate_digest: str | None,
    hold: bool,
    full: bool,
    output_json: bool,
    emit_json: bool = True,
    announce_key: bool = True,
) -> Any:
    """Sign one candidate and return the receipt; `proposal approve PROPOSAL_ID` is this.

    `emit_json=False` leaves the receipt to the caller (an ordered batch prints
    one document over every proposal); text output is printed either way.
    """
    _ensure(
        "ApprovalStatement",
        "LocalEd25519ApprovalSigner",
        "PrincipalRecord",
        "ProposalReview",
        "ReviewedCandidateChanged",
        "render_playbill_approval_summary",
        "render_playbill_proposal_review",
    )

    # The prompt shows the reviewer's view `proposal review` prints (its first page),
    # with --json too: the disclosure then goes to stderr, where the prompt goes.
    shows_summary = not (full or yes)

    def _prepare_with_scoped_workspace(
        client: CruxibleClient,
        instance_id: str,
        target_proposal_id: str,
        *,
        include_body: bool = False,
        reviewed_digest: str | None = None,
    ) -> contracts.ApprovalChallenge:
        from cruxible_client.contracts.errors import ProposalStale

        try:
            return client.prepare_approval(
                instance_id,
                target_proposal_id,
                signer_id=resolved_signer,
                include_body=include_body,
                reviewed_candidate_digest=reviewed_digest,
            )
        except ProposalStale as exc:
            if (
                exc.reason != "cruxible.repin.workspace_observation_required"
                or not exc.required_workspace_sources
            ):
                raise
            from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
            from cruxible_core.cli.commands.read_commands import _local_workspace_root

            ws = _local_workspace_root().workspace_root or Path.cwd().resolve()
            observed, _scanned = observe_next_workspace_with_coverage(
                client,
                instance_id,
                ws,
                only_source_ids=frozenset(exc.required_workspace_sources),
            )
            return client.prepare_approval(
                instance_id,
                target_proposal_id,
                signer_id=resolved_signer,
                include_body=include_body,
                reviewed_candidate_digest=reviewed_digest,
                workspace_observation=observed,
            )

    def _resolve_and_prepare(
        client: CruxibleClient, instance_id: str
    ) -> tuple[
        str,
        contracts.ApprovalChallenge,
        CompilerUpgradeSigningKey,
        contracts.ProposalReviewSummary | None,
    ]:
        key = _signing_key(private_key_path, instance_id=instance_id, signer_id=resolved_signer)
        if key is None:
            raise click.UsageError(_missing_signing_key_help(instance_id, resolved_signer))
        resolved_id = client.resolve_proposal_selector(instance_id, proposal_id).proposal_id
        # A signer registered after the proposal's base cannot sign its candidate;
        # the challenge then lands it at the head and names the landed proposal.
        challenge = _prepare_with_scoped_workspace(
            client,
            instance_id,
            resolved_id,
            include_body=True,
            reviewed_digest=candidate_digest,
        )
        summary = None
        if shows_summary:
            summary = _approval_summary(client, instance_id, challenge.proposal_id)
        return resolved_id, challenge, key, summary

    resolved_id, challenge, key, summary = _server_call(
        _resolve_and_prepare,
        command_name="cruxible proposal approve",
    )
    said_landed = challenge.proposal_id != resolved_id
    if said_landed:
        if not output_json:
            echo_human(
                f"Landed at the head as {challenge.proposal_id}: the same change set "
                f"(proposed as {resolved_id}, before {resolved_signer} was registered); "
                "signing it",
                digests=(challenge.proposal_id, resolved_id),
            )
        resolved_id = challenge.proposal_id
    review = ProposalReview.model_validate(challenge.review.model_dump(mode="json"))
    if not output_json or not yes:
        # With --json, stdout carries only the receipt: a disclosure before the
        # prompt goes to stderr, as in an ordered batch.
        # The proposal by its handle; a `Candidate:` line keeps the exact pin.
        if full:
            echo_human(
                render_playbill_proposal_review(review),
                digests=(review.proposal_id,),
                nl=False,
                err=output_json,
            )
        elif yes:
            for line in _approval_counts_lines(review):
                echo_human(line, digests=(review.candidate_digest, review.proposal_id))
        else:
            assert summary is not None
            echo_human(
                render_playbill_approval_summary(review, summary, file_paths=_display_file_paths()),
                digests=(review.proposal_id,),
                nl=False,
                err=output_json,
            )
    if announce_key and key.source != "option":
        click.echo(_signing_key_line(key), err=True)
    if not yes and not click.confirm("Sign this exact candidate?", err=True):
        # Declining is an answer, not an error: say so and sign nothing.
        click.echo("Not approved.", err=True)
        raise SystemExit(1)
    principal = PrincipalRecord.model_validate(challenge.signer_principal)
    signer = LocalEd25519ApprovalSigner.open(
        signer_id=resolved_signer,
        private_key_path=Path(key.private_key_path),
        expected_public_key=principal.public_key,
        forbidden_roots=_custody_forbidden_roots(),
    )
    statement = ApprovalStatement.model_validate(challenge.statement)
    if candidate_digest is not None and statement.payload_digest != candidate_digest:
        # The daemon refuses this itself; the key never signs past a challenge
        # that is not for the reviewed candidate, whatever served it.
        raise ReviewedCandidateChanged(
            proposal_id,
            reviewed_candidate_digest=candidate_digest,
            current_proposal_id=challenge.proposal_id,
            current_candidate_digest=statement.payload_digest,
        )
    attestation = signer.sign(statement)
    attestation_payload = attestation.model_dump(mode="json")

    def _submit_with_scoped_workspace(
        client: CruxibleClient,
        instance_id: str,
        target_proposal_id: str,
        payload: dict[str, Any],
        *,
        reviewed_digest: str | None = None,
        required_workspace_sources: tuple[str, ...] = (),
    ) -> contracts.ProposalApprovalResult:
        from cruxible_client.contracts.errors import ProposalStale

        def _observe_sources(source_ids: tuple[str, ...]) -> dict[str, Any]:
            from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
            from cruxible_core.cli.commands.read_commands import _local_workspace_root

            ws = _local_workspace_root().workspace_root or Path.cwd().resolve()
            observed, _scanned = observe_next_workspace_with_coverage(
                client,
                instance_id,
                ws,
                only_source_ids=frozenset(source_ids),
            )
            return observed

        submit_kwargs: dict[str, Any] = {}
        if required_workspace_sources:
            submit_kwargs["workspace_observation"] = _observe_sources(required_workspace_sources)
        try:
            return client.submit_approval(
                instance_id,
                target_proposal_id,
                attestation=payload,
                hold=hold,
                reviewed_candidate_digest=reviewed_digest,
                **submit_kwargs,
            )
        except ProposalStale as exc:
            if (
                exc.reason != "cruxible.repin.workspace_observation_required"
                or not exc.required_workspace_sources
            ):
                raise
            return client.submit_approval(
                instance_id,
                target_proposal_id,
                attestation=payload,
                hold=hold,
                reviewed_candidate_digest=reviewed_digest,
                workspace_observation=_observe_sources(exc.required_workspace_sources),
            )

    result = _server_call(
        lambda client, instance_id: _submit_with_scoped_workspace(
            client,
            instance_id,
            resolved_id,
            attestation_payload,
            reviewed_digest=candidate_digest,
            required_workspace_sources=tuple(getattr(challenge, "required_workspace_sources", ())),
        ),
        command_name="cruxible proposal approve",
    )
    landed = None if candidate_digest is not None else _landed_same_change_set(result)
    if landed is not None:
        said_landed = True
        # Nothing it touches changed since its base: the daemon landed the same
        # change set at the head under its author. That candidate is what
        # settles, so the approval confirmed above signs it.
        if not output_json:
            echo_human(
                f"Landed at the head as {landed}: the same change set "
                f"(proposed as {resolved_id}); signing it",
                digests=(landed, resolved_id),
            )

        def _approve_landed(
            client: CruxibleClient, instance_id: str
        ) -> contracts.ProposalApprovalResult:
            landed_challenge = _prepare_with_scoped_workspace(client, instance_id, landed)
            statement = ApprovalStatement.model_validate(landed_challenge.statement)
            return _submit_with_scoped_workspace(
                client,
                instance_id,
                landed,
                signer.sign(statement).model_dump(mode="json"),
                required_workspace_sources=tuple(
                    getattr(landed_challenge, "required_workspace_sources", ())
                ),
            )

        result = _server_call(_approve_landed, command_name="cruxible proposal approve")
    result = _with_git_workspace_note(result)
    if output_json:
        if emit_json:
            _emit_json(_json_receipt(result))
        return result
    if isinstance(result, contracts.ProposalRecompiled):
        _echo_recompiled_proposal(result)
        return result
    if isinstance(result, contracts.ActivationReceipt):
        _echo_activation(result)
        return result
    # Candidate, then the proposal it settles, as the Signing line names them.
    digests = (result.candidate_digest, result.proposal_id, result.readmits)
    echo_human(
        f"Approved {result.candidate_digest} ({result.proposal_id}) as {result.signer_id}",
        digests=digests,
    )
    if result.readmits is not None and not said_landed:
        # Said above when this command landed it; here the proposal passed is
        # itself a readmission, and the receipt names what it replaced.
        echo_human(_replaces_line(result.proposal_id, result.readmits), digests=digests)
    for line in _approval_outcome_lines(result):
        echo_human(line)
    return result


def _approval_summary(
    client: CruxibleClient, instance_id: str, proposal_id: str
) -> contracts.ProposalReviewSummary:
    """The first page of the proposal's review summary, with every Provider definition.

    Providers sort first among definitions, so while a page ends on a Provider
    and another page follows, the next one is read and its Providers are added:
    the approver sees every Provider build, its operations and what it may reach
    before signing, even past the first page. O(the proposal's Providers).
    """

    first = client.review_proposal(instance_id, proposal_id, groups=False)
    assert isinstance(first, contracts.ProposalReviewSummary)
    page = first
    extra: list[ReviewDefinition] = []
    while (
        page.definitions_next is not None
        and page.definitions
        and page.definitions[-1].kind == "Provider"
    ):
        following = client.review_proposal(
            instance_id, proposal_id, groups=False, definitions_from=page.definitions_next
        )
        assert isinstance(following, contracts.ProposalReviewSummary)
        page = following
        if page.candidate_digest != first.candidate_digest:
            raise click.ClickException(
                "the review summary changed candidate while paging; rerun proposal approve"
            )
        providers = [item for item in page.definitions if item.kind == "Provider"]
        extra.extend(providers)
        if len(providers) < len(page.definitions):
            break
    if not extra:
        return first
    shown = len(first.definitions) + len(extra)
    return first.model_copy(
        update={
            "definitions": (*first.definitions, *extra),
            "definitions_next": shown if shown < first.definition_count else None,
        }
    )


def _approve_in_order(
    proposal_ids: Sequence[str],
    *,
    resolved_signer: str,
    private_key_path: str | None,
    yes: bool,
    hold: bool,
    full: bool,
    output_json: bool,
) -> None:
    """`proposal approve P1 P2 ...`: one prompt, then each approved as `approve Pi --yes`.

    Every selector resolves (and the signer's key is found) before anything is
    signed, so a typo refuses the whole batch. Each proposal then goes through
    the one-proposal path in order: when an earlier one's activation moved the
    head, a later one with nothing it touches changed lands at the new head
    and is signed there. The first refusal, or the first approval that does not
    activate (without --hold), stops the batch; earlier ones stay accepted.
    Before the one prompt, every proposal shows what `proposal approve PROPOSAL_ID`
    shows before its own: the approval summary (Providers and their operations
    and reach, required approvals, compiler-upgrade and earlier-refusal notices)
    or, with `--full`, its full review (with --yes, before each is signed).
    """
    _ensure(
        "CoreError",
        "ProposalReview",
        "render_playbill_approval_summary",
        "render_playbill_proposal_review",
    )

    def _resolve_and_review(
        client: CruxibleClient, instance_id: str
    ) -> tuple[
        list[str],
        list[tuple[ProposalReview, contracts.ProposalReviewSummary | None]],
        CompilerUpgradeSigningKey,
    ]:
        key = _signing_key(private_key_path, instance_id=instance_id, signer_id=resolved_signer)
        if key is None:
            raise click.UsageError(_missing_signing_key_help(instance_id, resolved_signer))
        resolved: list[str] = []
        for selector in proposal_ids:
            proposal_id = client.resolve_proposal_selector(instance_id, selector).proposal_id
            if proposal_id not in resolved:
                resolved.append(proposal_id)
        reviews: list[tuple[ProposalReview, contracts.ProposalReviewSummary | None]] = []
        if not yes:
            for proposal_id in resolved:
                page = client.review_proposal(
                    instance_id, proposal_id, detail=True, include_body=full, groups=False
                )
                review = ProposalReview.model_validate(page.model_dump(mode="json"))
                summary = None
                if not full:
                    # The reviewer's view as one-proposal approve shows it: its first
                    # page, with every Provider definition however many pages they span.
                    summary = _approval_summary(client, instance_id, proposal_id)
                reviews.append((review, summary))
        return resolved, reviews, key

    resolved, reviews, key = _server_call(
        _resolve_and_review, command_name="cruxible proposal approve"
    )
    count = len(resolved)
    if key.source != "option":
        click.echo(_signing_key_line(key), err=True)
    if not yes:
        # The disclosure goes where the prompt goes when stdout carries the JSON.
        file_paths = None if full else _display_file_paths()
        for index, (review, summary) in enumerate(reviews, start=1):
            click.echo(
                f"[{index}/{count}] {_short_proposal_id(review.proposal_id)}", err=output_json
            )
            if summary is None:
                text = render_playbill_proposal_review(review)
            else:
                text = render_playbill_approval_summary(review, summary, file_paths=file_paths)
            echo_human(text, digests=(review.proposal_id,), nl=False, err=output_json)
        batch_digests = [review.candidate_digest for review, _ in reviews]
        for line in _batch_summary_lines([review for review, _ in reviews], signer=resolved_signer):
            echo_human(line, digests=batch_digests, err=output_json)
        verb = "Approve" if hold else "Approve and activate"
        noun = "proposal" if count == 1 else "proposals"
        if not click.confirm(f"{verb} {count} {noun} in order?", err=True):
            click.echo("Not approved.", err=True)
            raise SystemExit(1)
    approved: list[dict[str, Any]] = []
    failed: dict[str, Any] | None = None
    not_attempted: list[str] = []
    for index, proposal_id in enumerate(resolved):
        if not output_json:
            click.echo(f"[{index + 1}/{count}] {_short_proposal_id(proposal_id)}")
        try:
            result = _approve_one(
                proposal_id,
                resolved_signer=resolved_signer,
                private_key_path=private_key_path,
                yes=True,
                candidate_digest=None,
                hold=hold,
                # Reviewed in full before the prompt; with --yes, before each signature.
                full=full and yes,
                output_json=output_json,
                emit_json=False,
                announce_key=False,
            )
        except (CoreError, click.ClickException) as exc:
            code = getattr(exc, "error_code", None)
            message = exc.format_message() if isinstance(exc, click.ClickException) else str(exc)
            failed = {"proposal_id": proposal_id, "code": code, "message": message}
        else:
            stop = _batch_stop_reason(result, hold=hold)
            receipt = _json_receipt(result)
            if stop is None:
                approved.append({"proposal_id": proposal_id, "receipt": receipt})
            else:
                failed = {
                    "proposal_id": proposal_id,
                    "code": None,
                    "message": stop,
                    "receipt": receipt,
                }
        if failed is not None:
            not_attempted = resolved[index + 1 :]
            break
    if output_json:
        _emit_json({"approved": approved, "failed": failed, "not_attempted": not_attempted})
    else:
        for line in _batch_outcome_lines(approved, failed, not_attempted):
            click.echo(line)
    if failed is not None:
        raise SystemExit(1)


def _batch_summary_lines(reviews: Sequence[ProposalReview], *, signer: str) -> list[str]:
    """One numbered row per proposal: short id, proposer, change counts, candidate digest."""
    _ensure("printable")

    lines = [f"Approving {len(reviews)} proposals in order as {signer}:"]
    for index, review in enumerate(reviews, start=1):
        proposer = review.provenance.get("actor_id")
        dispositions = Counter(member.disposition for member in review.members)
        counts = ", ".join(f"{count} {name}" for name, count in sorted(dispositions.items()))
        total = len(review.members)
        changes = f"{total} change{'s' if total != 1 else ''}" + (f" ({counts})" if counts else "")
        lines.append(
            f"  {index}. {_short_proposal_id(review.proposal_id)}  "
            f"by {proposer or 'unknown'}  {changes}  candidate {review.candidate_digest}"
        )
        if review.rationale:
            lines.append(f"     {printable(review.rationale)}")
    lines.extend(
        (
            "Each is signed in turn. When an earlier one's activation moves the head, "
            "a later one is readmitted at the live head and signed there: the candidate "
            "digests above are not pinned across the batch.",
            "Review any in full: cruxible proposal review ID",
        )
    )
    return lines


def _batch_stop_reason(result: Any, *, hold: bool) -> str | None:
    """Why an ordered batch stops after this receipt, or None when it may go on.

    The batch promises each lands before the next is signed; with --hold it
    promises only the signatures.
    """

    if isinstance(result, contracts.ProposalRecompiled):
        if result.status == "already_live":
            return None
        target = "-" if result.proposal_id is None else _short_proposal_id(result.proposal_id)
        return (
            f"recompiled as {target} ({result.status}, members identical: "
            f"{result.members_identical}); review it"
        )
    if isinstance(result, contracts.ActivationReceipt):
        return None if result.status == "accepted" else f"not accepted ({result.status})"
    activation = result.activation
    if activation is not None:
        if activation.status == "accepted":
            return None
        return "not activated: another change was accepted first"
    if result.not_activated is None:
        return None
    if hold and result.not_activated != "stale":
        return None
    lines = _approval_outcome_lines(result)
    return lines[0] if lines else f"not activated ({result.not_activated})"


def _batch_outcome_lines(
    approved: Sequence[Mapping[str, Any]],
    failed: Mapping[str, Any] | None,
    not_attempted: Sequence[str],
) -> list[str]:
    _ensure("printable")
    total = len(approved) + (failed is not None) + len(not_attempted)
    shown = " ".join(_short_proposal_id(str(item["proposal_id"])) for item in approved)
    lines = [f"Approved {len(approved)} of {total}" + (f": {shown}" if shown else "")]
    if failed is not None:
        code = failed.get("code")
        lines.append(
            f"Failed: {_short_proposal_id(str(failed['proposal_id']))} "
            + (f"{code}: " if code else "")
            + printable(str(failed["message"]))
        )
    if not_attempted:
        lines.append(
            "Not attempted: " + " ".join(_short_proposal_id(item) for item in not_attempted)
        )
    return lines


#: Hex characters of a proposal id that human CLI text shows. Every proposal
#: command takes them back as a bare-hex selector (or refuses an ambiguous one);
#: --json and --full-ids keep the full ``sha256:<64 hex>`` (see cli/handles.py).
_SHORT_PROPOSAL_HEX = 12


def _short_proposal_id(proposal_id: str) -> str:
    """A proposal id as human CLI text shows it: its first 12 hex characters."""

    if proposal_id.startswith("sha256:"):
        return proposal_id[7 : 7 + _SHORT_PROPOSAL_HEX]
    return proposal_id


def _shorten_proposal_ids(text: str, proposal_ids: Iterable[str]) -> str:
    """``text`` with each full proposal id named in ``proposal_ids`` shown short."""

    for proposal_id in proposal_ids:
        if proposal_id.startswith("sha256:"):
            text = text.replace(proposal_id, _short_proposal_id(proposal_id))
    return text


def _replaces_line(proposal_id: str, source_id: str) -> str:
    """A readmission's receipt names the proposal it replaces, which is the one reviewed."""

    return f"{proposal_id} replaces {source_id} (readmitted at the head); act on {proposal_id}"


def _signer_from_daemon() -> str:
    """The signer when this process configures none: the principal the daemon says acts.

    A bearer credential bound to a principal names it. A process acting as no
    principal is refused exactly as every other proposal act refuses it (the
    daemon's ``authoring_refusal``: ``principal_unconfigured`` or
    ``credential_unbound``), with ``--principal-id ID --key FILE`` added to the
    repair: the submitter must be a principal too, so ``--signer-id`` alone
    would still refuse.
    """

    from cruxible_client.contracts.repairs import RepairOperation
    from cruxible_core.errors import PrincipalRefusedError

    identity = _server_call(
        lambda client, instance_id: client.whoami(instance_id),
        command_name="cruxible proposal approve",
    )
    if identity.can_author and identity.actor_id is not None:
        return identity.actor_id
    refusal = identity.authoring_refusal
    if refusal is None or refusal.code not in {
        "cruxible.identity.principal_unconfigured",
        "cruxible.identity.credential_unbound",
    }:
        if identity.actor_id is not None and identity.actor_id_source != "local_operator":
            return identity.actor_id
        raise click.UsageError(
            "proposal approve needs the signing principal; repair: pass --signer-id ID "
            "or set CRUXIBLE_PRINCIPAL_ID"
        )
    repair = refusal.repair
    if isinstance(repair, RepairOperation):
        repair = repair.model_copy(
            update={"arguments": {**repair.arguments, "or_pass": "--principal-id ID --key FILE"}}
        )
    code: Literal[
        "cruxible.identity.principal_unconfigured", "cruxible.identity.credential_unbound"
    ] = (
        "cruxible.identity.principal_unconfigured"
        if refusal.code == "cruxible.identity.principal_unconfigured"
        else "cruxible.identity.credential_unbound"
    )
    raise PrincipalRefusedError(
        code,
        f"{refusal.detail}; to approve, pass --principal-id ID --key FILE (it signs as that "
        "principal; --signer-id names a different signer, whose approval it submits)",
        repair=repair,
    )


def _landed_same_change_set(result: contracts.ProposalApprovalResult) -> str | None:
    """The proposal an approval landed at the head with the same change set, awaiting review.

    An approval of a proposal whose base moved, with nothing it touches changed
    since, lands the change set at the head as a new candidate; an approval
    signs exactly one candidate, so the landed one is signed next.
    """

    if (
        isinstance(result, contracts.ProposalRecompiled)
        and result.status == "pending_review"
        and result.members_identical
        and result.proposal_id is not None
    ):
        return result.proposal_id
    return None


def _approval_counts_lines(review: ProposalReview) -> list[str]:
    """What `approve --yes` prints before signing: one counts line, then every earlier
    refusal of a proposed statement on its evidence (`--full` renders everything)."""

    dispositions = Counter(member.disposition for member in review.members)
    counts = ", ".join(f"{count} {name}" for name, count in sorted(dispositions.items()))
    total = len(review.members)
    lines = [
        f"Signing {review.candidate_digest} ({review.proposal_id}): {total} change"
        f"{'s' if total != 1 else ''}" + (f" ({counts})" if counts else "")
    ]
    for member in review.members:
        for receipt in member.prior_refusals:
            verb = "retired" if receipt.kind == "claim_retired" else "rejected"
            subject = (
                f"Claim {receipt.claim_id}"
                if receipt.kind == "claim_retired"
                else f"proposal {receipt.proposal_id} (Claim {receipt.claim_id})"
            )
            code = "" if receipt.reason_code is None else f" [{receipt.reason_code}]"
            lines.append(
                f"  earlier refusal {member.path}: {subject} {verb} by {receipt.decided_by} "
                f"at {receipt.decided_at}{code}"
            )
    return lines


def _already_live_line(proposal_id: str) -> str:
    return (
        f"{proposal_id} is already live at the head: every change it carried is accepted; "
        "closed as answered, nothing to review."
    )


def _echo_recompiled_proposal(result: contracts.ProposalRecompiled) -> None:
    if result.status == "already_live" or result.proposal_id is None:
        echo_human(
            _already_live_line(result.source_proposal_id), digests=(result.source_proposal_id,)
        )
        return
    echo_human(
        f"Recompiled as {result.proposal_id}; review this new proposal "
        f"(members identical: {result.members_identical})",
        digests=(result.proposal_id,),
    )
    for member in result.changed_members:
        click.echo(f"  {member.change}: {member.path}")
    if result.changed_members_truncated:
        click.echo("  Changed member paths truncated; review the new proposal for all members.")
    operation = "review" if result.status == "pending_review" else "activate"
    click.echo(f"Next: cruxible proposal {operation} {_short_proposal_id(result.proposal_id)}")


def _approval_outcome_lines(receipt: contracts.ApprovalReceipt) -> list[str]:
    """What the approval did after signing: the activation, or what remains."""

    activation = receipt.activation
    if activation is not None:
        if activation.status == "accepted" and activation.accepted_coordinate is not None:
            return [f"Activated at {activation.accepted_coordinate.git_oid}"]
        return [
            "Not activated: another change was accepted first; "
            f"Next: cruxible proposal readmit {_short_proposal_id(receipt.proposal_id)}"
        ]
    proposal = _short_proposal_id(receipt.proposal_id)
    if receipt.not_activated == "approvals_remaining":
        count = receipt.approvals_remaining
        return [
            f"Awaiting {count} more approval{'s' if count != 1 else ''}"
            f"{_awaiting_whom(receipt)}; the approval that completes it activates it",
            *(f"Next: {step}" for step in _awaiting_approve_steps(receipt)),
        ]
    if receipt.not_activated == "held":
        return [f"Held: not activated. Next: cruxible proposal activate {proposal}"]
    if receipt.not_activated == "activation_not_permitted":
        return [
            "Not activated: your tier cannot activate (needs graph_write). "
            f"Next: someone who can runs cruxible proposal activate {proposal}"
        ]
    if receipt.not_activated == "stale":
        return [
            "Not activated: accepted state moved past this proposal. "
            f"Next: cruxible proposal readmit {proposal}"
        ]
    return []


def _awaiting_whom(receipt: contracts.ApprovalReceipt) -> str:
    """Whose signatures are outstanding, as the receipt names them."""

    parts = [f"{signer} must sign" for signer in receipt.required_signers]
    others = receipt.approvals_remaining - len(receipt.required_signers)
    if others and receipt.eligible_signers:
        parts.append(f"{others} from: {', '.join(receipt.eligible_signers)}")
    return f" ({'; '.join(parts)})" if parts else ""


def _awaiting_approve_steps(receipt: contracts.ApprovalReceipt) -> list[str]:
    """The approve command for each outstanding signer the receipt names.

    It names the signer and no key: the signer's key is found by the one
    lookup (its remembered settings here), or the refusal names the repair.
    """

    proposal = _short_proposal_id(receipt.proposal_id)
    steps = [
        f"cruxible proposal approve {proposal} --signer-id {signer}"
        for signer in receipt.required_signers
    ]
    if receipt.approvals_remaining > len(receipt.required_signers):
        signer = (
            receipt.eligible_signers[0]
            if len(receipt.eligible_signers) == 1
            else _SIGNER_PLACEHOLDER
        )
        steps.append(f"cruxible proposal approve {proposal} --signer-id {signer}")
    return steps


#: A signer only the caller can name, as every suggested command shows it.
_SIGNER_PLACEHOLDER = "'<SIGNER_ID>'"
#: A signer who must not be the proposal's author (independent approval).
_INDEPENDENT_SIGNER_PLACEHOLDER = "'<INDEPENDENT_REVIEWER>'"


@proposal_group.command("activate")
@click.argument("proposal_id")
@brief_option
@full_ids_option
@json_option
@handle_errors
def activate_proposal(proposal_id: str, output_brief: bool, output_json: bool) -> None:
    """Settle a candidate nothing activated yet; the daemon delivers the floor.

    That is one whose approval was held (`proposal approve --hold`), one that
    needs no approval, or one another signer completed without activating.

    Activation is a daemon act and writes nothing locally. A workspace the local
    daemon serves gets its floor from the daemon's floor-refresh trigger; other
    setups pull it with `cruxible floor export`. Read exactly what was accepted
    with `cruxible get` at the receipt's coordinate; `cruxible next` reports any
    projection block the change left stale.
    """

    def _activate_with_scoped_workspace(
        client: CruxibleClient, instance_id: str
    ) -> contracts.ProposalActivationResult:
        from cruxible_client.contracts.errors import ProposalStale

        resolved = client.resolve_proposal_selector(instance_id, proposal_id).proposal_id
        try:
            return client.activate_proposal(instance_id, resolved)
        except ProposalStale as exc:
            if (
                exc.reason != "cruxible.repin.workspace_observation_required"
                or not exc.required_workspace_sources
            ):
                raise
            from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
            from cruxible_core.cli.commands.read_commands import _local_workspace_root

            ws = _local_workspace_root().workspace_root or Path.cwd().resolve()
            observed, _scanned = observe_next_workspace_with_coverage(
                client,
                instance_id,
                ws,
                only_source_ids=frozenset(exc.required_workspace_sources),
            )
            return client.activate_proposal(
                instance_id,
                resolved,
                workspace_observation=observed,
            )

    result = _server_call(
        _activate_with_scoped_workspace,
        command_name="cruxible proposal activate",
    )
    if output_brief:
        _emit_brief(
            outcome=result.status,
            ids={
                "proposal": result.proposal_id,
                "coordinate": (
                    None
                    if result.accepted_coordinate is None
                    else result.accepted_coordinate.git_oid
                ),
            },
            next_command="cruxible next --brief",
        )
        return
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    if isinstance(result, contracts.ProposalRecompiled):
        _echo_recompiled_proposal(result)
        return
    _echo_activation(result)


def _echo_activation(result: contracts.ActivationReceipt) -> None:
    if result.readmits is not None:
        echo_human(
            _replaces_line(result.proposal_id, result.readmits),
            digests=(result.proposal_id, result.readmits),
        )
    if result.status == "accepted" and result.accepted_coordinate is not None:
        click.echo(f"accepted ({result.accepted_coordinate.git_oid[:12]}) by {result.activated_by}")
        click.echo("next: cruxible next")
    else:
        click.echo(
            f"not accepted ({result.status}): accepted state moved after this proposal was checked"
        )
        click.echo(f"next: cruxible proposal readmit {_short_proposal_id(result.proposal_id)}")


@playbill_group.command("whoami")
@json_option
@handle_errors
def whoami(output_json: bool) -> None:
    """Explain the transport-derived actor, permission mode, and principal status."""

    result = _server_call(
        lambda client, instance_id: client.whoami(instance_id),
        command_name="cruxible whoami",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    click.echo(f"Actor: {result.actor_id or 'none (this credential acts as no principal)'}")
    if result.actor_id_source == "runtime_credential":
        click.echo(
            f"Actor ID is the principal this bearer credential is bound to "
            f"(credential: {result.credential_label})"
        )
    elif result.actor_id_source == "unbound_credential":
        click.echo(
            f"Bearer credential {result.credential_label} is bound to no principal: it keeps "
            "its transport authority but cannot author"
        )
    elif result.actor_id_source == "principal_claim":
        click.echo("Actor ID comes from the configured principal ID (CRUXIBLE_PRINCIPAL_ID)")
    else:
        click.echo("Actor ID comes from the local operator identity (no principal configured)")
    if not result.authenticated:
        click.echo(
            "Identity is a claim, not authentication: daemon auth is off, so every "
            "process of this OS user is equally trusted."
        )
    click.echo(f"Credential permission mode: {result.credential_permission_mode}")
    click.echo(f"Principal registration: {result.principal_registration_status or 'none'}")
    click.echo(f"Active principals: {', '.join(result.active_principal_ids) or 'none'}")
    if result.authoring_refusal is None:
        click.echo("Can author: yes")
    else:
        refusal = result.authoring_refusal
        click.echo(f"Can author: no ({refusal.code})")
        click.echo(f"  Why: {refusal.detail}")
    click.echo(f"Coordinate: {result.coordinate.git_oid}")


@playbill_group.group("files")
def files_group() -> None:
    """Compile catalogued workspace files into exact-byte Document proposals."""


def _file_options(function: Callable[..., Any]) -> Callable[..., Any]:
    function = click.option(
        "--root",
        "repository_root",
        default=None,
        help="Workspace root the catalog's locators resolve against (default: this worktree).",
    )(function)
    function = click.option(
        "--local-catalog",
        default=None,
        help="A local overlay catalog (default: .cruxible/files.local.yaml when present).",
    )(function)
    function = click.option(
        "--root-alias",
        multiple=True,
        help="NAME=PATH for a local catalog entry's root_alias (repeatable).",
    )(function)
    return click.option(
        "--catalog",
        "portable_catalog",
        default=None,
        help="The portable catalog (default: the workspace's .cruxible/files.yaml).",
    )(function)


def _file_catalog_and_root(
    portable_catalog: str | None, local_catalog: str | None, repository_root: str | None
) -> tuple[FileCatalog, Path]:
    """The catalog the other commands use, discovered the same way unless named."""
    _ensure("WorkspaceFiles")

    if repository_root is not None:
        root = Path(repository_root).expanduser().resolve()
    else:
        resolution = _local_workspace_root()
        _emit_git_workspace_note(resolution)
        root = resolution.workspace_root or Path.cwd().resolve()
    if portable_catalog is not None:
        return _catalog(portable_catalog, local_catalog), root
    if local_catalog is not None:
        raise click.UsageError("--local-catalog needs --catalog; omit both to discover them")
    return WorkspaceFiles(root).catalog, root


@files_group.command("compile")
@_file_options
@click.option(
    "--output",
    required=True,
    type=click.Path(dir_okay=False),
    help="Where to write the bundle (refuses an existing file).",
)
@json_option
@handle_errors
def compile_files(
    portable_catalog: str | None,
    local_catalog: str | None,
    root_alias: tuple[str, ...],
    repository_root: str | None,
    output: str,
    output_json: bool,
) -> None:
    """Freeze every catalogued Document's exact bytes into a bundle for files propose.

    Each entry that declares a Document compiles to its next revision against
    the accepted head; evidence-only entries compile to nothing. Writes only
    the local bundle file.
    """

    catalog, root = _file_catalog_and_root(portable_catalog, local_catalog, repository_root)
    bundle = _server_call(
        lambda client, instance_id: _compile_remote_context(
            client,
            instance_id,
            catalog=catalog,
            repository_root=root,
            aliases=_root_aliases(root_alias),
        ),
        command_name="cruxible files compile",
    )
    _write_bundle(output, bundle)
    if output_json:
        _emit_json(bundle.manifest.model_dump(mode="json"))
    else:
        click.echo(f"Compiled {bundle.manifest.compilation_digest} -> {output}")


@files_group.command("check")
@_file_options
@json_option
@handle_errors
def check_files(
    portable_catalog: str | None,
    local_catalog: str | None,
    root_alias: tuple[str, ...],
    repository_root: str | None,
    output_json: bool,
) -> None:
    """Compare each catalogued Document's file with accepted and pending state; writes nothing.

    Each file reads aligned, modified, ahead, pending, behind, diverged or
    untracked.
    """

    catalog, root = _file_catalog_and_root(portable_catalog, local_catalog, repository_root)

    def call(client: CruxibleClient, instance_id: str) -> contracts.FileCheckResult:
        bundle = _compile_remote_context(
            client,
            instance_id,
            catalog=catalog,
            repository_root=root,
            aliases=_root_aliases(root_alias),
        )
        return client.check_file_bundle(instance_id, bundle=bundle.model_dump(mode="json"))

    result = _server_call(call, command_name="cruxible files check")
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    for alignment in result.alignments:
        click.echo(f"{alignment.get('name')}: {alignment.get('state')}")
    if not result.alignments:
        click.echo("No catalogued Documents to check.")


@files_group.command("propose")
@click.option(
    "--bundle",
    "bundle_path",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="A bundle files compile wrote (default: compile the workspace catalog now).",
)
@click.option(
    "--file",
    "file",
    required=True,
    help="The catalog file name or workspace path to propose.",
)
@click.option("--name", "proposal_name", required=True, help="The proposal's name.")
@click.option("--no-accept", is_flag=True, help="Propose only; do not land the change.")
@_file_options
@change_control_options
@json_option
@handle_errors
def propose_files(
    bundle_path: str | None,
    file: str,
    proposal_name: str,
    no_accept: bool,
    portable_catalog: str | None,
    local_catalog: str | None,
    root_alias: tuple[str, ...],
    repository_root: str | None,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Propose one catalogued file as its Document's next revision.

    Without --bundle the workspace catalog is compiled first, exactly as
    files compile does; with it, the frozen bundle is proposed as written.
    An ordinary Document proposal that lands when policy and your tier allow
    (--no-accept keeps the proposal); one that needs an approver waits for
    them. The compilation it came from is recorded with it.
    """
    _ensure("FileCompilationBundle")
    from cruxible_client.authoring.files import resolve_propose_file

    if bundle_path is not None and (
        portable_catalog or local_catalog or root_alias or repository_root
    ):
        raise click.UsageError("a --bundle is proposed as written; it takes no catalog options")
    frozen = None if bundle_path is None else _read_model(bundle_path, FileCompilationBundle)
    catalog_and_root = (
        None
        if frozen is not None
        else _file_catalog_and_root(portable_catalog, local_catalog, repository_root)
    )
    resolved_target: list[str] = []

    def call(client: CruxibleClient, instance_id: str) -> contracts.ProposalInspection:
        bundle = frozen
        catalog: FileCatalog | None = None
        root: Path | None = None
        aliases: dict[str, Path] = {}
        if bundle is None:
            assert catalog_and_root is not None
            catalog, root = catalog_and_root
            aliases = _root_aliases(root_alias)
            bundle = _compile_remote_context(
                client,
                instance_id,
                catalog=catalog,
                repository_root=root,
                aliases=aliases,
            )
        target = resolve_propose_file(
            file,
            bundle=bundle,
            catalog=catalog,
            repository_root=root,
            aliases=aliases,
            client=client,
            instance_id=instance_id,
        )
        resolved_target.append(target)
        return client.propose_file_bundle(
            instance_id,
            bundle=bundle.model_dump(mode="json"),
            file=target,
            proposal_name=proposal_name,
            dry_run=dry_run,
            at=at,
            accept="never" if no_accept else "if_allowed",
        )

    result = _server_call(call, command_name="cruxible files propose")
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    admission = result.proposal.get("admission")
    proposal_id = admission.get("proposal_id") if isinstance(admission, dict) else None
    shown_file = resolved_target[0] if resolved_target else file
    click.echo(f"{shown_file}: {result.status}")
    if proposal_id:
        click.echo(f"Proposal: {proposal_id}")
    _echo_landing(result.outcome)
    echo_preview_next(result.status, result.accepted_coordinate)


def _make_principal_list_command() -> click.Command:
    from cruxible_client.contracts._read_limits import ORIENT_DEFAULT_LIMIT, ORIENT_MAX_LIMIT

    @click.command("list")
    @click.option(
        "--limit",
        type=click.IntRange(1, ORIENT_MAX_LIMIT),
        default=ORIENT_DEFAULT_LIMIT,
        show_default=True,
    )
    @click.option("--cursor", default=None, help="next_cursor from the previous page.")
    @click.option(
        "--at",
        "at_oid",
        default=None,
        help=(
            "An accepted generation's Git OID, a unique 12+ hex prefix, or its number "
            "(all digits, 11 or fewer, is always a generation number)."
        ),
    )
    @click.option("--evaluation-time", default=None, help="Explicit ISO-8601 evaluation time.")
    @full_ids_option
    @json_option
    @handle_errors
    def list_principals(
        limit: int,
        cursor: str | None,
        at_oid: str | None,
        evaluation_time: str | None,
        output_json: bool,
    ) -> None:
        """List governed principals (same data as `cruxible orient --section principals`)."""

        result = _server_call(
            lambda client, instance_id: client.orient(
                instance_id,
                section="principals",
                limit=limit,
                cursor=cursor,
                at=at_oid,
                evaluation_time=evaluation_time,
                surface="cli",
                full_ids=full_ids_requested(),
            ),
            command_name="cruxible orient",
        )
        if output_json:
            _emit_json(result.model_dump(mode="json"))
            return
        principals = result.principals or ()
        if not principals:
            click.echo("(no principals)")
        else:
            click.echo("PRINCIPAL_ID  KIND  STATUS  PUBLIC_KEY")
            full = full_ids_requested()
            for record in principals:
                key_shown = record.public_key if full else record.public_key[:12]
                click.echo(f"{record.principal_id}  {record.kind}  {record.status}  {key_shown}")
        echo_human(f"Coordinate: {result.coordinate.git_oid}")
        _echo_list_continuation(result.next_cursor)

    return list_principals


@playbill_group.group(
    "principal",
    cls=_HintedGroup,
    command_aliases={"list": _make_principal_list_command},
)
def principal_group() -> None:
    """Govern ordinary/recovery public keys (`list` delegates to `orient --section principals`)."""


@principal_group.command("add")
@click.argument("principal_id")
@click.option(
    "--kind",
    type=click.Choice(("ordinary", "recovery")),
    default="ordinary",
    show_default=True,
    help="Closed principal kind; daemon is instance-owned.",
)
@click.option(
    "--algorithm",
    type=click.Choice(("ed25519-v1", "webauthn-es256-v1")),
    default="ed25519-v1",
    show_default=True,
    help="Signature algorithm for the new principal.",
)
@click.option(
    "--key-dir",
    default=None,
    help=(
        "New Ed25519 principal's custody directory: receives its key and its cruxible.env "
        "settings. Required for ed25519-v1; forbidden for webauthn-es256-v1."
    ),
)
@click.option(
    "--public-key",
    "public_key_hex",
    default=None,
    help="Uncompressed 65-byte P-256 public key hex (required for webauthn-es256-v1).",
)
@click.option(
    "--rp-id",
    default=None,
    help="Pinned WebAuthn relying-party DNS hostname (required for webauthn-es256-v1).",
)
@click.option(
    "--origin",
    default=None,
    help="Pinned WebAuthn canonical origin (required for webauthn-es256-v1).",
)
@click.option(
    "--credential-id",
    default=None,
    help="Pinned WebAuthn unpadded base64url credential ID (required for webauthn-es256-v1).",
)
@click.option(
    "--no-user-verification",
    is_flag=True,
    default=False,
    help="Allow WebAuthn assertions without the UV flag (webauthn-es256-v1 only).",
)
@click.option(
    "--name", "proposal_name", default=None, help="Proposal name (default: add-PRINCIPAL_ID)."
)
@click.option(
    "--signer-key",
    default=None,
    envvar=PRINCIPAL_KEY_ENV,
    type=click.Path(dir_okay=False),
    help=(
        "Your own private key (also CRUXIBLE_PRINCIPAL_KEY). Approves and activates the "
        "registration in the same command; without it the registration is only proposed."
    ),
)
@click.option(
    "--mode",
    "permission_mode",
    type=click.Choice(("read_only", "governed_write", "graph_write", "admin")),
    default="governed_write",
    show_default=True,
    help=(
        "Tier of the bearer credential minted for the new principal when the daemon runs "
        "with auth. governed_write proposes and authors but cannot approve or activate."
    ),
)
@change_control_options
@json_option
@handle_errors
def add_principal(
    principal_id: str,
    kind: str,
    algorithm: str,
    key_dir: str | None,
    public_key_hex: str | None,
    rp_id: str | None,
    origin: str | None,
    credential_id: str | None,
    no_user_verification: bool,
    proposal_name: str | None,
    signer_key: str | None,
    permission_mode: str,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Set up one principal (Ed25519 key or WebAuthn passkey).

    For `ed25519-v1`, generates the principal's key in `--key-dir`, proposes its
    registration, and with `--signer-key` approves, activates, and mints its
    credential into `DIR/cruxible.env`. For `webauthn-es256-v1`, registers a
    hardware/passkey public key pinned to `--rp-id`, `--origin`, and
    `--credential-id` with zero private key custody on the CLI or daemon.
    `--dry-run` evaluates the registration and writes nothing.
    """
    _ensure(
        "PrincipalKind",
        "adopt_client_principal_key",
        "canonical_proposal_ref_name",
        "generate_client_principal_key",
        "principal_records",
        "require_authoring_compatibility",
        "sign_runtime_credential_mint",
        "validate_client_principal_key_target",
        "write_principal_settings",
    )

    principal_kind = cast(PrincipalKind, kind)
    try:
        ref_name = canonical_proposal_ref_name(proposal_name or f"add-{principal_id}")
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--name") from exc

    if algorithm == "webauthn-es256-v1":
        if key_dir is not None:
            raise click.UsageError(
                "--key-dir is not used with --algorithm webauthn-es256-v1; "
                "passkey private keys stay on the user's authenticator"
            )
        missing_opts = [
            flag
            for flag, value in (
                ("--public-key", public_key_hex),
                ("--rp-id", rp_id),
                ("--origin", origin),
                ("--credential-id", credential_id),
            )
            if not value
        ]
        if missing_opts:
            raise click.UsageError(
                f"--algorithm webauthn-es256-v1 requires {', '.join(missing_opts)}"
            )
        from cruxible_client.contracts.types import PrincipalRecord
        from cruxible_client.contracts.webauthn import WebAuthnCredentialBinding

        assert public_key_hex is not None
        assert rp_id is not None
        assert origin is not None
        assert credential_id is not None
        try:
            webauthn_record = PrincipalRecord(
                principal_id=principal_id,
                algorithm="webauthn-es256-v1",
                public_key=public_key_hex,
                kind=principal_kind,
                webauthn=WebAuthnCredentialBinding(
                    rp_id=rp_id,
                    origin=origin,
                    credential_id=credential_id,
                    require_user_verification=not no_user_verification,
                ),
            )
        except Exception as exc:
            raise click.ClickException(str(exc)) from exc

        def _call_webauthn(
            client: CruxibleClient, instance_id: str
        ) -> contracts.ProposalInspection:
            require_authoring_compatibility(client)
            return client.propose_principal_change(
                instance_id,
                principal=webauthn_record.model_dump(mode="json"),
                proposal_name=ref_name,
                dry_run=dry_run,
                at=at,
            )

        webauthn_result = _server_call(_call_webauthn, command_name="cruxible principal add")
        if output_json:
            _emit_json(webauthn_result.model_dump(mode="json"))
        elif dry_run:
            _emit_principal_preview(webauthn_result, output_json=False)
        else:
            _echo_proposal(webauthn_result, webauthn_result.lint, principal_change=True)
        return

    if (
        any(value is not None for value in (public_key_hex, rp_id, origin, credential_id))
        or no_user_verification
    ):
        raise click.UsageError(
            "--public-key, --rp-id, --origin, --credential-id, and --no-user-verification "
            "require --algorithm webauthn-es256-v1"
        )
    if key_dir is None:
        raise click.UsageError("--key-dir is required for --algorithm ed25519-v1")
    custody = Path(key_dir).expanduser()
    signer_key_path = None if signer_key is None else Path(signer_key).expanduser()
    mode = cast(contracts.RuntimeCredentialPermissionMode, permission_mode)
    if dry_run:
        preview = _preview_principal_change(
            principal_id=principal_id,
            kind=principal_kind,
            key_dir=custody,
            proposal_name=ref_name,
            at=at,
            refuse_existing=True,
            signer_key_path=signer_key_path,
        )
        _emit_principal_preview(preview, output_json=output_json)
        return

    def call(client: CruxibleClient, instance_id: str) -> _PrincipalAddOutcome:
        existing = principal_records(client, instance_id)
        if any(item.principal_id == principal_id for item in existing):
            raise click.ClickException(f"Cruxible principal already exists: {principal_id}")
        require_authoring_compatibility(client)
        identity: contracts.WhoAmI | None = None
        if signer_key_path is not None:
            identity = client.whoami(instance_id)
            _preflight_principal_signer_key(
                existing=existing,
                signer_id=identity.actor_id,
                private_key_path=signer_key_path,
            )
        custody_existed = custody.exists()
        forbidden = _custody_forbidden_roots()
        validate_client_principal_key_target(
            custody,
            principal_id=principal_id,
            kind=principal_kind,
            forbidden_roots=forbidden,
        )
        material, proposed = _principal_add_locked_custody_and_proposal(
            client,
            instance_id,
            custody=custody,
            custody_existed=custody_existed,
            principal_id=principal_id,
            principal_kind=principal_kind,
            forbidden=forbidden,
            ref_name=ref_name,
            dry_run=dry_run,
            at=at,
        )
        outcome = _PrincipalAddOutcome(
            instance_id=instance_id,
            material=material,
            proposal=proposed,
            proposal_id=_admitted_proposal_id(proposed),
        )
        if signer_key_path is None or outcome.proposal_id is None:
            return outcome
        if identity is None:
            identity = client.whoami(instance_id)
        if identity.actor_id is None:
            return outcome
        outcome.signer_id = identity.actor_id
        approval = _approve_with_key(
            client,
            instance_id,
            outcome.proposal_id,
            signer_id=identity.actor_id,
            private_key_path=signer_key_path,
        )
        # The actor's own signature completes a lifecycle candidate, so the
        # approval activates it unless more approvals are required.
        outcome.approval = approval if isinstance(approval, contracts.ApprovalReceipt) else None
        outcome.activated = (
            isinstance(approval, contracts.ApprovalReceipt)
            and approval.activation is not None
            and approval.activation.status == "accepted"
        )
        if outcome.activated and identity.authenticated and principal_kind == "ordinary":
            minted = client.create_runtime_credential(
                instance_id,
                principal_id=principal_id,
                permission_mode=mode,
                principal_proof=sign_runtime_credential_mint(
                    instance_id=instance_id,
                    principal_id=principal_id,
                    permission_mode=mode,
                    label=principal_id,
                    private_key_path=material.private_key_path,
                    forbidden_roots=_custody_forbidden_roots(),
                ),
            )
            outcome.credential = minted
        return outcome

    outcome = _server_call(call, command_name="cruxible principal add")
    token = None if outcome.credential is None else outcome.credential.token
    settings = write_principal_settings(
        custody,
        ctx_obj=_root_ctx_obj(),
        instance_id=outcome.instance_id,
        principal_id=principal_id,
        private_key_path=outcome.material.private_key_path,
        token=token,
        written_by="cruxible principal add",
    )
    # Known to this CLI's context, not acted as: `context use --principal` switches.
    _remember_principal_settings(outcome.instance_id, principal_id, settings, activate=False)
    next_steps = _principal_add_next_steps(outcome, principal_id, custody, permission_mode)
    if output_json:
        _emit_json(
            {
                "principal_id": principal_id,
                "status": "active" if outcome.activated else "proposed",
                "proposal_id": outcome.proposal_id,
                "private_key_path": str(outcome.material.private_key_path),
                "settings_path": str(settings),
                "credential": (
                    None
                    if outcome.credential is None
                    else outcome.credential.credential.model_dump(mode="json")
                ),
                "next_steps": next_steps,
                "proposal": outcome.proposal.model_dump(mode="json"),
            }
        )
        return
    state = "registered and active" if outcome.activated else "proposed, not yet active"
    click.echo(f"Principal {principal_id}: {state}")
    if outcome.proposal_id is not None:
        click.echo(f"Proposal: {outcome.proposal_id}")
    click.echo(f"Private key retained locally at: {outcome.material.private_key_path}")
    if outcome.credential is not None:
        credential = outcome.credential.credential
        click.echo(
            f"Bearer credential: {credential.credential_id} ({credential.permission_mode}), "
            "written to the settings file, not printed"
        )
    click.echo(f"Settings: {settings}")
    click.echo(f"The agent loads them with: set -a; . {settings}; set +a")
    for step in next_steps:
        click.echo(f"Next: {step}")


@dataclass
class _PrincipalAddOutcome:
    instance_id: str
    material: GeneratedKeyMaterial
    proposal: contracts.ProposalInspection
    proposal_id: str | None
    signer_id: str | None = None
    activated: bool = False
    credential: contracts.RuntimeCredentialResult | None = None
    approval: contracts.ApprovalReceipt | None = None


def _admitted_proposal_id(proposed: contracts.ProposalInspection) -> str | None:
    admission = proposed.proposal.get("admission")
    if isinstance(admission, Mapping) and isinstance(admission.get("proposal_id"), str):
        return str(admission["proposal_id"])
    return None


def _preflight_principal_signer_key(
    *,
    existing: Sequence[PrincipalRecord],
    signer_id: str | None,
    private_key_path: Path,
) -> None:
    """Validate --signer-key custody and principal match before creating keys or proposals."""

    from cruxible_client.contracts.errors import SigningKeyError

    _ensure("LocalEd25519ApprovalSigner")
    if signer_id is None:
        raise SigningKeyError(
            "cannot sign with --signer-key without an active caller principal; "
            "pass --as <principal> or set CRUXIBLE_PRINCIPAL "
            "(or omit --signer-key to propose without signing)"
        )
    if not private_key_path.is_symlink() and not private_key_path.exists():
        raise SigningKeyError(f"signer key does not exist: {private_key_path}")
    forbidden = _custody_forbidden_roots()
    record = next((item for item in existing if item.principal_id == signer_id), None)
    if record is None:
        raise SigningKeyError(f"signing principal {signer_id!r} is not registered on this instance")
    if record.status != "active":
        raise SigningKeyError(
            f"signing principal {signer_id!r} is {record.status} and cannot sign approvals"
        )
    LocalEd25519ApprovalSigner.open(
        signer_id=signer_id,
        private_key_path=private_key_path,
        expected_public_key=record.public_key,
        forbidden_roots=forbidden,
    )


def _is_definite_non_admission_error(exc: BaseException) -> bool:
    """True only when the daemon definitely rejected the request without admitting a proposal."""

    from cruxible_client.errors import (
        AuthenticationError,
        ConfigError,
        CoreError,
        DataValidationError,
        InstanceNotFoundError,
        InstanceScopeError,
        PermissionDeniedError,
        ServerUnreachableError,
    )
    from cruxible_client.transport._http_types import IncompatibleDaemonVersion

    if isinstance(exc, ServerUnreachableError):
        return False
    if isinstance(
        exc,
        (
            ConfigError,
            DataValidationError,
            PermissionDeniedError,
            AuthenticationError,
            InstanceScopeError,
            InstanceNotFoundError,
            IncompatibleDaemonVersion,
        ),
    ):
        return True
    if isinstance(exc, CoreError):
        status = getattr(exc, "http_status", None)
        return isinstance(status, int) and 400 <= status < 500
    return False


def _principal_add_lock_path(custody: Path, principal_id: str) -> Path:
    return custody / f".principal-add-{principal_id}.lock"


@contextmanager
def _principal_add_custody_lock(custody: Path, principal_id: str) -> Iterator[tuple[Path, int]]:
    """Serialize principal-add custody creation and reconciliation per target.

    Yields ``(lock_path, dir_fd)`` with ``dir_fd`` held open on the verified
    custody directory for the full duration of key creation, submission,
    rollback, and marker updates.
    """

    import fcntl

    from cruxible_client.contracts.errors import SigningKeyError
    from cruxible_core.governance.keys import _secure_directory

    lock_path = _principal_add_lock_path(custody, principal_id)
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    lock_flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    symlink_errnos = {errno.ELOOP, getattr(errno, "EMLINK", errno.ELOOP)}
    fd = -1
    held_dir_fd = -1
    try:
        while True:
            _secure_directory(custody)
            try:
                dir_fd = os.open(custody, dir_flags)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise SigningKeyError(f"key directory is not a real directory: {custody}") from exc
            try:
                try:
                    fd = os.open(lock_path.name, lock_flags, 0o600, dir_fd=dir_fd)
                except OSError as exc:
                    if exc.errno in symlink_errnos:
                        raise SigningKeyError(
                            f"principal custody lock is a symbolic link: {lock_path}"
                        ) from exc
                    if exc.errno == errno.ENOENT:
                        continue
                    raise
            finally:
                os.close(dir_fd)
            try:
                st_fd = os.fstat(fd)
                if not stat.S_ISREG(st_fd.st_mode):
                    raise SigningKeyError(
                        f"principal custody lock is not a regular file: {lock_path}"
                    )
                os.fchmod(fd, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    verify_dir_fd = os.open(custody, dir_flags)
                except FileNotFoundError:
                    os.close(fd)
                    fd = -1
                    continue
                except OSError as exc:
                    raise SigningKeyError(
                        f"key directory is not a real directory: {custody}"
                    ) from exc
                try:
                    st_dir = os.fstat(verify_dir_fd)
                    if not stat.S_ISDIR(st_dir.st_mode) or stat.S_IMODE(st_dir.st_mode) & 0o077:
                        os.close(verify_dir_fd)
                        os.close(fd)
                        fd = -1
                        raise SigningKeyError(f"key directory is not a secure directory: {custody}")
                    st_path = os.lstat(lock_path.name, dir_fd=verify_dir_fd)
                except FileNotFoundError:
                    os.close(verify_dir_fd)
                    os.close(fd)
                    fd = -1
                    continue
                if stat.S_ISLNK(st_path.st_mode):
                    os.close(verify_dir_fd)
                    raise SigningKeyError(f"principal custody lock is a symbolic link: {lock_path}")
                if st_path.st_ino != st_fd.st_ino or st_path.st_dev != st_fd.st_dev:
                    os.close(verify_dir_fd)
                    os.close(fd)
                    fd = -1
                    continue
                held_dir_fd = verify_dir_fd
                break
            except BaseException:
                if fd >= 0:
                    os.close(fd)
                    fd = -1
                raise
        yield lock_path, held_dir_fd
    finally:
        if fd >= 0:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)
        if held_dir_fd >= 0:
            os.close(held_dir_fd)


def _remove_lock_and_empty_custody_dir(
    custody: Path, lock_path: Path | None, *, dir_fd: int | None = None
) -> None:
    if dir_fd is None:
        if custody.is_symlink():
            return
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            opened_fd = os.open(custody, dir_flags)
        except OSError:
            return
        try:
            _remove_lock_and_empty_custody_dir(custody, lock_path, dir_fd=opened_fd)
        finally:
            os.close(opened_fd)
        return
    try:
        st_held = os.fstat(dir_fd)
        if lock_path is not None:
            names = os.listdir(dir_fd)
            if names == [lock_path.name]:
                st = os.lstat(lock_path.name, dir_fd=dir_fd)
                if stat.S_ISREG(st.st_mode):
                    os.unlink(lock_path.name, dir_fd=dir_fd)
        st_path = os.lstat(custody)
        if st_path.st_ino == st_held.st_ino and st_path.st_dev == st_held.st_dev:
            custody.rmdir()
    except OSError:
        pass


def _principal_add_locked_custody_and_proposal(
    client: CruxibleClient,
    instance_id: str,
    *,
    custody: Path,
    custody_existed: bool,
    principal_id: str,
    principal_kind: PrincipalKind,
    forbidden: tuple[Path, ...],
    ref_name: str,
    dry_run: bool | None,
    at: str | None,
) -> tuple[GeneratedKeyMaterial, contracts.ProposalInspection]:
    """Serialize custody creation, adoption, marker checks, and proposal submission."""

    _ensure("adopt_client_principal_key", "generate_client_principal_key")
    from cruxible_client.contracts.errors import SigningKeyError
    from cruxible_core.governance.keys import _exists_or_symlink_at

    private_name = f"{principal_id}.ed25519"
    public_name = f"{principal_id}.ed25519.pub"
    with _principal_add_custody_lock(custody, principal_id) as (lock_path, dir_fd):
        if _exists_or_symlink_at(dir_fd, private_name) or _exists_or_symlink_at(
            dir_fd, public_name
        ):
            material = adopt_client_principal_key(
                custody,
                principal_id=principal_id,
                kind=principal_kind,
                forbidden_roots=forbidden,
                dir_fd=dir_fd,
            )
            matched = _reconcile_existing_principal_proposal(
                client,
                instance_id,
                principal_id=principal_id,
                kind=principal_kind,
                public_key=material.principal.public_key,
            )
            if matched is not None:
                proposed = matched
                _clear_principal_add_pending_marker(custody, principal_id, dir_fd=dir_fd)
            elif _matches_principal_add_pending_marker(
                custody,
                instance_id=instance_id,
                principal_id=principal_id,
                kind=principal_kind,
                public_key=material.principal.public_key,
                dir_fd=dir_fd,
            ):
                proposed = _submit_principal_add_with_custody(
                    client,
                    instance_id,
                    custody=custody,
                    custody_existed=custody_existed,
                    material=material,
                    ref_name=ref_name,
                    dry_run=dry_run,
                    at=at,
                    created_filenames=(),
                    lock_path=lock_path,
                    dir_fd=dir_fd,
                )
                _clear_principal_add_pending_marker(custody, principal_id, dir_fd=dir_fd)
            else:
                raise SigningKeyError(
                    f"refusing to overwrite existing key material for {principal_id}; "
                    f"no open proposal matches {material.private_key_path}"
                )
            return material, proposed

        material = generate_client_principal_key(
            custody,
            principal_id=principal_id,
            kind=principal_kind,
            forbidden_roots=forbidden,
            dir_fd=dir_fd,
        )
        created_identities = {
            name: (dev, ino) for name, dev, ino in material.created_file_identities
        }
        proposed = _submit_principal_add_with_custody(
            client,
            instance_id,
            custody=custody,
            custody_existed=custody_existed,
            material=material,
            ref_name=ref_name,
            dry_run=dry_run,
            at=at,
            created_filenames=(material.private_key_path.name, material.public_key_path.name),
            created_identities=created_identities,
            lock_path=lock_path,
            dir_fd=dir_fd,
        )
        _clear_principal_add_pending_marker(custody, principal_id, dir_fd=dir_fd)
        return material, proposed


def _principal_add_pending_marker(custody: Path, principal_id: str) -> Path:
    return custody / f".pending-add-{principal_id}.json"


def _write_principal_add_pending_marker(
    custody: Path,
    *,
    instance_id: str,
    principal_id: str,
    kind: PrincipalKind,
    public_key: str,
    dir_fd: int | None = None,
) -> None:
    from cruxible_client.contracts.errors import SigningKeyError

    marker = _principal_add_pending_marker(custody, principal_id)
    if dir_fd is None:
        if custody.is_symlink():
            raise SigningKeyError(f"key directory is not a real directory: {custody}")
        if marker.is_symlink():
            raise SigningKeyError(f"refusing to write pending marker to symbolic link: {marker}")
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            opened_fd = os.open(custody, dir_flags)
        except OSError as exc:
            raise SigningKeyError(f"key directory is not a real directory: {custody}") from exc
        try:
            _write_principal_add_pending_marker(
                custody,
                instance_id=instance_id,
                principal_id=principal_id,
                kind=kind,
                public_key=public_key,
                dir_fd=opened_fd,
            )
        finally:
            os.close(opened_fd)
        return
    payload = json.dumps(
        {
            "instance_id": instance_id,
            "principal_id": principal_id,
            "kind": kind,
            "public_key": public_key,
        },
        sort_keys=True,
    ).encode("utf-8")
    tmp_name = f".pending-add-{principal_id}.tmp-{os.getpid()}-{secrets.token_hex(8)}"
    tmp_created = False
    try:
        try:
            existing = os.lstat(marker.name, dir_fd=dir_fd)
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if stat.S_ISLNK(existing.st_mode):
                raise SigningKeyError(
                    f"refusing to write pending marker to symbolic link: {marker}"
                )
            if not stat.S_ISREG(existing.st_mode):
                raise SigningKeyError(f"pending marker is not a regular file: {marker}")
        tmp_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp_name, tmp_flags, 0o600, dir_fd=dir_fd)
        tmp_created = True
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            current = os.lstat(marker.name, dir_fd=dir_fd)
        except FileNotFoundError:
            current = None
        if current is not None:
            if stat.S_ISLNK(current.st_mode):
                raise SigningKeyError(
                    f"refusing to write pending marker to symbolic link: {marker}"
                )
            if not stat.S_ISREG(current.st_mode):
                raise SigningKeyError(f"pending marker is not a regular file: {marker}")
        os.replace(tmp_name, marker.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        tmp_created = False
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
    except BaseException:
        if tmp_created:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
        raise


def _clear_principal_add_pending_marker(
    custody: Path, principal_id: str, *, dir_fd: int | None = None
) -> None:
    marker = _principal_add_pending_marker(custody, principal_id)
    if dir_fd is None:
        if custody.is_symlink() or marker.is_symlink():
            return
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            opened_fd = os.open(custody, dir_flags)
        except OSError:
            return
        try:
            _clear_principal_add_pending_marker(custody, principal_id, dir_fd=opened_fd)
        finally:
            os.close(opened_fd)
        return
    try:
        try:
            st = os.lstat(marker.name, dir_fd=dir_fd)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(st.st_mode):
            return
        os.unlink(marker.name, dir_fd=dir_fd)
    except OSError:
        pass


def _matches_principal_add_pending_marker(
    custody: Path,
    *,
    instance_id: str,
    principal_id: str,
    kind: PrincipalKind,
    public_key: str,
    dir_fd: int | None = None,
) -> bool:
    marker = _principal_add_pending_marker(custody, principal_id)
    if dir_fd is None:
        if custody.is_symlink() or marker.is_symlink():
            return False
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            opened_fd = os.open(custody, dir_flags)
        except OSError:
            return False
        try:
            return _matches_principal_add_pending_marker(
                custody,
                instance_id=instance_id,
                principal_id=principal_id,
                kind=kind,
                public_key=public_key,
                dir_fd=opened_fd,
            )
        finally:
            os.close(opened_fd)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(marker.name, file_flags, dir_fd=dir_fd)
    except OSError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read()
    finally:
        os.close(fd)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    return (
        isinstance(data, dict)
        and data.get("instance_id") == instance_id
        and data.get("principal_id") == principal_id
        and data.get("kind") == kind
        and data.get("public_key") == public_key
    )


def _reconcile_existing_principal_proposal(
    client: CruxibleClient,
    instance_id: str,
    *,
    principal_id: str,
    kind: PrincipalKind,
    public_key: str,
) -> contracts.ProposalInspection | None:
    """Find an open proposal matching ``(principal_id, kind, public_key)`` or refuse conflicts."""

    target_path = f"principals/{principal_id}.json"
    conflict_id: str | None = None
    for status in ("open", "awaiting_readmit"):
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            page = client.list_proposals(
                instance_id,
                status=status,
                cursor=cursor,
            )
            for entry in page.entries:
                if entry.verdict != "candidate":
                    continue
                review = client.review_proposal(
                    instance_id,
                    entry.proposal_id,
                    detail=True,
                    include_body=True,
                    include_blast_radius=False,
                    groups=False,
                )
                if not isinstance(review, contracts.ProposalReview):
                    continue
                for member in review.members:
                    if member.path != target_path:
                        continue
                    artifact = member.candidate_semantic_artifact
                    if not isinstance(artifact, Mapping):
                        continue
                    if (
                        artifact.get("principal_id") == principal_id
                        and artifact.get("kind") == kind
                        and artifact.get("public_key") == public_key
                    ):
                        return contracts.ProposalInspection(
                            proposal={
                                "admission": {
                                    "proposal_id": review.proposal_id,
                                    "target_ref": entry.target_ref,
                                    "actor_id": entry.actor_id,
                                    "admitted_at": entry.admitted_at,
                                },
                                "evaluation": {
                                    "verdict": "candidate",
                                    "candidate_digest": review.candidate_digest,
                                },
                                "candidate": review.candidate,
                            },
                            accepted_coordinate=review.settlement_base,
                        )
                    conflict_id = review.proposal_id
            if not page.truncated or not page.next_cursor or page.next_cursor in seen_cursors:
                break
            seen_cursors.add(page.next_cursor)
            cursor = page.next_cursor
    if conflict_id is not None:
        raise click.ClickException(
            f"an open proposal ({conflict_id}) already targets principal {principal_id!r} with a "
            "different public key or kind; inspect or withdraw it before retrying"
        )
    return None


def _submit_principal_add_with_custody(
    client: CruxibleClient,
    instance_id: str,
    *,
    custody: Path,
    custody_existed: bool,
    material: GeneratedKeyMaterial,
    ref_name: str,
    dry_run: bool | None,
    at: str | None,
    created_filenames: Sequence[str],
    created_identities: Mapping[str, tuple[int, int]] | None = None,
    lock_path: Path | None = None,
    dir_fd: int | None = None,
) -> contracts.ProposalInspection:
    """Submit a principal-add proposal, cleaning up ONLY this invocation's created files."""

    from cruxible_client.errors import CoreError

    try:
        return client.propose_principal_change(
            instance_id,
            principal=material.principal.model_dump(mode="json"),
            proposal_name=ref_name,
            dry_run=False if dry_run is False else None,
            at=at,
        )
    except Exception as exc:
        if _is_definite_non_admission_error(exc):
            if created_filenames:
                from cruxible_core.governance.keys import remove_client_principal_key_files

                removed = remove_client_principal_key_files(
                    custody,
                    created_filenames,
                    dir_fd=dir_fd,
                    expected_identities=created_identities,
                )
                if removed:
                    _clear_principal_add_pending_marker(
                        custody, material.principal.principal_id, dir_fd=dir_fd
                    )
                    if not custody_existed:
                        _remove_lock_and_empty_custody_dir(custody, lock_path, dir_fd=dir_fd)
            raise
        _write_principal_add_pending_marker(
            custody,
            instance_id=instance_id,
            principal_id=material.principal.principal_id,
            kind=material.principal.kind,
            public_key=material.principal.public_key,
            dir_fd=dir_fd,
        )
        raise CoreError(
            f"{exc}; key custody was retained at {material.private_key_path} because proposal "
            "admission could not be confirmed. Retry `cruxible principal add` with the same "
            "--key-dir to reconcile any admitted proposal by public key."
        ) from exc


def _approve_with_key(
    client: CruxibleClient,
    instance_id: str,
    proposal_id: str,
    *,
    signer_id: str,
    private_key_path: Path,
) -> contracts.ProposalApprovalResult:
    _ensure("ApprovalStatement", "LocalEd25519ApprovalSigner", "PrincipalRecord")
    challenge = client.prepare_approval(instance_id, proposal_id, signer_id=signer_id)
    principal = PrincipalRecord.model_validate(challenge.signer_principal)
    signer = LocalEd25519ApprovalSigner.open(
        signer_id=signer_id,
        private_key_path=private_key_path,
        expected_public_key=principal.public_key,
        forbidden_roots=_custody_forbidden_roots(),
    )
    attestation = signer.sign(ApprovalStatement.model_validate(challenge.statement))
    return client.submit_approval(
        instance_id, proposal_id, attestation=attestation.model_dump(mode="json")
    )


def _principal_add_next_steps(
    outcome: _PrincipalAddOutcome, principal_id: str, custody: Path, permission_mode: str
) -> list[str]:
    _ensure("PRINCIPAL_SETTINGS_FILE")
    if outcome.activated:
        return []
    if outcome.proposal_id is None:
        return [
            "the registration proposal was not admitted; inspect it with `cruxible proposal list`"
        ]
    signer = outcome.signer_id or _SIGNER_PLACEHOLDER
    steps = []
    approval = outcome.approval
    if approval is not None and approval.not_activated == "approvals_remaining":
        # Signed, but more signatures are required: activating now would refuse.
        steps.extend(_awaiting_approve_steps(approval))
    elif outcome.signer_id is None:
        steps.append(f"cruxible proposal approve {outcome.proposal_id} --signer-id {signer}")
        steps.append(f"cruxible proposal activate {outcome.proposal_id}")
    else:
        steps.append(f"cruxible proposal activate {outcome.proposal_id}")
    steps.append(
        f"with daemon auth on: cruxible credential mint --principal-id {principal_id} "
        f"--key-dir {custody} --mode {permission_mode} (writes the token into "
        f"{PRINCIPAL_SETTINGS_FILE})"
    )
    return steps


def _preview_principal_change(
    *,
    principal_id: str,
    kind: PrincipalKind | None,
    key_dir: Path,
    proposal_name: str,
    at: str | None,
    refuse_existing: bool,
    signer_key_path: Path | None = None,
) -> contracts.ProposalInspection:
    """Preview a principal change whose key would be generated: nothing is written.

    The record carries a throwaway in-memory public key; the change set, the
    principal-lifecycle law and the approval it needs are exactly the commit's.
    """
    _ensure("preview_client_principal", "principal_records")

    def call(client: CruxibleClient, instance_id: str) -> contracts.ProposalInspection:
        matches = principal_records(client, instance_id)
        target = next((item for item in matches if item.principal_id == principal_id), None)
        if refuse_existing and target is not None:
            raise click.ClickException(f"Cruxible principal already exists: {principal_id}")
        if not refuse_existing and target is None:
            raise click.ClickException(f"Unknown Cruxible principal: {principal_id}")
        if signer_key_path is not None:
            identity = client.whoami(instance_id)
            _preflight_principal_signer_key(
                existing=matches,
                signer_id=identity.actor_id,
                private_key_path=signer_key_path,
            )
        principal_kind = kind if target is None else target.kind
        assert principal_kind is not None
        record = preview_client_principal(
            key_dir,
            principal_id=principal_id,
            kind=principal_kind,
            forbidden_roots=_custody_forbidden_roots(),
        )
        return client.propose_principal_change(
            instance_id,
            principal=record.model_dump(mode="json"),
            proposal_name=proposal_name,
            dry_run=True,
            at=at,
        )

    return _server_call(call, command_name="cruxible principal change")


def _emit_principal_preview(preview: contracts.ProposalInspection, *, output_json: bool) -> None:
    if output_json:
        _emit_json(preview.model_dump(mode="json"))
        return
    click.echo(f"Principal change: {preview.status}; nothing was written")
    echo_preview_next(preview.status, preview.accepted_coordinate)


def _principal_successor(
    *,
    target_id: str,
    key_dir: str,
    proposal_name: str,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
    command: str,
) -> None:
    """Propose a successor key for ``target_id`` and print it (``rotate`` and ``recover``).

    S5: the new key directory gets the principal's settings file, as `principal
    add` writes one: the connection, the instance, the new key and the bearer
    token of the settings file the CLI remembers for the principal. The CLI keeps
    acting with the old file until the change is active (activation is signed
    with the current key); the output names the new file to load then.
    """
    _ensure("generate_client_principal_key", "principal_records", "require_authoring_compatibility")

    generated: list[tuple[str, GeneratedKeyMaterial]] = []

    def call(client: CruxibleClient, instance_id: str) -> contracts.ProposalInspection:
        matches = principal_records(client, instance_id)
        target = next((item for item in matches if item.principal_id == target_id), None)
        if target is None:
            raise click.ClickException(f"Unknown Cruxible principal: {target_id}")
        require_authoring_compatibility(client)
        from cruxible_core.governance.keys import validate_client_principal_key_target

        successor_custody = Path(key_dir).expanduser()
        forbidden = _custody_forbidden_roots()
        # Validate forbidden roots and custody target BEFORE creating any
        # directory or lock file inside successor_custody.
        validate_client_principal_key_target(
            successor_custody,
            principal_id=target_id,
            kind=target.kind,
            forbidden_roots=forbidden,
            require_absent=True,
        )
        with _principal_add_custody_lock(successor_custody, target_id) as (_lock_path, dir_fd):
            material = generate_client_principal_key(
                successor_custody,
                principal_id=target_id,
                kind=target.kind,
                forbidden_roots=forbidden,
                dir_fd=dir_fd,
            )
            generated.append((instance_id, material))
            return client.propose_principal_change(
                instance_id,
                principal=material.principal.model_dump(mode="json"),
                proposal_name=proposal_name,
                dry_run=dry_run,
                at=at,
            )

    result = (
        _preview_principal_change(
            principal_id=target_id,
            kind=None,
            key_dir=Path(key_dir).expanduser(),
            proposal_name=proposal_name,
            at=at,
            refuse_existing=False,
        )
        if dry_run
        else _server_call(call, command_name="cruxible principal change")
    )
    settings = (
        _successor_settings(target_id, Path(key_dir).expanduser(), *generated[0], command=command)
        if generated
        else None
    )
    if output_json:
        payload = result.model_dump(mode="json")
        if settings is not None:
            payload["settings_path"] = str(settings)
        _emit_json(payload)
        return
    _echo_proposal(result, result.lint, principal_change=True)
    if settings is not None:
        click.echo(f"Settings for the new key: {settings}")
        click.echo(f"Once the change is active, load them with: set -a; . {settings}; set +a")


def _successor_settings(
    principal_id: str,
    key_dir: Path,
    instance_id: str,
    material: GeneratedKeyMaterial,
    *,
    command: str,
) -> Path:
    """Write the settings file beside a successor key, carrying the remembered token."""
    _ensure("write_principal_settings")

    from cruxible_client.authoring.principal_settings import read_principal_settings
    from cruxible_core.cli.context import principal_binding

    token: str | None = None
    transport = _transport_target(_root_ctx_obj())
    if transport is not None:
        known = load_cli_context().principals.get(principal_binding(transport, instance_id))
        remembered = None if known is None else known.settings.get(principal_id)
        if remembered is not None:
            try:
                token = read_principal_settings(Path(remembered)).token
            except (OSError, ValueError):
                token = None
    return write_principal_settings(
        key_dir,
        ctx_obj=_root_ctx_obj(),
        instance_id=instance_id,
        principal_id=principal_id,
        private_key_path=material.private_key_path,
        token=token,
        written_by=command,
    )


@principal_group.command("rotate")
@click.argument("principal_id")
@click.option(
    "--key-dir",
    default=None,
    help=(
        "Successor key directory for a client principal. Omit when rotating `daemon`, "
        "whose signing key stays in daemon-managed custody."
    ),
)
@click.option("--name", "proposal_name", required=True)
@change_control_options
@json_option
@handle_errors
def rotate_principal(
    principal_id: str,
    key_dir: str | None,
    proposal_name: str,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Propose a new key for PRINCIPAL_ID; activation needs your own key's signature.

    For `daemon`, the daemon stages a fresh Ed25519 key in managed custody and
    proposes governed succession without `--key-dir`. For client principals,
    what the change records depends on who is acting: when you are PRINCIPAL_ID
    it is a rotation; when another principal proposes it, a recovery.
    `principal recover` proposes the same change.
    """

    if principal_id == "daemon":
        if key_dir is not None:
            raise click.UsageError(
                "daemon signing keys stay in daemon-managed custody; omit --key-dir"
            )
        _ensure("require_authoring_compatibility")

        def _rotate_daemon(
            client: CruxibleClient, instance_id: str
        ) -> contracts.ProposalInspection:
            require_authoring_compatibility(client)
            return client.propose_daemon_key_rotation(
                instance_id,
                proposal_name=proposal_name,
                dry_run=dry_run,
                at=at,
            )

        result = _server_call(_rotate_daemon, command_name="cruxible principal rotate")
        if output_json:
            _emit_json(result.model_dump(mode="json"))
        elif dry_run:
            _emit_principal_preview(result, output_json=False)
        else:
            _echo_proposal(result, result.lint, principal_change=True)
        return

    if key_dir is None:
        raise click.UsageError("--key-dir is required when rotating a client principal")

    _principal_successor(
        target_id=principal_id,
        key_dir=key_dir,
        proposal_name=proposal_name,
        dry_run=dry_run,
        at=at,
        output_json=output_json,
        command="cruxible principal rotate",
    )


@principal_group.command("recover")
@click.argument("principal_id")
@click.option("--key-dir", required=True)
@click.option("--name", "proposal_name", required=True)
@change_control_options
@json_option
@handle_errors
def recover_principal(
    principal_id: str,
    key_dir: str,
    proposal_name: str,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Propose a new key for a locked-out or revoked PRINCIPAL_ID, acting as yourself.

    What the change records depends on who is acting: when another principal
    proposes it, it is a recovery; when you are PRINCIPAL_ID, a rotation. The
    signature that activates it is yours, never the locked-out principal's.
    `principal rotate` proposes the same change.
    """

    _principal_successor(
        target_id=principal_id,
        key_dir=key_dir,
        proposal_name=proposal_name,
        dry_run=dry_run,
        at=at,
        output_json=output_json,
        command="cruxible principal recover",
    )


@principal_group.command("revoke")
@click.argument("principal_id")
@click.option("--name", "proposal_name", required=True)
@change_control_options
@json_option
@handle_errors
def revoke_principal(
    principal_id: str, proposal_name: str, dry_run: bool | None, at: str | None, output_json: bool
) -> None:
    """Propose revoking a principal (and, once active, every credential that acts as it)."""
    _ensure("principal_records")

    def call(client: CruxibleClient, instance_id: str) -> contracts.ProposalInspection:
        matches = principal_records(client, instance_id)
        target = next((item for item in matches if item.principal_id == principal_id), None)
        if target is None:
            raise click.ClickException(f"Unknown Cruxible principal: {principal_id}")
        revoked = target.model_copy(update={"status": "revoked"})
        return client.propose_principal_change(
            instance_id,
            principal=revoked.model_dump(mode="json"),
            proposal_name=proposal_name,
            dry_run=dry_run,
            at=at,
        )

    result = _server_call(call, command_name="cruxible principal revoke")
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    else:
        _echo_proposal(result, result.lint, principal_change=True)


@playbill_group.group("claim-type")
def claim_type_group() -> None:
    """Propose and read the governed predicate vocabulary."""


_CLAIM_TYPE_INVERSE_HINT = (
    'Optional: "inverse": {"key": {"kind": "slot"}, "evidence_rules": ["RULE_ID"]} records '
    "absence (a none) on Captures one of those rules admits; a many-valued type keys it "
    '{"kind": "object"} or {"kind": "object_key", "predicate": KEY}; "stale_after": "P7D" '
    "overrides its freshness."
)


@playbill_group.group("capture-contract")
def capture_contract_group() -> None:
    """Author the shape and policies of captured evidence."""


@capture_contract_group.command("propose")
@click.option(
    "--input",
    "input_path",
    type=PayloadFile(),
    help="CaptureContractInputRecord: name and shape; edits state only what changes.",
)
@click.option(
    "--template", is_flag=True, help="Print a minimal input without contacting the daemon."
)
@click.option("--expanded", is_flag=True, help="With --template, include the defaults.")
@click.option("--name", "proposal_name")
@click.option("--no-accept", is_flag=True, help="Propose only; do not land the change.")
@change_control_options
@json_option
@handle_errors
def propose_capture_contract(
    input_path: str | None,
    template: bool,
    expanded: bool,
    proposal_name: str | None,
    no_accept: bool,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Propose one CaptureContract; it lands when policy and your tier allow."""
    _ensure("CaptureContractInputRecord", "capture_contract_input_template")
    if (input_path is None) == (not template):
        raise click.UsageError("provide exactly one of --input or --template")
    if expanded and not template:
        raise click.UsageError("--expanded applies only to --template")
    if template:
        _emit_json(capture_contract_input_template(expanded=expanded))
        return
    assert input_path is not None
    record = CaptureContractInputRecord.model_validate(_read_mapping(input_path))
    result = _server_call(
        lambda client, instance_id: client.propose_capture_contract_input(
            instance_id,
            input=record.model_dump(mode="json", exclude_unset=True),
            proposal_name=proposal_name or record.name,
            dry_run=dry_run,
            at=at,
            accept="never" if no_accept else "if_allowed",
        ),
        command_name="cruxible capture-contract propose",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    else:
        _echo_proposal(result, None)


@claim_type_group.command("propose")
@click.option(
    "--input",
    "input_path",
    type=PayloadFile(),
    help=(
        "A ClaimTypeInputRecord. A new ClaimType states predicate and cardinality. "
        "allowed_subject_kinds defaults to the predicate prefix before its last dot. "
        "value declares a native Contract field type (default string{max_len: 256}); "
        "Subject links use subject<K1 | K2>. Prose lives in Documents. "
        "String values default canonical_form to [nfc, trim]. "
        "permitted_roles defaults to [default_role] or [normative]; exactly [observation] "
        "defaults evidence_requirement to captured and needs evidence: [CONTRACT, ...]. "
        "Other roles default to self: one rule admitting own words and workspace file and "
        "section citations; evidence: [CONTRACT, ...] adds the shaped contracts. No "
        "admission requirements; supported, current resolution. An edit states only what "
        "changes: an omitted field keeps the accepted value. State canonical_form [] for "
        "no transforms (also needed for a non-string field that keys a SubjectKind). "
        "State inverse (key, evidence_rules, "
        "optional stale_after) for a type that records absence: a none. Durations take "
        "ISO-8601 (P30D)."
    ),
)
@click.option(
    "--template",
    is_flag=True,
    help="Print a minimal ClaimTypeInputRecord without contacting the daemon (stderr names "
    "the optional inverse field).",
)
@click.option(
    "--expanded",
    is_flag=True,
    help="With --template: print every default the minimal record takes.",
)
@click.option(
    "--builtin",
    type=_LazyChoice(lambda: sorted(_lazy("BUILTIN_CLAIM_TYPES"))),
    help="Adopt a built-in ClaimType this instance does not hold yet (new instances start "
    "with them).",
)
@click.option("--name", "proposal_name")
@click.option("--no-accept", is_flag=True, help="Propose only; do not land the change.")
@change_control_options
@json_option
@handle_errors
def propose_claim_type(
    input_path: str | None,
    template: bool,
    expanded: bool,
    builtin: str | None,
    proposal_name: str | None,
    no_accept: bool,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Propose one ClaimType; it lands when policy and your tier allow.

    An edit of a ClaimType that live Claims use carries them to the new
    version. --no-accept keeps the proposal for someone to activate.
    """
    _ensure(
        "BuiltinClaimTypeName",
        "ClaimTypeInputRecord",
        "ValidationError",
        "claim_type_input_template",
    )

    if sum((input_path is not None, template, builtin is not None)) != 1:
        raise click.UsageError("provide exactly one of --input, --template or --builtin")
    if expanded and not template:
        raise click.UsageError("--expanded applies only to --template")
    accept: AuthoringAccept = "never" if no_accept else "if_allowed"
    if template:
        _emit_json(claim_type_input_template(expanded=expanded).model_dump(mode="json"))
        click.echo(_CLAIM_TYPE_INVERSE_HINT, err=True)
        return
    if builtin is not None:
        builtin_result = _server_call(
            lambda client, instance_id: client.propose_builtin_claim_type(
                instance_id,
                builtin=cast(BuiltinClaimTypeName, builtin),
                proposal_name=proposal_name or f"builtin-{builtin.replace('.', '-')}",
                dry_run=dry_run,
                at=at,
                accept=accept,
            ),
            command_name="cruxible claim-type propose",
        )
        if output_json:
            _emit_json(builtin_result.model_dump(mode="json"))
            return
        _echo_proposal(builtin_result.proposal, builtin_result.lint)
        return
    assert input_path is not None
    try:
        claim_type_input = ClaimTypeInputRecord.model_validate(_read_mapping(input_path))
    except ValidationError as exc:
        raise click.ClickException(
            "Invalid ClaimType input: "
            + "; ".join(
                f"{_validation_path(tuple(item['loc']))}: {item['msg']}"
                for item in exc.errors(include_url=False)
            )
            + ". `cruxible claim-type propose --template` prints a minimal record"
        ) from exc
    input_result = _server_call(
        lambda client, instance_id: client.propose_claim_type_input(
            instance_id,
            input=claim_type_input.model_dump(mode="json"),
            proposal_name=proposal_name or claim_type_input.predicate,
            dry_run=dry_run,
            at=at,
            accept=accept,
        ),
        command_name="cruxible claim-type propose",
    )
    if output_json:
        _emit_json(input_result.model_dump(mode="json"))
        return
    _echo_proposal(input_result.proposal, input_result.lint)


def _claim_type_lint_meaning(code: str) -> str:
    """``: what it means`` for a lint warning that has words, else nothing."""

    from cruxible_client.contracts.claim_type_inputs import CLAIM_TYPE_LINT_TEXT

    meaning = CLAIM_TYPE_LINT_TEXT.get(code)
    return "" if meaning is None else f": {meaning}"


def _echo_proposal(
    inspection: contracts.ProposalInspection,
    lint: contracts.ClaimTypeProposalLint | None,
    *,
    principal_change: bool = False,
) -> None:
    """A proposal in a few lines; ``--json`` carries the whole record.

    A principal change never lands on submit: it needs its proposer's own
    signature, so its next line is that approval.
    """
    _ensure("_public_name", "printable")

    admission = inspection.proposal.get("admission") or {}
    evaluation = inspection.proposal.get("evaluation") or {}
    proposal_id = admission.get("proposal_id") if isinstance(admission, Mapping) else None
    verdict = evaluation.get("verdict", "-") if isinstance(evaluation, Mapping) else "-"
    click.echo(f"{inspection.status}  {proposal_id or '-'}  verdict={verdict}")
    diagnostics = evaluation.get("diagnostics", ()) if isinstance(evaluation, Mapping) else ()
    for item in diagnostics:
        if isinstance(item, Mapping):
            click.echo(f"  {item.get('code')}: {printable(str(item.get('message', '')))}")
    for warning in () if lint is None else lint.warnings:
        contract = (
            f" (contract {_public_name(warning.contract_identity)})"
            if warning.contract_identity and warning.contract_identity != "unresolved"
            else ""
        )
        click.echo(
            f"lint: {warning.code} at {warning.field_path}{contract}"
            + _claim_type_lint_meaning(warning.code)
        )
    actor = admission.get("actor_id") if isinstance(admission, Mapping) else None
    if inspection.outcome is not None:
        _echo_landing(inspection.outcome, inspection.warnings)
    elif (
        proposal_id
        and principal_change
        and verdict == "candidate"
        and isinstance(actor, str)
        and not inspection.status.startswith("would")
    ):
        click.echo(
            f"next: cruxible proposal approve {proposal_id} --signer-id {actor} "
            "(a principal change needs its proposer's own signature)"
        )
    elif proposal_id:
        click.echo(f"next: cruxible get {proposal_id}")
    echo_preview_next(inspection.status, inspection.accepted_coordinate)


def _echo_landing(outcome: contracts.AuthoringLanding | None, warnings: Sequence[str] = ()) -> None:
    """Whether a direct propose landed its change, or why it stopped and what to run.

    ``warnings`` (S7): each kit-bundled definition the change retires.
    """
    _ensure("landing_lines", "printable")

    for warning in warnings:
        click.echo(f"warning: {printable(warning)}", err=True)
    if outcome is None:
        return
    for line in landing_lines(outcome):
        click.echo(line)


@claim_type_group.command("retire")
@click.argument("predicates", nargs=-1, required=True, metavar="PREDICATE...")
@click.option("--because", required=True, help="Why the field is retired; the change's rationale.")
@click.option(
    "--reason",
    type=click.Choice(["superseded", "was-wrong", "was-rescinded"]),
    default="superseded",
    show_default=True,
    help="The retirement reason each live Claim of the field takes.",
)
@click.option("--dry-run", is_flag=True, help="Preflight the change set; save nothing.")
@click.option("--no-accept", is_flag=True, help="Propose only; do not land the change.")
@json_option
@handle_errors
def retire_claim_type(
    predicates: tuple[str, ...],
    because: str,
    reason: str,
    dry_run: bool,
    no_accept: bool,
    output_json: bool,
) -> None:
    """Retire one or more fields (ClaimTypes) as one change set.

    Each field's live Claims retire with it (--reason); it lands when policy
    and your tier allow, like any change set.
    """
    _ensure("printable")

    from cruxible_client.contracts.authoring.inputs import ClaimTypeSuccessionInput
    from cruxible_client.contracts.authoring_landing import landing_from_write_outcome
    from cruxible_client.contracts.claim_types import ClaimType, retired_successor
    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_client.contracts.write import WriteRequest

    def call(client: CruxibleClient, instance_id: str) -> Any:
        members = []
        for predicate in sorted(set(predicates)):
            proof = client.get(
                instance_id, request=GetRequest(ref=f"ClaimType:{predicate}", detail="proof")
            ).proof
            assert proof is not None
            members.append(
                ClaimTypeSuccessionInput(
                    kind="claim_type_succession",
                    successor=retired_successor(ClaimType.model_validate(proof["envelope"])),
                    retire_dependents=cast(Any, reason),
                )
            )
        return client.write(
            instance_id,
            request=WriteRequest(
                because=because,
                definitions=tuple(members),
                dry_run=dry_run,
                accept="never" if no_accept else "if_allowed",
                surface="cli",
                full_coordinate=True,
            ),
        )

    result = _server_call(call, command_name="cruxible claim-type retire")
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    if dry_run:
        click.echo(f"would {'refuse' if result.refused else 'pass'}")
        if result.frontier is not None:
            for item in result.frontier.diagnostics:
                click.echo(f"  {item.code}: {printable(item.message)}")
        elif result.refusal is not None:
            click.echo(f"  {result.refusal.code}: {printable(result.refusal.message)}")
        return
    if result.refused:
        if result.refusal is not None:
            click.echo(f"refused: {result.refusal.code}: {printable(result.refusal.message)}")
        else:
            click.echo("refused")
        return
    _echo_landing(landing_from_write_outcome(result))


@claim_type_group.command("migrate")
@click.argument("request_file", type=PayloadFile())
@click.option("--no-accept", is_flag=True, help="Propose only; do not land the change.")
@json_option
@handle_errors
def migrate_claim_type(request_file: str, no_accept: bool, output_json: bool) -> None:
    """Propose one ClaimType successor and every dependent disposition atomically.

    A submitted migration lands when policy and your tier allow, like a change
    set; --no-accept (or "accept": "never" in the request) keeps the proposal.
    To retire fields, ``cruxible claim-type retire`` needs no request file.
    """
    _ensure("ValidationError", "validation_summary")

    try:
        request = _claim_type_migration_adapter().validate_python(_read_mapping(request_file))
    except ValidationError as exc:
        raise click.ClickException(
            f"Invalid ClaimType migration: {validation_summary(exc)}"
        ) from exc
    if no_accept:
        request = request.model_copy(update={"accept": "never"})
    result = _server_call(
        lambda client, instance_id: client.migrate_claim_type(
            instance_id,
            request=request.model_dump(mode="json"),
        ),
        command_name="cruxible claim-type migrate",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    if result.tag == "playbill-claim-type-migration-preflight-v1":
        click.echo("ClaimType migration preflight")
        click.echo(f"Coordinate: {result.coordinate.git_oid}")
        click.echo(f"Successor: {result.successor_artifact_digest}")
        click.echo(f"Blast radius: {len(result.dependents)} dependent(s)")
        for dependent in result.dependents:
            identity = dependent.get("identity", {})
            identity_name = identity.get("name", dependent.get("claim_id", "<unknown>"))
            click.echo(
                f"  {identity.get('kind', 'Claim')}:{identity_name}"
                f" ({dependent.get('artifact_kind', 'claim')})"
            )
    else:
        click.echo("ClaimType migration proposal")
        click.echo(f"Operation: {result.operation_digest}")
        click.echo(f"Dependents: {len(result.dependents)}")
        admission = result.proposal.proposal.get("admission", {})
        proposal_id = admission.get("proposal_id", "<submitted>")
        click.echo(f"Proposal: {proposal_id}")
        if result.proposal.outcome is not None:
            _echo_landing(result.proposal.outcome, result.proposal.warnings)
        else:
            click.echo(f"Next: cruxible proposal approve {proposal_id}")
    click.echo("Semantic delta:")
    if not result.semantic_delta:
        click.echo("  (no semantic field changes)")
    for row in result.semantic_delta:
        before = (
            "<absent>"
            if row.before.state == "absent"
            else json.dumps(row.before.value, sort_keys=True, ensure_ascii=False)
        )
        after = (
            "<absent>"
            if row.after.state == "absent"
            else json.dumps(row.after.value, sort_keys=True, ensure_ascii=False)
        )
        click.echo(f"  {row.field_path or '/'}: {before} -> {after}")
    click.echo("Lint:")
    if result.lint is None or not result.lint.warnings:
        click.echo("  none")
    else:
        for warning in result.lint.warnings:
            click.echo(
                f"  {warning.field_path}: {warning.code}" + _claim_type_lint_meaning(warning.code)
            )


@playbill_group.group("claim")
def claim_group() -> None:
    """Propose, read, and explain first-class governed Claims."""


@playbill_group.group("prediction")
def prediction_group() -> None:
    """Propose, settle and list predictions: testable claims about a later observation.

    A prediction is stored as a ResolutionContract (`get ResolutionContract:NAME`
    reads one); `next` names each bound window that is ready to settle.
    """


@prediction_group.command("list")
@click.argument("claim")
@json_option
@handle_errors
def list_predictions(claim: str, output_json: bool) -> None:
    """List the accepted predictions that test one Claim (CLM-... or Claim:CLM-...).

    The daemon resolves the Claim's current accepted version and returns the
    accepted resolution contracts whose hypothesis is that exact version, retired
    ones included; contracts testing an earlier version of the Claim are not
    listed. A pending (unaccepted) prediction is a proposal: `cruxible proposal list`
    names it and `cruxible get PROPOSAL_ID` reads it. An accepted one and its
    settlement are read with `cruxible get ResolutionContract:NAME` and `cruxible next`.
    """

    request = contracts.ResolutionContractsRequest(hypothesis=claim)
    result = _server_call(
        lambda client, instance_id: client.list_predictions(instance_id, request=request),
        command_name="cruxible prediction list",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    if not result.contracts:
        click.echo("No accepted prediction tests this Claim version.")
        return
    for view in result.contracts:
        click.echo(
            f"{view.reference.identity.qualified} {view.reference.artifact_digest} "
            f"{view.contract.lifecycle.state}"
        )


@prediction_group.command("propose")
@click.argument("request_file", type=PayloadFile())
@json_option
@handle_errors
def propose_prediction(request_file: str, output_json: bool) -> None:
    """Propose a prediction about an accepted Claim from a PredictRequest file.

    The prediction becomes a governed resolution contract proposal; review,
    approve and activate it like any other, then settle it with `prediction
    settle` once a later observation is accepted.
    """
    _ensure("ValidationError", "validation_summary")

    try:
        request = contracts.PredictRequest.model_validate(_read_mapping(request_file))
    except ValidationError as exc:
        raise click.ClickException(
            f"Invalid prediction request: {validation_summary(exc)}"
        ) from exc
    result = _server_call(
        lambda client, instance_id: client.predict(instance_id, request=request),
        command_name="cruxible prediction propose",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    click.echo(f"Contract: {result.contract_identity}")
    click.echo(f"Proposal: {result.proposal_id}")


@prediction_group.command("settle")
@click.argument("prediction_id")
@click.option(
    "--observation",
    "observation",
    help="Claim ID (CLM-...) of the accepted observation that settles the prediction.",
)
@click.option(
    "--request",
    "request_file",
    type=PayloadFile(),
    help=(
        "Advanced: a SettleRequest file (exact contract reference, anchor event, "
        "or terminal evidence)."
    ),
)
@json_option
@handle_errors
def settle_prediction(
    prediction_id: str,
    observation: str | None,
    request_file: str | None,
    output_json: bool,
) -> None:
    """Settle one prediction from a later accepted observation.

    PREDICTION_ID is the contract name or the bound window id (RSC-...) that
    `cruxible next` names; the daemon resolves the exact contract, window and
    observation version from it and `--observation CLM-...`.
    """
    _ensure("ValidationError", "validation_summary")

    if (observation is None) == (request_file is None):
        raise click.UsageError(
            "provide --observation CLAIM_ID (the accepted observation that settles it) "
            "or --request FILE"
        )
    try:
        request = (
            contracts.SettleRequest.model_validate(_read_mapping(request_file))
            if request_file is not None
            else contracts.SettleRequest(observation=str(observation))
        )
    except ValidationError as exc:
        raise click.ClickException(
            f"Invalid settlement request: {validation_summary(exc)}"
        ) from exc
    result = _server_call(
        lambda client, instance_id: client.settle_prediction(
            instance_id,
            prediction_id,
            request=request,
        ),
        command_name="cruxible prediction settle",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    click.echo(f"Prediction {result.prediction_id}: settled")
    click.echo(f"Outcome: {result.resolution['settlement_outcome']}")


@playbill_group.group("action")
def action_group() -> None:
    """Fire a registered internal action on demand, outside any Trigger's schedule."""


@action_group.command("run")
@click.argument("action_name", metavar="NAME")
@click.option(
    "--wait",
    is_flag=True,
    help="Wait for the owning part's own progress to show this fire processed.",
)
@click.option(
    "--wait-timeout",
    "wait_timeout_seconds",
    type=float,
    default=60.0,
    show_default=True,
    help="Bound in seconds on --wait.",
)
@json_option
@handle_errors
def run_action(
    action_name: str, wait: bool, wait_timeout_seconds: float, output_json: bool
) -> None:
    """Fire one registered internal action (NAME, e.g. evidence.sweep) by hand.

    The fire lands in the same trigger journal a Trigger's own schedule
    writes to, so the daemon's normal consumer runner picks it up and runs
    it exactly as a scheduled fire; NAME need not have any Trigger aimed at
    it. Without --wait this only records the fire for the daemon's own next
    pass; --wait additionally waits, bounded by --wait-timeout, until the
    owning part's own recorded progress shows this fire processed -- it
    starts and runs no work itself (see the result's outcome).
    """

    request = contracts.ActionRunRequest(
        action=action_name, wait=wait, wait_timeout_seconds=wait_timeout_seconds
    )
    result = _server_call(
        lambda client, instance_id: client.run_internal_action(instance_id, request=request),
        command_name="cruxible action run",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    click.echo(f"Fired {result.action} (event {result.event_id})")
    click.echo(f"Outcome: {result.outcome.status}")
    if result.outcome.detail:
        click.echo(f"Detail: {result.outcome.detail}")


@claim_group.command("attest")
@click.argument("claim_id")
@click.option("--support", is_flag=True)
@click.option("--contradict", is_flag=True)
@click.option("--unsure", is_flag=True)
@click.option(
    "--because",
    default=None,
    help="Your own words; cited as a self-source Capture.",
)
@click.option(
    "--evidence-file",
    default=None,
    help=(
        "PATH#ANCHOR: cite text found once in a workspace file; or PATH:LINE / "
        "PATH:START-END: cite those lines, read here and checked to occur once. The "
        "write catalogues the file if it is not yet."
    ),
)
@click.option(
    "--section",
    "section_ref",
    default=None,
    help="FILE#Heading/Path: cite a catalogued file's section (FILE# for the preamble).",
)
@click.option(
    "--own-words",
    is_flag=True,
    help="With --section: the section's text is your own words, not observed evidence.",
)
@click.option(
    "--capture",
    default=None,
    help="Cite an existing Capture: its handle CAP-<12+ hex>, or its sha256 digest.",
)
@click.option(
    "--evidence-contract",
    default=None,
    help="Cite the newest verified Capture of this CaptureContract about the Claim's Subject.",
)
@click.option(
    "--workspace-root",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False),
    help="Workspace whose file catalog --evidence-file and --section read.",
)
@click.option(
    "--valid-until",
    default=None,
    help=(
        "ISO-8601 end of this attestation. An --unsure hold on stale or uncovered "
        "evidence otherwise lapses after the ClaimType's unsure_hold_for (default 30 days)."
    ),
)
@full_ids_option
@json_option
@handle_errors
def attest_claim(
    claim_id: str,
    support: bool,
    contradict: bool,
    unsure: bool,
    because: str | None,
    evidence_file: str | None,
    section_ref: str | None,
    own_words: bool,
    capture: str | None,
    evidence_contract: str | None,
    workspace_root: str,
    valid_until: str | None,
    output_json: bool,
) -> None:
    """Sign that this caller examined the current exact Claim.

    With no evidence option it cites the Claim's own evidence. --because cites
    your own words; --evidence-file, --section (with --own-words), --capture or
    --evidence-contract cite evidence the way `cruxible set` does. It stays a
    signed append, never a proposal. The attestation is shown on the Claim (get
    --detail evidence) and counts toward the verdict only through the
    ClaimType's consequence policy; with none, a standing --contradict is
    resurfaced in `next` for an agent to judge. --unsure holds the Claim's
    contested `next` rows until what you examined changes. --json prints the
    structured append result.
    """
    _ensure(
        "ClaimStance",
        "ContractEvidence",
        "ValidationError",
        "_attestation_counts_text",
        "local_attestation_signer_from_environment",
    )

    from cruxible_client.authoring.attestations import attest_claim as attest
    from cruxible_client.authoring.write_evidence import rebind_evidence

    selected = tuple(
        value
        for enabled, value in (
            (support, "support"),
            (contradict, "contradict"),
            (unsure, "unsure"),
        )
        if enabled
    )
    if len(selected) != 1:
        raise click.UsageError("choose exactly one of --support, --contradict, or --unsure")
    given = [
        flag
        for flag, value in (
            ("--evidence-file", evidence_file),
            ("--section", section_ref),
            ("--capture", capture),
            ("--evidence-contract", evidence_contract),
        )
        if value is not None
    ]
    if len(given) > 1:
        raise click.UsageError(f"pass one of {', '.join(given)}, not several")
    if own_words and section_ref is None:
        raise click.UsageError("--own-words applies to --section")
    evidence: Any = None
    try:
        if evidence_contract is not None:
            evidence = ContractEvidence(contract=evidence_contract)
        elif given:
            evidence = rebind_evidence(
                file=evidence_file,
                section=section_ref,
                capture=capture,
                workspace=Path(workspace_root),
            )
            if own_words:
                evidence = evidence.model_copy(update={"own_words": True})
    except (ValidationError, ValueError) as exc:
        raise click.UsageError(str(exc)) from None
    stance = selected[0]
    claim_ref = claim_id.removeprefix("Claim:")
    attested_at = datetime.now(UTC)

    def call(client: CruxibleClient, instance_id: str):  # type: ignore[no-untyped-def]
        signer = local_attestation_signer_from_environment(
            client,
            instance_id,
            workspace_root=_custody_workspace_root(),
        )
        appended = attest(
            client,
            instance_id,
            claim_id=claim_ref,
            stance=cast(ClaimStance, stance),
            signer=signer,
            attested_at=attested_at,
            because=because,
            evidence=evidence,
            workspace=Path(workspace_root),
            valid_until=(
                None
                if valid_until is None
                else datetime.fromisoformat(valid_until.replace("Z", "+00:00"))
            ),
        )
        if output_json:
            return appended, None
        return (
            appended,
            _attestation_shown(client, instance_id, claim_ref, appended, attested_at),
        )

    result, shown = _server_call(call, command_name="cruxible claim attest")
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    echo_human(
        f"Recorded {stance} on {claim_ref} at {result.recorded_at.isoformat()} "
        f"(event {result.event_digest})"
    )
    if isinstance(shown, str):
        click.echo(f"counts toward verdict: unknown ({shown})")
    else:
        click.echo(f"counts toward verdict: {_attestation_counts_text(shown)}")


def _attestation_shown(
    client: Any, instance_id: str, claim: str, appended: Any, attested_at: datetime
) -> Any:
    """The Claim's own account of the event just recorded, or why it could not be read."""
    _ensure("CoreError", "printable")

    from cruxible_client.contracts.get_reads import GetRequest

    try:
        read = client.get(
            instance_id,
            request=GetRequest(
                ref=claim,
                detail="evidence",
                surface="cli",
                # Read at the later of the two clocks, so the new word is current.
                evaluation_time=max(attested_at, appended.recorded_at),
            ),
        )
    except CoreError as exc:
        return printable(str(exc))
    evidence = getattr(read, "evidence", None)
    for item in () if evidence is None else evidence.attestations:
        if item.event == appended.event_digest:
            return item
    return "the Claim's evidence does not list the event"


@playbill_group.group("authoring")
def authoring_group() -> None:
    """Author definitions as governed changes: a payload in, a proposal out.

    \b
    One call:    authoring submit PAYLOAD        (compile, preflight and submit)
    Preview:     authoring submit PAYLOAD --dry-run
    Staged work: authoring compile PAYLOAD, then compile PAYLOAD --intent-id ID
                 as often as needed, and submit --intent-id ID (an intent
                 the head moved past advances when it checks clean there)
    Templates:   authoring example [NAME]
    Find work:   authoring list, authoring get ID, authoring status ID

    PAYLOAD is a tagless authoring input file, or - for stdin. Value changes
    (set, add, retire, write) take the shorter value lane instead.
    """


@authoring_group.command("example")
@click.argument(
    "name",
    required=False,
    metavar="[NAME]",
    type=_AuthoringExampleChoice(lambda: _lazy("AUTHORING_EXAMPLE_NAMES")),
)
@click.option(
    "--attestation-claim-id",
    help="Claim ID an attestation-door example revises (with --capture-digest).",
)
@click.option(
    "--capture-digest",
    help="Capture digest an attestation-door example cites (with --attestation-claim-id).",
)
@handle_errors
def authoring_example_command(
    name: str | None,
    attestation_claim_id: str | None,
    capture_digest: str | None,
) -> None:
    """Print one model-generated authoring payload template, or list the names.

    \b
    With NAME, prints that example as one JSON document on stdout (any note goes
    to stderr), ready to edit and pass to `authoring compile -` or
    `authoring submit -`. Both kebab-case (`procedure-mandate`) and snake_case
    (`procedure_mandate`) names are accepted. Without NAME, lists every example
    name. Nothing is sent to the daemon.

    \b
    Input kind family: claim | procedure |
    subject | subject_kind | subject_succession | query_definition |
    approval_policy | procedure_runtime_policy | procedure_mandate |
    capture_contract | line | trigger | runbook | source | contract |
    capability | change_set (tagless).

    \b
    Change-set member kind family: claim | claim_type | claim_type_succession |
    claim_retirement | subject | subject_kind | subject_succession |
    query_definition | procedure_mandate | capture_contract | line | trigger |
    runbook | source | contract | capability | procedure.
    claim_type, claim_type_succession and
    claim_retirement are member kinds only -- none is a top-level input.
    approval_policy and procedure_runtime_policy are the reverse: the member
    union parses either, but a change set refuses either, so author each as its
    own singleton input.

    \b
    One payload is one changeset: a change_set input carries any mix of those
    member kinds, lowers once, and admits or refuses whole, typed to the member
    index that offends. `change-set` prints a mixed set and
    `claim-type-succession` a vocabulary evolution; `procedure`, `line`,
    `trigger` and `procedure-mandate` are accepted together as members of one
    change set.
    """
    _ensure(
        "AUTHORING_EXAMPLE_NAMES",
        "AuthoringExampleName",
        "authoring_example",
        "authoring_example_note",
    )

    if name is None:
        if attestation_claim_id is not None or capture_digest is not None:
            raise click.UsageError("--attestation-claim-id/--capture-digest require NAME")
        for example_name in AUTHORING_EXAMPLE_NAMES:
            click.echo(example_name)
        return
    try:
        example = authoring_example(
            cast(AuthoringExampleName, name),
            claim_id=attestation_claim_id,
            capture_digest=capture_digest,
        )
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    click.echo(
        json.dumps(
            example.model_dump(mode="json", by_alias=True),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
    )
    note = authoring_example_note(cast(AuthoringExampleName, name))
    if note is not None:
        # Beside the payload, never in it: stdout stays one JSON document.
        click.echo(f"# {note}", err=True)


@authoring_group.command("get")
@click.argument("intent_id")
@handle_errors
def get_authoring_intent(intent_id: str) -> None:
    """Read one of your authoring intents: payload, base, last preflight and status.

    With `authoring list`, this is how staged work is picked up again after the
    conversation that started it is gone.
    """

    result = _server_call(
        lambda client, instance_id: client.get_authoring_intent(instance_id, intent_id),
        command_name="cruxible authoring get",
    )
    _emit_json(result.model_dump(mode="json"))


@authoring_group.command("list")
@handle_errors
def list_pending_authoring_intents() -> None:
    """List your authoring intents that are still in progress, newest state each."""

    result = _server_call(
        lambda client, instance_id: client.list_pending_authoring_intents(instance_id),
        command_name="cruxible authoring list",
    )
    _emit_json(result.model_dump(mode="json"))


@authoring_group.command("compile")
@click.argument("payload", type=PayloadFile())
@click.option(
    "--intent-id",
    default=None,
    help="Revise this staged intent instead of creating one; the daemon keeps every revision.",
)
@handle_errors
def compile_authoring(payload: str, intent_id: str | None) -> None:
    """Stage PAYLOAD as an intent and run every check on it, without submitting.

    PAYLOAD is a tagless authoring input file, or - for stdin (`authoring
    example` prints templates). Without --intent-id, compile creates a new
    intent and reports its ID in certificate.intent_id; with --intent-id, the
    payload replaces that intent's payload. The result is the complete
    preflight: verdict, certificate and every diagnostic. A refused preflight
    also names its diagnostics on stderr and exits 1, as submit does. Nothing is
    proposed until `authoring submit --intent-id ID`; for one-shot work,
    `authoring submit PAYLOAD` compiles and submits in one call.
    """

    # Parsed before any daemon call: a malformed payload names its field path
    # and the matching example without needing a reachable daemon.
    parsed_input = _read_authoring_input(payload)
    result = _server_call(
        lambda client, instance_id: client.compile_authoring_input(
            instance_id,
            input=parsed_input.model_dump(mode="json"),
            intent_id=intent_id,
        ),
        command_name="cruxible authoring compile",
    )
    _emit_json(result.model_dump(mode="json"))
    _exit_if_preflight_refused(result)


@authoring_group.command("bind")
@click.option("--file", "source_path", required=True, type=click.Path(exists=True, dir_okay=False))
@click.option("--anchor", required=True)
@click.option("--window-lines", type=click.IntRange(min=0), default=None)
@click.option(
    "--occurrence",
    type=click.IntRange(min=1),
    default=None,
    help="Select the 1-based anchor occurrence when the anchor is not unique.",
)
@click.option(
    "--payload-file",
    required=True,
    type=PayloadFile(),
    help="Claim stub whose source holds only the working tag and the catalog source_id.",
)
@click.option(
    "--workspace-root",
    default=None,
    type=click.Path(file_okay=False),
    help="The workspace whose file catalog names --file (default: this worktree).",
)
@handle_errors
def bind_authoring_selection(
    source_path: str,
    anchor: str,
    window_lines: int | None,
    occurrence: int | None,
    payload_file: str,
    workspace_root: str | None,
) -> None:
    """Bind a Claim to one exact anchor in a local file, then compile it.

    The payload file is a Claim stub whose source names only the working tag and
    a logical source_id, which must be the name the workspace's file catalog
    gives --file. Bind reads --file, finds --anchor (--occurrence picks one of
    several matches, --window-lines widens the cited window), derives the exact
    observation and compiles the Claim as a new staged intent.
    """
    _ensure("ClaimInput", "bind_catalogued_selection_input")

    if workspace_root is not None:
        workspace = Path(workspace_root).expanduser().resolve()
    else:
        resolution = _local_workspace_root()
        _emit_git_workspace_note(resolution)
        workspace = resolution.workspace_root or Path.cwd().resolve()
    parsed_input = _read_authoring_input(payload_file)
    if not isinstance(parsed_input, ClaimInput):
        raise click.ClickException("authoring bind accepts only a claim input")

    from cruxible_client.authoring.bind import (
        AuthoringBindAmbiguityError,
        AuthoringBindAnchorNotFoundError,
        AuthoringBindError,
    )

    local_resolved = None
    try:
        local_resolved = bind_catalogued_selection_input(
            parsed_input,
            workspace=workspace,
            path=Path(source_path).expanduser().resolve(),
            anchor=anchor,
            window_lines=window_lines,
            occurrence=occurrence,
        )
    except (AuthoringBindAnchorNotFoundError, AuthoringBindAmbiguityError):
        raise
    except AuthoringBindError:
        local_resolved = None

    def _bind_and_compile(client: Any, instance_id: str) -> Any:
        payload = local_resolved
        if payload is None:
            payload = bind_catalogued_selection_input(
                parsed_input,
                workspace=workspace,
                path=Path(source_path).expanduser().resolve(),
                anchor=anchor,
                window_lines=window_lines,
                occurrence=occurrence,
                client=client,
                instance_id=instance_id,
            )
        return client.compile_authoring(
            instance_id,
            payload=payload.model_dump(mode="json"),
            intent_id=None,
        )

    result = _server_call(
        _bind_and_compile,
        command_name="cruxible authoring bind",
    )
    _emit_json(result.model_dump(mode="json"))


@authoring_group.command("preflight")
@click.argument("intent_id")
@brief_option
@handle_errors
def preflight_authoring_intent(intent_id: str, output_brief: bool) -> None:
    """Re-run every check on a staged intent.

    A refused intent whose base is behind the accepted head is checked again at
    the head and, when it passes there, advances to it; one with a payload fault
    stays refused and is revised with `authoring compile PAYLOAD --intent-id ID`.
    A refused preflight names its diagnostics on stderr and exits 1, as submit does.
    """

    result = _server_call(
        lambda client, instance_id: client.preflight_authoring_intent(instance_id, intent_id),
        command_name="cruxible authoring preflight",
    )
    if output_brief:
        codes = [item.code for item in result.frontier.diagnostics]
        if result.unchanged:
            # S2: identical to accepted state; a submit would propose nothing.
            _emit_brief(outcome="unchanged", ids={"intent": intent_id}, next_command=None)
            return
        _emit_brief(
            outcome=result.verdict + (f" ({', '.join(codes)})" if codes else ""),
            ids={"intent": intent_id},
            next_command=(
                f"cruxible authoring submit --intent-id {intent_id}"
                if result.verdict == "passed"
                else f"cruxible authoring compile - --intent-id {intent_id}  # repaired payload"
            ),
        )
    else:
        _emit_json(result.model_dump(mode="json"))
    _exit_if_preflight_refused(result)


@authoring_group.command("submit")
@click.argument(
    "payload",
    required=False,
    metavar="[PAYLOAD]",
    type=PayloadFile(),
)
@click.option(
    "--intent-id",
    default=None,
    help="Submit this staged intent; with PAYLOAD, revise it to PAYLOAD first.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Return the preflight submitting PAYLOAD would run, with every refusal; save nothing.",
)
@click.option("--no-accept", is_flag=True, help="Submit a proposal without activating it.")
@brief_option
@full_ids_option
@json_option
@handle_errors
def submit_authoring_intent(
    payload: str | None,
    intent_id: str | None,
    dry_run: bool,
    no_accept: bool,
    output_brief: bool,
    output_json: bool,
) -> None:
    """Compile, check and submit PAYLOAD as one proposal, or submit a staged intent.

    \b
    authoring submit PAYLOAD                  compile and submit in one call
    authoring submit PAYLOAD --dry-run        every refusal, nothing saved (exits 1 if refused)
    authoring submit --intent-id ID           submit a staged intent
    authoring submit PAYLOAD --intent-id ID   revise a staged intent, then submit

    PAYLOAD is a tagless authoring input file, or - for stdin. A refused
    preflight returns the unsubmitted intent with its diagnostics; a passing one
    lands immediately when policy and caller allow. Otherwise the typed result
    names why it stopped and the next step. --no-accept keeps the proposal.
    The full record prints as JSON; a refused preflight prints the brief block
    (outcome, ids, reason, next) instead, with the record behind --json.
    """

    if payload is None and intent_id is None:
        raise click.UsageError("provide PAYLOAD, --intent-id, or both")
    if dry_run and (payload is None or intent_id is not None):
        raise click.UsageError("--dry-run previews a new PAYLOAD and takes no --intent-id")
    # Parsed before any daemon call: a malformed payload names its field path
    # and the matching example without needing a reachable daemon.
    parsed = None if payload is None else _read_authoring_input(payload).model_dump(mode="json")
    if dry_run:
        assert parsed is not None
        preview = _server_call(
            lambda client, instance_id: client.preview_authoring_input(instance_id, input=parsed),
            command_name="cruxible authoring submit",
        )
        if output_brief:
            codes = [item.code for item in preview.frontier.diagnostics]
            _emit_brief(
                outcome=f"would {'pass' if preview.verdict == 'passed' else 'refuse'}"
                + (f" ({', '.join(codes)})" if codes else ""),
                ids={},
                next_command=(
                    f"cruxible authoring submit {shlex.quote(payload or '')}"
                    if preview.verdict == "passed" and payload != "-"
                    else None
                ),
            )
        else:
            _emit_json(preview.model_dump(mode="json"))
        _exit_if_preflight_refused(preview)
        return

    def call(client: CruxibleClient, instance_id: str) -> contracts.AuthoringSubmitResultRecord:
        accept: AuthoringAccept = "never" if no_accept else "if_allowed"
        if parsed is None:
            assert intent_id is not None
            return client.submit_authoring_intent(instance_id, intent_id, accept=accept)
        return client.submit_authoring_input(
            instance_id, input=parsed, intent_id=intent_id, accept=accept
        )

    submitted = _server_call(call, command_name="cruxible authoring submit")
    refused = isinstance(submitted.outcome, contracts.AuthoringRefused)
    if output_brief or (refused and not output_json):
        _echo_submit_brief(submitted)
    else:
        _emit_json(submitted.model_dump(mode="json"))
    if refused:
        # Nothing was proposed: a script reading the exit code must not see success.
        raise click.exceptions.Exit(1)


def _echo_submit_brief(submitted: contracts.AuthoringSubmitResultRecord) -> None:
    """The brief block of one authoring submit: outcome, ids, reason, next."""

    outcome = submitted.outcome
    if isinstance(outcome, contracts.AuthoringLanded):
        headline = "accepted"
        coordinate: str | None = outcome.accepted_coordinate.git_oid
        reason = None
        next_command = _landed_line_next(submitted.members)
    else:
        headline = (
            f"refused ({outcome.reason})"
            if isinstance(outcome, contracts.AuthoringRefused)
            else f"submitted ({submitted.status.state})"
        )
        coordinate = None
        reason = outcome.message
        next_command = outcome.next
    proposal_id = getattr(outcome, "proposal_id", None)
    if isinstance(proposal_id, str) and next_command is not None:
        next_command = _shorten_proposal_ids(next_command, (proposal_id,))
    _emit_brief(
        outcome=headline,
        ids={
            "intent": str(submitted.intent.get("intent_id")),
            "proposal": _short_proposal_id(proposal_id) if isinstance(proposal_id, str) else None,
            "coordinate": coordinate,
        },
        reason=_submit_refusal_reason(submitted) or reason,
        next_command=next_command,
    )


def _landed_line_next(members: Sequence[Mapping[str, Any]]) -> str | None:
    """A landed change that created Lines: enabling them is the next step. O(members)."""

    names = [
        str(member["path"]).removeprefix("lines/").removesuffix(".json")
        for member in members
        if str(member.get("path", "")).startswith("lines/")
        and member.get("disposition") == "create"
    ]
    return " && ".join(f"cruxible line enable {shlex.quote(name)}" for name in names) or None


def _submit_refusal_reason(submitted: Any) -> str | None:
    """Render the complete typed preflight refusal on one transcript line."""

    if submitted.status.state != "preflight_refused" or not isinstance(submitted.intent, Mapping):
        return None
    return _preflight_refusal_reason(submitted.intent.get("last_preflight"))


def _exit_if_preflight_refused(result: contracts.AuthoringPreflightResult) -> None:
    """Every authoring command refuses alike: the refusal line on stderr, exit 1.

    The record (or brief) is already on stdout; a script or agent reading the
    exit code of compile, preflight or a dry run must not see success.
    """

    if result.verdict != "passed":
        click.echo(
            f"refused: {_preflight_refusal_reason(result.model_dump(mode='json'))}", err=True
        )
        raise click.exceptions.Exit(1)


def _preflight_refusal_reason(preflight: object) -> str:
    """One transcript line for a refused preflight: every diagnostic and blocked check."""

    frontier = preflight.get("frontier") if isinstance(preflight, Mapping) else None
    diagnostics = frontier.get("diagnostics") if isinstance(frontier, Mapping) else None
    blocked_checks = frontier.get("blocked_checks") if isinstance(frontier, Mapping) else None
    if not isinstance(diagnostics, list | tuple) and not isinstance(blocked_checks, list | tuple):
        return "preflight refused without a delivered diagnostic"
    rendered: list[str] = []
    shown: set[str] = set()
    for diagnostic in diagnostics if isinstance(diagnostics, list | tuple) else ():
        if not isinstance(diagnostic, Mapping):
            continue
        code = diagnostic.get("code")
        message = diagnostic.get("message")
        if not isinstance(code, str) or not isinstance(message, str):
            continue
        one_line_message = " ".join(message.split())
        # A message that already leads with its code is not prefixed twice.
        rendered.append(
            one_line_message if one_line_message.startswith(code) else f"{code}: {one_line_message}"
        )
        shown.add(code)
    for blocked in blocked_checks if isinstance(blocked_checks, list | tuple) else ():
        if not isinstance(blocked, Mapping):
            continue
        check = blocked.get("check")
        reason = blocked.get("reason")
        blocked_by = blocked.get("blocked_by")
        if (
            not isinstance(check, str)
            or not isinstance(reason, str)
            or not isinstance(blocked_by, list | tuple)
            or not all(isinstance(dependency, str) for dependency in blocked_by)
        ):
            continue
        if blocked_by and set(blocked_by) <= shown:
            continue  # blocked only by a refusal printed above: nothing new to say
        dependencies = ", ".join(blocked_by)
        one_line_reason = " ".join(reason.split())
        rendered.append(f"blocked {check} by {dependencies}: {one_line_reason}")
    return "; ".join(rendered) or "preflight refused without a delivered diagnostic"


@authoring_group.command("status")
@click.argument("intent_id")
@handle_errors
def authoring_intent_status(intent_id: str) -> None:
    """Read what still separates an intent from acceptance.

    The answer names each remaining condition (a refusal to repair, an approval
    to collect, an activation to run) without acting for the actor who owns it.
    """

    result = _server_call(
        lambda client, instance_id: client.authoring_intent_status(instance_id, intent_id),
        command_name="cruxible authoring status",
    )
    _emit_json(result.model_dump(mode="json"))


# -- the write verbs: set, retire, write --------------------------------------------


_WRITE_FILE_V1_CLS: Any = None


def _write_file_v1_cls() -> type[Any]:
    global _WRITE_FILE_V1_CLS
    if _WRITE_FILE_V1_CLS is None:
        from pydantic import BaseModel as _BaseModel
        from pydantic import ConfigDict as _ConfigDict
        from pydantic import Field as _Field

        from cruxible_client.contracts.write import (
            Change as _Change,
        )
        from cruxible_client.contracts.write import (
            DocOp as _DocOp,
        )
        from cruxible_client.contracts.write import (
            SubjectRef as _SubjectRef,
        )
        from cruxible_client.contracts.write import (
            WriteSourceRegistration as _WriteSourceRegistration,
        )

        class _WriteFileV1(_BaseModel):
            """What ``cruxible write FILE`` reads: the changes, and why."""

            model_config = _ConfigDict(extra="forbid")

            because: str | None = _Field(
                default=None, min_length=1, description="Why; --because overrides it."
            )
            subject: _SubjectRef | None = _Field(
                default=None,
                description="The Subject (kind/id) of every change that names none.",
            )
            changes: list[_Change] = _Field(default_factory=list, max_length=500)
            docs: list[_DocOp] = _Field(default_factory=list, max_length=500)
            sources: list[_WriteSourceRegistration] = _Field(default_factory=list, max_length=500)

        _WriteFileV1.model_rebuild(
            _types_namespace={
                "_SubjectRef": _SubjectRef,
                "_Change": _Change,
                "_DocOp": _DocOp,
                "_WriteSourceRegistration": _WriteSourceRegistration,
            }
        )
        _WRITE_FILE_V1_CLS = _WriteFileV1
    return cast("type[Any]", _WRITE_FILE_V1_CLS)


def _write_options(function: Callable[..., Any]) -> Callable[..., Any]:
    for option in reversed(
        (
            click.option("--dry-run", is_flag=True, help="Run every check; write nothing."),
            click.option(
                "--no-accept",
                is_flag=True,
                help="Only propose, even when policy would let this write be accepted now.",
            ),
            click.option(
                "--at",
                "at_oid",
                default=None,
                help="The git oid (or 12+ hex prefix) you read at; refuse if the slot moved.",
            ),
            full_ids_option,
            json_option,
        )
    ):
        function = option(function)
    return function


def _write_text(outcome: WriteOutcome) -> None:
    # Claims, generations and the proposal by their handles; --full-ids keeps them whole.
    _ensure("write_outcome_lines")
    proposal_id = None if outcome.proposal is None else outcome.proposal.proposal_id
    for text, err in write_outcome_lines(outcome):
        echo_human(text, digests=(proposal_id,), err=err)


def _finish_write(outcome: WriteOutcome, *, output_json: bool) -> None:
    if output_json:
        _emit_json(outcome.model_dump(mode="json"))
    else:
        _write_text(outcome)
    if outcome.refused:
        raise SystemExit(1)


def _write_request(model: type[ResultT], fields: Mapping[str, Any], *, example: str) -> ResultT:
    _ensure("ValidationError")
    validator = getattr(model, "model_validate")
    try:
        return cast(
            ResultT,
            validator({**fields, "surface": "cli", "full_ids": full_ids_requested()}),
        )
    except ValidationError as exc:
        raise click.UsageError(
            "; ".join(_model_field_errors(exc)) + f" (example: {example})"
        ) from None


_BASED_ON_HELP = (
    "A Claim (CLM-..., or SUBJECT#FIELD for that field's one live Claim) this value was "
    "judged from, pinned at its current version; repeatable. A later revision or "
    "retirement of it flags this value in next."
)


def _based_on_option_value(based_on: tuple[str, ...], clear: bool) -> list[str] | None:
    """--based-on refs, [] for --clear-based-on, None to keep a revision's pins."""

    if clear and based_on:
        raise click.UsageError("pass --based-on or --clear-based-on, not both")
    if clear:
        return []
    if not based_on:
        return None
    return list(based_on)


def _expect_option_value(values: tuple[str, ...]) -> str | tuple[str, ...] | None:
    """``--expect`` given once is the value; given again, every live value."""

    if not values:
        return None
    return values[0] if len(values) == 1 else values


_EXPECT_HELP = (
    "Refuse unless the field holds this value now (compare-and-set); repeat it "
    "for every value of a many-valued field."
)


def _evidence_option_value(
    evidence_file: str | None,
    capture: str | None,
    workspace_root: str,
    contract: str | None = None,
    *,
    evidence_snapshot: str | None = None,
    snapshot_id: str | None = None,
    snapshot_section: str | None = None,
    snapshot_replace: bool = False,
) -> dict[str, Any] | None:
    _ensure("FileEvidence", "SnapshotEvidence", "ValidationError")
    if evidence_snapshot is None and (
        snapshot_id is not None or snapshot_section is not None or snapshot_replace
    ):
        raise click.UsageError(
            "--snapshot-id, --snapshot-section, and --snapshot-replace require --evidence-snapshot"
        )
    given = [
        flag
        for flag, value in (
            ("--evidence-file", evidence_file),
            ("--evidence-snapshot", evidence_snapshot),
            ("--capture", capture),
            ("--evidence-contract", contract),
        )
        if value is not None
    ]
    if len(given) > 1:
        raise click.UsageError(f"pass one of {', '.join(given)}, not both")
    if capture is not None:
        return {"kind": "capture", "capture": capture}
    if contract is not None:
        return {"kind": "contract", "contract": contract}
    if evidence_snapshot is not None:
        parsed_section = (
            tuple(part.strip() for part in snapshot_section.split("/") if part.strip())
            if snapshot_section is not None
            else None
        )
        try:
            snapped = SnapshotEvidence.parse(
                evidence_snapshot,
                source_id=snapshot_id,
                section=parsed_section,
                replace=snapshot_replace,
            )
        except ValidationError as exc:
            raise click.UsageError(
                f"--evidence-snapshot {evidence_snapshot!r}: PATH, PATH#ANCHOR, PATH:LINE, "
                f"PATH:START-END, or SOURCE_ID ({exc.errors(include_url=False)[0]['msg']})"
            ) from None
        return snapped.model_dump(mode="json", exclude={"observation"})
    if evidence_file is None:
        return None
    # Read on this side by the workspace write (_workspace_write), as write does.
    try:
        cited = FileEvidence.parse(evidence_file)
    except ValidationError as exc:
        raise click.UsageError(
            f"--evidence-file {evidence_file!r}: PATH#ANCHOR, PATH:LINE or PATH:START-END "
            f"({exc.errors(include_url=False)[0]['msg']})"
        ) from None
    return cited.model_dump(mode="json", exclude={"observation"})


_NONE_HELP = (
    "Write a none: FIELD holds nothing (an inverse Claim; its ClaimType declares one). "
    "Cite evidence its inverse rules admit."
)


_SECTION_HELP = (
    "FILE#Heading/Path: cite that section of a workspace file (FILE# for the preamble); "
    "with --section-body, the section this write appends and cites."
)
_SECTION_BODY_HELP = (
    "With --section: append that heading with this body (- reads stdin) and cite it, "
    "in the same write; FILE is created and catalogued if new."
)
_OWN_WORDS_HELP = "With --section: the section's text is your own words, not observed evidence."
#: The doc op id a --section-body append is cited by.
_SECTION_BODY_ID = "section"
_SECTION_BODY_EXAMPLE = (
    "cruxible set dev.item/tidy-cli status done --section notes.md#Decisions/tidy-cli "
    '--section-body "Shipped in 0.6." --because "Shipped."'
)


def _section_option_value(
    section_ref: str | None,
    section_body: str | None,
    own_words: bool,
    *,
    others: Sequence[tuple[str, object]],
    workspace_root: str,
) -> tuple[Any, list[AppendSection]]:
    """--section (and --section-body, --own-words): the evidence, and the append it cites.

    --section alone cites an existing section, as rebind and claim attest do.
    With --section-body the write appends that heading (under its parents)
    with the body and cites the new section by the append's id: prose and
    the Claim it backs land in one write. Returns (None, []) without --section.
    """
    _ensure("AppendSection", "ValidationError")

    from cruxible_client.authoring.write_evidence import rebind_evidence
    from cruxible_client.contracts.write import SectionEvidence
    from cruxible_core.cli.payloads import STDIN, _claim_stdin, read_payload_text

    if section_ref is None:
        if section_body is not None:
            raise click.UsageError(
                "--section-body needs --section FILE#Heading/Path: the heading it appends"
            )
        if own_words:
            raise click.UsageError("--own-words applies to --section")
        return None, []
    given = [flag for flag, value in others if value is not None]
    if given:
        raise click.UsageError(f"pass --section or {', '.join(given)}, not both")
    if section_body is None:
        try:
            evidence = rebind_evidence(section=section_ref, workspace=Path(workspace_root))
        except ValueError as exc:
            raise click.UsageError(f"--section: {exc}") from None
        return (evidence.model_copy(update={"own_words": True}) if own_words else evidence), []
    file, mark, rest = section_ref.partition("#")
    heading = tuple(item.strip() for item in rest.split("/") if item.strip())
    if not file or not mark or not heading:
        raise click.UsageError(
            "--section with --section-body takes FILE#Heading/Path: the heading to append"
        )
    if section_body == STDIN:
        _claim_stdin(click.get_current_context(silent=True))
        section_body = read_payload_text(STDIN)
    try:
        append = AppendSection(
            id=_SECTION_BODY_ID,
            file=file,
            under=heading[:-1],
            heading=heading[-1],
            text=section_body,
        )
    except ValidationError as exc:
        raise click.UsageError("--section: " + "; ".join(_model_field_errors(exc))) from None
    evidence = SectionEvidence(ref=_SECTION_BODY_ID, own_words=True if own_words else None)
    return evidence, [append]


@playbill_group.command("set")
@click.argument("subject")
@click.argument("field")
@click.argument("value", required=False)
@click.option("--none", "none_", is_flag=True, help=_NONE_HELP + " Leave VALUE out.")
@click.option("--because", required=True, help="Why; also the default evidence.")
@click.option(
    "--evidence-file",
    default=None,
    help=(
        "PATH#ANCHOR: cite text found once in a workspace file; or PATH:LINE / "
        "PATH:START-END: cite those lines, read here and checked to occur once. The "
        "write registers the file in the ledger if it is not yet."
    ),
)
@click.option(
    "--evidence-snapshot",
    default=None,
    help=(
        "PATH[#ANCHOR|:LINE|:START-END] or SOURCE_ID[#ANCHOR|:LINES]: snapshot an "
        "external/local file into CAS (or cite a registered snapshot) in one atomic write."
    ),
)
@click.option(
    "--snapshot-id",
    default=None,
    help="With --evidence-snapshot: explicit source_id for an updatable named snapshot slot.",
)
@click.option(
    "--snapshot-section",
    default=None,
    help="With --evidence-snapshot: Markdown Heading/Path to cite inside a UTF-8 snapshot.",
)
@click.option(
    "--snapshot-replace",
    is_flag=True,
    help="With --evidence-snapshot --snapshot-id: replace an existing named snapshot slot.",
)
@click.option(
    "--capture",
    default=None,
    help="Cite an existing Capture: its handle CAP-<12+ hex>, or its sha256 digest.",
)
@click.option(
    "--evidence-contract",
    default=None,
    help="Cite the newest verified Capture of this CaptureContract about SUBJECT.",
)
@click.option("--section", "section_ref", default=None, help=_SECTION_HELP)
@click.option("--section-body", default=None, help=_SECTION_BODY_HELP)
@click.option("--own-words", is_flag=True, help=_OWN_WORDS_HELP)
@click.option("--role", default=None, help="Only when the field permits several roles.")
@click.option("--contend", is_flag=True, help="Contest the live value instead of replacing it.")
@click.option("--expect", "expect", multiple=True, help=_EXPECT_HELP)
@click.option(
    "--expect-absent",
    is_flag=True,
    help="Refuse unless the field holds no value now (compare-and-set on an empty field).",
)
@click.option(
    "--based-on",
    "based_on",
    multiple=True,
    metavar="CLAIM_ID",
    help=_BASED_ON_HELP,
)
@click.option(
    "--clear-based-on",
    is_flag=True,
    help="Drop the based-on pins this revision would keep.",
)
@click.option(
    "--workspace-root",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False),
    help="Workspace whose files --evidence-file and --section read.",
)
@_write_options
@handle_errors
def set_value(
    subject: str,
    field: str,
    value: str | None,
    none_: bool,
    because: str,
    evidence_file: str | None,
    evidence_snapshot: str | None,
    snapshot_id: str | None,
    snapshot_section: str | None,
    snapshot_replace: bool,
    capture: str | None,
    evidence_contract: str | None,
    section_ref: str | None,
    section_body: str | None,
    own_words: bool,
    role: str | None,
    contend: bool,
    expect: tuple[str, ...],
    expect_absent: bool,
    based_on: tuple[str, ...],
    clear_based_on: bool,
    workspace_root: str,
    dry_run: bool,
    no_accept: bool,
    at_oid: str | None,
    output_json: bool,
) -> None:
    """Set FIELD of SUBJECT (kind/id) to VALUE, replacing the live value.

    The Claim it replaces is found for you. SUBJECT may also be kind/<key
    value> as written (kind/CVE-2021-44228): a one-key kind's Subject that does
    not exist yet is added by that key. VALUE is text: an enum member, a number or true/false
    for such fields, a JSON array (e.g. '["a", "b"]') for a list<T> collection field, a Subject
    as kind/id, or bounded text (ordinary string fields keep text starting with '[' verbatim).
    --none instead states that FIELD holds nothing (a none), replacing the live value.
    --based-on CLM-... pins a Claim the value was judged from: a later revision
    or retirement of it flags this value in next (claim_dependency_stale).
    --section FILE#Heading/Path cites that section; with --section-body the
    write appends it and cites it in one step (reasoning past a 280-character
    --because goes there).
    """
    _ensure("SetRequest", "WriteRequest", "as_write_request")

    if expect_absent and expect:
        raise click.UsageError("pass --expect or --expect-absent, not both")
    if none_ == (value is not None):
        raise click.UsageError("pass VALUE, or --none for a field that holds nothing; not both")
    section_evidence, docs = _section_option_value(
        section_ref,
        section_body,
        own_words,
        others=(
            ("--evidence-file", evidence_file),
            ("--evidence-snapshot", evidence_snapshot),
            ("--capture", capture),
            ("--evidence-contract", evidence_contract),
        ),
        workspace_root=workspace_root,
    )
    request = _write_request(
        SetRequest,
        {
            "subject": subject,
            "field": field,
            "value": {"none": None} if none_ else value,
            "because": because,
            "evidence": section_evidence
            or _evidence_option_value(
                evidence_file,
                capture,
                workspace_root,
                evidence_contract,
                evidence_snapshot=evidence_snapshot,
                snapshot_id=snapshot_id,
                snapshot_section=snapshot_section,
                snapshot_replace=snapshot_replace,
            ),
            "role": role,
            "contend": contend,
            "expect": () if expect_absent else _expect_option_value(expect),
            "based_on": _based_on_option_value(based_on, clear_based_on),
            "dry_run": dry_run,
            "accept": "never" if no_accept else "if_allowed",
            "at": at_oid,
        },
        example='cruxible set dev.item/tidy-cli status done --because "Shipped."',
    )
    if evidence_file is not None or evidence_snapshot is not None or section_evidence is not None:
        written = as_write_request(request)
        if docs:
            # The append the section evidence cites, in the same change set.
            written = _write_request(
                WriteRequest,
                {**dict(written), "docs": docs},
                example=_SECTION_BODY_EXAMPLE,
            )
        _workspace_write(
            written,
            workspace_root=workspace_root,
            command_name="cruxible set",
            output_json=output_json,
        )
        return
    outcome = _server_call(
        lambda client, instance_id: client.write(instance_id, request=as_write_request(request)),
        command_name="cruxible set",
    )
    _finish_write(outcome, output_json=output_json)


@playbill_group.command("add")
@click.argument("subject")
@click.argument("field")
@click.argument("value")
@click.option(
    "--none",
    "none_",
    is_flag=True,
    help=_NONE_HELP.replace("holds nothing", "does not hold VALUE")
    + " VALUE is the value (or key value) it does not hold.",
)
@click.option("--because", required=True, help="Why; also the default evidence.")
@click.option(
    "--evidence-file",
    default=None,
    help=(
        "PATH#ANCHOR: cite text found once in a workspace file; or PATH:LINE / "
        "PATH:START-END: cite those lines, read here and checked to occur once. The "
        "write registers the file in the ledger if it is not yet."
    ),
)
@click.option(
    "--evidence-snapshot",
    default=None,
    help=(
        "PATH[#ANCHOR|:LINE|:START-END] or SOURCE_ID[#ANCHOR|:LINES]: snapshot an "
        "external/local file into CAS (or cite a registered snapshot) in one atomic write."
    ),
)
@click.option(
    "--snapshot-id",
    default=None,
    help="With --evidence-snapshot: explicit source_id for an updatable named snapshot slot.",
)
@click.option(
    "--snapshot-section",
    default=None,
    help="With --evidence-snapshot: Markdown Heading/Path to cite inside a UTF-8 snapshot.",
)
@click.option(
    "--snapshot-replace",
    is_flag=True,
    help="With --evidence-snapshot --snapshot-id: replace an existing named snapshot slot.",
)
@click.option(
    "--capture",
    default=None,
    help="Cite an existing Capture: its handle CAP-<12+ hex>, or its sha256 digest.",
)
@click.option(
    "--evidence-contract",
    default=None,
    help="Cite the newest verified Capture of this CaptureContract about SUBJECT.",
)
@click.option("--section", "section_ref", default=None, help=_SECTION_HELP)
@click.option("--section-body", default=None, help=_SECTION_BODY_HELP)
@click.option("--own-words", is_flag=True, help=_OWN_WORDS_HELP)
@click.option("--role", default=None, help="Only when the field permits several roles.")
@click.option(
    "--expect-absent",
    is_flag=True,
    help="Refuse when the value is already there, instead of answering it as done.",
)
@click.option(
    "--based-on",
    "based_on",
    multiple=True,
    metavar="CLAIM_ID",
    help=_BASED_ON_HELP,
)
@click.option(
    "--clear-based-on",
    is_flag=True,
    help="Drop the based-on pins this revision would keep.",
)
@click.option(
    "--workspace-root",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False),
    help="Workspace whose files --evidence-file and --section read.",
)
@_write_options
@handle_errors
def add_value(
    subject: str,
    field: str,
    value: str,
    none_: bool,
    because: str,
    evidence_file: str | None,
    evidence_snapshot: str | None,
    snapshot_id: str | None,
    snapshot_section: str | None,
    snapshot_replace: bool,
    capture: str | None,
    evidence_contract: str | None,
    section_ref: str | None,
    section_body: str | None,
    own_words: bool,
    role: str | None,
    expect_absent: bool,
    based_on: tuple[str, ...],
    clear_based_on: bool,
    workspace_root: str,
    dry_run: bool,
    no_accept: bool,
    at_oid: str | None,
    output_json: bool,
) -> None:
    """Add VALUE to many-valued FIELD of SUBJECT (kind/id), beside the values there.

    A value already there is answered as done (--expect-absent refuses instead).
    A Subject of a known kind that does not exist yet is added. VALUE is text, as
    for set: a Subject as kind/id for a Subject-valued field. --none adds a none:
    FIELD does not hold VALUE (retire a value it holds in the same write file).
    --section-body appends the --section heading and cites it in the same write.
    """
    _ensure("WriteRequest")

    section_evidence, docs = _section_option_value(
        section_ref,
        section_body,
        own_words,
        others=(
            ("--evidence-file", evidence_file),
            ("--evidence-snapshot", evidence_snapshot),
            ("--capture", capture),
            ("--evidence-contract", evidence_contract),
        ),
        workspace_root=workspace_root,
    )
    request = _write_request(
        WriteRequest,
        {
            "docs": docs,
            "changes": [
                {
                    "op": "add",
                    "subject": subject,
                    "field": field,
                    "value": {"none": value} if none_ else value,
                    "evidence": section_evidence
                    or _evidence_option_value(
                        evidence_file,
                        capture,
                        workspace_root,
                        evidence_contract,
                        evidence_snapshot=evidence_snapshot,
                        snapshot_id=snapshot_id,
                        snapshot_section=snapshot_section,
                        snapshot_replace=snapshot_replace,
                    ),
                    "role": role,
                    "expect_absent": expect_absent,
                    "based_on": _based_on_option_value(based_on, clear_based_on),
                }
            ],
            "because": because,
            "dry_run": dry_run,
            "accept": "never" if no_accept else "if_allowed",
            "at": at_oid,
        },
        example=(
            'cruxible add dev.item/tidy-cli governs dev.item/cli-docs --because "Linked in review."'
        ),
    )
    _workspace_write(
        request,
        workspace_root=workspace_root,
        command_name="cruxible add",
        output_json=output_json,
    )


@playbill_group.command("retire")
@click.argument("target")
@click.argument("field", required=False)
@click.argument("value", required=False)
@click.option("--because", required=True, help="Why it ends.")
@click.option(
    "--reason",
    type=click.Choice(["was-rescinded", "was-wrong", "superseded"]),
    default="was-rescinded",
    show_default=True,
    help="was-rescinded: withdrawn; was-wrong: it was false; superseded: its shape is gone.",
)
@click.option("--expect", "expect", multiple=True, help=_EXPECT_HELP)
@click.option(
    "--with-claims",
    is_flag=True,
    help="Retiring a Subject: also retire its live Claims, under --reason.",
)
@_write_options
@handle_errors
def retire(
    target: str,
    field: str | None,
    value: str | None,
    because: str,
    reason: str,
    expect: tuple[str, ...],
    with_claims: bool,
    dry_run: bool,
    no_accept: bool,
    at_oid: str | None,
    output_json: bool,
) -> None:
    """Retire one live Claim, or a Subject: TARGET is a Claim ID, or kind/id.

    With FIELD (and VALUE, when FIELD holds several), TARGET's Claim in that
    field retires; Claims that depend on it retire with it, in the same change
    set. TARGET alone as kind/id retires the Subject and its key Claims: its
    other live Claims retire only with --with-claims, and Claims of other
    Subjects whose value it is must be re-pointed or retired first (the refusal
    lists each). To merge, alias the survivor with this Subject's id first.
    """
    _ensure("RetireRequest")

    if value is not None and field is None:
        raise click.UsageError("VALUE needs FIELD: cruxible retire SUBJECT FIELD VALUE")
    if with_claims and field is not None:
        raise click.UsageError("--with-claims retires a Subject: pass kind/id without FIELD")
    slot: dict[str, object] | None = None
    if field is not None:
        from cruxible_client.contracts.claim_handles import parse_claim_slot_ref

        if parse_claim_slot_ref(target) is not None:
            raise click.UsageError(
                "TARGET already names a field (kind/id#field); omit FIELD, or pass SUBJECT FIELD"
            )
        slot = {"subject": target, "field": field}
        if value is not None:
            slot["value"] = value
    request = _write_request(
        RetireRequest,
        {
            "target": target if slot is None else slot,
            "because": because,
            "reason": reason,
            "expect": _expect_option_value(expect),
            "with_claims": with_claims,
            "dry_run": dry_run,
            "accept": "never" if no_accept else "if_allowed",
            "at": at_oid,
        },
        example='cruxible retire dev.item/tidy-cli#status --because "Wrong."',
    )
    outcome = _server_call(
        lambda client, instance_id: client.write(instance_id, request=as_write_request(request)),
        command_name="cruxible retire",
    )
    _finish_write(outcome, output_json=output_json)


@playbill_group.command("rebind")
@click.argument("claim", required=False)
@click.option(
    "--from-capture",
    "from_capture",
    default=None,
    help="CAP-... or digest, instead of CLAIM: re-bind every live Claim citing this Capture "
    "onto the supplied evidence (at most 500).",
)
@click.option("--because", required=True, help="Why the new text backs it.")
@click.option(
    "--file",
    "file_anchor",
    default=None,
    help="FILE#ANCHOR: the text, found once in a workspace file, the Claim rests on now.",
)
@click.option(
    "--section",
    "section_ref",
    default=None,
    help="FILE#Heading/Path: the section the Claim rests on now (FILE# for the preamble).",
)
@click.option(
    "--snapshot",
    "snapshot_ref",
    default=None,
    help="PATH[#ANCHOR|:LINES] or SOURCE_ID[#ANCHOR|:LINES]: snapshot evidence to rebind onto.",
)
@click.option(
    "--snapshot-id",
    default=None,
    help="With --snapshot: explicit source_id for an updatable named snapshot slot.",
)
@click.option(
    "--snapshot-section",
    default=None,
    help="With --snapshot: Markdown Heading/Path to cite inside a UTF-8 snapshot.",
)
@click.option(
    "--snapshot-replace",
    is_flag=True,
    help="With --snapshot --snapshot-id: replace an existing named snapshot slot.",
)
@click.option(
    "--capture",
    "capture_ref",
    default=None,
    help="CAP-... or digest: a fresh Capture, under the replaced citation's contract.",
)
@click.option(
    "--citation",
    default=None,
    help="The citation to replace (12+ hex); default: the Claim's one citation of FILE "
    "or of the Capture's contract.",
)
@click.option(
    "--workspace-root",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False),
    help="Workspace whose files FILE is read through.",
)
@_write_options
@handle_errors
def rebind(
    claim: str | None,
    from_capture: str | None,
    because: str,
    file_anchor: str | None,
    section_ref: str | None,
    snapshot_ref: str | None,
    snapshot_id: str | None,
    snapshot_section: str | None,
    snapshot_replace: bool,
    capture_ref: str | None,
    citation: str | None,
    workspace_root: str,
    dry_run: bool,
    no_accept: bool,
    at_oid: str | None,
    output_json: bool,
) -> None:
    """Re-cite CLAIM on the text it rests on now, or on a fresh Capture.

    The statement stays as it is: the named citation is replaced by the new
    one, recorded as one revision of the same Claim (history shows it as
    rebound). FILE is a workspace file's path or source name. --capture
    replaces a Capture citation with a fresh Capture under the same contract,
    which is how a Claim whose Capture was erased moves onto a new
    observation. A value that changed is restated with set; a Claim that no
    longer holds is retired.

    --from-capture CAP, instead of CLAIM, re-binds every live Claim citing
    CAP onto the supplied evidence in one write, each replacing its citation of
    CAP; it takes no --citation.
    """
    _ensure("WriteRequest", "rebind_evidence")

    if (claim is None) == (from_capture is None):
        raise click.UsageError("pass CLAIM or --from-capture CAP, not both")
    if from_capture is not None and citation is not None:
        raise click.UsageError(
            "--from-capture selects each Claim’s citation of that Capture. Omit --citation."
        )
    if snapshot_ref is None and (
        snapshot_id is not None or snapshot_section is not None or snapshot_replace
    ):
        raise click.UsageError(
            "--snapshot-id, --snapshot-section, and --snapshot-replace require --snapshot"
        )
    try:
        evidence = rebind_evidence(
            file=file_anchor,
            section=section_ref,
            capture=capture_ref,
            snapshot=snapshot_ref,
            snapshot_id=snapshot_id,
            snapshot_section=snapshot_section,
            snapshot_replace=snapshot_replace,
            workspace=Path(workspace_root),
        )
    except ValueError as exc:
        raise click.UsageError(f"--file / --section / --snapshot / --capture: {exc}") from None
    change: dict[str, object] = {"op": "rebind", "evidence": evidence}
    if from_capture is not None:
        change["from_capture"] = from_capture
    else:
        assert claim is not None
        change["target"] = claim
    if citation is not None:
        change["citation"] = citation
    request = _write_request(
        WriteRequest,
        {
            "changes": [change],
            "because": because,
            "dry_run": dry_run,
            "accept": "never" if no_accept else "if_allowed",
            "at": at_oid,
        },
        example=(
            "cruxible rebind arch.premise/foo#status "
            '--section docs/acme.md#Pricing --because "The price moved to its own section."'
        ),
    )
    _workspace_write(
        request,
        workspace_root=workspace_root,
        command_name="cruxible rebind",
        output_json=output_json,
    )


@playbill_group.command("write")
@click.argument("file", required=False, type=PayloadFile())
@click.option("--because", default=None, help="Why; overrides the file's because.")
@click.option("--schema", is_flag=True, help="Print the JSON schema FILE is validated against.")
@click.option(
    "--example",
    "example",
    is_flag=True,
    help="Print a worked FILE (docs, create, set with file and section evidence, based_on).",
)
@click.option(
    "--workspace-root",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False),
    help="Workspace whose file catalog file evidence reads.",
)
@click.option(
    "--based-on",
    "based_on",
    multiple=True,
    metavar="CLAIM_ID",
    help=_BASED_ON_HELP + " Applies to each set and add change that names no based_on.",
)
@_write_options
@handle_errors
def write_changes(
    file: str | None,
    because: str | None,
    schema: bool,
    example: bool,
    workspace_root: str,
    based_on: tuple[str, ...],
    dry_run: bool,
    no_accept: bool,
    at_oid: str | None,
    output_json: bool,
) -> None:
    """Apply FILE's document edits and create, set, add and retire changes.

    FILE (YAML or JSON; - reads stdin) holds {"because": ..., "changes": [...]},
    or a bare list of changes with --because. Each change is {"op": "set" |
    "add", "subject", "field", "value"}, {"op": "retire", "target"} or {"op":
    "create", "label", "subject_kind", "key"}, where key is one value or
    {field: value, ...} (e.g. {"occurrence": "kind/id", "vulnerability":
    "kind/id"}); other changes name a created Subject {"created": label}, as
    subject or value. A top-level "subject" is
    the Subject of every change that names none. Optional docs hold append
    {file, under, text} or replace {file, section, text, expect}. Paths are
    heading lists; [] selects the preamble. Section evidence {kind: section,
    file, section} cites the edited text in the same call.

    --example prints a worked FILE to start from (cruxible write --example >
    changes.json); --schema prints the JSON schema FILE is validated against.
    With a Python environment, the typed SDK (cruxible python, with
    .cruxible/world.pyi) writes the same changes without hand-written JSON.
    """
    _ensure("AddChange", "DataValidationError", "SetChange", "ValidationError", "WriteRequest")

    if schema and example:
        raise click.UsageError("pass --schema or --example, not both")
    if schema:
        _emit_json(_write_file_v1_cls().model_json_schema())
        return
    if example:
        from cruxible_client.authoring.examples import WRITE_FILE_EXAMPLE

        click.echo(WRITE_FILE_EXAMPLE, nl=False)
        return
    if file is None:
        raise click.UsageError(
            "pass FILE, --example for a worked FILE, or --schema to see what FILE holds"
        )
    source = payload_label(file)
    payload = read_payload_document(file)
    if isinstance(payload, list):
        payload = {"changes": payload}
    try:
        parsed = _write_file_v1_cls().model_validate(payload)
    except ValidationError as exc:
        raise DataValidationError(
            f"{source} is not a valid write file (cruxible write --schema prints it)",
            errors=_model_field_errors(exc),
        ) from exc
    rationale = because or parsed.because
    if rationale is None:
        raise click.UsageError("give the write a reason: --because, or because in FILE")
    changes: Sequence[Change] = parsed.changes
    if based_on:
        changes = tuple(
            change.model_copy(update={"based_on": _based_on_option_value(based_on, False)})
            if isinstance(change, SetChange | AddChange) and change.based_on is None
            else change
            for change in changes
        )
    request = _write_request(
        WriteRequest,
        {
            "changes": changes,
            "docs": parsed.docs,
            "sources": parsed.sources,
            "subject": parsed.subject,
            "because": rationale,
            "dry_run": dry_run,
            "accept": "never" if no_accept else "if_allowed",
            "at": at_oid,
        },
        example="cruxible write changes.yaml",
    )
    _workspace_write(
        request,
        workspace_root=workspace_root,
        command_name="cruxible write",
        output_json=output_json,
    )


def _workspace_write(
    request: WriteRequest,
    *,
    workspace_root: str,
    command_name: str = "cruxible write",
    send: Callable[[WriteRequest], WriteOutcome] | None = None,
    output_json: bool,
) -> None:
    """Send a write through the workspace seam: cited files/snapshots are observed here."""
    _ensure("write_workspace")

    from cruxible_client.contracts.errors import WriteRefusalError
    from cruxible_core.cli.commands._common import _echo_refusal, _get_client

    submitted = False

    def _lazy_client() -> tuple[Any, str]:
        return _get_client(), _require_instance_id()

    def _submit(observed: WriteRequest) -> WriteOutcome:
        nonlocal submitted
        submitted = True
        if send is not None:
            return send(observed)
        return _server_call(
            lambda client, instance_id: client.write(instance_id, request=observed),
            command_name=command_name,
        )

    try:
        outcome = write_workspace(
            request,
            workspace=Path(workspace_root),
            submit=_submit,
            client_factory=None if send is not None else _lazy_client,
        )
    except WriteRefusalError as exc:
        # A write refused while observing files never reached the daemon.
        if submitted or output_json:
            raise
        _echo_refusal(
            "not submitted",
            code=exc.error_code,
            message=exc.detail,
            change=exc.change,
            candidates=exc.candidates,
            repair=exc.repair_line,
        )
        raise SystemExit(1) from None
    _finish_write(outcome, output_json=output_json)


@playbill_group.command("note")
@click.argument("file")
@click.option(
    "--text",
    required=True,
    help="The section to append; it starts with its heading, or is the body under --heading.",
)
@click.option(
    "--heading",
    default=None,
    help="The new heading's text, once; written at the depth --under needs.",
)
@click.option(
    "--under",
    default=None,
    help="Heading/Path to append under (default: the end of FILE, at TEXT's level).",
)
@click.option(
    "--about",
    "subjects",
    multiple=True,
    required=True,
    help="A Subject (kind/id) the note is about; repeat for more.",
)
@click.option("--because", required=True, help="Why this note is recorded.")
@click.option(
    "--workspace-root",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False),
    help="Workspace whose file catalog FILE is read through.",
)
@_write_options
@handle_errors
def note(
    file: str,
    text: str,
    heading: str | None,
    under: str | None,
    subjects: tuple[str, ...],
    because: str,
    workspace_root: str,
    dry_run: bool,
    no_accept: bool,
    at_oid: str | None,
    output_json: bool,
) -> None:
    """Append a section to FILE and link it about Subjects: a note, never a Claim.

    Shorthand for one write: an append of TEXT plus an about change on the new
    section. Same governance as write; the file is written once admitted. A
    note retains the section's bytes; backlinks on each Subject list it.
    """
    _ensure("WriteRequest")

    request = _write_request(
        WriteRequest,
        {
            "docs": [
                {
                    "op": "append",
                    "id": "note",
                    "file": file,
                    "under": [] if under is None else [p for p in under.split("/") if p],
                    "text": text,
                    **({} if heading is None else {"heading": heading}),
                }
            ],
            "changes": [{"op": "about", "ref": "note", "subjects": list(subjects)}],
            "because": because,
            "dry_run": dry_run,
            "accept": "never" if no_accept else "if_allowed",
            "at": at_oid,
        },
        example=(
            'cruxible note notes/triage.md --text "## wi-1\nBlocked on review." '
            '--about project.work_item/wi-1 --because "Triage context"'
        ),
    )

    _workspace_write(
        request,
        workspace_root=workspace_root,
        command_name="cruxible note",
        output_json=output_json,
    )


@playbill_group.command("link")
@click.argument("source", metavar="FILE[#Heading/Path]")
@click.option(
    "--about",
    "subjects",
    multiple=True,
    help="With FILE#Heading/Path: a Subject (kind/id) the section is about; repeat for more.",
)
@click.option(
    "--guides",
    "guides",
    multiple=True,
    help="With a registered FILE: ClaimType:NAME or Procedure:NAME it guides; repeat for more.",
)
@click.option("--unlink", is_flag=True, help="Remove the named links instead of adding them.")
@click.option("--because", default=None, help="With --about: why the note is linked.")
@click.option(
    "--name",
    "proposal_name",
    default=None,
    help="With --guides: the Document proposal's name (default: link-<file>).",
)
@click.option(
    "--workspace-root",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False),
    help="Workspace whose file catalog FILE is read through.",
)
@_write_options
@handle_errors
def link(
    source: str,
    subjects: tuple[str, ...],
    guides: tuple[str, ...],
    unlink: bool,
    because: str | None,
    proposal_name: str | None,
    workspace_root: str,
    dry_run: bool,
    no_accept: bool,
    at_oid: str | None,
    output_json: bool,
) -> None:
    """Link a section about Subjects (a note), or a registered page as guidance.

    FILE#Heading/Path --about kind/id links that section about Subjects: a
    note on what the text says, in the value lane under the same governance as
    write; backlinks on the Subject list it. FILE --guides ClaimType:NAME (or
    Procedure:NAME) links the whole registered page to a definition as its
    review guidance: the link is recorded on the file's entry in files.yaml
    and the Document's next revision is proposed from the file's bytes plus
    its links (later files propose keeps them); proposal review shows it.
    FILE is a path or a catalog name. --unlink removes the named links.
    """

    from cruxible_client.authoring.links import (
        LINK_ONE_LANE,
        about_link_request,
        link_guides,
    )
    from cruxible_client.contracts.errors import WriteRefusalError
    from cruxible_core.cli.commands._common import _echo_refusal

    accept: Literal["if_allowed", "never"] = "never" if no_accept else "if_allowed"
    try:
        if bool(subjects) == bool(guides):
            raise WriteRefusalError(
                LINK_ONE_LANE,
                "link takes --about (a section's note) or --guides (a page's guidance), "
                + ("not both" if subjects else "and got neither"),
                repair_line=(
                    'cruxible link FILE#Heading --about kind/id --because "..."; or '
                    "cruxible link FILE --guides ClaimType:NAME"
                ),
            )
        if subjects:
            if because is None:
                raise click.UsageError("--about records a note: give it --because")
            if proposal_name is not None:
                raise click.UsageError("--name names a --guides proposal; --about is a write")
            request = about_link_request(
                source,
                subjects=subjects,
                unlink=unlink,
                because=because,
                dry_run=dry_run,
                accept=accept,
                at=at_oid,
            )
        elif because is not None:
            raise click.UsageError(
                "--because goes with --about; a --guides link is a Document proposal "
                "(name it with --name)"
            )
    except WriteRefusalError as exc:
        if output_json:
            raise
        _echo_refusal(
            "not submitted", code=exc.error_code, message=exc.detail, repair=exc.repair_line
        )
        raise SystemExit(1) from None
    if subjects:
        _workspace_write(
            request,
            workspace_root=workspace_root,
            command_name="cruxible link",
            output_json=output_json,
        )
        return

    def call(client: CruxibleClient, instance_id: str) -> Any:
        return link_guides(
            client,
            instance_id,
            workspace=Path(workspace_root),
            source=source,
            guides=guides,
            unlink=unlink,
            proposal_name=proposal_name,
            dry_run=dry_run,
            accept=accept,
            at=at_oid,
        )

    try:
        outcome = _server_call(call, command_name="cruxible link")
    except WriteRefusalError as exc:
        if output_json:
            raise
        _echo_refusal(
            "not submitted", code=exc.error_code, message=exc.detail, repair=exc.repair_line
        )
        raise SystemExit(1) from None
    refused = (
        not outcome.catalog_written
        and not outcome.catalog_conflict
        and not outcome.proposal.status.startswith("would_")
    )
    if output_json:
        _emit_json(outcome.model_dump(mode="json"))
        if refused or outcome.catalog_conflict:
            raise SystemExit(1)
        return
    result = outcome.proposal
    targets = ", ".join(item.target_identity for item in outcome.links if item.relation == "guides")
    click.echo(f"{outcome.file}: guides {targets or 'nothing'} ({result.status})")
    if outcome.declared_document:
        click.echo(f"Declared Document {outcome.document_id} on its catalog entry")
    admission = result.proposal.get("admission")
    proposal_id = admission.get("proposal_id") if isinstance(admission, dict) else None
    if proposal_id:
        click.echo(f"Proposal: {proposal_id}")
    _echo_landing(result.outcome)
    if outcome.catalog_written:
        click.echo("Recorded in files.yaml; files propose keeps these links")
    elif result.status.startswith("would_"):
        click.echo(
            f"Preview at {result.accepted_coordinate.git_oid}; nothing was written. "
            f"Commit it: rerun without --dry-run, with --at {result.accepted_coordinate.git_oid}"
        )
    elif outcome.catalog_conflict:
        click.echo(
            "the catalog changed this entry meanwhile, so the links were not recorded there; "
            "run the same link again to record them"
        )
        raise SystemExit(1)
    elif refused:
        click.echo("The proposal was refused; files.yaml is unchanged")
        raise SystemExit(1)


@playbill_group.command("section")
@click.argument("locator")
@click.option(
    "--workspace-root",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False),
    help="Workspace whose file catalog LOCATOR's file is read through.",
)
@json_option
@handle_errors
def section_read(locator: str, workspace_root: str, output_json: bool) -> None:
    """Read one section of a catalogued Markdown file: LOCATOR is FILE#Heading/Path.

    FILE is the file's path or its files.yaml name; FILE# reads the preamble.
    Prints the section's own body (its heading and prose, up to its first
    subsection) and the subsections to read next. The locators get, backlinks
    and floor cards print read here; --json adds the digest a citation records.
    Reads the workspace only; the daemon is not asked.
    """

    from cruxible_client.authoring.section_read import SectionReadError, read_section
    from cruxible_core.cli.commands._common import _echo_refusal

    try:
        try:
            result = _server_call(
                lambda client, instance_id: read_section(
                    Path(workspace_root),
                    locator,
                    client=client,
                    instance_id=instance_id,
                ),
                command_name="cruxible section",
            )
        except click.UsageError:
            # Unconfigured / offline workspace with no target instance falls back locally.
            result = read_section(Path(workspace_root), locator)
    except SectionReadError as exc:
        _echo_refusal(
            "not read",
            code=exc.code,
            message=exc.message,
            candidates=exc.candidates,
            repair=exc.repair,
        )
        raise SystemExit(1) from None
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    click.echo(result.text, nl=not result.text.endswith("\n"))
    if result.subsections:
        prefix = "/".join(result.section)
        click.echo(
            "subsections: "
            + ", ".join(
                shlex.quote(f"{result.path}#{prefix + '/' if prefix else ''}{name}")
                for name in result.subsections
            )
        )


def _echo_history(history: Any) -> None:
    _ensure("history_lines")
    for line in history_lines(history):
        click.echo(line)


def _echo_proposed_reason(reason: Any) -> None:
    _ensure("proposed_reason_lines")
    for line in proposed_reason_lines(reason):
        click.echo(line)


@playbill_group.group("block")
def block_group() -> None:
    """Maintain local declarations without rendering or replacing authored prose."""


@block_group.command("depublish")
@click.argument("file_id")
@click.argument("block_id")
@change_control_options
@json_option
@handle_errors
def depublish_projection(
    file_id: str, block_id: str, dry_run: bool | None, at: str | None, output_json: bool
) -> None:
    """Release the declared registration that demands one page block.

    FILE_ID is the stored projection file identity; the file and catalog entry
    need not still exist.

    The registration is what `next` reads to decide a removed marker is a
    blocking row. Releasing it does not edit the page and does not touch the
    block's backings: strip the markers with `block detach PAGE` or by hand,
    and use this when the block itself is not coming back.
    """

    result = _server_call(
        lambda client, instance_id: client.depublish_block(
            instance_id,
            file_id,
            block_id,
            dry_run=dry_run,
            at=at,
        ),
        command_name="cruxible block depublish",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    click.echo(f"{result.source_id}#{result.block_id}: {result.outcome}")
    echo_preview_next(result.outcome, result.coordinate)


@block_group.command("repin")
@click.argument("file")
@click.argument("block_id")
@click.option("--claim", "claims", multiple=True, help="Accepted Claim backing identity.")
@click.option("--query", "queries", multiple=True, help="Accepted QueryDefinition identity.")
@click.option(
    "--artifact", "artifacts", multiple=True, help="Subject or ClaimType qualified identity."
)
@click.option("--clear-claims", is_flag=True)
@click.option("--clear-queries", is_flag=True)
@click.option("--clear-artifacts", is_flag=True)
@click.option("--currency-policy", type=click.Choice(["warn", "require_current"]), default=None)
@click.option(
    "--backing",
    "backing_digest",
    default=None,
    help="Exact successor artifact digest selected from an ambiguity refusal.",
)
@click.option(
    "--params",
    "parameters",
    multiple=True,
    help="Canonical JSON object corresponding positionally to each --query.",
)
@click.option("--workspace-root", default=".", show_default=True, type=click.Path(file_okay=False))
@click.option("--evaluation-time", default=None, help="Explicit absolute ISO-8601 instant.")
@click.option(
    "--render",
    is_flag=True,
    help="Write the block body as a table or list from its one --query backing.",
)
@click.option("--dry-run", is_flag=True, help="Compute and check the stamp; write nothing.")
@json_option
@handle_errors
def repin_projection(
    file: str,
    block_id: str,
    claims: tuple[str, ...],
    queries: tuple[str, ...],
    artifacts: tuple[str, ...],
    clear_claims: bool,
    clear_queries: bool,
    clear_artifacts: bool,
    currency_policy: Literal["warn", "require_current"] | None,
    backing_digest: str | None,
    parameters: tuple[str, ...],
    workspace_root: str,
    evaluation_time: str | None,
    render: bool,
    dry_run: bool,
    output_json: bool,
) -> None:
    """Stamp one block's marker from its backings and declare it to the instance.

    FILE is the page: its workspace path or its file catalog name. The client
    reads the backings and computes the stamp, rewrites the opening marker and
    then declares the block, creating its registration the first time. The
    authored body is kept as written, unless ``--render`` writes it from the
    block's one query backing (a table, or a list when the query projects no
    fields). A body that is still its query's rendering is rendered again, so
    a repin never stamps an old table current.
    """
    _ensure(
        "CanonicalEncodingError",
        "canonical_bytes",
        "parse_artifact_identity",
        "repin_projection_block",
    )

    if (clear_claims and claims) or (clear_queries and queries) or (clear_artifacts and artifacts):
        raise click.ClickException("a backing category cannot be cleared and replaced together")
    if backing_digest is not None and (
        claims
        or queries
        or parameters
        or artifacts
        or clear_claims
        or clear_queries
        or clear_artifacts
    ):
        raise click.ClickException(
            "--backing cannot be combined with --claim, --query, or --params"
        )
    if parameters and len(parameters) != len(queries):
        raise click.ClickException("--params must appear once for each --query or not at all")
    resolved: list[tuple[str, Mapping[str, object]]] = []
    for index, name in enumerate(queries):
        if parameters:
            try:
                payload = json.loads(parameters[index])
                if (
                    not isinstance(payload, dict)
                    or canonical_bytes(payload).decode() != parameters[index]
                ):
                    raise ValueError("expected one canonical JSON object")
            except (CanonicalEncodingError, ValueError, TypeError) as exc:
                raise click.ClickException(
                    f"--params for query {name!r} is not canonical JSON"
                ) from exc
        else:
            payload = {}
        resolved.append((name, payload))
    try:
        instant = (
            datetime.now(UTC)
            if evaluation_time is None
            else datetime.fromisoformat(evaluation_time.replace("Z", "+00:00"))
        )
    except ValueError as exc:
        raise click.ClickException(
            "--evaluation-time must be an absolute ISO-8601 instant"
        ) from exc
    stamp = _server_call(
        lambda client, instance_id: repin_projection_block(
            client,
            instance_id,
            workspace=workspace_root,
            file=file,
            block_id=block_id,
            claims=claims if claims or clear_claims else None,
            queries=resolved if queries or clear_queries else None,
            artifacts=tuple(parse_artifact_identity(x) for x in artifacts)
            if artifacts or clear_artifacts
            else None,
            currency_policy=currency_policy,
            backing_digest=backing_digest,
            evaluation_time=instant,
            render=render,
            dry_run=dry_run,
        ),
        command_name="cruxible block repin",
    )
    if output_json:
        _emit_json(stamp.model_dump(mode="json"))
        return
    if dry_run:
        click.echo(
            f"Would repin {file}#{block_id} at generation {stamp.declared_generation}; "
            "nothing was written."
        )
        return
    click.echo(f"Repinned {file}#{block_id} at generation {stamp.declared_generation}.")


@block_group.command("sync")
@click.argument("paths", nargs=-1, type=click.Path(dir_okay=False))
@click.option("--all", "all_files", is_flag=True, help="Check every catalog file.")
@click.option(
    "--workspace-root",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False),
    help="The attached workspace whose pages are checked.",
)
@click.option(
    "--check",
    is_flag=True,
    help="Only report each block's drift: re-render nothing, record nothing, write nothing.",
)
@json_option
@handle_errors
def sync_projection(
    paths: tuple[str, ...],
    all_files: bool,
    workspace_root: str,
    check: bool,
    output_json: bool,
) -> None:
    """Check each block against its backings, and re-render what is a projection of state.

    Each block reads unchanged, stale (its backing moved), dirty (its prose
    moved from the stamp: re-check and repin) or skipped (unstamped). A stale
    block whose body is its query's rendering (`block repin --render`) is
    derived from state, so sync re-renders it from the query at the head and
    repins it (rendered); stale prose is only reported, since repinning it is
    the author declaring the text right. Sync then records the declared blocks
    of the pages it checked for block-churn detection. --check is the pure
    report. Exits non-zero on a refusal, which a require_current block's drift
    is.
    """
    _ensure("sync_projection_blocks")

    result = _server_call(
        lambda client, instance_id: sync_projection_blocks(
            client,
            instance_id,
            workspace=workspace_root,
            paths=paths,
            all_files=all_files,
            converge_at=None if check else datetime.now(UTC),
        ),
        command_name="cruxible block sync",
    )
    _echo_block_sync(result, output_json=output_json)
    if result.has_refusals:
        raise click.exceptions.Exit(1)


@block_group.command("detach")
@click.argument("paths", nargs=-1, required=True, type=click.Path(dir_okay=False))
@click.option(
    "--workspace-root",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False),
    help="The attached workspace the pages belong to.",
)
@change_control_options
@json_option
@handle_errors
def detach_projection(
    paths: tuple[str, ...],
    workspace_root: str,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Strip blocks' markers from these pages, keeping each body as prose.

    Detaches a block this instance no longer publishes (after `block
    depublish`), one whose every backing is retired, or one that belongs to
    another instance. A block the instance still publishes is refused with
    `block_still_published`; depublish it first. Edits pages only, never
    governed state. ``--dry-run`` reports what would change; ``--commit --at``
    commits only if the pages still hold the bytes the preview read.
    """
    _ensure("detach_projection_pages")

    root = Path(workspace_root).expanduser().resolve()
    pages = tuple(Path(item).expanduser().resolve() for item in paths)
    result = _server_call(
        lambda client, instance_id: detach_projection_pages(
            client, instance_id, root=root, pages=pages, dry_run=dry_run, at=at
        ),
        command_name="cruxible block detach",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    else:
        _echo_block_sync(result.sync, output_json=False)
        echo_preview_next(result.status, result.coordinate)
    if result.sync.has_refusals:
        raise click.exceptions.Exit(1)


def _echo_block_sync(result: BlockSyncResult, *, output_json: bool) -> None:
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    for item in result.items:
        target = item.path
        if item.block_id is not None:
            target += f"#{item.block_id}"
        suffix = "" if item.reason is None else f":{item.reason}"
        click.echo(f"{target}: {item.outcome}{suffix}")
        if item.repair is not None:
            click.echo(f"  repair: {_block_repair_line(item.repair, path=item.path)}")


def _block_repair_line(repair: Any, *, path: str | None = None) -> str:
    """A block repair as the command that performs it, in the files vocabulary.

    The served arguments keep their wire names (``source_id`` is the catalog
    file name); the line is the CLI form, ``block repin FILE BLOCK_ID``, naming
    the page by ``path`` (the workspace path people read and type) when known.
    """
    _ensure("RepairOperation", "normalize_code", "render_repair")

    if not isinstance(repair, RepairOperation):
        return render_repair(repair, surface="cli")
    values = repair.arguments
    operation = normalize_code(repair.operation)
    if operation == "cruxible.block.repin":
        file, block = path or values.get("source_id"), values.get("block_id")
        if not isinstance(file, str) or not isinstance(block, str):
            return render_repair(repair, surface="cli")
        parts = ["cruxible block repin", shlex.quote(file), shlex.quote(block)]
        claims = values.get("claim")
        for claim in claims if isinstance(claims, list) else ():
            parts.extend(["--claim", shlex.quote(str(claim))])
        if values.get("clear_claims") is True:
            parts.append("--clear-claims")
        candidates = values.get("backing_candidates")
        if isinstance(candidates, list) and candidates:
            parts.append("--backing '<DIGEST>'")
            line = " ".join(parts)
            return f"{line}  (<DIGEST>: one of {', '.join(map(str, candidates))})"
        return " ".join(parts)
    if operation == "cruxible.block.sync" and values.get("all") is True:
        return "cruxible block sync --all"
    if operation == "cruxible.block.depublish":
        file, block = values.get("source_id"), values.get("block_id")
        if isinstance(file, str) and isinstance(block, str):
            return f"cruxible block depublish {shlex.quote(file)} {shlex.quote(block)}"
        return render_repair(repair, surface="cli")
    paths = values.get("paths")
    if operation == "cruxible.block.detach" and isinstance(paths, list) and paths:
        return " ".join(["cruxible block detach", *(shlex.quote(str(path)) for path in paths)])
    return render_repair(repair, surface="cli")


def _echo_list_continuation(next_cursor: str | None) -> None:
    if next_cursor is not None:
        click.echo(f"Truncated. Next: --cursor {next_cursor}")


@playbill_group.group("compiler")
def compiler_group() -> None:
    """Explicit, reviewed changes to the instance's accepted compiler."""


@compiler_group.command("upgrade")
@click.option(
    "--to",
    "target_digest",
    default=None,
    help="Target compiler digest (default: the compiler the daemon runs).",
)
@click.option(
    "--name",
    "proposal_name",
    default=None,
    help="Proposal name (default: upgrade-to-<revision label>).",
)
@click.option(
    "--key",
    "private_key_path",
    default=None,
    envvar=PRINCIPAL_KEY_ENV,
    type=click.Path(dir_okay=False),
    help=(
        "Your private key (also CRUXIBLE_PRINCIPAL_KEY; default: the key your remembered "
        "settings or `cruxible init` keep). With it the upgrade is signed and activated "
        "in this command when no other principal's approval is needed."
    ),
)
@click.option(
    "--no-accept",
    is_flag=True,
    help="Only propose; sign and activate later with `cruxible proposal approve`.",
)
@change_control_options
@json_option
@handle_errors
def propose_compiler_upgrade(
    target_digest: str | None,
    proposal_name: str | None,
    private_key_path: str | None,
    no_accept: bool,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Propose the compiler upgrade, and sign and activate it when nothing else is needed.

    \b
    compiler upgrade                    preview, then (at a terminal) ask to commit
    compiler upgrade --yes              commit without asking
    compiler upgrade --commit --at OID  commit exactly the preview at OID
    compiler upgrade --no-accept        propose only

    With no --to it targets the compiler the daemon runs; the proposal pins its
    full digest. When you hold a signing key and the approval policy needs no
    other principal, committing proposes, signs with your key and activates:
    activation is one-way, so the command previews first. Otherwise it proposes
    and the result names why it stopped and the next step.
    """
    _ensure("CompilerUpgradeResult")
    from cruxible_client.contracts.types import CompilerCoordinate

    def call(client: CruxibleClient, instance_id: str) -> CompilerUpgradeResult:
        head = client.head(instance_id)
        signer_id = None if no_accept else client.whoami(instance_id).actor_id
        key = (
            None
            if signer_id is None
            else _signing_key(private_key_path, instance_id=instance_id, signer_id=signer_id)
        )
        proposed = client.propose_compiler_upgrade(
            instance_id,
            target=None if target_digest is None else CompilerCoordinate(rule_digest=target_digest),
            base=contracts.AcceptedCoordinate.model_validate(
                head.coordinate.model_dump(mode="json")
            ),
            proposal_name=proposal_name,
            # Signing activates, and activation cannot be undone: preview first.
            dry_run=True if dry_run is None and key is not None else dry_run,
            at=at,
        )
        if proposed.status != "admitted":
            return CompilerUpgradeResult(proposal=proposed, signing_key=key)
        return _land_compiler_upgrade(
            client,
            instance_id,
            proposed,
            key=key,
            no_accept=no_accept,
            signer_id=signer_id,
        )

    result = _server_call(call, command_name="cruxible compiler upgrade")
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    else:
        _echo_compiler_upgrade(result)


def _signing_key(
    explicit: str | None, *, instance_id: str, signer_id: str
) -> CompilerUpgradeSigningKey | None:
    """The key that signs as ``signer_id``, by the lookup every client shares.

    `--key`; CRUXIBLE_PRINCIPAL_KEY unless the process acts as another
    principal; the signer's remembered settings; the folder record when it
    names the signer; the default key directory `cruxible init` uses. Never
    another principal's key: `--signer-id reviewer` from the owner's shell
    finds the reviewer's remembered key or refuses with the repair. The path
    stays on this client.
    """
    _ensure("CompilerUpgradeSigningKey", "principal_key")

    obj = _root_ctx_obj()
    from_option = (
        bool(explicit)
        and click.get_current_context().get_parameter_source("private_key_path")
        is not click.core.ParameterSource.ENVIRONMENT
    )
    workspace = obj.get("playbill_workspace")
    found = principal_key(
        signer_id,
        instance_id=instance_id,
        server_url=obj.get("server_url"),
        server_socket=obj.get("server_socket"),
        explicit=explicit if from_option else None,
        folder=(
            Path(str(workspace))
            if workspace is not None and obj.get("target_instance_source") == "workspace"
            else None
        ),
    )
    if found is None:
        return None
    source = found.source
    settings = found.settings_path
    if source == "environment" and obj.get("principal_key_source") is not None:
        # The CLI exported it from the acting principal's settings or folder record.
        source = obj["principal_key_source"]
        settings = obj.get("principal_settings")
    obj["signing_key_settings"] = None if settings is None else str(settings)
    return CompilerUpgradeSigningKey(
        signer_id=signer_id, private_key_path=str(found.private_key_path), source=source
    )


def _missing_signing_key_help(instance_id: str, signer_id: str) -> str:
    """No key signs as the signer here: the repairs, never another principal's key."""
    _ensure("principal_key_missing")

    del instance_id
    return principal_key_missing(signer_id, client="cli")


def _signing_key_line(key: CompilerUpgradeSigningKey) -> str:
    settings = _root_ctx_obj().get("signing_key_settings")
    where = {
        "option": "--key",
        "environment": "CRUXIBLE_PRINCIPAL_KEY",
        "remembered_settings": "remembered settings" + (f" {settings}" if settings else ""),
        "folder": "the folder's identity record",
        "default_key_dir": "the default key directory",
    }[key.source]
    return f"Signing key for {key.signer_id}: {key.private_key_path} (from {where})"


def _land_compiler_upgrade(
    client: CruxibleClient,
    instance_id: str,
    proposed: contracts.ProposalInspection,
    *,
    key: CompilerUpgradeSigningKey | None,
    no_accept: bool,
    signer_id: str | None,
) -> CompilerUpgradeResult:
    """Sign and activate an admitted upgrade when policy and caller allow; else say why not.

    The caller's own signature is the one settlement requires when the policy
    asks for no independent approval; under one, the creator never counts, so
    nothing is signed and the eligible approver's `proposal approve` lands it.
    """
    _ensure("CompilerUpgradeLanded", "CompilerUpgradeProposed", "CompilerUpgradeResult")
    proposal_id = _admitted_proposal_id(proposed)
    candidate = proposed.proposal.get("candidate")
    stop: CompilerUpgradeProposed | None = None
    if proposal_id is None or not isinstance(candidate, Mapping):
        stop = CompilerUpgradeProposed(
            proposal_id=proposal_id,
            reason="refused",
            message="not activated: the upgrade was evaluated and refused",
            next=None if proposal_id is None else f"cruxible get {proposal_id}",
        )
    elif no_accept:
        stop = CompilerUpgradeProposed(
            proposal_id=proposal_id,
            reason="accept_never",
            message="not activated: --no-accept proposes only",
            next=f"cruxible proposal approve {proposal_id}",
        )
    elif candidate.get("approval_requirements"):
        stop = CompilerUpgradeProposed(
            proposal_id=proposal_id,
            reason="independent_approval_required",
            message=(
                "not activated: the approval policy needs an ordinary principal other than "
                "the proposer; that principal's `cruxible proposal approve` activates it"
            ),
            next=(
                f"cruxible proposal approve {proposal_id} "
                f"--signer-id {_INDEPENDENT_SIGNER_PLACEHOLDER}"
            ),
        )
    elif key is None or signer_id is None:
        stop = CompilerUpgradeProposed(
            proposal_id=proposal_id,
            reason="signing_key_missing",
            message="not activated: "
            + (
                _missing_signing_key_help(instance_id, signer_id)
                if signer_id is not None
                else "the credential acts as no principal, so nothing can be signed"
            ),
            next=f"cruxible proposal approve {proposal_id} --key PATH",
        )
    if stop is not None:
        return CompilerUpgradeResult(proposal=proposed, signing_key=key, outcome=stop)
    assert proposal_id is not None and key is not None and signer_id is not None
    approval = _approve_with_key(
        client,
        instance_id,
        proposal_id,
        signer_id=signer_id,
        private_key_path=Path(key.private_key_path),
    )
    activation = approval if isinstance(approval, contracts.ActivationReceipt) else None
    if isinstance(approval, contracts.ApprovalReceipt):
        activation = approval.activation
    outcome: CompilerUpgradeLanded | CompilerUpgradeProposed
    if isinstance(approval, contracts.ProposalRecompiled):
        outcome = CompilerUpgradeProposed(
            proposal_id=approval.proposal_id,
            reason="recompiled",
            message="not activated: the proposal was recompiled at a new head",
            next=f"cruxible proposal review {approval.proposal_id}",
        )
    elif (
        activation is not None
        and activation.accepted_coordinate is not None
        and (activation.status == "accepted")
    ):
        outcome = CompilerUpgradeLanded(
            proposal_id=proposal_id, accepted_coordinate=activation.accepted_coordinate
        )
    elif activation is not None or (
        isinstance(approval, contracts.ApprovalReceipt) and approval.not_activated == "stale"
    ):
        outcome = CompilerUpgradeProposed(
            proposal_id=proposal_id,
            reason="head_moved",
            message="not activated: accepted state moved after this proposal was checked",
            next=f"cruxible proposal readmit {proposal_id}",
        )
    elif isinstance(approval, contracts.ApprovalReceipt) and (
        approval.not_activated == "activation_not_permitted"
    ):
        outcome = CompilerUpgradeProposed(
            proposal_id=proposal_id,
            reason="activation_not_permitted",
            message="signed, not activated: activating a compiler upgrade requires admin",
            next=f"an admin runs cruxible proposal activate {proposal_id}",
        )
    else:
        remaining = (
            approval.approvals_remaining if isinstance(approval, contracts.ApprovalReceipt) else 0
        )
        outcome = CompilerUpgradeProposed(
            proposal_id=proposal_id,
            reason="approvals_remaining",
            message=f"signed, not activated: {remaining} more approval(s) required",
            next=f"cruxible proposal approve {proposal_id}",
        )
    return CompilerUpgradeResult(
        proposal=proposed, signing_key=key, approval=approval, outcome=outcome
    )


def _echo_compiler_upgrade(result: CompilerUpgradeResult) -> None:
    """The proposal, its one-way notice, the key used, and what happened or what is next."""
    _ensure("CompilerUpgradeLanded", "printable")
    inspection = result.proposal
    notice = inspection.compiler_upgrade
    if notice is not None:
        source = notice.source_revision or notice.source_compiler_digest
        target = notice.target_revision or notice.target_compiler_digest
        click.echo(f"Compiler upgrade: {source} -> {target}")
        click.echo(f"Target compiler: {notice.target_compiler_digest}")
        click.echo(notice.message)
    if result.signing_key is not None:
        click.echo(_signing_key_line(result.signing_key))
    outcome = result.outcome
    if outcome is None:
        if result.signing_key is not None and inspection.status == "would_propose":
            candidate = inspection.proposal.get("candidate")
            if isinstance(candidate, Mapping) and candidate.get("approval_requirements"):
                click.echo("On commit: proposes only; the approval policy needs another principal.")
            else:
                click.echo("On commit: proposes, signs with this key and activates.")
        _echo_proposal(inspection, inspection.lint)
        return
    admission = inspection.proposal.get("admission") or {}
    evaluation = inspection.proposal.get("evaluation") or {}
    verdict = evaluation.get("verdict", "-") if isinstance(evaluation, Mapping) else "-"
    proposal_id = admission.get("proposal_id") if isinstance(admission, Mapping) else None
    click.echo(f"{inspection.status}  {proposal_id or '-'}  verdict={verdict}")
    diagnostics = evaluation.get("diagnostics", ()) if isinstance(evaluation, Mapping) else ()
    for item in diagnostics:
        if isinstance(item, Mapping):
            click.echo(f"  {item.get('code')}: {printable(str(item.get('message', '')))}")
    if isinstance(outcome, CompilerUpgradeLanded):
        click.echo(f"Activated at {outcome.accepted_coordinate.git_oid}")
        return
    click.echo(printable(outcome.message))
    if outcome.next is not None:
        click.echo(f"Next: {outcome.next}")


@playbill_group.group("procedure")
def procedure_group() -> None:
    """Run and measure accepted Procedures; read one with cruxible get Procedure:<name>."""


def _cli_repair(repair: Any) -> str:
    """Render a served repair as the CLI command that performs it."""
    _ensure("render_repair")

    return render_repair(repair, surface="cli")


def _inbox_counts_text(counts: Any) -> str:
    from cruxible_client.contracts.text_display import inbox_counts_text

    return inbox_counts_text(counts)


def _counts_text(counts: Any) -> str:
    """A run's counts on one line; incompleteness and refusals named."""

    from cruxible_client.contracts.text_display import run_counts_text

    return run_counts_text(counts)


def _echo_run_outcome(result: contracts.ProcedureRunState, label: str) -> None:
    """Lead with the answer: the structured gate outcome, result on success, refusal details."""
    from cruxible_client.contracts.gate_outcome import gate_outcome_summary_line

    _ensure("ProcedureHaltTerminal")

    counts = getattr(result, "counts", None)
    attention = counts is not None and counts.needs_attention
    click.echo(f"{label}: {result.status}" + ("  (needs attention)" if attention else ""))
    gate = getattr(result, "gate_outcome", None)
    if gate is not None:
        click.echo(gate_outcome_summary_line(gate))
    if counts is not None:
        click.echo("Counts: " + _counts_text(counts))
    if result.status == "succeeded" and result.result is not None:
        click.echo("Result: " + json.dumps(result.result, sort_keys=True))
    terminal = result.terminal
    code = getattr(terminal, "code", None)
    if code is not None:
        detail_code = getattr(terminal, "detail_code", None)
        code_label = f"{code} ({detail_code})" if detail_code else str(code)
        click.echo(f"Refused: {code_label}: {getattr(terminal, 'message', '')}")
        details = getattr(terminal, "details", None)
        if isinstance(details, dict) and details.get("field_path"):
            click.echo(f"Field: {details['field_path']}")
        affected = (
            details.get("affected_identities")
            if isinstance(details, dict) and isinstance(details.get("affected_identities"), list)
            else None
        )
        if affected:
            click.echo("Affected: " + ", ".join(str(item) for item in affected[:10]))
        detail_repair = (
            details.get("repair")
            if isinstance(details, dict) and isinstance(details.get("repair"), str)
            else None
        )
        repair = getattr(terminal, "repair", None)
        if detail_repair and detail_repair.strip():
            click.echo(f"Repair: {detail_repair.strip()}")
        elif repair is not None:
            click.echo(f"Repair: {_cli_repair(repair)}")
        cause = getattr(terminal, "cause", None)
        if cause is not None:
            # The Provider's own account: a transport error and an HTTP status
            # differ in kind, which the code alone does not say.
            click.echo(
                f"Cause: {cause.node_id}: {cause.kind or cause.provider_code}: {cause.message}"
            )
    elif isinstance(terminal, ProcedureHaltTerminal) and terminal.reason:
        click.echo(f"Halted at {terminal.node_id}: {terminal.reason}")
    click.echo(f"Next: {result.next_operation['kind']}")


#: A run that ends in one of these exits 1, after its output, so `&&` stops.
_FAILED_RUN_STATUSES = frozenset(
    {"admission_refused", "node_refused", "operational_failed", "internal_failed"}
)


def _exit_for_run(result: contracts.ProcedureRunState | Mapping[str, Any]) -> None:
    """Exit 1 when the run refused or failed; succeeded, halted and running exit 0."""

    status = result.get("status") if isinstance(result, Mapping) else result.status
    if status in _FAILED_RUN_STATUSES:
        raise SystemExit(1)


def _echo_source_observations(result: contracts.ProcedureRunState) -> None:
    """Print what each admitted Source occurrence really observed.

    A run with no Source occurrence prints nothing extra. `--json` already
    carries the whole receipt; this is the one-glance version of it.
    """
    _ensure("_run_node_line")

    for observation in result.source_observations:
        receipt = observation.source_read_receipt
        where = observation.input_name or observation.occurrence_path
        if receipt is not None:
            click.echo(
                f"Read {where}: {receipt.relative_path} "
                f"({receipt.byte_length} bytes, {receipt.bytes_digest})"
            )
        if observation.capture_digest is not None:
            click.echo(f"Capture {where}: {observation.capture_digest}")
    for node in result.nodes:
        click.echo("Node " + _run_node_line(node.model_dump(mode="json")))
    _echo_terminal_egress(result)


#: A delivered proposal's changed item paths printed before the rest are counted.
_EGRESS_CHANGED_PATHS_SHOWN = 10


def _proposed_children_lines(
    proposal_id: str, children: Sequence[ProcedureTerminalEgressChild]
) -> list[str]:
    """A delivered proposal's items: one counts line, every item matching an earlier
    refusal, the first changed paths, then where the rest are."""

    if not children:
        return []
    changed = [child for child in children if not child.unchanged]
    refused = [child for child in children if child.prior_refusals]
    counts = [f"{len(changed)} changed"]
    if len(changed) != len(children):
        counts.append(f"{len(children) - len(changed)} unchanged")
    if refused:
        counts.append(f"{len(refused)} with earlier refusals")
    total = len(children)
    lines = [f"  {total} item{'s' if total != 1 else ''}: {', '.join(counts)}"]
    for child in refused:
        count = len(child.prior_refusals)
        lines.append(
            f"  {child.path or child.item_key} ({count} earlier refusal"
            f"{'s' if count != 1 else ''} of this statement on this evidence; "
            "see proposal review)"
        )
    listed = [child for child in changed if child.path is not None and not child.prior_refusals]
    lines.extend(f"  {child.path}" for child in listed[:_EGRESS_CHANGED_PATHS_SHOWN])
    if len(listed) > _EGRESS_CHANGED_PATHS_SHOWN:
        lines.append(
            f"  ... and {len(listed) - _EGRESS_CHANGED_PATHS_SHOWN} more: "
            f"cruxible proposal review {proposal_id} (or --json)"
        )
    return lines


def _restated_count(result: contracts.ProcedureRunState, egress: Any) -> int:
    """How many of a claims terminal's items restated accepted state: its summary's count."""

    for node in getattr(result, "nodes", ()):
        summary = getattr(node, "summary", None)
        if node.node == egress.node_id and getattr(summary, "kind", None) == "claims":
            return int(
                summary.re_observed  # type: ignore[union-attr]
                + summary.no_op  # type: ignore[union-attr]
                + sum(summary.reobservations_refused.values())  # type: ignore[union-attr]
            )
    return len(egress.children)


def _echo_terminal_egress(result: contracts.ProcedureRunState) -> None:
    """Print what each terminal of the run did, and the handles a manager needs.

    A delivered `claims` prints the proposal id and the exact
    candidate digest, which are the two arguments the existing proposal
    verbs take; a settled `claims` prints the generation it
    accepted, and one that fell back prints its proposal and why. A capped
    terminal names the authority it needed and the authority the run had; a
    refused one prints the code the run refused with. A Line run whose change
    is its Line's open proposal's says that proposal is still current; one
    whose change differs names the proposal it superseded.
    """

    for egress in result.terminal_egress:
        kept = egress.line_open_proposal
        if kept is not None and kept.outcome == "still_current":
            click.echo(
                f"Terminal {egress.node_id}: no change; open proposal {kept.proposal_id} "
                "still current"
            )
        elif egress.settle_outcome == "settled":
            click.echo(
                f"Settled {egress.node_id}: accepted {egress.accepted_git_oid} "
                f"(proposal {egress.proposal_id})"
            )
        elif egress.verdict == "delivered" and egress.proposal_id is not None:
            outside = (
                "; outside the mandate's scope: "
                + ", ".join(
                    f"{gap.claim_type} {gap.change}"
                    + (f" [{gap.basis}]" if gap.basis else "")
                    + f" ({gap.term})"
                    for gap in egress.outside_scope
                )
                if egress.outside_scope
                else ""
            )
            fallback = (
                f" (settle fell back: {egress.fallback_reason}{outside})"
                if egress.settle_outcome == "proposed"
                else ""
            )
            superseded = (
                f" (superseded {kept.proposal_id})"
                if kept is not None and kept.outcome == "superseded"
                else ""
            )
            click.echo(
                f"Proposal {egress.node_id}: {egress.proposal_id} "
                f"candidate {egress.candidate_digest}{fallback}{superseded}"
            )
            for line in _proposed_children_lines(egress.proposal_id, egress.children):
                click.echo(line)
        elif (
            egress.verdict == "delivered"
            and egress.kind == "claims"
            and all(child.unchanged for child in egress.children)
            and (count := _restated_count(result, egress)) > 0
        ):
            # Every item restates accepted state, so no proposal was needed. An
            # item restating exactly what is live has no child at all (ruling
            # 1e): the count is the node's summary's, not the children's.
            click.echo(
                f"Terminal {egress.node_id}: nothing changed ({count} item"
                f"{'s' if count != 1 else ''} restate{'' if count != 1 else 's'} accepted state)"
            )
        elif egress.verdict == "delivered":
            click.echo(f"Terminal {egress.node_id}: {egress.kind} delivered")
        elif egress.verdict == "refused_effective_authority":
            click.echo(
                f"Terminal {egress.node_id}: {egress.kind} needs {egress.required_authority}; "
                f"the {egress.limiting_term} term allowed {egress.effective_authority}"
            )
        else:
            code = egress.refusal_code or egress.verdict
            click.echo(f"Terminal {egress.node_id}: {egress.kind} {egress.verdict} ({code})")


@procedure_group.command("run")
@click.option("--bind", "bind_values", multiple=True, help="Bind a Provider slot: slot=provider.")
@click.option(
    "--secret",
    "secret_values",
    multiple=True,
    help="Bind a Provider secret slot: slot.secret_slot=realm/name.",
)
@click.argument("name")
@click.argument("input_file", type=_InlineJsonOrPayloadFile())
@click.option(
    "--evaluation-time",
    default=None,
    help=(
        "Explicit ISO-8601 evaluation time; default: the instant the daemon admits the run. "
        "With the same current Procedure and matching input, an explicit time may reuse "
        "a retained Source observation under its replayability and age policy."
    ),
)
@click.option(
    "--at",
    "at_file",
    default=None,
    type=PayloadFile(),
    help=(
        "AcceptedCoordinate JSON/YAML file (- for stdin) to bind the run to; it runs only "
        "while the Procedure is still current there."
    ),
)
@click.option(
    "--resolution-contract",
    "contract_file",
    type=PayloadFile(),
    help="Exact accepted ResolutionContract reference JSON/YAML.",
)
@click.option(
    "--trigger-event",
    "event_file",
    type=PayloadFile(),
    help="Exact retained Capture event reference JSON/YAML.",
)
@click.option(
    "--parameters",
    "parameters_file",
    type=_InlineJsonOrPayloadFile(),
    help=(
        "The Procedure's parameter values JSON/YAML file, - for stdin, or inline JSON object, "
        "over its parameter_defaults (checked against its params Contract)."
    ),
)
@json_option
@handle_errors
def run_procedure(
    name: str,
    bind_values: tuple[str, ...],
    secret_values: tuple[str, ...],
    input_file: str,
    evaluation_time: str | None,
    at_file: str | None,
    output_json: bool,
    contract_file: str | None,
    event_file: str | None,
    parameters_file: str | None,
) -> None:
    """Run an accepted Procedure.

    INPUT_FILE may be a JSON/YAML file path, '-' for stdin, or an inline JSON object
    such as '{}'.

    Exits 1 after its output (`--json` too) when the run refused or failed:
    admission_refused, node_refused, operational_failed, internal_failed.
    """
    _ensure("AcceptedCoordinate", "ResolutionContractReference", "TriggerEventReference")

    bindings = {}
    for binding in bind_values:
        slot, sep, provider = binding.partition("=")
        if not sep or not slot or not provider or slot in bindings:
            raise click.BadParameter("use one slot=provider per slot", param_hint="--bind")
        bindings[slot] = provider
    secrets: dict[str, dict[str, str]] = {}
    for entry in secret_values:
        lhs, sep, ref = entry.partition("=")
        slot, dot, secret_slot = lhs.rpartition(".")
        if not sep or not dot or not slot or not secret_slot or "/" not in ref:
            raise click.BadParameter(
                "use slot.secret_slot=realm/name per secret slot", param_hint="--secret"
            )
        slot_map = secrets.setdefault(slot, {})
        if secret_slot in slot_map:
            raise click.BadParameter(
                f"duplicate secret binding for {slot}.{secret_slot}", param_hint="--secret"
            )
        slot_map[secret_slot] = ref
    resolution_contract = (
        None if contract_file is None else _read_model(contract_file, ResolutionContractReference)
    )
    trigger_event = None if event_file is None else _read_model(event_file, TriggerEventReference)
    at = None if at_file is None else _read_model(at_file, AcceptedCoordinate)
    result = _server_call(
        lambda client, instance_id: client.run_procedure(
            instance_id,
            name,
            evaluation_time=evaluation_time,
            resolution_contract=resolution_contract,
            trigger_event=trigger_event,
            at=None if at is None else at.model_dump(mode="json"),
            input=_read_mapping_or_inline(input_file),
            **({"parameters": _read_mapping_or_inline(parameters_file)} if parameters_file else {}),
            bindings=bindings or None,
            secrets=secrets or None,
        ),
        command_name="cruxible procedure run",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        _exit_for_run(result)
        return
    _echo_run_outcome(result, result.run_id or name)
    if result.receipt_digest is not None:
        click.echo(f"Receipt: {result.receipt_digest}")
    _echo_source_observations(result)
    _exit_for_run(result)


@procedure_group.command("measure")
@click.argument("name")
@click.option("--run-id", default=None, help="Credit this finalized run's exact grain.")
@click.option(
    "--measurement",
    "measurements",
    multiple=True,
    help="Evaluate only these declared measurements (default: every declaration).",
)
@click.option(
    "--evaluation-time",
    default=None,
    help="Explicit ISO-8601 OBSERVATION instant (default: now).",
)
@click.option(
    "--at",
    "at_file",
    default=None,
    type=PayloadFile(),
    help="AcceptedCoordinate JSON/YAML file naming the OBSERVATION coordinate.",
)
@json_option
@handle_errors
def procedure_measure(
    name: str,
    run_id: str | None,
    measurements: tuple[str, ...],
    evaluation_time: str | None,
    at_file: str | None,
    output_json: bool,
) -> None:
    """Evaluate due measurements from real evidence; retry replays, never duplicates."""
    _ensure("AcceptedCoordinate")

    at = None if at_file is None else _read_model(at_file, AcceptedCoordinate)
    request = contracts.ProcedureMeasureRequest(
        run_id=run_id,
        measurement_names=tuple(sorted(set(measurements), key=lambda item: item.encode())),
        evaluation_time=(
            None
            if evaluation_time is None
            else datetime.fromisoformat(evaluation_time.replace("Z", "+00:00"))
        ),
        at=at,
    )
    result = _server_call(
        lambda client, instance_id: client.measure_procedure(instance_id, name, request=request),
        command_name="cruxible procedure measure",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    for row in result.rows:
        line = f"{row.measurement_name}: {row.status}"
        if row.resolution is not None:
            line += f" ({row.resolution.verdict}, {row.resolution.resolution_id})"
        if row.reading_status != "not_requested":
            line += f" reading={row.reading_status}"
            if row.reading is not None:
                line += f" {row.reading.reading_id}"
        click.echo(line)
        if row.detail:
            click.echo(f"  {row.detail}")


@procedure_group.command("dispose")
@click.argument("name")
@click.argument("resolution_id")
@click.option("--verdict", required=True, type=click.Choice(["upheld", "overturned"]))
@click.option("--reason", required=True, help="Your review reason, recorded verbatim.")
@click.option("--json", "output_json", is_flag=True, help="Emit the typed result as JSON.")
@handle_errors
def procedure_dispose(
    name: str,
    resolution_id: str,
    verdict: Literal["upheld", "overturned"],
    reason: str,
    output_json: bool,
) -> None:
    """Record a judgment on the latest measurement answer; find IDs with readings or get."""
    _ensure("ValidationError", "validation_summary")
    try:
        request = contracts.ProcedureResolutionDispositionRequest(
            resolution_id=resolution_id, verdict=verdict, reason=reason
        )
    except ValidationError as exc:
        raise click.ClickException(validation_summary(exc)) from exc
    result = _server_call(
        lambda client, instance_id: client.dispose_procedure_resolution(
            instance_id, name, request=request
        ),
        command_name="cruxible procedure dispose",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    click.echo(f"{resolution_id}: {result.disposition.verdict} by {result.disposition.reviewer_id}")
    click.echo(f"Reason: {result.disposition.reason}")
    click.echo(f"Standing answer: {result.standing_resolution_id or 'none'}")


@procedure_group.command("readings")
@click.argument("name")
@click.option("--run-id", default=None, help="Only readings crediting this run.")
@click.option("--measurement", "measurements", multiple=True, help="Only these measurements.")
@click.option(
    "--subject-grain",
    type=click.Choice(["procedure_unit", "node", "arm"]),
    default=None,
    help="Only readings at this grain.",
)
@click.option(
    "--evaluation-time",
    default=None,
    help="Explicit ISO-8601 instant the standing is read at (default: now).",
)
@click.option(
    "--at",
    "at_file",
    default=None,
    type=PayloadFile(),
    help="AcceptedCoordinate JSON/YAML file (- for stdin) to read the Procedure at.",
)
@click.option("--limit", default=50, show_default=True, type=click.IntRange(1, 200))
@click.option("--cursor", default=None, help="Continue a previous page.")
@json_option
@handle_errors
def procedure_readings(
    name: str,
    run_id: str | None,
    measurements: tuple[str, ...],
    subject_grain: str | None,
    evaluation_time: str | None,
    at_file: str | None,
    limit: int,
    cursor: str | None,
    output_json: bool,
) -> None:
    """Inspect measurement standing and retained readings. Read-only.

    A measurement reads `pending` before its window opens, `open` while it is open
    and unresolved (run `cruxible procedure measure`), `resolved`, or `expired`.
    """
    _ensure("AcceptedCoordinate")

    request = contracts.ProcedureReadingsRequest(
        run_id=run_id,
        measurement_names=tuple(sorted(set(measurements), key=lambda item: item.encode())),
        subject_grain=subject_grain,  # type: ignore[arg-type]
        evaluation_time=(
            None
            if evaluation_time is None
            else datetime.fromisoformat(evaluation_time.replace("Z", "+00:00"))
        ),
        at=None if at_file is None else _read_model(at_file, AcceptedCoordinate),
        limit=limit,
        cursor=cursor,
    )
    result = _server_call(
        lambda client, instance_id: client.list_procedure_readings(
            instance_id, name, request=request
        ),
        command_name="cruxible procedure readings",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    for contract in result.contracts:
        line = f"{contract.measurement_name}: {contract.status} readings={contract.reading_count}"
        if contract.resolution is not None:
            line += f" ({contract.resolution.verdict}, {contract.resolution.resolution_id})"
        click.echo(line)
        if contract.review is not None and contract.review.last_disposition is not None:
            review = contract.review.last_disposition
            click.echo(
                f"  {review.resolution_id}: {review.verdict} by {review.reviewer_id} "
                f"reason: {review.reason}"
            )
    for reading in result.readings:
        click.echo(
            f"{reading.reading_id} {reading.measurement_name} {reading.subject_grain} "
            f"{reading.verdict} run={reading.run_id}"
        )
    if result.cursor is not None:
        click.echo(f"Next: --cursor {result.cursor}")


@playbill_group.group("inbox")
def inbox_group() -> None:
    """Judge what Lines sent to intelligence.

    A Line's post_inbox terminal posts items it could not decide, as they are,
    with the Captures behind each. Posting never changes accepted state. Read
    them with list and get, then ack, dismiss (with a reason) or link each to
    the proposal or Subject that records your judgment. An item that recurs
    with the same payload is counted and keeps its decision (`linked (+N
    since)`); a changed payload is a new item.
    """


def _inbox_row(envelope: Any) -> str:
    from cruxible_client.contracts.text_display import inbox_row

    return inbox_row(envelope)


@inbox_group.command("list")
@click.option("--line", default=None, help="Only this Line's items (NAME or Line:NAME).")
@click.option(
    "--status",
    type=click.Choice(["unread", "acknowledged", "dismissed", "linked"]),
    default=None,
    help="Only items with this status.",
)
@click.option(
    "--limit",
    default=INBOX_LIST_DEFAULT_LIMIT,
    show_default=True,
    type=click.IntRange(1, INBOX_LIST_MAX_LIMIT),
    help="Items per page.",
)
@click.option("--cursor", default=None, help="Continue a previous page of the same listing.")
@json_option
@handle_errors
def inbox_list(
    line: str | None, status: str | None, limit: int, cursor: str | None, output_json: bool
) -> None:
    """List inbox items, most recently posted first, one compact row each.

    Each row is the item's id, status, Line, posting terminal, seen count and a
    one-line title; `inbox get ITEM` shows every field and the whole payload.
    """
    _ensure("compact_inbox_list")

    result = compact_inbox_list(
        _server_call(
            lambda client, instance_id: client.list_inbox(
                instance_id, line=line, status=cast(Any, status), limit=limit, cursor=cursor
            ),
            command_name="cruxible inbox list",
        )
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    if not result.rows:
        click.echo("No inbox items.")
        return
    click.echo("STATUS  ITEM  LINE  KIND  SEEN  TITLE")
    for row in result.rows:
        click.echo(
            f"{row.status}  {row.item_id[:16]}  {row.line}  {row.kind}  {row.seen}  {row.title}"
        )
    _echo_list_continuation(result.next_cursor)


def _echo_inbox_disposition(result: Any) -> None:
    from cruxible_client.contracts.text_display import inbox_disposition_line

    click.echo(inbox_disposition_line(result))


@inbox_group.command("get")
@click.argument("item_id")
@click.option(
    "--inline",
    "output_inline",
    is_flag=True,
    default=False,
    help="Print full JSON inline instead of exporting payloads > 8 KiB to .cruxible/inspect/.",
)
@json_option
@handle_errors
def inbox_get(item_id: str, output_inline: bool, output_json: bool) -> None:
    """Read one item whole: envelope, payload as posted, and its latest dispositions."""

    result = _server_call(
        lambda client, instance_id: client.get_inbox_item(instance_id, item_id),
        command_name="cruxible inbox get",
    )
    if output_json:
        _emit_json(
            result.model_dump(mode="json"),
            category="inbox",
            slug=result.item.item_id[:16],
            inline=output_inline,
            allow_export=True,
        )
        return
    from cruxible_client.contracts.text_display import inbox_item_lines

    for line in inbox_item_lines(result):
        click.echo(line)


@inbox_group.command("ack")
@click.argument("item_id")
@json_option
@handle_errors
def inbox_ack(item_id: str, output_json: bool) -> None:
    """Acknowledge an item: seen, and owed nothing further."""

    result = _server_call(
        lambda client, instance_id: client.ack_inbox_item(instance_id, item_id),
        command_name="cruxible inbox ack",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    _echo_inbox_disposition(result)


@inbox_group.command("dismiss")
@click.argument("item_id")
@click.option("--reason", required=True, help="Why the item needs nothing. Recorded verbatim.")
@json_option
@handle_errors
def inbox_dismiss(item_id: str, reason: str, output_json: bool) -> None:
    """Dismiss an item, recording why it needs nothing."""

    result = _server_call(
        lambda client, instance_id: client.dismiss_inbox_item(instance_id, item_id, reason=reason),
        command_name="cruxible inbox dismiss",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    _echo_inbox_disposition(result)


@inbox_group.command("link")
@click.argument("item_id")
@click.option("--proposal", default=None, help="The proposal that records your judgment.")
@click.option("--subject", default=None, help="The Subject (KIND/ID), such as a note.")
@json_option
@handle_errors
def inbox_link(item_id: str, proposal: str | None, subject: str | None, output_json: bool) -> None:
    """Link an item to the proposal or Subject that records your judgment of it."""

    if (proposal is None) == (subject is None):
        raise click.UsageError("name exactly one of --proposal or --subject")
    target: contracts.InboxLinkTarget = (
        contracts.InboxLinkProposal(proposal_id=proposal)
        if proposal is not None
        else contracts.InboxLinkSubject(subject=cast(str, subject))
    )
    result = _server_call(
        lambda client, instance_id: client.link_inbox_item(instance_id, item_id, target=target),
        command_name="cruxible inbox link",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    _echo_inbox_disposition(result)


@playbill_group.group(
    "line",
    cls=_HintedGroup,
    missing_command_hints={
        "list": (
            "No such command 'list'. Lines are listed via orient.\n"
            "Repair: cruxible orient --section lines"
        )
    },
)
def line_group() -> None:
    """Enable, run, grant and recover accepted Lines.

    enable, disable and run are the normal flow; evaluate and dispatch recover
    what automation missed, as `cruxible next` names it; grant writes the one
    settle Mandate over the observations a Line writes. `cruxible get
    Line:NAME` reads a Line's enablement, Triggers, pending work and runs.
    """


def _echo_line_enablement(result: Any) -> None:
    from cruxible_client.contracts.text_display import line_enablement_lines

    for line in line_enablement_lines(result):
        click.echo(line)
    echo_preview_next(result.outcome or "", result.coordinate)


def _runbook_lines(client: CruxibleClient, instance_id: str, runbook: str) -> tuple[str, ...]:
    """The Lines RUNBOOK's steps name or fan out to, in first-step order, once each.

    A Procedure step's Lines are the card's ``lines``: a Line that takes an event
    is left out (``excluded_lines``), as the run leaves it out.
    """

    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_client.contracts.operational_reads import GetRunbookCard

    name = runbook.removeprefix("Runbook:")
    found = client.get(instance_id, request=GetRequest(ref=f"Runbook:{name}"))
    card = found.card
    if not isinstance(card, GetRunbookCard):
        raise click.ClickException(f"Runbook:{name} has no accepted definition to read Lines from")
    if card.lifecycle != "live":
        raise click.ClickException(f"Runbook:{name} is {card.lifecycle}; name its Lines instead")
    lines = tuple(
        dict.fromkeys(
            line.removeprefix("Line:")
            for step in card.steps
            for line in ((step.target,) if step.target.startswith("Line:") else step.lines)
        )
    )
    if not lines:
        if any(step.excluded_lines for step in card.steps):
            raise click.ClickException(
                f"Runbook:{name} runs no Lines: its Procedures' Lines take an event, which "
                "no Runbook step hands them; nothing to enable"
            )
        if any(step.target.startswith("Procedure:") for step in card.steps):
            raise click.ClickException(f"Runbook:{name} runs no Lines yet; nothing to enable")
        raise click.ClickException(
            f"Runbook:{name} lists no Lines (only actions); nothing to enable"
        )
    return lines


def _enable_lines(
    lines: tuple[str, ...], dry_run: bool | None, at: str | None, output_json: bool
) -> None:
    """Enable each Line in turn and report each: enabled, unchanged, or refused and why.

    Every Line is attempted; a refusal is reported beside the others and the
    command exits 1 after its output when any Line was refused. A transport,
    authentication or permission failure stops at once, as for one Line.
    """

    from cruxible_client.contracts.text_display import line_enablement_lines
    from cruxible_client.errors import AuthenticationError, ServerUnreachableError
    from cruxible_client.errors import CoreError as ClientCoreError
    from cruxible_core.cli.main import _is_permission_denied

    entries: list[dict[str, Any]] = []
    rendered: list[str] = []
    preview: Any = None
    counts = {"enabled": 0, "unchanged": 0, "previewed": 0, "refused": 0}

    def enable(name: str) -> Any:
        return _server_call(
            lambda client, instance_id: client.enable_line(
                instance_id, name, dry_run=dry_run, at=at
            ),
            command_name="cruxible line enable",
        )

    for name in lines:
        try:
            result = enable(name)
        except ClientCoreError as exc:
            if isinstance(exc, ServerUnreachableError | AuthenticationError) or (
                _is_permission_denied(exc)
            ):
                raise
            counts["refused"] += 1
            code = getattr(exc, "error_code", None)
            message = str(exc)
            repairs = [str(item) for item in getattr(exc, "repair_commands", ())]
            entries.append(
                {
                    "line": name,
                    "refused": {"code": code, "message": message, "repairs": repairs},
                }
            )
            shown = message if not code or message.startswith(f"{code}:") else f"{code}: {message}"
            rendered.append(f"Line:{name}: refused ({shown})")
            rendered.extend(f"  repair: {item}" for item in repairs)
            continue
        entries.append({"line": name, "enablement": result.model_dump(mode="json")})
        rendered.append(line_enablement_lines(result)[0])
        if result.detail:
            rendered.append(f"  {result.detail}")
        outcome = result.outcome or ""
        if outcome.startswith("would_"):
            counts["previewed"] += 1
            preview = preview or result
        else:
            counts["unchanged" if outcome.startswith("already_") else "enabled"] += 1
    if output_json:
        _emit_json({"lines": entries})
    else:
        for item in rendered:
            click.echo(item)
        click.echo("Lines: " + ", ".join(f"{n} {label}" for label, n in counts.items() if n))
        if preview is not None and not counts["refused"]:
            echo_preview_next(preview.outcome or "", preview.coordinate)
    if counts["refused"]:
        raise SystemExit(1)


def _build_list_lines() -> click.Command:
    from cruxible_client.contracts._read_limits import ORIENT_DEFAULT_LIMIT, ORIENT_MAX_LIMIT

    @line_group.command("list")
    @click.option(
        "--limit",
        type=click.IntRange(1, ORIENT_MAX_LIMIT),
        default=ORIENT_DEFAULT_LIMIT,
        show_default=True,
    )
    @click.option("--cursor", default=None, help="next_cursor from the previous page.")
    @click.option(
        "--at",
        "at_oid",
        default=None,
        help=(
            "An accepted generation's Git OID, a unique 12+ hex prefix, or its number "
            "(all digits, 11 or fewer, is always a generation number)."
        ),
    )
    @click.option("--evaluation-time", default=None, help="Explicit ISO-8601 evaluation time.")
    @full_ids_option
    @json_option
    @handle_errors
    def _list_lines(
        limit: int,
        cursor: str | None,
        at_oid: str | None,
        evaluation_time: str | None,
        output_json: bool,
    ) -> None:
        """List accepted Lines (same data as `cruxible orient --section lines`)."""

        result = _server_call(
            lambda client, instance_id: client.orient(
                instance_id,
                section="lines",
                limit=limit,
                cursor=cursor,
                at=at_oid,
                evaluation_time=evaluation_time,
                surface="cli",
                full_ids=full_ids_requested(),
            ),
            command_name="cruxible line list",
        )
        if output_json:
            _emit_json(result.model_dump(mode="json"))
            return
        lines = result.lines or ()
        if not lines:
            click.echo("(no lines)")
        else:
            click.echo("LINE  PROCEDURE  AUTHORITY  ENABLEMENT  TRIGGER  DUE  WAITING")
            for record in lines:
                enabled = record.enablement or "-"
                click.echo(
                    f"{record.line}  {record.procedure}  {record.authority}  "
                    f"{enabled}  {record.trigger}  {record.due}  {record.waiting}"
                )
        echo_human(f"Coordinate: {result.coordinate.git_oid}")
        _echo_list_continuation(result.next_cursor)

    return _list_lines


list_lines = _build_list_lines()


@line_group.command("enable")
@click.argument("lines", nargs=-1, metavar="[LINE]...")
@click.option(
    "--runbook",
    default=None,
    metavar="RUNBOOK",
    help="Also enable every Line RUNBOOK's steps name.",
)
@change_control_options
@json_option
@handle_errors
def enable_line(
    lines: tuple[str, ...],
    runbook: str | None,
    dry_run: bool | None,
    at: str | None,
    output_json: bool,
) -> None:
    """Enable LINE: its Triggers admit what they match from now on, under your credential.

    A Trigger aimed at a Line does nothing until the Line is enabled. The
    enablement pins the current Line version and the exact Trigger versions
    aimed at it; any change to them stops it until you enable it again. It
    never catches up: `cruxible next` names restart gaps and pending work for
    `line evaluate` and `line dispatch`. Enabling needs governed write, even for
    an observe-only Line; a Line that proposes or settles also needs a covering
    ProcedureMandate. Read it with `cruxible get Line:LINE`.

    Several LINEs, or `--runbook RUNBOOK` (every Line its steps name), enable
    each in turn, once each, and print one receipt line per Line (`--json`:
    `{"lines": [...]}`, each with its enablement or refusal); any refusal
    exits 1 after every Line is tried.
    """

    if not lines and runbook is None:
        raise click.UsageError("name a LINE, or --runbook RUNBOOK")
    if len(lines) == 1 and runbook is None:
        line = lines[0]
        result = _server_call(
            lambda client, instance_id: client.enable_line(
                instance_id, line, dry_run=dry_run, at=at
            ),
            command_name="cruxible line enable",
        )
        if output_json:
            _emit_json(result.model_dump(mode="json"))
        else:
            _echo_line_enablement(result)
        return
    named = [item.removeprefix("Line:") for item in lines]
    if runbook is not None:
        named.extend(
            _server_call(
                lambda client, instance_id: _runbook_lines(client, instance_id, runbook),
                command_name="cruxible line enable --runbook",
            )
        )
    _enable_lines(tuple(dict.fromkeys(named)), dry_run, at, output_json)


@line_group.command("disable")
@click.argument("line")
@change_control_options
@json_option
@handle_errors
def disable_line(line: str, dry_run: bool | None, at: str | None, output_json: bool) -> None:
    """Stop LINE admitting work on its own; runs already admitted keep going.

    Disabling a Line whose enablement already stopped changes nothing. A Line
    never enabled has no enablement to stop and refuses
    (`cruxible.line.never_enabled`). A retired Line can be disabled too.
    """

    result = _server_call(
        lambda client, instance_id: client.disable_line(instance_id, line, dry_run=dry_run, at=at),
        command_name="cruxible line disable",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    else:
        _echo_line_enablement(result)


#: A settle grant's validity when ``--expires`` is not given.
LINE_GRANT_DEFAULT_EXPIRES = "90d"


def _grant_expiry(value: str, *, now: datetime) -> datetime:
    """``--expires``: a span (``30d``, ``12w``, ``1y``, ``36h``, ``P90D``) or an instant."""

    from cruxible_client.contracts.temporal import ensure_utc, parse_validity_span

    text = value.strip()
    if text.startswith("P") or text[-1:].lower() in {"h", "d", "w", "y"}:
        try:
            expires = now + parse_validity_span(text)
        except (ValueError, OverflowError) as exc:
            raise click.BadParameter(str(exc), param_hint="--expires") from exc
    else:
        try:
            expires = ensure_utc(datetime.fromisoformat(text.replace("Z", "+00:00")))
        except ValueError as exc:
            raise click.BadParameter(
                "give a span (30d, 12w, 1y, 36h, P90D) or an ISO-8601 instant",
                param_hint="--expires",
            ) from exc
    if expires <= now:
        raise click.BadParameter("the grant must expire after now", param_hint="--expires")
    return expires


def _observation_grant_scope(
    client: CruxibleClient, instance_id: str, line: str, mandate: Any
) -> Any:
    """What ``scope: observations`` lowers to for LINE at the head, read as lowering reads it."""
    _ensure("CoreError")

    from cruxible_client.contracts.claim_types import ClaimType
    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_client.contracts.observation_settle import observation_settle_scope
    from cruxible_client.contracts.procedures.line_specs import LineSpec

    def proof(ref: str) -> Any:
        found = client.get(instance_id, request=GetRequest(ref=ref, detail="proof")).proof
        return None if found is None else found.get("envelope")

    spec = LineSpec.model_validate(proof(f"Line:{line}"))
    readiness = client.procedure_readiness(instance_id, spec.procedure.target.name)
    if readiness.artifact_digest != spec.procedure.artifact_digest:
        raise click.ClickException(
            f"cruxible.authoring.procedure_mandate_observations_procedure_moved: Line {line!r} "
            f"pins another version of Procedure {spec.procedure.target.name!r} than the "
            "accepted one; revise the Line to pin it, then grant it."
        )

    def claim_type(predicate: str) -> ClaimType | None:
        try:
            envelope = proof(f"ClaimType:{predicate}")
        except CoreError:
            return None
        return None if envelope is None else ClaimType.model_validate(envelope)

    return observation_settle_scope(
        readiness.artifact.definition.nodes,
        claim_type,
        include_derived=mandate.include_derived,
        subject_creation=mandate.subject_creation,
    )


def _echo_observation_grant(mandate: Any, scope: Any) -> None:
    from cruxible_client.contracts.mandate_scope import MANDATE_CHANGE_KIND_ORDER

    click.echo(f"grant  Mandate:{mandate.name}  settle  Line:{mandate.line_name}")
    click.echo(f"valid  {_instant_text(mandate.valid_from)} .. {_instant_text(mandate.expires_at)}")
    click.echo(f"namespace  {', '.join(mandate.namespace)}")
    for item in scope.claim_types:
        changes = "  ".join(
            f"{kind}={','.join(item.changes.of(kind).basis)}"
            for kind in MANDATE_CHANGE_KIND_ORDER
            if item.changes.of(kind) is not None
        )
        click.echo(f"ClaimType:{item.claim_type}  {changes}")
    if mandate.subject_creation:
        click.echo(f"may create  {', '.join(mandate.subject_creation)}")
    unscoped = sorted(set(scope.creatable_subject_kinds) - set(mandate.subject_creation))
    if unscoped:
        click.echo(f"creates, proposes  {', '.join(unscoped)}  (--create-subjects to settle)")


def _instant_text(value: datetime) -> str:
    from cruxible_client.contracts.temporal import format_datetime

    return str(format_datetime(value))


@line_group.command("grant")
@click.argument("line")
@click.option(
    "--settle-observations",
    is_flag=True,
    help="Grant settle over every observation-only ClaimType LINE's Procedure writes.",
)
@click.option(
    "--include-derived",
    is_flag=True,
    help="Also settle values computed by Procedure logic (basis derived).",
)
@click.option(
    "--create-subjects",
    "create_subjects",
    multiple=True,
    metavar="KIND",
    help="A Subject kind the run may create by key and settle; repeatable.",
)
@click.option(
    "--expires",
    default=LINE_GRANT_DEFAULT_EXPIRES,
    show_default=True,
    help="Span (30d, 12w, 1y, 36h, P90D) or ISO-8601 instant the grant ends at.",
)
@click.option("--name", "mandate_name", default=None, help="Mandate name [default: LINE-settle].")
@click.option("--dry-run", is_flag=True, help="Preflight the grant; save nothing.")
@click.option("--no-accept", is_flag=True, help="Propose only; do not land the grant.")
@json_option
@handle_errors
def grant_line(
    line: str,
    settle_observations: bool,
    include_derived: bool,
    create_subjects: tuple[str, ...],
    expires: str,
    mandate_name: str | None,
    dry_run: bool,
    no_accept: bool,
    output_json: bool,
) -> None:
    """Grant LINE settle authority over the observations it writes, as one Mandate.

    --settle-observations pins every ClaimType LINE's Procedure writes (each
    must permit only the observation role) with the changes its templates
    make: creates and revises on extracted and measured values, retirements and
    inverses on a complete source's absence. Subject creation settles only for
    the kinds --create-subjects names. The grant is an ordinary Mandate pinned to
    LINE's exact version; it lands when policy and your tier allow.
    """
    _ensure("ValidationError", "printable")

    from cruxible_client.contracts.authoring.inputs import ProcedureMandateInput
    from cruxible_client.contracts.authoring_landing import landing_from_write_outcome
    from cruxible_client.contracts.observation_settle import (
        OBSERVATION_SETTLE_NAMESPACE,
        ObservationSettleRefusal,
    )
    from cruxible_client.contracts.procedure_mandates import (
        ProcedureMandateError,
        procedure_mandate_path,
    )
    from cruxible_client.contracts.write import WriteRequest

    if not settle_observations:
        raise click.UsageError("name the grant: --settle-observations")
    now = datetime.now(UTC).replace(microsecond=0)
    try:
        mandate = ProcedureMandateInput(
            kind="procedure_mandate",
            name=mandate_name or f"{line}-settle",
            line_name=line,
            grants="settle",
            namespace=OBSERVATION_SETTLE_NAMESPACE,
            valid_from=now,
            expires_at=_grant_expiry(expires, now=now),
            scope="observations",
            include_derived=include_derived,
            subject_creation=tuple(sorted(set(create_subjects), key=str.encode)),
        )
        procedure_mandate_path(mandate.name)
    except (ValidationError, ProcedureMandateError) as exc:
        raise click.UsageError(
            f"cannot name the Mandate {mandate_name or line + '-settle'!r}: "
            "give --name in lowercase letters, digits, . _ -"
        ) from exc

    def call(client: CruxibleClient, instance_id: str) -> tuple[Any, Any]:
        scope = _observation_grant_scope(client, instance_id, line, mandate)
        if isinstance(scope, ObservationSettleRefusal):
            return scope, None
        return scope, client.write(
            instance_id,
            request=WriteRequest(
                because=f"Settle the observations Line {line} writes.",
                definitions=(mandate,),
                dry_run=dry_run,
                accept="never" if no_accept else "if_allowed",
                surface="cli",
                full_coordinate=True,
            ),
        )

    scope, result = _server_call(call, command_name="cruxible line grant")
    if isinstance(scope, ObservationSettleRefusal):
        if output_json:
            _emit_json({"refusal": scope.model_dump(mode="json")})
        else:
            click.echo(f"refused: {scope.code}: {printable(scope.message)}", err=True)
            click.echo(f"repair: {printable(scope.repair_description)}", err=True)
        raise click.exceptions.Exit(1)
    if output_json:
        _emit_json(
            {
                "mandate": mandate.model_dump(mode="json"),
                "scope": scope.model_dump(mode="json"),
                "result": result.model_dump(mode="json"),
            }
        )
        if result.refused:
            raise click.exceptions.Exit(1)
        return
    _echo_observation_grant(mandate, scope)
    if dry_run:
        click.echo(f"would {'refuse' if result.refused else 'pass'}")
        if result.refused:
            if result.refusal is not None:
                click.echo(
                    f"refused: {result.refusal.code}: {printable(result.refusal.message)}",
                    err=True,
                )
                if result.refusal.repair:
                    click.echo(f"repair: {printable(result.refusal.repair)}", err=True)
            raise click.exceptions.Exit(1)
        return
    if result.refused:
        if result.refusal is not None:
            click.echo(
                f"refused: {result.refusal.code}: {printable(result.refusal.message)}", err=True
            )
            if result.refusal.repair:
                click.echo(f"repair: {printable(result.refusal.repair)}", err=True)
        else:
            click.echo("refused", err=True)
        raise click.exceptions.Exit(1)
    _echo_landing(landing_from_write_outcome(result))


@line_group.command("evaluate")
@click.argument("line")
@click.option("--since", default=None, help="Inclusive ISO-8601 start of the range.")
@click.option(
    "--until", default=None, help="Exclusive ISO-8601 end of the range, capped at daemon time."
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Only report what the range makes eligible; enqueue nothing (no range needed).",
)
@click.option("--limit", default=100, type=click.IntRange(1, 256), help="Occurrences per page.")
@click.option(
    "--cursor",
    default=None,
    help="Continue an incomplete page of the same range, in the same --dry-run mode.",
)
@click.option(
    "--dispatch",
    "and_dispatch",
    is_flag=True,
    help=(
        "Then dispatch what this evaluation enqueued: every page of the range is "
        "evaluated, and each occurrence it made pending is dispatched (one command "
        "for a restart gap)."
    ),
)
@click.option(
    "--backfill",
    is_flag=True,
    help=(
        "Include events and windows at or before the Trigger version's acceptance "
        "as a bounded explicit backfill (requires --since and --until unless --dry-run)."
    ),
)
@json_option
@handle_errors
def evaluate_line(
    line: str,
    since: str | None,
    until: str | None,
    dry_run: bool,
    limit: int,
    cursor: str | None,
    and_dispatch: bool,
    backfill: bool,
    output_json: bool,
) -> None:
    """Turn a missed range of LINE's Triggers into pending work; never runs anything.

    Use it to recover what automation missed (a daemon restart leaves a gap
    `cruxible next` names with the exact command), then `line dispatch`, or
    pass --dispatch to do both in one command. Without --dry-run, --since and
    --until are required. Pass --backfill for bounded initial import of arrivals
    that landed before the Trigger was accepted.
    """

    from cruxible_client.contracts.line_dispatch import (
        LineDispatchRequest,
        LineEvaluateRequest,
    )

    if and_dispatch and dry_run:
        raise click.UsageError(
            "--dispatch runs what the evaluation enqueues; --dry-run enqueues nothing"
        )

    def evaluate(page_cursor: str | None) -> Any:
        request = LineEvaluateRequest.model_validate(
            dict(
                since=since,
                until=until,
                limit=limit,
                cursor=page_cursor,
                dry_run=dry_run,
                backfill=backfill,
            )
        )
        return _server_call(
            lambda client, instance_id: client.evaluate_line(instance_id, line, request=request),
            command_name="cruxible line evaluate",
        )

    if not and_dispatch:
        result = evaluate(cursor)
        if output_json:
            _emit_json(result.model_dump(mode="json"))
            return
        _echo_line_evaluation(result)
        if result.cursor:
            click.echo(
                f"Next cursor: {result.cursor}; retain --until {result.checked_until.isoformat()}"
            )
        return
    # Every page of the same range: this call's own enqueue marks what it
    # made pending, across pages -- never an occurrence already pending from
    # an earlier evaluation, which the general `pending` flag cannot tell
    # apart from one this call just enqueued.
    pages = [evaluate(cursor)]
    while pages[-1].cursor is not None:
        pages.append(evaluate(pages[-1].cursor))
    newly_enqueued = [
        item.occurrence_id for page in pages for item in page.occurrences if item.newly_enqueued
    ]

    def dispatch(occurrence_id: str) -> Any:
        request = LineDispatchRequest(occurrence_id=occurrence_id, limit=1)
        return _server_call(
            lambda client, instance_id: client.dispatch_line(instance_id, line, request=request),
            command_name="cruxible line dispatch",
        )

    items: list[Any] = [
        item for occurrence_id in newly_enqueued for item in dispatch(occurrence_id).items
    ]
    combined = _line_evaluate_dispatched_cls()(evaluations=tuple(pages), dispatched=tuple(items))
    if output_json:
        _emit_json(combined.model_dump(mode="json"))
        return
    for page in pages:
        _echo_line_evaluation(page)
    if not items:
        click.echo("Nothing enqueued to dispatch.")
    for item in items:
        _echo_line_dispatch_item(item)


_LINE_EVALUATE_DISPATCHED_CLS: Any = None


def _line_evaluate_dispatched_cls() -> type[Any]:
    global _LINE_EVALUATE_DISPATCHED_CLS
    if _LINE_EVALUATE_DISPATCHED_CLS is None:
        from pydantic import BaseModel as _BaseModel
        from pydantic import ConfigDict as _ConfigDict

        from cruxible_client.contracts.line_dispatch import (
            LineDispatchItem as _LineDispatchItem,
        )
        from cruxible_client.contracts.line_dispatch import (
            LineEvaluateResult as _LineEvaluateResult,
        )

        class _LineEvaluateDispatched(_BaseModel):
            """`line evaluate --dispatch`: every evaluated page, then each enqueued dispatch."""

            model_config = _ConfigDict(extra="forbid", frozen=True)
            tag: Literal["playbill-line-evaluate-dispatch-v1"] = (
                "playbill-line-evaluate-dispatch-v1"
            )
            evaluations: tuple[_LineEvaluateResult, ...]
            dispatched: tuple[_LineDispatchItem, ...]

        _LineEvaluateDispatched.model_rebuild(
            _types_namespace={
                "_LineEvaluateResult": _LineEvaluateResult,
                "_LineDispatchItem": _LineDispatchItem,
            }
        )
        _LINE_EVALUATE_DISPATCHED_CLS = _LineEvaluateDispatched
    return cast("type[Any]", _LINE_EVALUATE_DISPATCHED_CLS)


def _echo_line_evaluation(result: LineEvaluateResult) -> None:
    click.echo(f"{result.line}: {result.status} ({len(result.occurrences)} occurrences)")
    if result.detail:
        click.echo(result.detail)


def _echo_line_dispatch_item(item: LineDispatchItem) -> None:
    from cruxible_client.contracts.gate_outcome import gate_outcome_summary_line

    suffix = ""
    if item.run_id:
        suffix += f" run={item.run_id}"
    if item.obligation_state:
        suffix += f" obligation={item.obligation_state}"
    if item.proposal_id:
        suffix += f" proposal={item.proposal_id}"
    click.echo(f"{item.occurrence_id}: {item.status}{suffix}")
    if item.gate_outcome is not None:
        click.echo(f"  {gate_outcome_summary_line(item.gate_outcome)}")
    if item.detail:
        click.echo(item.detail)


#: Occurrences one `line dispatch` request attempts while draining.
_LINE_DISPATCH_PAGE = 100


@line_group.command("dispatch")
@click.argument("line")
@click.option("--occurrence-id", default=None, help="Dispatch only this pending occurrence.")
@click.option(
    "--retry",
    is_flag=True,
    help="Explicitly retry --occurrence-id against the current Line in the same epoch.",
)
@click.option(
    "--resolve",
    is_flag=True,
    help=(
        "Explicitly close --occurrence-id (failed or review-required) as reviewed "
        "without re-running it; requires --because."
    ),
)
@click.option(
    "--because",
    "resolution_note",
    default=None,
    help="Audit note explaining why --occurrence-id was closed as reviewed (with --resolve).",
)
@click.option(
    "--limit",
    default=None,
    type=click.IntRange(1, 100),
    help="Dispatch at most this many; by default every pending occurrence is drained.",
)
@json_option
@handle_errors
def dispatch_line(
    line: str,
    occurrence_id: str | None,
    limit: int | None,
    retry: bool,
    resolve: bool,
    resolution_note: str | None,
    output_json: bool,
) -> None:
    """Run LINE's pending occurrences under your current authority.

    An enabled Line admits only what it matched itself; work evaluated
    explicitly, or matched before a restart, waits for this command. By
    default it drains every pending occurrence; one that stays blocked is
    reported once.
    """

    from cruxible_client.contracts.line_dispatch import LineDispatchRequest, LineDispatchResult

    page = _LINE_DISPATCH_PAGE if limit is None else limit
    items: list[Any] = []
    cursor: str | None = None
    while True:
        request = LineDispatchRequest(
            occurrence_id=occurrence_id,
            limit=page,
            retry=retry,
            resolve=resolve,
            resolution_note=resolution_note,
            cursor=cursor,
        )
        result = _server_call(
            lambda client, instance_id: client.dispatch_line(instance_id, line, request=request),
            command_name="cruxible line dispatch",
        )
        items.extend(result.items)
        # Each page continues past every occurrence the last one attempted, so
        # a page that stayed blocked never hides the occurrences after it.
        if limit is not None or result.cursor is None:
            break
        cursor = result.cursor
    drained = LineDispatchResult(items=tuple(items))
    if output_json:
        _emit_json(drained.model_dump(mode="json"))
    elif not drained.items:
        click.echo("No pending occurrences for this Line epoch.")
    else:
        for item in drained.items:
            _echo_line_dispatch_item(item)


@line_group.command("run")
@click.argument("line")
@click.option(
    "--event",
    "event_file",
    type=PayloadFile(),
    help=(
        "Retained Capture event reference JSON/YAML (- for stdin) for a Line whose "
        "Procedure takes an event input."
    ),
)
@click.option(
    "--repeat",
    is_flag=True,
    help="Run on an event the enabled Line already admitted, deliberately again.",
)
@click.option(
    "--resolution-contract",
    "contract_file",
    type=PayloadFile(),
    help="Exact accepted ResolutionContract reference JSON/YAML (- for stdin).",
)
@click.option(
    "--occurrence-id",
    default=None,
    help=(
        "Assert this admission's daemon-derived id; manual ids include its instant. "
        "Use line dispatch --occurrence-id to select retained pending work."
    ),
)
@click.option(
    "--evaluation-time",
    default=None,
    help="Assert the ISO-8601 instant you expect; the daemon clock decides.",
)
@click.option(
    "--parameters",
    "parameters_file",
    type=PayloadFile(),
    help=(
        "Parameter values JSON/YAML over the Line's, for this run only (checked against "
        "the Procedure's params Contract). A run on other parameters runs without the "
        "Line's mandate: it may propose, never settle."
    ),
)
@click.option(
    "--full",
    "output_full",
    is_flag=True,
    default=False,
    help=(
        "With --json, emit the full raw ProcedureRunState receipt instead of the compact summary."
    ),
)
@inline_option
@json_option
@handle_errors
def run_line(
    line: str,
    event_file: str | None,
    repeat: bool,
    contract_file: str | None,
    occurrence_id: str | None,
    evaluation_time: str | None,
    parameters_file: str | None,
    output_full: bool,
    output_json: bool,
) -> None:
    """Run LINE once now: one manual occurrence under the Line's inputs, budgets and authority.

    It never selects, consumes or waits on a Trigger, and runs whether or not
    the Line is enabled; the run is recorded on the Line's history. Exits 1
    after its output (`--json` too) when the run refused or failed.
    """
    _ensure("LineRunRequest", "ResolutionContractReference", "TriggerEventReference")

    resolution_contract = (
        None if contract_file is None else _read_model(contract_file, ResolutionContractReference)
    )
    event = None if event_file is None else _read_model(event_file, TriggerEventReference)
    request = LineRunRequest.model_validate(
        {
            "line": line,
            "occurrence_id": occurrence_id,
            "evaluation_time": evaluation_time,
            "resolution_contract": resolution_contract,
            "event": event,
            "repeat": repeat,
            "parameters": None if parameters_file is None else _read_mapping(parameters_file),
        }
    )

    def _call_run_line(client: Any, instance_id: str) -> tuple[Any, bool]:
        eval_time = None if request.evaluation_time is None else request.evaluation_time.isoformat()
        if (
            output_json
            and type(client).__name__ == "CruxibleClient"
            and hasattr(client, "_run_line_raw_json")
        ):
            return (
                client._run_line_raw_json(
                    instance_id,
                    line,
                    occurrence_id=request.occurrence_id,
                    resolution_contract=resolution_contract,
                    event=event,
                    repeat=repeat,
                    evaluation_time=eval_time,
                    parameters=request.parameters,
                    compact=not output_full,
                ),
                True,
            )
        return (
            client.run_line(
                instance_id,
                line,
                occurrence_id=request.occurrence_id,
                resolution_contract=resolution_contract,
                event=event,
                repeat=repeat,
                evaluation_time=eval_time,
                parameters=request.parameters,
                compact=not output_full,
            ),
            False,
        )

    result, is_raw_json = _server_call(
        _call_run_line,
        command_name="cruxible line run",
    )
    if output_json:
        run_id = result.get("run_id") if is_raw_json else result.run_id
        if output_full:
            _emit_json(
                result if is_raw_json else result.model_dump(mode="json"),
                category="runs",
                slug=f"{run_id or line}.full",
                allow_export=True,
            )
        else:
            _emit_json(
                _compact_line_run_payload(result),
                category="runs",
                slug=f"{run_id or line}.summary",
            )
        _exit_for_run(result)
        return
    _echo_run_outcome(result, result.run_id or line)
    _echo_source_observations(result)
    _exit_for_run(result)


def _compact_line_run_payload(
    result: contracts.ProcedureRunState | Mapping[str, Any],
) -> dict[str, Any]:
    """Compact summary JSON for ``cruxible line run --json``; ``--full`` prints the raw receipt."""

    from collections import Counter

    if isinstance(result, Mapping):
        proc_id = result.get("procedure_identity")
        procedure = (
            f"{proc_id.get('kind')}:{proc_id.get('name')}"
            if isinstance(proc_id, Mapping) and proc_id.get("kind") and proc_id.get("name")
            else str(proc_id)
        )
        bound = result.get("bound_coordinate")
        git_oid = str(bound.get("git_oid", "")) if isinstance(bound, Mapping) else ""
        payload: dict[str, Any] = {
            "status": result.get("status"),
            "procedure": procedure,
            "coordinate": git_oid[:12],
            "evaluation_time": result.get("evaluation_time"),
        }
        run_id = result.get("run_id")
        if run_id is not None:
            payload["run_id"] = run_id
        if result.get("receipt_digest") is not None:
            payload["receipt_digest"] = result["receipt_digest"]
        for key in ("counts", "gate_outcome", "completeness", "terminal", "withheld"):
            if result.get(key) is not None:
                payload[key] = result[key]
        if result.get("outcomes_count"):
            payload["outcomes_count"] = result["outcomes_count"]
            if result.get("outcomes_by_kind"):
                payload["outcomes_by_kind"] = dict(sorted(result["outcomes_by_kind"].items()))
        elif result.get("outcomes"):
            outcomes = result["outcomes"]
            counts = Counter(str(item.get("event_kind", "unknown")) for item in outcomes)
            payload["outcomes_count"] = len(outcomes)
            payload["outcomes_by_kind"] = dict(sorted(counts.items()))
        if result.get("findings_count"):
            payload["findings_count"] = result["findings_count"]
        if result.get("terminal_egress_summary"):
            payload["terminal_egress"] = list(result["terminal_egress_summary"])
        elif result.get("terminal_egress"):
            from cruxible_client.contracts.operational_reads import summarize_terminal_egress
            from cruxible_client.contracts.procedures.results import ProcedureTerminalEgress

            payload["terminal_egress"] = [
                summarize_terminal_egress(ProcedureTerminalEgress.model_validate(item)).model_dump(
                    mode="json"
                )
                for item in result["terminal_egress"]
            ]
        if result.get("result") is not None:
            if result.get("result_truncated"):
                payload["result"] = result["result"]
                payload["result_truncated"] = True
            else:
                val = result["result"]
                if isinstance(val, str) and len(val) <= 500:
                    payload["result"] = val
                elif (
                    not isinstance(val, str)
                    and len(
                        json.dumps(
                            val,
                            ensure_ascii=False,
                            sort_keys=True,
                            default=str,
                        )
                    )
                    <= 500
                ):
                    payload["result"] = val
                else:
                    from cruxible_client.contracts.operational_reads import trim_run_result_preview

                    preview, truncated = trim_run_result_preview(val)
                    payload["result"] = preview
                    if truncated:
                        payload["result_truncated"] = True
        if result.get("next_operation"):
            payload["next_operation"] = result["next_operation"]
        if run_id is not None:
            payload["inspect"] = f"cruxible get ProcedureRun:{run_id}"
        return payload

    from cruxible_client.contracts.operational_reads import (
        summarize_terminal_egress,
        trim_run_result_preview,
    )

    proc_id = result.procedure_identity
    procedure = (
        f"{proc_id.get('kind')}:{proc_id.get('name')}"
        if isinstance(proc_id, Mapping) and proc_id.get("kind") and proc_id.get("name")
        else str(proc_id)
    )
    payload = {
        "status": result.status,
        "procedure": procedure,
        "coordinate": result.bound_coordinate.git_oid[:12],
        "evaluation_time": result.evaluation_time,
    }
    if result.run_id is not None:
        payload["run_id"] = result.run_id
    if result.receipt_digest is not None:
        payload["receipt_digest"] = result.receipt_digest
    if result.counts is not None:
        payload["counts"] = result.counts.model_dump(mode="json")
    if result.gate_outcome is not None:
        payload["gate_outcome"] = result.gate_outcome.model_dump(mode="json")
    if result.completeness is not None:
        payload["completeness"] = result.completeness.model_dump(mode="json")
    if result.outcomes_count:
        payload["outcomes_count"] = result.outcomes_count
        if result.outcomes_by_kind:
            payload["outcomes_by_kind"] = dict(sorted(result.outcomes_by_kind.items()))
    elif result.outcomes:
        counts = Counter(str(item.get("event_kind", "unknown")) for item in result.outcomes)
        payload["outcomes_count"] = len(result.outcomes)
        payload["outcomes_by_kind"] = dict(sorted(counts.items()))
    if result.findings_count:
        payload["findings_count"] = result.findings_count
    if result.terminal_egress_summary:
        payload["terminal_egress"] = [
            item.model_dump(mode="json") for item in result.terminal_egress_summary
        ]
    elif result.terminal_egress:
        payload["terminal_egress"] = [
            summarize_terminal_egress(item).model_dump(mode="json")
            for item in result.terminal_egress
        ]
    if result.result is not None:
        if result.result_truncated:
            payload["result"] = result.result
            payload["result_truncated"] = True
        else:
            preview, truncated = trim_run_result_preview(result.result)
            payload["result"] = preview
            if truncated:
                payload["result_truncated"] = True
    if result.terminal is not None:
        payload["terminal"] = result.terminal.model_dump(mode="json")
    if result.withheld is not None:
        payload["withheld"] = result.withheld.model_dump(mode="json")
    if result.next_operation:
        payload["next_operation"] = result.next_operation
    if result.run_id is not None:
        payload["inspect"] = f"cruxible get ProcedureRun:{result.run_id}"
    return payload


@playbill_group.group("runbook")
def runbook_group() -> None:
    """Run or preview an accepted Runbook: an ordered list of Lines and actions.

    `run` runs the steps in order and stops at the first one that fails or
    sends writes to review; `preview` (or `run --dry-run`) shows what each step
    can read, write, settle, propose and set off, from definitions only.
    """


def _echo_runbook_run(result: Any) -> None:
    from cruxible_client.contracts.text_display import runbook_run_lines

    # Runs, the Runbook run and its proposals by their handles; --full-ids keeps them whole.
    proposals = [item for step in result.steps for item in step.proposal_ids]
    for line in runbook_run_lines(result):
        echo_human(line, digests=proposals)


def _echo_runbook_preview(preview: Any) -> None:
    from cruxible_client.contracts.text_display import runbook_preview_lines

    for line in runbook_preview_lines(preview):
        click.echo(line)


@runbook_group.command("run")
@click.argument("runbook")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show the static preview instead of running: definitions only, nothing executes.",
)
@full_ids_option
@json_option
@handle_errors
def run_runbook(runbook: str, dry_run: bool, output_json: bool) -> None:
    """Run RUNBOOK now: its steps in order, each Line as your manual run.

    Stops at the first step that fails or sends writes to review. Exits 1
    after its output (`--json` too) when a step failed; a stop for review
    exits 0.
    """

    if dry_run:
        preview = _server_call(
            lambda client, instance_id: client.preview_runbook(instance_id, runbook),
            command_name="cruxible runbook run --dry-run",
        )
        if output_json:
            _emit_json(preview.model_dump(mode="json"))
            return
        _echo_runbook_preview(preview)
        return
    result = _server_call(
        lambda client, instance_id: client.run_runbook(instance_id, runbook),
        command_name="cruxible runbook run",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    else:
        _echo_runbook_run(result)
    if result.stop_reason in ("step_failed", "line_not_enabled"):
        raise SystemExit(1)


@runbook_group.command("preview")
@click.argument("runbook")
@json_option
@handle_errors
def preview_runbook(runbook: str, output_json: bool) -> None:
    """Show what RUNBOOK's steps can read, write, settle, propose and set off.

    Composed from accepted definitions only: nothing runs, and no outcome is
    predicted.
    """

    preview = _server_call(
        lambda client, instance_id: client.preview_runbook(instance_id, runbook),
        command_name="cruxible runbook preview",
    )
    if output_json:
        _emit_json(preview.model_dump(mode="json"))
        return
    _echo_runbook_preview(preview)


@playbill_group.command("duplicates")
@click.option("--kind", required=True, help="The Subject kind to audit.")
@click.option(
    "--limit",
    default=DUPLICATES_AUDIT_DEFAULT_LIMIT,
    show_default=True,
    type=click.IntRange(1, DUPLICATES_AUDIT_MAX_LIMIT),
    help="Groups per page.",
)
@click.option("--cursor", default=None, help="Continue a previous page of the same audit.")
@json_option
@handle_errors
def duplicates_audit(kind: str, limit: int, cursor: str | None, output_json: bool) -> None:
    """List possible duplicates of one kind; a pure, bounded read.

    Subjects whose ids or aliases, and values of one predicate, that meet under
    a broad comparison (casefold, no punctuation, the alias graph) but differ
    under the declared rules; and Subjects of a hint kind holding one key.
    Resolve a Subject or key group with an alias plus a retirement or with
    semantic.distinct_from; a value group with a governed canonical_form
    succession.
    """

    result = _server_call(
        lambda client, instance_id: client.duplicates(
            instance_id, kind=kind, limit=limit, cursor=cursor
        ),
        command_name="cruxible duplicates",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    scanned = result.scanned
    click.echo(
        f"Possible duplicates of {result.kind}: {len(result.groups)} group(s); read "
        f"{scanned.subjects} Subject(s), {scanned.aliases} alias(es), {scanned.values} value(s)"
        + (" (stopped at its bound)" if result.budget_exhausted else "")
        + "."
    )
    for group in result.groups:
        if group.group == "subjects":
            members = ", ".join(
                f"{item.subject} ({', '.join(item.names)})" for item in group.subjects
            )
            click.echo(f"  subjects {group.key!r}: {members}")
        elif group.group == "keys":
            key = ", ".join(f"{part.predicate}={part.value!r}" for part in group.key)
            click.echo(f"  key {key}: {', '.join(group.subjects)}")
        else:
            members = ", ".join(f"{item.value!r} {item.claim}" for item in group.values)
            click.echo(f"  {group.predicate} {group.key!r}: {members}")
    _echo_list_continuation(result.next_cursor)


@playbill_group.command("audit")
@click.option("--claim-type", "claim_types", multiple=True)
@click.option("--subject-kind", "subject_kinds", multiple=True)
@click.option(
    "--max-rows",
    default=AUDIT_BUDGET_DEFAULT_MAX_ROWS,
    show_default=True,
    type=click.IntRange(AUDIT_BUDGET_MIN_MAX_ROWS, AUDIT_BUDGET_MAX_MAX_ROWS),
)
@click.option(
    "--max-bytes",
    default=AUDIT_BUDGET_DEFAULT_MAX_BYTES,
    show_default=True,
    type=click.IntRange(AUDIT_BUDGET_MIN_MAX_BYTES, AUDIT_BUDGET_MAX_MAX_BYTES),
)
@click.option(
    "--access-profile",
    "access_profile_path",
    default=None,
    type=PayloadFile(),
    help="CoverageAccessProfile JSON/YAML; defaults to public and instance access.",
)
@click.option(
    "--cursor",
    "cursor_path",
    default=None,
    type=PayloadFile(),
    help="AuditCursor JSON/YAML returned by a prior page.",
)
@json_option
@handle_errors
def audit(
    claim_types: tuple[str, ...],
    subject_kinds: tuple[str, ...],
    max_rows: int,
    max_bytes: int,
    access_profile_path: str | None,
    cursor_path: str | None,
    output_json: bool,
) -> None:
    """Read the deterministic verification patrol without changing governed state."""
    _ensure("CoverageAccessProfile")

    profile = (
        CoverageAccessProfile(
            profile_id="cli-audit",
            permitted_access_classes=("instance", "public"),
        ).model_dump(mode="json")
        if access_profile_path is None
        else _read_model(access_profile_path, CoverageAccessProfile).model_dump(mode="json")
    )
    cursor = None if cursor_path is None else _read_model(cursor_path, contracts.AuditCursor)
    result = _server_call(
        lambda client, instance_id: client.audit(
            instance_id,
            evaluation_time=datetime.now(UTC).isoformat(),
            access_profile=profile,
            claim_type_identities=tuple(
                sorted(set(claim_types), key=lambda item: item.encode("utf-8"))
            ),
            subject_kinds=tuple(sorted(set(subject_kinds), key=lambda item: item.encode("utf-8"))),
            max_rows=max_rows,
            max_bytes=max_bytes,
            cursor=cursor,
        ),
        command_name="cruxible audit",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    from cruxible_client.contracts.get_display import render_claim_line

    for row in result.rows:
        scores = (
            f"stake={row.factors.stake} weakness={row.factors.weakness} "
            f"staleness={row.factors.staleness}"
        )
        if row.statement is not None:
            click.echo(f"{render_claim_line(row.statement, lead=str(row.rank_score))}  {scores}")
        else:
            claim = f"{row.claim_identity['kind']}:{row.claim_identity['name']}"
            click.echo(f"{row.rank_score}  {claim}  {scores}")
    if not result.rows:
        click.echo("No Claims in the visible audit scope.")
    if result.next_cursor is not None:
        scope = [
            *(item for value in claim_types for item in ("--claim-type", value)),
            *(item for value in subject_kinds for item in ("--subject-kind", value)),
        ]
        click.echo(
            "More: "
            + _cursor_page_line(
                [
                    "audit",
                    *map(shlex.quote, scope),
                    *_page_bounds(max_rows, max_bytes),
                    *_profile_flag(access_profile_path),
                ],
                result.next_cursor.model_dump(mode="json"),
            )
        )


@playbill_group.command("stub")
@click.option(
    "--out",
    "out_path",
    default=None,
    help="Write the stub to this path instead of standard output.",
)
@handle_errors
def world_stub(out_path: str | None) -> None:
    """Write a compact schema.py module typing this instance's accepted vocabulary.

    Emits plain typed Subject subclasses plus companion *Patch and *Row TypedDicts
    from the accepted SubjectKinds and ClaimTypes. The header stamps the vocabulary digest,
    so output changes only when definitions move. `cruxible init` and
    `workspace attach` write it to .cruxible/schema.py, and floor delivery keeps
    that file current; this command writes it explicitly (stdout or --out).
    """
    _ensure("render_schema_stub_for")

    rendered = _server_call(
        lambda client, instance_id: render_schema_stub_for(
            client,
            instance_id,
            workspace=Path.cwd(),
        ),
        command_name="cruxible stub",
    )
    if out_path is None:
        click.echo(rendered, nl=False)
        return
    target = Path(out_path).expanduser()
    if target.parent != Path("."):
        target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(rendered, encoding="utf-8")
    click.echo(f"Wrote {target}")


@playbill_group.group("vocabulary")
def vocabulary_group() -> None:
    """The vocabulary file: every kind and field in .cruxible/vocabulary.yaml.

    `export` writes it from accepted state; edit it, `plan` shows what would
    change, `apply` submits that as one change set. A kind or field left out is
    untouched; only `retired: true` retires.
    """


def _vocabulary_workspace(command_name: str) -> Path:
    resolution = _local_workspace_root(required=command_name)
    _emit_git_workspace_note(resolution)
    assert resolution.workspace_root is not None
    return Path(resolution.workspace_root)


def _vocabulary_path(file: str | None) -> Path | None:
    """A FILE argument as the shell meant it: relative to the current directory."""

    return None if file is None else Path(file).expanduser().resolve()


@vocabulary_group.command("export")
@click.option("--force", is_flag=True, help="Replace a file holding changes not in accepted state.")
@json_option
@handle_errors
def export_vocabulary(force: bool, output_json: bool) -> None:
    """Write the accepted vocabulary to .cruxible/vocabulary.yaml.

    Shorthand where it says the same thing, the full ClaimType input form
    otherwise; every entry is checked by lowering it back. The header records the
    accepted coordinate it was read at, which plan and apply read against.
    """
    _ensure("vocabulary_export_for")

    workspace = _vocabulary_workspace("cruxible vocabulary export")
    result = _server_call(
        lambda client, instance_id: vocabulary_export_for(
            client, instance_id, workspace=workspace, force=force
        ),
        command_name="cruxible vocabulary export",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    click.echo(str(result))


@vocabulary_group.command("plan")
@click.argument("file", required=False)
@json_option
@handle_errors
def plan_vocabulary(file: str | None, output_json: bool) -> None:
    """Show what applying the vocabulary file would add, replace and retire.

    Reads at the export the file names; writes nothing. Claims an enum mapping
    moves are listed first; definitions the file leaves out are listed as left
    as they are.
    """
    _ensure("vocabulary_plan_for")

    workspace = _vocabulary_workspace("cruxible vocabulary plan")
    plan = _server_call(
        lambda client, instance_id: vocabulary_plan_for(
            client, instance_id, workspace=workspace, path=_vocabulary_path(file)
        ),
        command_name="cruxible vocabulary plan",
    )
    if output_json:
        _emit_json(plan.model_dump(mode="json"))
        return
    click.echo(str(plan))


@vocabulary_group.command("apply")
@click.argument("file", required=False)
@click.option("--rationale", default=None, help="Why the vocabulary changes.")
@click.option("--no-accept", is_flag=True, help="Keep the proposal instead of landing it.")
@json_option
@handle_errors
def apply_vocabulary(
    file: str | None, rationale: str | None, no_accept: bool, output_json: bool
) -> None:
    """Submit the vocabulary file's changes as one change set; lands when policy allows."""
    _ensure("vocabulary_apply_for")

    workspace = _vocabulary_workspace("cruxible vocabulary apply")
    result = _server_call(
        lambda client, instance_id: vocabulary_apply_for(
            client,
            instance_id,
            workspace=workspace,
            path=_vocabulary_path(file),
            rationale=rationale,
            accept="never" if no_accept else "if_allowed",
        ),
        command_name="cruxible vocabulary apply",
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    click.echo(str(result))


@playbill_group.group("floor")
def floor_group() -> None:
    """The greppable floor of accepted state: export it, and choose who delivers it."""


@floor_group.command("export")
@click.option("--force", is_flag=True, help="Replace a non-empty .cruxible/floor cache.")
@click.option(
    "--with-discovery",
    is_flag=True,
    help=(
        "Also write the discovery cards (subjects/, claim-types/, procedures/, "
        "coverage-manifest.json); refresh after activation keeps them."
    ),
)
@json_option
@handle_errors
def export_floor(
    force: bool,
    with_discovery: bool,
    output_json: bool,
) -> None:
    """Write the accepted greppable floor to a deterministic local tree."""
    _ensure(
        "daemon_floor_delivery",
        "floor_export_parts",
        "write_workspace_floor",
        "write_workspace_floor_delta",
    )

    include: tuple[contracts.FloorExportPart, ...] = ("discovery",) if with_discovery else ()
    workspace_resolution = _local_workspace_root(required="cruxible floor export")
    _emit_git_workspace_note(workspace_resolution)
    workspace_root = workspace_resolution.workspace_root
    assert workspace_root is not None
    transport = _workspace_config_transport()
    if include:
        # The discovery cards are a full export's; they never travel in a delta.
        result, written = _server_call(
            lambda client, instance_id: write_workspace_floor(
                lambda: client.export_floor(instance_id, **floor_export_parts(include)),
                delivery=lambda: daemon_floor_delivery(
                    client, instance_id, workspace_root, include=include
                ),
                instance_id=instance_id,
                workspace=workspace_root,
                include=include,
                force=force,
                **transport,
            ),
            command_name="cruxible floor export",
        )
        manifest: dict[str, Any] = dict(result.manifest)
        touched = len(result.files)
    else:
        # The default floor goes through the one shared apply: the daemon is
        # sent this floor's own generation and answers with only what changed.
        delta, written = _server_call(
            lambda client, instance_id: write_workspace_floor_delta(
                lambda generation, renderer: client.floor_delta(
                    instance_id, base_generation=generation, base_renderer=renderer
                ),
                delivery=lambda: daemon_floor_delivery(client, instance_id, workspace_root),
                instance_id=instance_id,
                workspace=workspace_root,
                force=force,
                **transport,
            ),
            command_name="cruxible floor export",
        )
        manifest = json.loads(Path(written.destination, "manifest.json").read_text("utf-8"))
        touched = len(delta.files) + len(delta.tombstones)
    written = _with_git_workspace_note(written)
    if output_json:
        payload = manifest
        if written.git_workspace_note is not None:
            payload["git_workspace_note"] = written.git_workspace_note.model_dump(mode="json")
        _emit_json(payload)
        return
    if written.status == "unchanged":
        click.echo(f"Floor already current at {written.destination}; nothing written")
    else:
        click.echo(f"Wrote {touched} floor file(s) to {written.destination}")
    click.echo(f"Floor digest: {manifest['floor_digest']}")
    click.echo(f"Coordinate: {written.coordinate.git_oid}")


@floor_group.command("delivery")
@click.argument("state", type=click.Choice(["on", "off"]))
@click.option("--instance-id", default=None, help="Existing registered daemon host ID.")
@json_option
@handle_errors
def floor_delivery(state: str, instance_id: str | None, output_json: bool) -> None:
    """Choose whether the local daemon writes this workspace's floor.

    On (the default for an attached workspace), the daemon refreshes the floor
    after every accepted generation and is its only writer, so ``floor export``
    over TCP refuses. Off, nothing delivers it and ``floor export`` pulls it.
    Needs the local --server-socket the workspace was attached through.
    """

    ensure_cli_daemon()
    if not _root_ctx_obj().get("server_socket"):
        raise click.UsageError("floor delivery requires a local --server-socket")
    selected = instance_id or _require_instance_id()
    result = _dispatch_cli(
        lambda client: client.set_floor_delivery(selected, enabled=state == "on"),
        lambda: None,
        allow_local=False,
        command_name="cruxible floor delivery",
    )
    assert result is not None
    if output_json:
        _emit_json(result.model_dump(mode="json"))
    else:
        click.echo(f"Floor delivery {state} for {selected}")


@playbill_group.group("coverage")
def coverage_group() -> None:
    """Deliver what working files have to do with accepted state."""


def _coverage_options(function: Callable[..., Any]) -> Callable[..., Any]:
    function = click.option(
        "--bind",
        "bind_values",
        multiple=True,
        help="Override the catalog for one path as PATH=PLANE:IDENTITY (repeatable).",
    )(function)
    function = click.option(
        "--bindings",
        "bindings_path",
        default=None,
        type=PayloadFile(),
        help="A mapping of working path to PLANE:IDENTITY overriding the catalog (- for stdin).",
    )(function)
    function = click.option(
        "--root",
        default=None,
        type=click.Path(file_okay=False),
        help="Working root every bound path is read under (default: this worktree).",
    )(function)
    return function


def _coverage_bindings(
    root: Path,
    bind_values: tuple[str, ...],
    bindings_path: str | None,
) -> WorkingPathBindingsV1:
    """The file catalog's bindings, overridden path by path by declared ones.

    The catalog is the one path-to-source mapping; coverage never infers one.
    """
    _ensure("SourceSelectionError", "WorkspaceFiles", "bindings_from_mapping")

    try:
        declared: dict[str, str] = WorkspaceFiles(root).coverage_bindings()
    except SourceSelectionError:
        if not (bind_values or bindings_path):
            raise
        declared = {}
    if bindings_path is not None:
        for path, value in _read_mapping(bindings_path).items():
            if not isinstance(value, str):
                raise click.BadParameter("each binding value must be PLANE:IDENTITY")
            declared[str(path)] = value
    for entry in bind_values:
        path, separator, value = entry.partition("=")
        if not separator or not path or not value:
            raise click.BadParameter("a binding must be PATH=PLANE:IDENTITY")
        declared[path] = value

    return bindings_from_mapping(declared)


def _coverage_observations(
    bindings: WorkingPathBindingsV1,
    *,
    root: Path,
    files: tuple[str, ...],
    ranges: tuple[str, ...],
    grep_path: str | None,
    whole_working_set: bool,
) -> tuple[WorkingSourceObservation, ...]:
    """Read the working set locally and hand the operation observations.

    Whole-source and windowed requests over the same path collapse to one
    observation, because a source is observed once per snapshot. A path named
    as changed is asked about whole, which is what makes an edit's drift
    visible without the caller having to guess which window moved.
    """
    _ensure("observe_workspace")

    grep_text = None if grep_path is None else read_payload_text(grep_path)
    return observe_workspace(
        bindings,
        root=root,
        files=files,
        ranges=ranges,
        grep_text=grep_text,
        whole_working_set=whole_working_set,
    )


def _resolved_coverage_answer(
    observations: tuple[WorkingSourceObservation, ...],
    *,
    command_name: str,
) -> tuple[CoverageResultV3, tuple[contracts.ClaimLine, ...]]:
    """The frozen answer and, beside it, the Claim lines its cards address."""
    _ensure("CoverageResultV3")

    result = _server_call(
        lambda client, instance_id: client.resolve_coverage(
            instance_id,
            observations=[item.model_dump(mode="json") for item in observations],
        ),
        command_name=command_name,
    )
    return CoverageResultV3.model_validate(result.result), tuple(result.claims)


@coverage_group.command("resolve")
@_coverage_options
@click.option("--file", "files", multiple=True, help="A changed or read working path.")
@click.option("--range", "ranges", multiple=True, help="A read selection as PATH:START-END.")
@click.option(
    "--grep-results",
    "grep_path",
    default=None,
    type=PayloadFile(),
    help="A `grep -n` result batch to resolve as one operation (- for stdin).",
)
@click.option("--all", "whole_working_set", is_flag=True, help="Resolve every bound file.")
@click.option(
    "--view",
    type=click.Choice(["cards", "manifest"]),
    default="cards",
    show_default=True,
    help=(
        "cards: each governed span's Claims and a summary; manifest: the coverage "
        "manifest (epoch, health, completeness, scope) and each card's full binding."
    ),
)
@brief_option
@json_option
@handle_errors
def resolve_coverage(
    bind_values: tuple[str, ...],
    bindings_path: str | None,
    root: str | None,
    files: tuple[str, ...],
    ranges: tuple[str, ...],
    grep_path: str | None,
    whole_working_set: bool,
    view: str,
    output_brief: bool,
    output_json: bool,
) -> None:
    """Resolve what the working files you just read or changed are governed by.

    Files are bound to their sources by the workspace's file catalog;
    --bind and --bindings override it path by path. Governed spans are
    annotated inline and the ungoverned majority is summarized once;
    --all --view manifest renders the coverage manifest over every bound file.
    Changes no accepted state. It writes the coverage manifest cache, and a
    consumption receipt when the daemon runs with CRUXIBLE_CONSUMPTION_RECEIPTS=on.
    """
    _ensure("render_coverage_manifest")

    if root is not None:
        working_root = Path(root).expanduser().resolve()
    else:
        resolution = _local_workspace_root()
        _emit_git_workspace_note(resolution)
        working_root = resolution.workspace_root or Path.cwd().resolve()
    bindings = _coverage_bindings(working_root, bind_values, bindings_path)
    observations = _coverage_observations(
        bindings,
        root=working_root,
        files=files,
        ranges=ranges,
        grep_path=grep_path,
        whole_working_set=whole_working_set,
    )
    result, claims = _resolved_coverage_answer(
        observations, command_name="cruxible coverage resolve"
    )
    if output_json:
        _emit_json(result.model_dump(mode="json"))
        return
    if output_brief:
        _emit_brief(
            outcome=(
                f"{result.health} ({result.summary.exact} exact, {result.summary.drifted} drifted)"
            ),
            ids={"coordinate": result.at.git_oid, "epoch": str(result.epoch)},
            next_command=(
                "cruxible next --brief"
                if result.summary.drifted or result.health != "complete"
                else None
            ),
        )
        return
    from cruxible_core.coverage.render import render_card, render_coverage_text

    rendered = (
        (
            *render_coverage_manifest(result),
            # Each card's whole binding: commitments, captures, handle, dependents.
            *(render_card(card) for span in result.spans for card in span.cards),
        )
        if view == "manifest"
        else render_coverage_text(
            result,
            claims,
            paths={item.source: item.path for item in bindings.bindings},
        )
    )
    for line in rendered:
        click.echo(line)


__all__ = ["playbill_group"]
