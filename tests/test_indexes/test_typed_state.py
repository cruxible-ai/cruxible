"""Versioned typed storage parity and exact selection, independent of page layout."""

import sqlite3

from cruxible_core.compiler.assembler import PYTHON_REFERENCE_ASSEMBLER
from cruxible_core.indexes.mvcc import initialize_mvcc_database
from cruxible_core.indexes.projection import PROJECTION_STORAGE_SCHEMA_VERSION, AssemblerRequest
from cruxible_core.indexes.sqlite import (
    bind_projection,
    canonical_logical_export,
    projection_logical_digest,
)
from cruxible_core.indexes.typed_state import TypedStateReader, schema_sql
from tests.test_claims.test_claim_type_migrations import _accepted_claim_world
from tests.test_indexes.test_projection_claim_reuse import _parse


def test_typed_claim_source_parity_and_no_builtin_payload_copy(tmp_path):
    instance, claim_id, _ = _accepted_claim_world(tmp_path)
    parsed, original = _parse(instance)
    request = AssemblerRequest(**original.model_dump(exclude={"tag"}))
    assert request.compiler_digest == original.compiler_digest
    pub = tmp_path / "typed-pub"
    pub.mkdir()
    manifest, manifest_path = initialize_mvcc_database(
        pub,
        request=request,
        parsed=parsed,
        sources=instance.tree_at(request.git_oid),
        repository=instance._ledger,
        assembler_implementation=PYTHON_REFERENCE_ASSEMBLER,
        bodies=instance.body_store(),
    )
    db_path = pub / manifest.pieces[0].name
    with bind_projection(manifest_path, expected=instance.accepted_coordinate()) as handle:
        connection = handle._connection
        reader = TypedStateReader(
            connection,
            instance.accepted_coordinate(),
            instance._ledger,
            bodies=instance.body_store(),
        )
        identity = f"Claim:{claim_id}"
        row = reader.envelope(identity)
        assert row == next(row for row in parsed.envelopes if row.identity == identity)
        actual = reader.facts(identity=identity)
        expected = tuple(f for f in parsed.semantic_facts if f.subject_identity == identity)
        assert actual == expected
        assert reader.source(identity).identity.qualified == identity
        names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            )
        }
        assert (
            not {
                "artifact_envelopes",
                "live_identities",
                "fixtures",
                "semantic_facts",
                "presentation_facts",
                "projection_fact_schemas",
                "presentation_fact_schemas",
            }
            & names
        )
        assert connection.execute(
            "SELECT subject_selector_scheme,subject_selector_value FROM claims"
        ).fetchone()[:] == ("artifact-v1", "")
        assert reader.principal("owner", active=True).principal_id == "owner"
        assert (
            reader.principal_registry().semantic_root
            == instance.accepted_coordinate().semantic_root
        )
    exported = canonical_logical_export(db_path)
    assert exported["storage_schema_version"] == PROJECTION_STORAGE_SCHEMA_VERSION
    assert projection_logical_digest(db_path) == projection_logical_digest(db_path)


def test_typed_reverse_and_full_address_indexes_are_present():
    connection = sqlite3.connect(":memory:")
    connection.executescript(schema_sql())
    index_columns = tuple(
        row[2] for row in connection.execute("PRAGMA index_info(claims_by_subject_predicate)")
    )
    assert index_columns == (
        "subject_path",
        "predicate",
        "subject_selector_scheme",
        "subject_selector_value",
        "identity",
    )
    branches = tuple(
        connection.execute(
            "EXPLAIN QUERY PLAN SELECT identity FROM artifact_lookup WHERE identity='Claim:abc'"
        )
    )
    searches = tuple(row[3] for row in branches if row[3].startswith("SEARCH "))
    # Every surviving owner family must use its identity seek; removed
    # Blueprint/interface/policy tables contribute no branch.
    expected_tables = {
        "resolution_contracts",
        "attestations",
        "claims",
        "claim_evidence",
        "procedures",
        "lines",
        "triggers",
        "notes",
        "runbooks",
        "sources",
        "subjects",
        "subject_kinds",
        "documents",
        "claim_types",
        "providers",
        "procedure_mandates",
        "query_definitions",
        "contracts",
        "capabilities",
        "capture_contracts",
        "exhaust_promotions",
    }
    assert {detail.split()[1] for detail in searches} == expected_tables
    assert len(searches) == len(expected_tables)
    assert all("(identity=?)" in detail for detail in searches)
    connection.close()


