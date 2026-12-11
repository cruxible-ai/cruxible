"""Provider name summaries maintained from accepted changed owners and records.

Only cold construction reads all retained records. A successor consumes its new
records and changed providers; indexed top-two seeks maintain newest selection
and ambiguity without enumerating a name's retained builds.
"""

# ruff: noqa: E501

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable, Mapping

from cruxible_client.contracts.providers import parse_provider, provider_build_key, provider_digest
from cruxible_core.indexes.sql_batch import execute_in, execute_values, insert_rows, select_in
from cruxible_core.ledger.git import _proven_blob_entries
from cruxible_core.ledger.protocols import LedgerRepositoryProtocol
from cruxible_core.proposals.settlement import parse_change_set_record

SCHEMA_SQL = """
CREATE TABLE provider_registration_order (
 path TEXT NOT NULL, digest TEXT NOT NULL, sequence INTEGER NOT NULL,
 PRIMARY KEY(path,digest)
) STRICT;
CREATE TABLE provider_heads (
 provider_name TEXT PRIMARY KEY, identity TEXT, ambiguous INTEGER NOT NULL CHECK(ambiguous IN (0,1)),
 head_paths_json TEXT NOT NULL DEFAULT '[]',
 last_retired_paths_json TEXT NOT NULL DEFAULT '[]'
) STRICT;
CREATE TABLE provider_control_domains (
 provider_name TEXT NOT NULL, control_domain TEXT NOT NULL, build_count INTEGER NOT NULL CHECK(build_count>0),
 PRIMARY KEY(provider_name,control_domain)
) STRICT;
CREATE INDEX providers_by_registration ON providers(provider_name,registration_sequence DESC,identity) WHERE lifecycle='live';
CREATE TABLE provider_pinners (
 source_identity TEXT NOT NULL, target_identity TEXT NOT NULL, target_digest TEXT, provider_name TEXT NOT NULL,
 PRIMARY KEY(source_identity,target_identity)
) STRICT;
CREATE INDEX provider_pinners_by_name ON provider_pinners(provider_name,source_identity,target_identity);
CREATE INDEX provider_pinners_by_target ON provider_pinners(target_identity,source_identity);
CREATE TABLE provider_retained_locks (
 lock_sha256 TEXT NOT NULL, target_identity TEXT NOT NULL,
 reason TEXT NOT NULL CHECK(reason IN ('head','pin')),
 provider_name TEXT NOT NULL, path TEXT NOT NULL,
 PRIMARY KEY(lock_sha256,target_identity,reason)
) STRICT;
CREATE INDEX provider_retained_locks_by_name ON provider_retained_locks(provider_name,reason,lock_sha256,target_identity);
CREATE INDEX provider_retained_locks_by_target ON provider_retained_locks(target_identity,reason,lock_sha256);
"""


def remove_provider_domains(connection: sqlite3.Connection, identities: list[str]) -> None:
    """Subtract only replaced builds, aggregating domains before chunking SQL."""
    counts = Counter(
        (name, domain)
        for name, domain in select_in(
            connection,
            "SELECT provider_name,control_domain FROM providers WHERE identity IN ({})",
            identities,
        )
    )
    removed = [(name, domain, count) for (name, domain), count in counts.items()]
    relation = "WITH removed(provider_name,control_domain,n) AS (VALUES {}) "
    match = (
        "SELECT n FROM removed WHERE removed.provider_name=provider_control_domains.provider_name "
        "AND removed.control_domain=provider_control_domains.control_domain"
    )
    execute_values(
        connection,
        relation + "DELETE FROM provider_control_domains WHERE (provider_name,control_domain) "
        f"IN (SELECT provider_name,control_domain FROM removed) AND build_count=({match})",
        removed,
    )
    execute_values(
        connection,
        relation + f"UPDATE provider_control_domains SET build_count=build_count-({match}) "
        "WHERE (provider_name,control_domain) IN (SELECT provider_name,control_domain FROM removed)",
        removed,
    )