def test_claim_lifecycle_selection_uses_covering_index():
    with sqlite3.connect(":memory:") as connection:
        connection.executescript(schema_sql())
        plan = tuple(
            row[3]
            for row in connection.execute(
                "EXPLAIN QUERY PLAN SELECT identity FROM claims "
                "WHERE lifecycle='retired' ORDER BY identity"
            )
        )
    assert plan == ("SEARCH claims USING COVERING INDEX claims_by_lifecycle (lifecycle=?)",)


def test_registered_procedure_and_singletons_read_exact_selected_sources(tmp_path, monkeypatch):
    from cruxible_client.contracts.approval_policy import APPROVAL_POLICY_IDENTITY
    from cruxible_client.contracts.procedures.artifacts import procedure_runnability
    from tests.test_procedures.test_procedure_measurement_readings import _world

    instance, _, procedure = _world(tmp_path)
    parsed, _ = _parse(instance)
    with instance.bind_accepted_projection(instance.accepted_coordinate()) as projection:
        reader = projection.typed
        assert reader is not None
        row = reader.connection.execute(
            "SELECT definition_format,runnable FROM procedures WHERE identity=?",
            (procedure.identity.qualified,),
        ).fetchone()
        assert tuple(row) == (
            str(procedure.definition.graph_format),
            procedure_runnability(procedure.definition)[0],
        )
        assert reader.source(procedure.identity.qualified) == procedure
        from cruxible_core.indexes.history.history_index import HistoryReader

        monkeypatch.setattr(
            HistoryReader,
            "read_member_record",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("singleton envelope read old record body")
            ),
        )
        assert reader.envelope(APPROVAL_POLICY_IDENTITY) == next(
            row for row in parsed.envelopes if row.identity == APPROVAL_POLICY_IDENTITY
        )


def test_line_identity_lookup_and_role_sensitive_dependency_read(tmp_path):
    from cruxible_client.contracts.procedures.artifacts import procedure_runnability
    from cruxible_client.contracts.procedures.line_specs import line_identity_digest
    from tests.test_procedures.test_procedure_measurement_readings import _line_world

    instance, procedure, line = _line_world(tmp_path)
    with instance.bind_accepted_projection(instance.accepted_coordinate()) as projection:
        reader = projection.typed
        assert reader is not None
        assert (
            reader.connection.execute(
                "SELECT identity FROM lines WHERE identity_digest=?",
                (line_identity_digest(line.identity),),
            ).fetchone()[0]
            == line.identity.qualified
        )
        selected = reader.dependency_state(line.identity.qualified)
        from cruxible_client.contracts.procedures.artifacts import procedure_path, render_procedure
        from cruxible_client.contracts.procedures.line_specs import line_spec_path, render_line_spec
        from cruxible_core.claims.closure import parse_dependency_artifact

        assert (
            selected.pins
            == parse_dependency_artifact(
                line_spec_path(line.identity.name), render_line_spec(line)
            ).pins
        )
        assert selected.identity == line.identity
        selected_procedure = reader.dependency_state(procedure.identity.qualified)
        assert (
            selected_procedure.pins
            == parse_dependency_artifact(
                procedure_path(procedure.identity.name), render_procedure(procedure)
            ).pins
        )
        assert reader.dependency_state("Procedure:missing") is None
        assert [
            (row.identity, row.path, row.lifecycle, row.runnable)
            for row in reader.procedure_inventory()
        ] == [
            (
                procedure.identity.qualified,
                selected_procedure.path,
                procedure.lifecycle.state,
                procedure_runnability(procedure.definition)[0],
            )
        ]