def registration_key(content: bytes, path: str) -> str:
    """Stable runtime identity, unaffected by signing/capture metadata successors."""

    provider = parse_provider(content, path=path)
    runtime = getattr(provider, "runtime_artifact", None)
    return "" if runtime is None else provider_build_key(runtime).tagged


def cold_provider_source(
    repository: LedgerRepositoryProtocol, head_oid: str, sources: Mapping[str, bytes]
) -> Callable[[str, int], bytes | None]:
    """Cold reconstruction only: locate exact historical legacy runtime bytes.

    Walk ancestry and list each needed historical tree once, only on cold
    reconstruction; ordinary deltas supply their own bytes.
    """
    records = [
        parse_change_set_record(raw, path=path)
        for path, raw in sources.items()
        if path.startswith("changesets/")
    ]
    latest = max((record.sequence for record in records), default=0)
    coordinates: dict[int, str | None] = {latest: head_oid}
    oldest = latest
    historical_entries: dict[str, dict[str, str]] = {}

    def read(path: str, sequence: int) -> bytes | None:
        nonlocal oldest
        if sequence == latest:
            return sources.get(path)
        while sequence not in coordinates:
            oid = coordinates[oldest]
            if oid is None:
                return None
            coordinates[oldest - 1] = repository.parent_of(oid)
            oldest -= 1
        oid = coordinates[sequence]
        if oid is None:
            return None
        # Only cold reconstruction needs historical listings. Cache each once;
        # use the repository protocol rather than assuming an on-disk Git ledger.
        if oid not in historical_entries:
            historical_entries[oid] = {
                entry.path: entry.oid for entry in _proven_blob_entries(repository.list_tree(oid))
            }
        blob_oid = historical_entries[oid].get(path)
        return None if blob_oid is None else repository.read_blob(blob_oid)

    return read