def test_claim_type_name_selection_has_indexed_lookups():
    with sqlite3.connect(":memory:") as connection:
        connection.executescript(schema_sql())
        for column in ("name", "leaf"):
            plan = [
                row[3]
                for row in connection.execute(
                    "EXPLAIN QUERY PLAN SELECT source_identity,kind,name "
                    f"FROM claim_type_names WHERE {column}=?",
                    ("status",),
                )
            ]
            assert len(plan) == 1
            assert "SEARCH claim_type_names USING COVERING INDEX" in plan[0]
            assert f"({column}=?)" in plan[0]


def test_claim_type_name_overlay_and_delta_match_cold_reconstruction(tmp_path):
    from cruxible_client.contracts.artifacts import ArtifactLifecycle
    from cruxible_client.contracts.claim_types import (
        claim_type_digest,
        claim_type_path,
        render_claim_type,
    )
    from cruxible_core.indexes.evaluated_state import EvaluationRows
    from cruxible_core.indexes.typed_sqlite import parse_static_owners, replace_rows
    from tests.test_claims.test_claims import _claim_type
    from tests.test_indexes.test_indexed_evaluation import _fixture

    original = _claim_type()
    path = claim_type_path(original.identity.name)
    sources = {path: render_claim_type(original)}
    tree, _, _ = _fixture(tmp_path, sources)
    successor = original.model_copy(
        update={
            "allowed_subject_kinds": ("new.work_item",),
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(original).tagged),
        }
    )
    retired = successor.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=claim_type_digest(original).tagged,
            )
        }
    )
    for index, changed in enumerate(
        (render_claim_type(successor), render_claim_type(retired), None)
    ):
        base = EvaluationRows(tree._accepted_reader())
        try:
            selected = base.overlay({path: changed})
            assert base.claim_type_names(("project.work_item",))[1] == ("project.work_item",)
            assert selected.claim_type_names(("project.work_item",)) == ((), ())
            if index == 0:
                assert selected.source(original.identity.qualified).allowed_subject_kinds == (
                    "new.work_item",
                )
                assert selected.claim_type_names(("status",))[0] == (original.identity.qualified,)
                assert selected.claim_type_names(("new.work_item",))[1] == ("new.work_item",)
            else:
                assert selected.claim_type_names(("status", "new.work_item")) == ((), ())
            candidate_rows = [
                tuple(row)
                for row in selected.connection.execute(
                    "SELECT * FROM selected_claim_type_names ORDER BY source_identity,kind,name"
                )
            ]
        finally:
            base.close()
        cold_dir = tmp_path / str(index)
        cold_dir.mkdir()
        updated = {} if changed is None else {path: changed}
        cold, _, _ = _fixture(cold_dir, updated)
        projection = cold._accepted_reader()
        try:
            expected = [
                tuple(row)
                for row in projection._connection.execute(
                    "SELECT * FROM claim_type_names ORDER BY source_identity,kind,name"
                )
            ]
            assert candidate_rows == expected
            warm = tree._accepted_reader()
            try:
                # A real delta writer must remove old name rows before inserting a successor.
                replace_rows(
                    warm._connection,
                    request=warm.accepted,
                    parsed=parse_static_owners(updated, accepted=warm.accepted),
                    sources=updated,
                    changed_paths=(path,),
                )
                assert [
                    tuple(row)
                    for row in warm._connection.execute(
                        "SELECT * FROM claim_type_names ORDER BY source_identity,kind,name"
                    )
                ] == expected
            finally:
                warm.close()  # Roll back; each case starts from the same accepted projection.
        finally:
            projection.close()