def refresh_provider_heads(
    connection: sqlite3.Connection,
    sources: Mapping[str, bytes],
    *,
    historical_source: Callable[[str, int], bytes | None] | None = None,
    removed_provider_names: Iterable[str] = (),
    removed_provider_identities: Iterable[str] = (),
    touched_pin_targets: Iterable[str] | None = None,
) -> None:
    # sources is the accepted delta (the entire source only at cold construction).
    registrations: dict[tuple[str, str], int] = {}
    last_touched: dict[str, int] = {}

    def register(path: str, digest: str, sequence: int) -> None:
        key = (path, digest)
        registrations[key] = min(registrations.get(key, sequence), sequence)

    if historical_source is not None:
        # Genesis has no change record. Seed its legacy runtime/contract keys
        # before folding recorded occurrences, so metadata cannot re-register it.
        for path in sources:
            if path.count("/") != 1 or not path.startswith("providers/"):
                continue
            original = historical_source(path, 0)
            if original is not None:
                register(path, registration_key(original, path), 0)
    for path, content in sources.items():
        if not path.startswith("changesets/"):
            continue
        record = parse_change_set_record(content, path=path)
        for member in record.members:
            if member.artifact_kind != "provider":
                continue
            if record.sequence > last_touched.get(member.path, -1):
                last_touched[member.path] = record.sequence
            name = member.path.partition("/")[2].removesuffix(".json")
            digest = ""
            if "/" not in name:
                raw = sources.get(member.path)
                commitment = member.candidate_artifact_digest
                matches = (
                    raw is not None
                    and commitment is not None
                    and provider_digest(parse_provider(raw, path=member.path)).tagged == commitment
                )
                if not matches:
                    if historical_source is None:
                        raise ValueError(
                            "cold legacy registration reconstruction needs historical bytes"
                        )
                    raw = historical_source(member.path, record.sequence)
                if raw is None:
                    raise ValueError(
                        f"historical registration {member.path} at {record.sequence} is absent"
                    )
                digest = registration_key(raw, member.path)
            register(member.path, digest, record.sequence)
    provider_paths = [path for path in sources if path.startswith("providers/")]
    by_path = {
        row[0]: row
        for row in select_in(
            connection,
            "SELECT path,provider_name,identity,control_domain FROM providers WHERE path IN ({})",
            provider_paths,
        )
    }
    providers = [by_path[path] for path in provider_paths if path in by_path]
    keys = list(
        dict.fromkeys(
            (path, "" if "/" in identity else registration_key(sources[path], path))
            for path, _name, identity, _domain in providers
        )
    )
    sequences = {
        (path, digest): sequence
        for path, digest, sequence in execute_values(
            connection,
            "WITH wanted(path,digest) AS (VALUES {}) "
            "SELECT r.path,r.digest,r.sequence FROM wanted w "
            "JOIN provider_registration_order r ON r.path=w.path AND r.digest=w.digest",
            keys,
        )
    }
    for key in keys:
        if key in registrations:
            sequences[key] = min(sequences.get(key, registrations[key]), registrations[key])
        elif key not in sequences:
            registrations[key] = sequences[key] = 0
    insert_rows(
        connection,
        "provider_registration_order",
        [(path, digest, sequence) for (path, digest), sequence in registrations.items()],
        suffix=" ON CONFLICT(path,digest) DO UPDATE SET sequence=min(sequence,excluded.sequence)",
    )
    # Only changed owners are updated. Exact (path, runtime-key) seeks above
    # never enumerate a legacy path's retained registrations.
    by_key = {path: key for path, key in keys}
    for table, paths in (("providers", [path for path, _name, _identity, _domain in providers]),):
        execute_values(
            connection,
            "WITH changed(path,sequence) AS (VALUES {}) "
            f"UPDATE {table} SET registration_sequence=(SELECT sequence FROM changed "
            f"WHERE changed.path={table}.path) WHERE path IN (SELECT path FROM changed)",
            [(path, sequences.get((path, by_key[path]), 0)) for path in paths],
        )
    counts = Counter((name, domain) for _path, name, _identity, domain in providers)
    insert_rows(
        connection,
        "provider_control_domains",
        [(name, domain, count) for (name, domain), count in counts.items()],
        suffix=" ON CONFLICT(provider_name,control_domain) DO UPDATE SET "
        "build_count=build_count+excluded.build_count",
    )
    names = list(
        dict.fromkeys(
            [*(name for _path, name, _identity, _domain in providers), *removed_provider_names]
        )
    )
    # Remove head rows for provider names with zero remaining provider records
    # (matching cold reconstruction), while keeping (name, NULL, 0) when all
    # surviving builds are retired. EXISTS stops at the first index entry per name.
    surviving_names: list[str] = []
    if names:
        surviving = {
            str(row[0])
            for row in execute_values(
                connection,
                "WITH changed(provider_name) AS (VALUES {}) "
                "SELECT provider_name FROM changed "
                "WHERE EXISTS (SELECT 1 FROM providers p WHERE p.provider_name=changed.provider_name)",
                [(name,) for name in names],
            )
        }
        vanished = [name for name in names if name not in surviving]
        if vanished:
            execute_in(
                connection,
                "DELETE FROM provider_heads WHERE provider_name IN ({})",
                vanished,
            )
        surviving_names = [name for name in names if name in surviving]
    # Snapshot prior head/retired paths for changed names BEFORE overwriting so
    # retiring the final live build preserves last_retired_paths_json on the live
    # row across MVCC compaction and eviction.
    prior_heads: dict[str, tuple[str, str]] = {}
    if surviving_names:
        for pname, prev_head_json, prev_retired_json in select_in(
            connection,
            "SELECT provider_name,head_paths_json,last_retired_paths_json "
            "FROM provider_heads WHERE provider_name IN ({})",
            surviving_names,
        ):
            prior_heads[str(pname)] = (str(prev_head_json), str(prev_retired_json))
    # Indexed top-two lookups per surviving changed name, regardless of retained build count.
    raw_heads = execute_values(
        connection,
        "WITH changed(provider_name) AS (VALUES {}), selected AS ("
        "SELECT provider_name,"
        "(SELECT identity FROM providers p WHERE p.provider_name=changed.provider_name "
        "AND lifecycle='live' ORDER BY registration_sequence DESC,identity LIMIT 1) AS identity,"
        "(SELECT path FROM providers p WHERE p.provider_name=changed.provider_name "
        "AND lifecycle='live' ORDER BY registration_sequence DESC,identity LIMIT 1) AS head_path,"
        "(SELECT registration_sequence FROM providers p WHERE p.provider_name=changed.provider_name "
        "AND lifecycle='live' ORDER BY registration_sequence DESC,identity LIMIT 1) AS first,"
        "(SELECT registration_sequence FROM providers p WHERE p.provider_name=changed.provider_name "
        "AND lifecycle='live' ORDER BY registration_sequence DESC,identity LIMIT 1 OFFSET 1) AS second "
        "FROM changed) SELECT provider_name,identity,head_path,first,coalesce(first=second,0) FROM selected",
        [(name,) for name in surviving_names],
    )
    heads: list[tuple[object, ...]] = []
    for pname, ident, head_path, first_seq, is_amb in raw_heads:
        pname_str = str(pname)
        amb_int = int(is_amb or 0)
        if ident is None:
            paths_json = "[]"
            prev_head_json, prev_retired_json = prior_heads.get(pname_str, ("[]", "[]"))
            if prev_head_json != "[]":
                last_retired_json = prev_head_json
            elif prev_retired_json != "[]":
                last_retired_json = prev_retired_json
            else:
                # Cold rebuild (no prior provider_heads row): derive the latest
                # retired head(s) by last changeset touch sequence (breaking ties
                # by registration_sequence) for exact cold==inc parity.
                retired_rows = list(
                    connection.execute(
                        "SELECT path, registration_sequence FROM providers "
                        "WHERE provider_name=? AND lifecycle!='live'",
                        (pname_str,),
                    )
                )
                if retired_rows:
                    scored = [
                        (last_touched.get(str(r[0]), 0), int(r[1]), str(r[0])) for r in retired_rows
                    ]
                    best_key = max((touch_seq, reg_seq) for touch_seq, reg_seq, _ in scored)
                    ret_paths = sorted(
                        path
                        for touch_seq, reg_seq, path in scored
                        if (touch_seq, reg_seq) == best_key
                    )
                    last_retired_json = json.dumps(ret_paths, separators=(",", ":"))
                else:
                    last_retired_json = "[]"
        elif amb_int:
            tied_paths = [
                str(r[0])
                for r in connection.execute(
                    "SELECT path FROM providers "
                    "WHERE provider_name=? AND lifecycle='live' AND registration_sequence=? "
                    "ORDER BY path",
                    (pname_str, int(first_seq)),
                )
            ]
            paths_json = json.dumps(tied_paths, separators=(",", ":"))
            last_retired_json = "[]"
        else:
            paths_json = json.dumps([str(head_path)], separators=(",", ":"))
            last_retired_json = "[]"
        heads.append((pname, ident, amb_int, paths_json, last_retired_json))
    insert_rows(
        connection,
        "provider_heads",
        heads,
        suffix=" ON CONFLICT(provider_name) DO UPDATE SET "
        "identity=excluded.identity,ambiguous=excluded.ambiguous,"
        "head_paths_json=excluded.head_paths_json,"
        "last_retired_paths_json=excluded.last_retired_paths_json",
    )
    # Maintain lock-keyed retention index for heads and active pinners so
    # automatic GC and under-lock rechecks seek directly by lock_sha256 in O(1)
    # without enumerating unrelated provider names, pins, or build history.
    if names:
        if select_in(
            connection,
            "SELECT 1 FROM provider_retained_locks "
            "WHERE provider_name IN ({}) AND reason='head' LIMIT 1",
            names,
        ):
            execute_in(
                connection,
                "DELETE FROM provider_retained_locks WHERE provider_name IN ({}) AND reason='head'",
                names,
            )
        head_lock_rows = list(
            select_in(
                connection,
                "SELECT p.lock_sha256,p.identity,'head',p.provider_name,p.path "
                "FROM provider_heads h CROSS JOIN providers p ON p.identity=h.identity "
                "WHERE h.provider_name IN ({}) AND h.ambiguous=0 AND h.identity IS NOT NULL "
                "AND p.lifecycle='live' AND p.lock_sha256 IS NOT NULL",
                names,
            )
        )
        ambiguous_names = [
            str(r[0])
            for r in select_in(
                connection,
                "SELECT provider_name FROM provider_heads "
                "WHERE provider_name IN ({}) AND ambiguous=1",
                names,
            )
        ]
        for amb_name in ambiguous_names:
            top = connection.execute(
                "SELECT registration_sequence FROM providers "
                "WHERE provider_name=? AND lifecycle='live' "
                "ORDER BY registration_sequence DESC LIMIT 1",
                (amb_name,),
            ).fetchone()
            if top is not None:
                head_lock_rows.extend(
                    connection.execute(
                        "SELECT lock_sha256,identity,'head',provider_name,path FROM providers "
                        "WHERE provider_name=? AND lifecycle='live' AND registration_sequence=? "
                        "AND lock_sha256 IS NOT NULL",
                        (amb_name, int(top[0])),
                    ).fetchall()
                )
        if head_lock_rows:
            insert_rows(
                connection,
                "provider_retained_locks",
                head_lock_rows,
                suffix=" ON CONFLICT DO NOTHING",
            )
    if touched_pin_targets is None:
        if (
            connection.execute(
                "SELECT 1 FROM provider_retained_locks WHERE reason='pin' LIMIT 1"
            ).fetchone()
            is not None
        ):
            connection.execute("DELETE FROM provider_retained_locks WHERE reason='pin'")
        pin_lock_rows = connection.execute(
            "SELECT DISTINCT b.lock_sha256,b.identity,'pin',b.provider_name,b.path "
            "FROM provider_pinners p CROSS JOIN providers b ON b.identity=p.target_identity "
            "WHERE b.lock_sha256 IS NOT NULL"
        ).fetchall()
        if pin_lock_rows:
            insert_rows(
                connection,
                "provider_retained_locks",
                pin_lock_rows,
                suffix=" ON CONFLICT DO NOTHING",
            )
    else:
        pin_targets = list(
            dict.fromkeys(
                [
                    *touched_pin_targets,
                    *(identity for _path, _name, identity, _domain in providers),
                    *removed_provider_identities,
                ]
            )
        )
        if pin_targets:
            if select_in(
                connection,
                "SELECT 1 FROM provider_retained_locks "
                "WHERE target_identity IN ({}) AND reason='pin' LIMIT 1",
                pin_targets,
            ):
                execute_in(
                    connection,
                    "DELETE FROM provider_retained_locks "
                    "WHERE target_identity IN ({}) AND reason='pin'",
                    pin_targets,
                )
            pin_lock_rows = select_in(
                connection,
                "SELECT b.lock_sha256,b.identity,'pin',b.provider_name,b.path "
                "FROM providers b "
                "WHERE b.identity IN ({}) AND b.lock_sha256 IS NOT NULL "
                "AND EXISTS (SELECT 1 FROM provider_pinners p WHERE p.target_identity=b.identity)",
                pin_targets,
            )
            if pin_lock_rows:
                insert_rows(
                    connection,
                    "provider_retained_locks",
                    pin_lock_rows,
                    suffix=" ON CONFLICT DO NOTHING",
                )