#: The one current physical schema pin. A schema change must deliberately
#: move its version and this expected digest; no historical reader matrix.
STORAGE_SCHEMA_DIGESTS = {
    50: "d4bbc5df7c8efe4c1a1be7bd7523737cbafc7706a88adcaa139c5e2a72171681",
    51: "7e9a50034809bd5498a5a3bce2e5d4b1016ddbbb23829ad1492f5197f2806830",
    52: "0ae8648f48d44ccb13c5226b53a8bd0b72c7c8c2bc97070c7767f836c3dfaea0",
}


def test_a_physical_schema_change_moves_the_storage_schema_version():
    import hashlib

    from cruxible_core.indexes.typed_sqlite import complete_schema_sql

    version = AssemblerRequest.model_fields["storage_schema_version"].default
    digest = hashlib.sha256(complete_schema_sql().encode()).hexdigest()
    assert STORAGE_SCHEMA_DIGESTS.get(version) == digest, (
        "The typed projection schema changed: bump storage_schema_version and pin "
        f"the new schema here ({version}: {digest})."
    )
    assert len(set(STORAGE_SCHEMA_DIGESTS.values())) == len(STORAGE_SCHEMA_DIGESTS)


def _seed_contracts(connection: sqlite3.Connection, names: list[str]) -> None:
    """Rows enough to exercise the ``contracts`` table's reads; no real Contract bytes."""

    for index, name in enumerate(names):
        path = f"contracts/{name}/v1.json"
        connection.execute(
            "INSERT INTO members(path, git_blob_oid, file_digest, byte_length) VALUES (?,?,?,?)",
            (path, f"oid{index}", f"digest{index}", 1),
        )
        connection.execute(
            "INSERT INTO contracts(identity, path, format_tag, artifact_digest, "
            "predecessor_digest, revision, lifecycle, contract_name, contract_version, "
            "field_count) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                f"Contract:{name}/v1",
                path,
                "cruxible-contract-v1",
                f"sha256:{index:064d}",
                None,
                1,
                "live",
                name,
                1,
                1,
            ),
        )
    connection.commit()


def _query_plan(connection: sqlite3.Connection, statement: str, params: tuple[object, ...]) -> str:
    return " | ".join(
        str(row[-1]) for row in connection.execute(f"EXPLAIN QUERY PLAN {statement}", params)
    )


def test_newest_contract_lookup_seeks_the_name_version_index():
    """``get Contract:<name>`` (service/discovery/get.py's newest lookup) seeks, never scans."""

    connection = sqlite3.connect(":memory:")
    connection.executescript(schema_sql())
    _seed_contracts(connection, [f"security.c{i:04d}" for i in range(500)])
    plan = _query_plan(
        connection,
        "SELECT identity FROM contracts WHERE contract_name=? "
        "ORDER BY contract_version DESC LIMIT 1",
        ("security.c0250",),
    )
    assert "SCAN contracts" not in plan
    assert "contracts_by_name_version" in plan


def test_orient_contracts_page_is_a_bounded_keyset_seek_not_a_full_sort():
    """orient's contracts section (contracts_page) never sorts the whole population."""

    from cruxible_core.service.discovery.contracts import ContractKey, contracts_page

    connection = sqlite3.connect(":memory:")
    connection.executescript(schema_sql())
    names = sorted(f"security.c{i:04d}" for i in range(500))
    _seed_contracts(connection, names)

    page, stop = contracts_page(connection, limit=10, after=None)
    assert len(page) == 10
    assert [name for _identity, name, _version in page] == names[:10]
    assert stop == ContractKey(names[9], 1)

    plan = _query_plan(
        connection,
        "SELECT identity, contract_name, contract_version FROM contracts "
        "WHERE (contract_name, contract_version) > (?, ?) "
        "ORDER BY contract_name, contract_version LIMIT ?",
        (names[9], 1, 10),
    )
    assert "USE TEMP B-TREE" not in plan
    assert "contracts_by_name_version" in plan


#: The predicate-scoped Claim reads a served query makes (as the scaling probe saw them).
_PREDICATE_READS = (
    "SELECT path FROM claims INDEXED BY claims_by_predicate "
    "WHERE 1 AND predicate IN (?) AND lifecycle='live' ORDER BY path",
    "SELECT DISTINCT t.path FROM claims c INDEXED BY claims_by_predicate "
    "JOIN claim_types t ON t.identity=c.claim_type_identity "
    "WHERE 1 AND c.predicate IN (?) AND c.lifecycle='live'",
    "SELECT path,envelope_digest,artifact_digest FROM attestations WHERE "
    "(claim_identity,claim_artifact_digest) IN (SELECT identity,artifact_digest FROM claims "
    "INDEXED BY claims_by_predicate "
    "WHERE predicate IN (?)) ORDER BY attested_at_us,envelope_digest",
)


def _claim_row(number: int, predicate: str) -> tuple[object, ...]:
    return (
        f"Claim:CLM-{number:032d}",
        f"claims/{number:02d}/CLM-{number:032d}.json",
        "playbill-claim-v4",
        f"sha256:{number:064d}",
        1,
        "live",
        f"sha256:{number:064d}",
        f"ClaimType:{predicate}",
        f"sha256:{0:064d}",
        f"subjects/other.kind/s-{number}.json",
        "artifact-v1",
        "",
        predicate,
        "normative",
        "literal",
        "string",
        f"s-{number}",
    )


def _predicate_read_work(other_claims: int, index: str) -> tuple[list[int], list[int]]:
    """VM instructions per predicate-scoped read, beside ``other_claims`` other-kind key Claims."""

    with sqlite3.connect(":memory:") as connection:
        connection.executescript(schema_sql())
        rows = [_claim_row(number, "other.kind.slug") for number in range(other_claims)]
        rows += [_claim_row(other_claims + n, "project.work_item.status") for n in range(2)]
        connection.executemany(
            "INSERT INTO claims (identity,path,format_tag,artifact_digest,revision,lifecycle,"
            "statement_digest,claim_type_identity,claim_type_digest,subject_path,"
            "subject_selector_scheme,subject_selector_value,predicate,role,object_kind,"
            "literal_type,literal_text) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        # Projections are never ANALYZEd: the planner reads the schema alone.
        work = []
        visited = []
        for statement in _PREDICATE_READS:
            statement = statement.replace("claims_by_predicate", index)
            steps = [0]

            def tick(steps: list[int] = steps) -> int:
                steps[0] += 1
                return 0

            connection.set_progress_handler(tick, 1)
            connection.execute(statement, ("project.work_item.status",)).fetchall()
            connection.set_progress_handler(None, 1)
            work.append(steps[0])
            # Count the Claim rows reached inside each seek, including the
            # attestation subquery even when no attestation is present.
            visits = []
            connection.create_function(
                "visit_claim", 1, lambda identity: visits.append(identity) or 1
            )
            column = "c.predicate" if "c.predicate" in statement else "predicate"
            identity = "c.identity" if column == "c.predicate" else "identity"
            counted = statement.replace(
                column + " IN (?)", column + f" IN (?) AND visit_claim({identity})"
            )
            assert connection.execute(counted, ("project.work_item.status",)).fetchall() == (
                connection.execute(statement, ("project.work_item.status",)).fetchall()
            )
            visited.append(len(visits))
        return work, visited


def test_predicate_scoped_claim_reads_seek_and_do_not_grow_with_other_key_claims(record_property):
    """Every keyed Subject holds a key Claim, so other kinds' Claims must never be scanned.

    ``claims_by_predicate`` answers each predicate-scoped read by seeking its
    predicate (review follow-up: counted work for this index).
    """

    with sqlite3.connect(":memory:") as connection:
        connection.executescript(schema_sql())
        for statement in _PREDICATE_READS:
            plan = " ".join(
                str(row[3]) for row in connection.execute("EXPLAIN QUERY PLAN " + statement, ("x",))
            )
            assert "claims_by_predicate" in plan, plan
            record_property("predicate_plan", plan)
            unhinted = statement.replace("INDEXED BY claims_by_predicate", "")
            unhinted_plan = " ".join(
                str(row[3]) for row in connection.execute("EXPLAIN QUERY PLAN " + unhinted, ("x",))
            )
            record_property("unhinted_plan", unhinted_plan)
            assert "claims_by_predicate" in unhinted_plan and "(predicate=?" in unhinted_plan
            # Literal indexes are partial (WHERE literal_* IS NOT NULL), so they
            # cannot compete with unscoped predicate reads at all.
            forced_literal = statement.replace(
                "INDEXED BY claims_by_predicate", "INDEXED BY claims_by_literal_boolean"
            )
            try:
                connection.execute("EXPLAIN QUERY PLAN " + forced_literal, ("x",))
            except sqlite3.OperationalError:
                pass
            else:
                raise AssertionError("partial boolean literal index matched an unscoped read")
    small, small_rows = _predicate_read_work(10, "claims_by_predicate")
    large, large_rows = _predicate_read_work(2000, "claims_by_predicate")
    record_property("predicate_vm_steps", str((small, large)))
    record_property("predicate_claim_rows", str((small_rows, large_rows)))
    assert small_rows == large_rows == [2, 2, 2]
    # A deeper b-tree costs a few instructions per seek, never a row per other Claim.
    assert all(after - before <= 16 for before, after in zip(small, large, strict=True)), (
        small,
        large,
    )


def test_served_predicate_reads_use_the_pinned_statements(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from cruxible_core.service.discovery.query import build_accepted_query_facts

    instance, _, _ = _accepted_claim_world(tmp_path)
    statements = []
    bind = instance.bind_accepted_projection

    @contextmanager
    def traced(*args, **kwargs):
        with bind(*args, **kwargs) as projection:
            projection.typed.connection.set_trace_callback(statements.append)
            try:
                yield projection
            finally:
                projection.typed.connection.set_trace_callback(None)

    monkeypatch.setattr(instance, "bind_accepted_projection", traced)
    facts = build_accepted_query_facts(
        instance,
        coordinate=instance.accepted_coordinate(),
        predicates=("project.work_item.status",),
    )
    from cruxible_core.indexes.mvcc import rewrite_mvcc_read_sql

    assert facts.claims
    for statement in _PREDICATE_READS:
        expected_sql = rewrite_mvcc_read_sql(statement).replace("?", "'project.work_item.status'")
        assert expected_sql in statements
    with instance.bind_accepted_projection(instance.accepted_coordinate()) as projection:
        for statement in _PREDICATE_READS:
            plan = " ".join(
                str(row[3])
                for row in projection.typed.connection.execute(
                    f"EXPLAIN QUERY PLAN {statement}",
                    ("project.work_item.status",),
                )
            )
            assert "SEARCH" in plan and "claims_by_predicate" in plan


def _slot_reads() -> tuple[tuple[str, tuple[str, ...]], ...]:
    from cruxible_core.indexes.subject_identity import LIVE_KEY_CLAIMS_SQL
    from cruxible_core.indexes.typed_state import (
        LIVE_SLOT_CLAIM_DIGESTS_SQL,
        LIVE_SLOT_CLAIMS_SQL,
        LIVE_SUBJECT_PREDICATE_CLAIMS_SQL,
    )

    slot = ("subjects/other.kind/s-1.json", "other.kind.slug")
    return (
        (LIVE_SLOT_CLAIMS_SQL, (*slot, None)),
        (LIVE_SLOT_CLAIM_DIGESTS_SQL, (*slot, None)),
        (LIVE_SUBJECT_PREDICATE_CLAIMS_SQL, slot),
        (LIVE_KEY_CLAIMS_SQL, slot),
    )


def _slot_world(connection: sqlite3.Connection, other_claims: int) -> None:
    connection.executescript(schema_sql())
    rows = [_claim_row(number, "other.kind.slug") for number in range(other_claims)]
    # A second, retired Claim in the probed slot: the lifecycle filter still applies.
    retired = list(_claim_row(other_claims, "other.kind.slug"))
    retired[5], retired[9] = "retired", "subjects/other.kind/s-1.json"
    connection.executemany(
        "INSERT INTO claims (identity,path,format_tag,artifact_digest,revision,lifecycle,"
        "statement_digest,claim_type_identity,claim_type_digest,subject_path,"
        "subject_selector_scheme,subject_selector_value,predicate,role,object_kind,"
        "literal_type,literal_text) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [*rows, tuple(retired)],
    )


def test_live_slot_claim_reads_seek_the_subject_predicate_index():
    """A slot's live Claims are one seek, never a walk of the live Claims of a predicate.

    Without the no-op ``+lifecycle`` the unanalyzed planner picks
    ``claims_by_lifecycle`` or ``claims_by_predicate`` and visits every live
    Claim (of the predicate); the answer is unchanged either way.
    """

    with sqlite3.connect(":memory:") as connection:
        connection.executescript(schema_sql())
        for statement, params in _slot_reads():
            plan = [
                str(row[3]) for row in connection.execute("EXPLAIN QUERY PLAN " + statement, params)
            ]
            assert plan[0].startswith("SEARCH claims USING INDEX claims_by_subject_predicate"), plan
            assert "(subject_path=? AND predicate=?" in plan[0], plan

    def work(other_claims: int) -> list[int]:
        with sqlite3.connect(":memory:") as connection:
            _slot_world(connection, other_claims)
            counts = []
            for statement, params in _slot_reads():
                steps = [0]

                def tick(steps: list[int] = steps) -> int:
                    steps[0] += 1
                    return 0

                connection.set_progress_handler(tick, 1)
                found = connection.execute(statement, params).fetchall()
                connection.set_progress_handler(None, 1)
                # The unplussed statement (the old planner choice) answers identically.
                assert (
                    found
                    == connection.execute(
                        statement.replace("+lifecycle", "lifecycle"), params
                    ).fetchall()
                )
                assert [row[0] for row in found] == ["Claim:CLM-" + f"{1:032d}"]
                counts.append(steps[0])
            return counts

    small, large = work(10), work(2000)
    assert all(after - before <= 16 for before, after in zip(small, large, strict=True)), (
        small,
        large,
    )


def test_claim_revision_clears_old_object_columns_and_only_updates_changed_fields(tmp_path):
    from cruxible_client.contracts.claims import LiteralClaimObject, claim_path, render_claim
    from cruxible_core.indexes.typed_sqlite import parse_static_owners, replace_rows
    from tests.test_claims.test_claims import _claim
    from tests.test_indexes.test_indexed_evaluation import _fixture

    claim = _claim(
        claim_id="CLM-0123456789abcdef0123456789abcdef",
        capture_digest="sha256:" + "1" * 64,
        source_digest="sha256:" + "2" * 64,
        source_length=1,
    )
    path = claim_path(claim.identity.name)
    tree, _, _ = _fixture(tmp_path, {path: render_claim(claim)})
    warm = tree._accepted_reader()
    try:
        warm._connection.executescript(
            "CREATE TEMP TABLE recounted (identity TEXT);"
            "CREATE TEMP TRIGGER watch_recount AFTER UPDATE OF lifecycle,predicate,subject_path "
            "ON claims BEGIN INSERT INTO recounted VALUES (NEW.identity); END;"
        )
        for index, value in enumerate((17, True, {"nested": [1, 2]}, None, "ready", "ready")):
            successor = claim.model_copy(
                update={
                    "statement": claim.statement.model_copy(
                        update={"object": LiteralClaimObject(value=value)}
                    )
                }
            )
            sources = {path: render_claim(successor)}
            previous_changes = warm._connection.total_changes
            replace_rows(
                warm._connection,
                request=warm.accepted,
                parsed=parse_static_owners(sources, accepted=warm.accepted),
                sources=sources,
                changed_paths=(path,),
            )
            if index == 5:
                assert warm._connection.total_changes == previous_changes
            directory = tmp_path / f"object-{index}"
            directory.mkdir()
            cold_tree, _, _ = _fixture(directory, sources)
            cold = cold_tree._accepted_reader()
            try:
                for table in (
                    "claims",
                    "pins",
                    "members",
                    "predicate_counts",
                    "predicate_subjects",
                    "claim_units",
                    "subject_keys",
                ):
                    assert [
                        tuple(row) for row in warm._connection.execute(f"SELECT * FROM {table}")
                    ] == [tuple(row) for row in cold._connection.execute(f"SELECT * FROM {table}")]
            finally:
                cold.close()
        assert warm._connection.execute("SELECT count(*) FROM recounted").fetchone()[0] == 0
    finally:
        warm.close()


def test_schema_v44_compaction_invariants():
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.claims import LiteralClaimObject
    from cruxible_client.contracts.subjects import SubjectShell
    from cruxible_core.indexes.typed_sqlite import complete_schema_sql
    from cruxible_core.indexes.typed_state import vocabulary_terms
    from tests.test_claims.test_claims import _claim, _claim_type

    with sqlite3.connect(":memory:") as connection:
        connection.executescript(complete_schema_sql())
        ddl = {
            str(name): str(sql)
            for name, sql in connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
        for table in ("pins", "citation_uses", "citation_group_members"):
            assert "WITHOUT ROWID" in ddl[table], table
        assert "subjects_by_kind_path" not in ddl
        for index_name, col in (
            ("claims_by_literal_text", "literal_text"),
            ("claims_by_literal_integer", "literal_integer_text"),
            ("claims_by_literal_boolean", "literal_boolean"),
        ):
            assert f"WHERE {col} IS NOT NULL" in ddl[index_name], ddl[index_name]
            plan = " ".join(
                str(row[3])
                for row in connection.execute(
                    f"EXPLAIN QUERY PLAN SELECT subject_path FROM claims "
                    f"WHERE predicate=? AND literal_type=? AND {col} IN (?,?) AND lifecycle='live'",
                    ("p", "string", "a", "b"),
                )
            )
            assert index_name in plan, plan

    subject = SubjectShell(
        identity=ArtifactIdentity(kind="Subject", name="project.work_item/one"),
        subject_kind="project.work_item",
        subject_id="one",
    )
    assert vocabulary_terms(subject, path="subjects/project.work_item/one.json") == ()
    assert vocabulary_terms(_claim_type(), path="claim-types/project.work_item.status.json") == ()
    base_claim = _claim(
        claim_id="CLM-0123456789abcdef0123456789abcdef",
        capture_digest="sha256:" + "1" * 64,
        source_digest="sha256:" + "2" * 64,
        source_length=1,
    )
    tag_claim = base_claim.model_copy(
        update={
            "statement": base_claim.statement.model_copy(
                update={"predicate": "semantic.tag", "object": LiteralClaimObject(value="urgent")}
            )
        }
    )
    alias_claim = base_claim.model_copy(
        update={
            "statement": base_claim.statement.model_copy(
                update={
                    "predicate": "semantic.alias",
                    "object": LiteralClaimObject(value="Alpha One"),
                }
            )
        }
    )
    assert vocabulary_terms(tag_claim, path="claims/01/tag.json") == ()
    rows = vocabulary_terms(alias_claim, path="claims/01/alias.json")
    assert len(rows) == 1 and rows[0][2] == "alias" and rows[0][3] == "alpha one"
