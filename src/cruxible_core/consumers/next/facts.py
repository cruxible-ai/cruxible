"""Incremental next: each Claim's facts (Layer 1) and rows (Layer 2), kept from change records.

next's Claim rows are a function of each Claim's facts -- its verdict,
resolution status, visibility, lineage and citations -- and of the door. This
part keeps those facts in one disposable state and moves them with the change
records that already exist: an accepted generation's member paths, the door's
published events, the body store's landing log, the re-observation journal and
this part's own expiry deadline. ``fact_reads`` maps every read a Claim's facts
made to that Claim, so a record that touches a read recomputes only the Claims
behind it, and a resolution slot is resolved again only when a member's
verdict, membership or ClaimType moved (early cutoff).

A full rebuild runs only on a cold start, a format change (``FORMAT``, part of
the schema text), a compiler change, or cursors that no longer validate against
the logs they follow: a reseeded history, a replaced landing log or journal, a
door root the chain no longer holds. Layer 2 (``rows``) derives each row
family's keys from these facts in the same transaction. orient's Claim counts
come from ``tally``.

A read is a point-in-time snapshot. Holding the state, it records once where
every log stands -- the accepted coordinate, the door head, the re-observation
journal, the expiry and sweep triggers and, last, the landing log
(``read_heads``) -- and answers as of exactly those positions: the stored rows,
caught up in memory on whatever the worker has not followed up to them and
rolled back (reads never write this state). Writes that land meanwhile are
simply not in that answer; a read never retries, waits or refuses for them.
Capture presence is the landing log's at the read's position, never a file's
(``storage.read_positions``); the worker derives at its heads the same way.

Time enters only through the trigger log. Each fact holds on the half-open
interval its verdict's boundaries bound; the part arms one deadline at the
earliest end, and a fire recomputes the facts it reaches. The body store logs
landings and erases, not a body rewritten in place: ``capture_bodies`` keeps the
identity each consulted object had, for the evidence sweep to compare. The
worker's sweep pass re-hashes each object that moved before it records its
heads, and the store records one it finds damaged (or whole again) in the
landing log: presence at that pass's position and every later one reads it
absent (or present), in the stored rows and a fold alike.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, timezone
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from pydantic import TypeAdapter

from cruxible_client.contracts.captures import CanonicalDuration
from cruxible_client.contracts.claim_verdicts import (
    ClaimVerdictResult,
    reported_claim_verdict,
)
from cruxible_client.contracts.claims import (
    ClaimArtifact,
    SubjectClaimObject,
    claim_artifact_digest,
    claim_citation_references,
    claim_path,
    claim_polarity,
)
from cruxible_client.contracts.errors import CruxibleError
from cruxible_client.contracts.primitives import canonical_json
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_client.contracts.temporal import format_datetime, parse_datetime
from cruxible_core.consumers.next import rows
from cruxible_core.consumers.protocol import ConsumerHealth, ConsumerRepair, ConsumerWork
from cruxible_core.consumers.state import DisposableState
from cruxible_core.exhaust.events import emit_event
from cruxible_core.indexes.typed_state import LIVE_SELECTED_SLOT_CLAIMS_SQL, utc_microseconds
from cruxible_core.server.config import get_disabled_consumers
from cruxible_core.startup_progress import slow_step
from cruxible_core.storage.read_positions import (
    ReadPositions,
    body_identity,
    current_positions,
    reading_at,
    recording_body_identities,
    unpositioned_operation,
)
from cruxible_core.triggers.journal import (
    cancel_deadline,
    latest_sequence,
    schedule_deadline,
    trigger_events,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
    from cruxible_core.service.discovery.next import PlaybillNextItemV1, _Holds
    from cruxible_core.service.evidence.evidence import ClaimVerdictReadContext

#: The derivation format. Bump it whenever a row's derivation changes: the
#: number is part of the schema text, so a new one rebuilds the state (R5).
#: 17: a current Claim's facts end at its freshness expiry less next's lead, and
#: a content observation derives only the Claims it changes (built at 16: rebuild).
#: 20: a new row map of a Capture derives the Claims citing it again. A state built
#: at 19 can hold a supported Claim with its cursor already past the conflicting map,
#: which no later record names: it must rebuild once.
#: 21: governed snapshot SourceRegistration drift rows (``SNAPSHOT_SOURCE``) and
#: ``source_kind``/``selector_json`` columns on ``citation_commitments``.
#: 22: unbounded stale-dependency detection (no 50-item/32 KiB prefix budget) and
#: per-edge ``SOURCE`` keys so single-leaf refreshes stay O(1) and upgraded states
#: recover any omitted stale tails.
#: 23: ``claim_dependency_stale`` rows lead with ``cruxible.get`` inspect-first
#: repairs and place ``cruxible.claim.retire`` as a secondary alternative.
#: 24: ``whole`` column on ``citation_commitments`` so whole-file workspace
#: citations compare the full source digest instead of unique substring matches.
#: 25: ``claim_citation_commitments`` keeps carried-over citations visible across
#: ClaimType succession (ignoring ``claim_type_digest``-only statement changes), so
#: states built at 24 must rebuild once to recover any masked commitments.
#: 26: indexed ``non_workspace_sources``, ``cited_source_counts``, and
#: ``eligible_workspace_sources`` tables so scoped omission probes stay
#: O(len(scope)+1) regardless of unrelated remote or snapshot citations.
#: 27: citations inherit repair arguments from their single claim_facts row.
#: 28: ``citation_drifted`` rows carry ``source_kind`` (``"workspace"`` or
#: ``"snapshot"``) in ``detail``.
#: 29: compact Layer 1 density schema -- intern ``claim_id`` (via ``claim_facts.id``),
#: ``res_slot``/``conflict_slot`` (``intern_slots``), ``read_key`` (``intern_read_keys``),
#: and digests (``intern_digests``); drop redundant JSON columns (``input_digests``,
#: ``lineage_digests``, ``pin_targets``); and store compact lossless ``verdict_json``.
#: 30: reference-counted ``intern_slots``, ``intern_read_keys``, and ``intern_digests``
#: with automatic zero-ref reclamation triggers so fixed-population revisions never
#: accumulate obsolete dictionary entries between rebuilds.
#: 31: next repair operations unified onto ``cruxible.write`` and ``cruxible.rebind``
#: after retiring the legacy ``cruxible.authoring.*`` lanes.
#: 32: composite ``capture_bodies_by_claim(claim_rowid, capture_id)`` index,
#: O(1) verdict summary in ``claim_facts.verdict_json``, incremental
#: ``claim_freshness`` expiration rows, and ``claim_reobs_sync`` watermarks for
#: O(1) citation/attachment maintenance.
#: 33: ``claim_type_cardinality`` metadata table, per-Claim ``SLOT_CLAIM`` row
#: keys isolating ``cardinality == "many"`` Claims from siblings, and per-
#: ``(source_id, claim_id)`` ``SNAPSHOT_SOURCE`` keys isolating single-Claim
#: snapshot drift repairs from sibling drifted Claims.
#: 34: ``claim_facts_intern_updated`` trigger enabling in-place ``claim_facts``
#: updates on Claim revisions without ``claim_lineage``/``fact_reads`` churn,
#: and partial index ``door_events_examined_by_claim`` for O(1) ``_served_holds``.
#: 35: covering partial index ``claim_facts_by_key_subject`` for O(1) subject-end
#: key lookup over non-key siblings, ``claim_lineage_counts`` and
#: ``source_dependents`` for O(1) revision/door lineage tracking, and
#: ``door_events_unsure_holds`` + ``accepted_unsure_holds`` for hold-scoped
#: ``_served_holds`` discovery under unrelated attestations.
#: 36: ``account_captures`` and door resolution fold active live
#: ``ClaimEvidenceAttachment`` backing alongside inline Claim citations, so
#: states built at 35 rebuild once to clear stale attachment-resolved door rows.
#: 37: canonical caller- and surface-independent ``item_id`` on persisted Claim
#: rows, so upgraded states rebuild once instead of serving stale pre-0.8 IDs.
FORMAT = 37
#: (<TEXT>, <CLAIM_ID>), and a due dispatch names its Line. A state built at 15 stores
#: rows with the old commands and ids, so it must rebuild once. (15: subject-end entries
#: per (end, pair) key; live key-object index.)
#: The one deadline next arms: the earliest instant a stored fact or row stops holding.
NEXT_EXPIRE = "next.expire"
#: The daily evidence sweep: each fire compares every consulted body's file identity,
#: the one change no record carries (a body rewritten in place, R2).
EVIDENCE_SWEEP = "evidence.sweep"
#: The statuses ``tally`` counts; ``error`` is a live Claim whose slot did not resolve.
TALLY_STATUSES = ("accepted", "conflicted", "ineligible", "overturned", "retired", "error")

_SCHEMA = (
    f"""
CREATE TABLE format (v INTEGER NOT NULL CHECK(v={FORMAT})) STRICT;
INSERT INTO format VALUES ({FORMAT});
CREATE TABLE progress (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), target TEXT NOT NULL,
 failed TEXT, last_error TEXT, last_error_at TEXT
) STRICT;
CREATE TABLE cursors (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), heads TEXT NOT NULL,
 generation INTEGER NOT NULL, generation_oid TEXT NOT NULL, compiler TEXT NOT NULL,
 door_root TEXT NOT NULL, landing_log TEXT NOT NULL, landing INTEGER NOT NULL,
 reobs_journal TEXT NOT NULL, reobs INTEGER NOT NULL,
 expire INTEGER NOT NULL, sweep INTEGER NOT NULL, evaluated_at TEXT NOT NULL
) STRICT;
CREATE TABLE intern_slots (
 id INTEGER PRIMARY KEY, slot TEXT NOT NULL UNIQUE, ref_count INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE TABLE intern_read_keys (
 id INTEGER PRIMARY KEY, read_key TEXT NOT NULL UNIQUE, ref_count INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE TABLE intern_digests (
 id INTEGER PRIMARY KEY, digest BLOB NOT NULL UNIQUE, ref_count INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE TABLE claim_facts (
 id INTEGER PRIMARY KEY,
 claim_id TEXT NOT NULL UNIQUE, path TEXT NOT NULL, artifact_digest_id INTEGER NOT NULL,
 lifecycle TEXT NOT NULL, predicate TEXT NOT NULL, qualifier TEXT,
 subject_path TEXT NOT NULL, object_path TEXT, res_slot_id INTEGER NOT NULL,
 claim_type_id INTEGER,
 lineage_complete INTEGER, verdict_json TEXT, verdict TEXT,
 currency TEXT, status TEXT, visible INTEGER, max_support_expiry_us INTEGER,
 set_args_json TEXT, lower_us INTEGER, upper_us INTEGER, error_code TEXT,
 error_detail TEXT, citation_error TEXT, account_captures TEXT,
 is_key INTEGER
) STRICT;
CREATE INDEX claim_facts_by_slot ON claim_facts(res_slot_id,id);
CREATE INDEX claim_facts_by_subject ON claim_facts(subject_path,lifecycle,id);
CREATE INDEX claim_facts_by_key_subject ON claim_facts(subject_path,lifecycle,object_path)
 WHERE is_key=1 AND object_path IS NOT NULL;
CREATE INDEX claim_facts_by_key_object ON claim_facts(object_path,lifecycle,subject_path)
 WHERE is_key=1 AND object_path IS NOT NULL;
CREATE INDEX claim_facts_by_support_expiry ON claim_facts(max_support_expiry_us)
 WHERE max_support_expiry_us IS NOT NULL;
CREATE INDEX claim_facts_with_errors ON claim_facts(lifecycle,path) WHERE error_code IS NOT NULL;
CREATE TABLE claim_inputs (
 digest_id INTEGER NOT NULL, claim_rowid INTEGER NOT NULL, PRIMARY KEY(digest_id,claim_rowid)
) STRICT, WITHOUT ROWID;
CREATE INDEX claim_inputs_by_claim ON claim_inputs(claim_rowid);
CREATE TABLE claim_lineage (
 digest_id INTEGER NOT NULL, claim_rowid INTEGER NOT NULL, PRIMARY KEY(digest_id,claim_rowid)
) STRICT, WITHOUT ROWID;
CREATE INDEX claim_lineage_by_claim ON claim_lineage(claim_rowid);
CREATE TABLE claim_lineage_counts (
 claim_rowid INTEGER PRIMARY KEY, count INTEGER NOT NULL CHECK(count>0)
) STRICT;
CREATE TABLE source_dependents (
 source_rowid INTEGER NOT NULL, digest_id INTEGER NOT NULL, dep_rowid INTEGER NOT NULL,
 PRIMARY KEY(source_rowid,digest_id,dep_rowid)
) STRICT, WITHOUT ROWID;
CREATE INDEX source_dependents_by_dep ON source_dependents(dep_rowid,digest_id,source_rowid);
CREATE TABLE claim_pins (
 target TEXT NOT NULL, claim_rowid INTEGER NOT NULL, PRIMARY KEY(target,claim_rowid)
) STRICT, WITHOUT ROWID;
CREATE INDEX claim_pins_by_claim ON claim_pins(claim_rowid);
CREATE INDEX claim_facts_by_conflict_slot ON claim_facts(res_slot_id,qualifier,id);
CREATE INDEX claim_facts_by_upper ON claim_facts(upper_us) WHERE upper_us IS NOT NULL;
CREATE INDEX claim_facts_by_lower ON claim_facts(lower_us) WHERE lower_us IS NOT NULL;
CREATE TABLE slot_status (
 res_slot_id INTEGER PRIMARY KEY, members TEXT NOT NULL, cardinality TEXT,
 claim_type_id INTEGER, statuses TEXT, lower_us INTEGER, upper_us INTEGER,
 error_code TEXT, error_detail TEXT
) STRICT;
CREATE TABLE fact_reads (
 read_key_id INTEGER NOT NULL, claim_rowid INTEGER NOT NULL,
 PRIMARY KEY(read_key_id,claim_rowid)
) STRICT, WITHOUT ROWID;
CREATE INDEX fact_reads_by_claim ON fact_reads(claim_rowid,read_key_id);
CREATE TABLE capture_bodies (
 body_id INTEGER NOT NULL, capture_id INTEGER NOT NULL, claim_rowid INTEGER NOT NULL,
 identity TEXT,
 PRIMARY KEY(body_id,capture_id,claim_rowid)
) STRICT, WITHOUT ROWID;
CREATE INDEX capture_bodies_by_claim ON capture_bodies(claim_rowid,capture_id);
CREATE TABLE claim_freshness (
 claim_rowid INTEGER NOT NULL, capture_id INTEGER NOT NULL,
 observed_at_us INTEGER NOT NULL, expires_at_us INTEGER NOT NULL,
 lead_start_us INTEGER NOT NULL, reobserved_by_id INTEGER, reobserved_at_us INTEGER,
 observed_tz_offset_s INTEGER, reobserved_tz_offset_s INTEGER,
 PRIMARY KEY(claim_rowid,capture_id)
) STRICT, WITHOUT ROWID;
CREATE INDEX claim_freshness_by_expiry ON claim_freshness(claim_rowid,expires_at_us);
CREATE INDEX claim_freshness_by_lead ON claim_freshness(claim_rowid,lead_start_us);
CREATE TABLE claim_reobs_sync (
 claim_rowid INTEGER PRIMARY KEY, reobs_seq INTEGER NOT NULL, evaluated_at_us INTEGER NOT NULL
) STRICT;
CREATE TABLE claim_type_cardinality (
 claim_type_id INTEGER PRIMARY KEY, cardinality TEXT NOT NULL
) STRICT;
CREATE TABLE door_events (
 event_digest TEXT PRIMARY KEY, chain_pos INTEGER NOT NULL UNIQUE,
 claim_identity TEXT NOT NULL, partition TEXT NOT NULL, partition_seq INTEGER NOT NULL,
 claim_artifact_digest TEXT NOT NULL, basis TEXT NOT NULL, principal TEXT NOT NULL,
 stance TEXT NOT NULL, attested_at_us INTEGER NOT NULL, valid_until_us INTEGER,
 current_at_append INTEGER NOT NULL, referent_json TEXT NOT NULL, cited_captures TEXT NOT NULL
) STRICT;
CREATE INDEX door_events_by_claim ON door_events(claim_identity,chain_pos);
CREATE INDEX door_events_examined_by_claim
 ON door_events(claim_identity,claim_artifact_digest,chain_pos)
 WHERE basis='examined_existing';
CREATE INDEX door_events_unsure_holds
 ON door_events(claim_identity,claim_artifact_digest,chain_pos)
 WHERE basis='examined_existing' AND stance='unsure' AND current_at_append=1;
CREATE TABLE accepted_unsure_holds (
 path TEXT PRIMARY KEY,
 claim_identity TEXT NOT NULL,
 claim_artifact_digest TEXT NOT NULL
) STRICT, WITHOUT ROWID;
CREATE INDEX accepted_unsure_holds_by_claim
 ON accepted_unsure_holds(claim_identity,claim_artifact_digest);
CREATE TABLE citation_commitments (
 claim_rowid INTEGER NOT NULL, citation_id TEXT NOT NULL, commitment_digest BLOB NOT NULL,
 byte_length INTEGER NOT NULL, source_id TEXT, source_digest_id INTEGER, original_start INTEGER,
 original_end INTEGER, lineage_note TEXT, restatable INTEGER CHECK(restatable IN (0,1)),
 section TEXT,
 source_kind TEXT, selector_json TEXT, whole INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(claim_rowid,citation_id)
) STRICT;
CREATE INDEX citation_commitments_by_source ON citation_commitments(source_id,claim_rowid)
 WHERE source_id IS NOT NULL;
CREATE INDEX citation_commitments_by_snapshot_source ON citation_commitments(source_id,claim_rowid)
 WHERE source_id IS NOT NULL AND source_kind='snapshot';
CREATE INDEX citation_commitments_by_id ON citation_commitments(citation_id);
CREATE INDEX claim_facts_citation_errors ON claim_facts(id) WHERE citation_error IS NOT NULL;
CREATE TABLE citation_unavailable (
 claim_rowid INTEGER NOT NULL, citation_id TEXT NOT NULL, capture_digest TEXT NOT NULL,
 PRIMARY KEY(claim_rowid,citation_id)
) STRICT;
CREATE INDEX citation_unavailable_by_id ON citation_unavailable(citation_id);
CREATE TABLE non_workspace_sources (source_id TEXT PRIMARY KEY) STRICT, WITHOUT ROWID;
CREATE TABLE cited_source_counts (source_id TEXT PRIMARY KEY, live INTEGER NOT NULL) STRICT;
CREATE TABLE eligible_workspace_sources (source_id TEXT PRIMARY KEY) STRICT, WITHOUT ROWID;
CREATE TRIGGER citation_source_added AFTER INSERT ON citation_commitments
 WHEN new.source_id IS NOT NULL AND new.source_digest_id IS NOT NULL
  AND (new.source_kind IS NULL OR new.source_kind != 'snapshot') BEGIN
 INSERT OR IGNORE INTO cited_source_counts VALUES (new.source_id,0);
 UPDATE cited_source_counts SET live=live+1 WHERE source_id=new.source_id;
 INSERT OR IGNORE INTO eligible_workspace_sources
  SELECT new.source_id WHERE NOT EXISTS (
   SELECT 1 FROM non_workspace_sources WHERE source_id=new.source_id
  ); END;
CREATE TRIGGER citation_source_removed AFTER DELETE ON citation_commitments
 WHEN old.source_id IS NOT NULL AND old.source_digest_id IS NOT NULL
  AND (old.source_kind IS NULL OR old.source_kind != 'snapshot') BEGIN
 UPDATE cited_source_counts SET live=live-1 WHERE source_id=old.source_id;
 DELETE FROM cited_source_counts WHERE source_id=old.source_id AND live<=0;
 DELETE FROM eligible_workspace_sources
  WHERE source_id=old.source_id AND NOT EXISTS (
   SELECT 1 FROM cited_source_counts WHERE source_id=old.source_id
  ); END;
CREATE TRIGGER non_workspace_source_added AFTER INSERT ON non_workspace_sources BEGIN
 DELETE FROM eligible_workspace_sources WHERE source_id=new.source_id; END;
CREATE TRIGGER non_workspace_source_removed AFTER DELETE ON non_workspace_sources BEGIN
 INSERT OR IGNORE INTO eligible_workspace_sources
  SELECT source_id FROM cited_source_counts WHERE source_id=old.source_id; END;
CREATE TABLE subject_shells (path TEXT PRIMARY KEY, kind TEXT NOT NULL) STRICT, WITHOUT ROWID;
CREATE INDEX subject_shells_by_kind ON subject_shells(kind,path);
CREATE TABLE subject_kind_counts (kind TEXT PRIMARY KEY, live INTEGER NOT NULL) STRICT;
CREATE TRIGGER subject_shell_added AFTER INSERT ON subject_shells BEGIN
 INSERT OR IGNORE INTO subject_kind_counts VALUES (new.kind,0);
 UPDATE subject_kind_counts SET live=live+1 WHERE kind=new.kind; END;
CREATE TRIGGER subject_shell_removed AFTER DELETE ON subject_shells BEGIN
 UPDATE subject_kind_counts SET live=live-1 WHERE kind=old.kind;
 DELETE FROM subject_kind_counts WHERE kind=old.kind AND live=0; END;
CREATE TABLE mandate_expiries (
 path TEXT PRIMARY KEY, identity TEXT NOT NULL, expires_at_us INTEGER NOT NULL
) STRICT, WITHOUT ROWID;
CREATE INDEX mandate_expiries_by_expiry ON mandate_expiries(expires_at_us,identity);
CREATE TABLE tally (status TEXT PRIMARY KEY, count INTEGER NOT NULL) STRICT;
INSERT INTO tally VALUES ('accepted',0),('conflicted',0),('overturned',0),('ineligible',0),
 ('retired',0),('error',0);
CREATE TRIGGER tally_added AFTER INSERT ON claim_facts BEGIN
 UPDATE tally SET count=count+1 WHERE status=coalesce(new.status,'error'); END;
CREATE TRIGGER tally_removed AFTER DELETE ON claim_facts BEGIN
 UPDATE tally SET count=count-1 WHERE status=coalesce(old.status,'error'); END;
CREATE TRIGGER tally_moved AFTER UPDATE OF status ON claim_facts BEGIN
 UPDATE tally SET count=count-1 WHERE status=coalesce(old.status,'error');
 UPDATE tally SET count=count+1 WHERE status=coalesce(new.status,'error'); END;
CREATE TRIGGER claim_facts_intern_added AFTER INSERT ON claim_facts BEGIN
 UPDATE intern_slots SET ref_count=ref_count+1 WHERE id=new.res_slot_id;
 UPDATE intern_digests SET ref_count=ref_count+1 WHERE id=new.artifact_digest_id;
 UPDATE intern_digests SET ref_count=ref_count+1 WHERE id=new.claim_type_id; END;
CREATE TRIGGER claim_facts_intern_removed AFTER DELETE ON claim_facts BEGIN
 UPDATE intern_slots SET ref_count=ref_count-1 WHERE id=old.res_slot_id;
 DELETE FROM intern_slots WHERE id=old.res_slot_id AND ref_count<=0;
 UPDATE intern_digests SET ref_count=ref_count-1 WHERE id=old.artifact_digest_id;
 UPDATE intern_digests SET ref_count=ref_count-1 WHERE id=old.claim_type_id;
 DELETE FROM intern_digests WHERE id=old.artifact_digest_id AND ref_count<=0;
 DELETE FROM intern_digests WHERE id=old.claim_type_id AND ref_count<=0; END;
CREATE TRIGGER claim_facts_intern_updated
 AFTER UPDATE OF artifact_digest_id,res_slot_id,claim_type_id ON claim_facts BEGIN
 UPDATE intern_slots SET ref_count=ref_count-1
  WHERE old.res_slot_id IS NOT new.res_slot_id AND id=old.res_slot_id;
 UPDATE intern_slots SET ref_count=ref_count+1
  WHERE old.res_slot_id IS NOT new.res_slot_id AND id=new.res_slot_id;
 DELETE FROM intern_slots
  WHERE old.res_slot_id IS NOT new.res_slot_id AND id=old.res_slot_id AND ref_count<=0;
 UPDATE intern_digests SET ref_count=ref_count-1
  WHERE old.artifact_digest_id IS NOT new.artifact_digest_id AND id=old.artifact_digest_id;
 UPDATE intern_digests SET ref_count=ref_count+1
  WHERE old.artifact_digest_id IS NOT new.artifact_digest_id AND id=new.artifact_digest_id;
 DELETE FROM intern_digests
  WHERE old.artifact_digest_id IS NOT new.artifact_digest_id AND id=old.artifact_digest_id
   AND ref_count<=0;
 UPDATE intern_digests SET ref_count=ref_count-1
  WHERE old.claim_type_id IS NOT new.claim_type_id AND id=old.claim_type_id;
 UPDATE intern_digests SET ref_count=ref_count+1
  WHERE old.claim_type_id IS NOT new.claim_type_id AND id=new.claim_type_id;
 DELETE FROM intern_digests
  WHERE old.claim_type_id IS NOT new.claim_type_id AND id=old.claim_type_id AND ref_count<=0; END;
CREATE TRIGGER slot_status_intern_added AFTER INSERT ON slot_status BEGIN
 UPDATE intern_slots SET ref_count=ref_count+1 WHERE id=new.res_slot_id;
 UPDATE intern_digests SET ref_count=ref_count+1 WHERE id=new.claim_type_id; END;
CREATE TRIGGER slot_status_intern_removed AFTER DELETE ON slot_status BEGIN
 UPDATE intern_slots SET ref_count=ref_count-1 WHERE id=old.res_slot_id;
 DELETE FROM intern_slots WHERE id=old.res_slot_id AND ref_count<=0;
 UPDATE intern_digests SET ref_count=ref_count-1 WHERE id=old.claim_type_id;
 DELETE FROM intern_digests WHERE id=old.claim_type_id AND ref_count<=0; END;
CREATE TRIGGER slot_status_intern_updated AFTER UPDATE OF claim_type_id ON slot_status
 WHEN old.claim_type_id IS NOT new.claim_type_id BEGIN
 UPDATE intern_digests SET ref_count=ref_count-1 WHERE id=old.claim_type_id;
 UPDATE intern_digests SET ref_count=ref_count+1 WHERE id=new.claim_type_id;
 DELETE FROM intern_digests WHERE id=old.claim_type_id AND ref_count<=0; END;
CREATE TRIGGER fact_reads_intern_added AFTER INSERT ON fact_reads BEGIN
 UPDATE intern_read_keys SET ref_count=ref_count+1 WHERE id=new.read_key_id; END;
CREATE TRIGGER fact_reads_intern_removed AFTER DELETE ON fact_reads BEGIN
 UPDATE intern_read_keys SET ref_count=ref_count-1 WHERE id=old.read_key_id;
 DELETE FROM intern_read_keys WHERE id=old.read_key_id AND ref_count<=0; END;
CREATE TRIGGER claim_inputs_intern_added AFTER INSERT ON claim_inputs BEGIN
 UPDATE intern_digests SET ref_count=ref_count+1 WHERE id=new.digest_id; END;
CREATE TRIGGER claim_inputs_intern_removed AFTER DELETE ON claim_inputs BEGIN
 UPDATE intern_digests SET ref_count=ref_count-1 WHERE id=old.digest_id;
 DELETE FROM intern_digests WHERE id=old.digest_id AND ref_count<=0; END;
CREATE TRIGGER claim_lineage_intern_added AFTER INSERT ON claim_lineage BEGIN
 UPDATE intern_digests SET ref_count=ref_count+1 WHERE id=new.digest_id; END;
CREATE TRIGGER claim_lineage_intern_removed AFTER DELETE ON claim_lineage BEGIN
 UPDATE intern_digests SET ref_count=ref_count-1 WHERE id=old.digest_id;
 DELETE FROM intern_digests WHERE id=old.digest_id AND ref_count<=0; END;
CREATE TRIGGER claim_lineage_count_added AFTER INSERT ON claim_lineage BEGIN
 INSERT INTO claim_lineage_counts VALUES (new.claim_rowid,1)
  ON CONFLICT(claim_rowid) DO UPDATE SET count=count+1; END;
CREATE TRIGGER claim_lineage_count_removed AFTER DELETE ON claim_lineage BEGIN
 DELETE FROM claim_lineage_counts WHERE claim_rowid=old.claim_rowid AND count<=1;
 UPDATE claim_lineage_counts SET count=count-1 WHERE claim_rowid=old.claim_rowid AND count>1; END;
CREATE TRIGGER source_dependents_lineage_added AFTER INSERT ON claim_lineage BEGIN
 INSERT OR IGNORE INTO source_dependents(source_rowid,digest_id,dep_rowid)
  SELECT new.claim_rowid,new.digest_id,ci.claim_rowid
  FROM claim_inputs ci
  WHERE ci.digest_id=new.digest_id AND ci.claim_rowid!=new.claim_rowid; END;
CREATE TRIGGER source_dependents_lineage_removed AFTER DELETE ON claim_lineage BEGIN
 DELETE FROM source_dependents
  WHERE source_rowid=old.claim_rowid AND digest_id=old.digest_id; END;
CREATE TRIGGER source_dependents_input_added AFTER INSERT ON claim_inputs BEGIN
 INSERT OR IGNORE INTO source_dependents(source_rowid,digest_id,dep_rowid)
  SELECT cl.claim_rowid,new.digest_id,new.claim_rowid
  FROM claim_lineage cl
  WHERE cl.digest_id=new.digest_id AND cl.claim_rowid!=new.claim_rowid; END;
CREATE TRIGGER source_dependents_input_removed AFTER DELETE ON claim_inputs BEGIN
 DELETE FROM source_dependents
  WHERE dep_rowid=old.claim_rowid AND digest_id=old.digest_id; END;
CREATE TRIGGER capture_bodies_intern_added AFTER INSERT ON capture_bodies BEGIN
 UPDATE intern_digests SET ref_count=ref_count+1 WHERE id=new.body_id;
 UPDATE intern_digests SET ref_count=ref_count+1 WHERE id=new.capture_id; END;
CREATE TRIGGER capture_bodies_intern_removed AFTER DELETE ON capture_bodies BEGIN
 UPDATE intern_digests SET ref_count=ref_count-1 WHERE id=old.body_id;
 UPDATE intern_digests SET ref_count=ref_count-1 WHERE id=old.capture_id;
 DELETE FROM intern_digests WHERE id=old.body_id AND ref_count<=0;
 DELETE FROM intern_digests WHERE id=old.capture_id AND ref_count<=0; END;
CREATE TRIGGER citation_commitments_intern_added AFTER INSERT ON citation_commitments
 WHEN new.source_digest_id IS NOT NULL BEGIN
 UPDATE intern_digests SET ref_count=ref_count+1 WHERE id=new.source_digest_id; END;
CREATE TRIGGER citation_commitments_intern_removed AFTER DELETE ON citation_commitments
 WHEN old.source_digest_id IS NOT NULL BEGIN
 UPDATE intern_digests SET ref_count=ref_count-1 WHERE id=old.source_digest_id;
 DELETE FROM intern_digests WHERE id=old.source_digest_id AND ref_count<=0; END;
CREATE TRIGGER claim_freshness_intern_added AFTER INSERT ON claim_freshness BEGIN
 UPDATE intern_digests SET ref_count=ref_count+1 WHERE id=new.capture_id;
 UPDATE intern_digests SET ref_count=ref_count+1
  WHERE new.reobserved_by_id IS NOT NULL AND id=new.reobserved_by_id; END;
CREATE TRIGGER claim_freshness_intern_removed AFTER DELETE ON claim_freshness BEGIN
 UPDATE intern_digests SET ref_count=ref_count-1 WHERE id=old.capture_id;
 DELETE FROM intern_digests WHERE id=old.capture_id AND ref_count<=0;
 UPDATE intern_digests SET ref_count=ref_count-1
  WHERE old.reobserved_by_id IS NOT NULL AND id=old.reobserved_by_id;
 DELETE FROM intern_digests
  WHERE old.reobserved_by_id IS NOT NULL AND id=old.reobserved_by_id AND ref_count<=0; END;
CREATE TRIGGER claim_reobs_sync_removed AFTER DELETE ON claim_facts BEGIN
 DELETE FROM claim_reobs_sync WHERE claim_rowid=old.id; END;
CREATE TRIGGER intern_digests_cardinality_removed AFTER DELETE ON intern_digests BEGIN
 DELETE FROM claim_type_cardinality WHERE claim_type_id=old.id; END;
"""
    + rows.SCHEMA
)
_STATE = DisposableState("next/facts", _SCHEMA)

#: The Layer 1 tables, in dump order (cursors, progress, and intern dicts are bookkeeping).
LAYER1_TABLES = (
    "claim_facts",
    "slot_status",
    "fact_reads",
    "capture_bodies",
    "claim_freshness",
    "door_events",
    "accepted_unsure_holds",
    "citation_commitments",
    "citation_unavailable",
    "cited_source_counts",
    "non_workspace_sources",
    "eligible_workspace_sources",
    "claim_inputs",
    "claim_lineage",
    "claim_pins",
    "subject_shells",
    "subject_kind_counts",
    "mandate_expiries",
    "tally",
)
#: Every table a rebuild writes, Layer 1 then Layer 2.
TABLES = (*LAYER1_TABLES, *rows.TABLES)
_INTERN_TABLES = ("intern_slots", "intern_read_keys", "intern_digests")
#: Logical column order of a Claim fact dict (and ``_dump`` row order for ``claim_facts``).
_FACT_COLUMNS = (
    "claim_id",
    "path",
    "artifact_digest",
    "lifecycle",
    "predicate",
    "qualifier",
    "subject_path",
    "object_path",
    "res_slot",
    "conflict_slot",
    "claim_type_digest",
    "input_digests",
    "lineage_digests",
    "lineage_complete",
    "verdict_json",
    "verdict",
    "currency",
    "status",
    "visible",
    "max_support_expiry_us",
    "set_args_json",
    "lower_us",
    "upper_us",
    "error_code",
    "error_detail",
    "citation_error",
    "account_captures",
    "pin_targets",
    "is_key",
    "cardinality",
)
_CLAIM_FACTS_COLUMNS = (
    "claim_id",
    "path",
    "artifact_digest_id",
    "lifecycle",
    "predicate",
    "qualifier",
    "subject_path",
    "object_path",
    "res_slot_id",
    "claim_type_id",
    "lineage_complete",
    "verdict_json",
    "verdict",
    "currency",
    "status",
    "visible",
    "max_support_expiry_us",
    "set_args_json",
    "lower_us",
    "upper_us",
    "error_code",
    "error_detail",
    "citation_error",
    "account_captures",
    "is_key",
)
_CLAIM_PATH = re.compile(r"claims/[0-9a-f]{2}/(CLM-[0-9a-f]{32})\.json")
_VERDICTS: TypeAdapter[ClaimVerdictResult] = TypeAdapter(ClaimVerdictResult)
_FIRES_PAGE = 1024


def _json(value: object) -> str:
    return canonical_json(value)


def _strip_sha256(digest: str) -> str:
    return digest[7:] if digest.startswith("sha256:") else digest


def _restore_sha256(compact: str) -> str:
    return compact if ":" in compact else f"sha256:{compact}"


def encode_verdict(verdict: ClaimVerdictResult) -> str:
    """Lossless compact JSON encoding for ``claim_facts.verdict_json``.

    Deduplicates repeated evidence/capture digests into a local digest table,
    strips fixed ``sha256:`` prefixes and constant model tags, and omits empty
    optional lists so each ``claim_facts`` row packs multiple rows per 4 KiB page.
    """

    dumped = verdict.model_dump(mode="json")
    digests: list[str] = []
    digest_idx: dict[str, int] = {}

    def idx(digest: str) -> int:
        short = _strip_sha256(digest)
        existing = digest_idx.get(short)
        if existing is not None:
            return existing
        slot = len(digests)
        digest_idx[short] = slot
        digests.append(short)
        return slot

    compact: dict[str, Any] = {
        "s": _strip_sha256(dumped["claim_statement_digest"]),
        "r": _strip_sha256(dumped["adjudication_rule_digest"]),
        "v": dumped["verdict"],
        "c": dumped["currency"],
    }
    if dumped["basis_kinds"]:
        compact["b"] = dumped["basis_kinds"]
    if dumped["authority_basis"]:
        compact["a"] = dumped["authority_basis"]
    if dumped["provenance_grades"]:
        compact["p"] = dumped["provenance_grades"]
    if dumped["epistemic_grades"]:
        compact["e"] = dumped["epistemic_grades"]
    if dumped["supporting_evidence_digests"]:
        compact["su"] = [idx(item) for item in dumped["supporting_evidence_digests"]]
    if dumped["contradicting_evidence_digests"]:
        compact["co"] = [idx(item) for item in dumped["contradicting_evidence_digests"]]
    if dumped["unsure_evidence_digests"]:
        compact["un"] = [idx(item) for item in dumped["unsure_evidence_digests"]]
    if dumped["control_components"]:
        components: list[list[Any]] = []
        for comp in dumped["control_components"]:
            entry: list[Any] = [
                [idx(item) for item in comp["evidence_digests"]],
                comp["control_domains"],
            ]
            if comp["provider_identities"]:
                entry.append(comp["provider_identities"])
            components.append(entry)
        compact["cc"] = components
    if dumped["freshness_expirations"]:
        exps: list[list[Any]] = []
        for exp in dumped["freshness_expirations"]:
            entry = [idx(exp["capture_digest"]), exp["observed_at"], exp["expires_at"]]
            if "reobserved_by" in exp or "reobserved_at" in exp:
                entry.append(
                    None if exp.get("reobserved_by") is None else idx(exp["reobserved_by"])
                )
                entry.append(exp.get("reobserved_at"))
            exps.append(entry)
        compact["fe"] = exps
    if dumped["refusal_codes"]:
        compact["rc"] = dumped["refusal_codes"]
    if digests:
        compact["d"] = digests
    return _json(compact)


_VERDICT_SUMMARY_FORMAT = 2
_MAX_SUMMARY_DOMAINS = 16
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
_FreshnessRow = tuple[str, int, int, int, str | None, int | None, int | None, int | None]


def _tz_offset_seconds(value: datetime | None) -> int | None:
    """UTC offset in seconds (``None`` for UTC / zero offset) to preserve non-UTC output parity."""

    if value is None:
        return None
    offset = value.utcoffset()
    if offset is None:
        return None
    seconds = int(offset.total_seconds())
    return None if seconds == 0 else seconds


def _us_to_datetime(value: int, tz_offset_s: int | None = None) -> datetime:
    dt = _EPOCH_UTC + timedelta(microseconds=value)
    if tz_offset_s is None:
        return dt
    return dt.astimezone(timezone(timedelta(seconds=tz_offset_s)))


def _encode_verdict_summary_fields(
    *,
    statement_digest: str,
    rule_digest: str,
    verdict: str,
    currency: str,
    basis_kinds: Sequence[str],
    authority_basis: Sequence[str],
    provenance_grades: Sequence[str],
    epistemic_grades: Sequence[str],
    refusal_codes: Sequence[str],
    contradicting_count: int,
    unsure_count: int,
    supporting_components: int,
    domain_counts: Mapping[str, tuple[int, int]] | None,
    has_freshness: bool,
) -> str:
    """Constant-size O(1) verdict summary stored in ``claim_facts.verdict_json``."""

    summary: dict[str, Any] = {
        "fmt": _VERDICT_SUMMARY_FORMAT,
        "s": _strip_sha256(statement_digest),
        "r": _strip_sha256(rule_digest),
        "v": verdict,
        "c": currency,
    }
    if basis_kinds:
        summary["b"] = list(basis_kinds)
    if authority_basis:
        summary["a"] = list(authority_basis)
    if provenance_grades:
        summary["p"] = list(provenance_grades)
    if epistemic_grades:
        summary["e"] = list(epistemic_grades)
    if refusal_codes:
        summary["rc"] = list(refusal_codes)
    if contradicting_count:
        summary["co"] = contradicting_count
    if unsure_count:
        summary["un"] = unsure_count
    if supporting_components:
        summary["sc"] = supporting_components
    if domain_counts:
        summary["dc"] = {domain: [sup, cur] for domain, (sup, cur) in sorted(domain_counts.items())}
    if has_freshness:
        summary["fe"] = 1
    return _json(summary)


def _encode_verdict_summary(verdict: ClaimVerdictResult) -> str:
    """Encode a full ``ClaimVerdictResult`` into its O(1) ``claim_facts`` summary."""

    supporting = set(verdict.supporting_evidence_digests)
    supporting_components = sum(
        bool(supporting.intersection(comp.evidence_digests)) for comp in verdict.control_components
    )
    domain_counts: dict[str, tuple[int, int]] | None = None
    if 1 <= len(verdict.control_components) <= _MAX_SUMMARY_DOMAINS and all(
        not comp.provider_identities and len(comp.control_domains) == 1
        for comp in verdict.control_components
    ):
        domain_counts = {
            comp.control_domains[0]: (
                sum(1 for d in comp.evidence_digests if d in supporting),
                len(comp.evidence_digests),
            )
            for comp in verdict.control_components
        }
    return _encode_verdict_summary_fields(
        statement_digest=verdict.claim_statement_digest,
        rule_digest=verdict.adjudication_rule_digest,
        verdict=verdict.verdict,
        currency=verdict.currency,
        basis_kinds=verdict.basis_kinds,
        authority_basis=verdict.authority_basis,
        provenance_grades=verdict.provenance_grades,
        epistemic_grades=verdict.epistemic_grades,
        refusal_codes=verdict.refusal_codes,
        contradicting_count=len(verdict.contradicting_evidence_digests),
        unsure_count=len(verdict.unsure_evidence_digests),
        supporting_components=supporting_components,
        domain_counts=domain_counts,
        has_freshness=bool(verdict.freshness_expirations),
    )


def _summary_to_verdict(
    parsed: Mapping[str, Any],
    *,
    evaluation_time: datetime,
    freshness_expirations: tuple[Any, ...] = (),
    supporting_evidence_digests: tuple[str, ...] = (),
) -> ClaimVerdictResult:
    """Construct a lightweight ``ClaimVerdictResult`` from an O(1) summary dict."""

    return ClaimVerdictResult.model_construct(
        tag="cruxible-claim-verdict-v3",
        claim_statement_digest=_restore_sha256(str(parsed["s"])),
        adjudication_rule_digest=_restore_sha256(str(parsed["r"])),
        evaluation_time=evaluation_time,
        verdict=parsed["v"],
        currency=parsed["c"],
        basis_kinds=tuple(parsed.get("b", ())),
        authority_basis=tuple(parsed.get("a", ())),
        provenance_grades=tuple(parsed.get("p", ())),
        epistemic_grades=tuple(parsed.get("e", ())),
        supporting_evidence_digests=supporting_evidence_digests,
        contradicting_evidence_digests=(),
        unsure_evidence_digests=(),
        control_components=(),
        freshness_expirations=freshness_expirations,
        refusal_codes=tuple(parsed.get("rc", ())),
    )


def _freshness_row_from_expiration(item: Any, *, within: CanonicalDuration) -> _FreshnessRow:
    from cruxible_core.service.discovery.next import _expiring_lead

    obs_us = utc_microseconds(item.observed_at)
    exp_us = utc_microseconds(item.expires_at)
    lead_us = utc_microseconds(item.expires_at - _expiring_lead(item, within))
    assert obs_us is not None and exp_us is not None and lead_us is not None
    reobs_at_us = None if item.reobserved_at is None else utc_microseconds(item.reobserved_at)
    return (
        item.capture_digest,
        obs_us,
        exp_us,
        lead_us,
        item.reobserved_by,
        reobs_at_us,
        _tz_offset_seconds(item.observed_at),
        _tz_offset_seconds(item.reobserved_at),
    )


def _freshness_rows_from_verdict(verdict: ClaimVerdictResult) -> tuple[_FreshnessRow, ...]:
    if not verdict.freshness_expirations:
        return ()
    from cruxible_core.service.discovery.next import DEFAULT_EXPIRING_WITHIN_MICROSECONDS

    within = CanonicalDuration(microseconds=DEFAULT_EXPIRING_WITHIN_MICROSECONDS)
    return tuple(
        _freshness_row_from_expiration(item, within=within)
        for item in verdict.freshness_expirations
    )


def decode_verdict(raw: str, *, evaluation_time: datetime) -> ClaimVerdictResult:
    """Restore ``ClaimVerdictResult`` from summary, compact, or full ``verdict_json``."""

    parsed = json.loads(raw)
    if parsed.get("fmt") == _VERDICT_SUMMARY_FORMAT:
        return _summary_to_verdict(parsed, evaluation_time=evaluation_time)
    if "tag" in parsed:
        return _VERDICTS.validate_python({**parsed, "evaluation_time": evaluation_time})
    digests = [_restore_sha256(item) for item in parsed.get("d", ())]
    components = [
        {
            "evidence_digests": [digests[slot] for slot in comp[0]],
            "control_domains": comp[1],
            "provider_identities": comp[2] if len(comp) > 2 else [],
        }
        for comp in parsed.get("cc", ())
    ]
    expirations = []
    for exp in parsed.get("fe", ()):
        entry: dict[str, Any] = {
            "tag": "playbill-evidence-freshness-expiration-v1",
            "capture_digest": digests[exp[0]],
            "observed_at": exp[1],
            "expires_at": exp[2],
        }
        if len(exp) > 3 and exp[3] is not None:
            entry["reobserved_by"] = digests[exp[3]]
        if len(exp) > 4 and exp[4] is not None:
            entry["reobserved_at"] = exp[4]
        expirations.append(entry)
    full: dict[str, Any] = {
        "tag": "cruxible-claim-verdict-v3",
        "claim_statement_digest": _restore_sha256(parsed["s"]),
        "adjudication_rule_digest": _restore_sha256(parsed["r"]),
        "evaluation_time": evaluation_time,
        "verdict": parsed["v"],
        "currency": parsed["c"],
        "basis_kinds": parsed.get("b", ()),
        "authority_basis": parsed.get("a", ()),
        "provenance_grades": parsed.get("p", ()),
        "epistemic_grades": parsed.get("e", ()),
        "supporting_evidence_digests": [digests[slot] for slot in parsed.get("su", ())],
        "contradicting_evidence_digests": [digests[slot] for slot in parsed.get("co", ())],
        "unsure_evidence_digests": [digests[slot] for slot in parsed.get("un", ())],
        "control_components": components,
        "freshness_expirations": expirations,
        "refusal_codes": parsed.get("rc", ()),
    }
    return _VERDICTS.validate_python(full)


def _pack_digest(value: str) -> bytes:
    if value.startswith("sha256:") and len(value) == 71:
        try:
            return b"\x00" + bytes.fromhex(value[7:])
        except ValueError:
            pass
    return b"\x01" + value.encode("utf-8")


def _unpack_digest(raw: bytes | str) -> str:
    if isinstance(raw, str):
        return raw
    if raw.startswith(b"\x00") and len(raw) == 33:
        return "sha256:" + raw[1:].hex()
    return raw[1:].decode("utf-8")


def _conflict_slot(res_slot: str, qualifier: str | None) -> str:
    try:
        parsed = json.loads(res_slot)
    except json.JSONDecodeError:
        return res_slot
    if not isinstance(parsed, dict):
        return res_slot
    parsed["qualifier"] = qualifier
    return _json(parsed)


def _intern(
    connection: sqlite3.Connection,
    table: str,
    column: str,
    value: str,
    cache: dict[str, int] | None = None,
) -> int:
    if cache is not None and value in cache:
        return cache[value]
    row = connection.execute(f"SELECT id FROM {table} WHERE {column}=?", (value,)).fetchone()
    if row is None:
        connection.execute(f"INSERT OR IGNORE INTO {table}({column}) VALUES (?)", (value,))
        row = connection.execute(f"SELECT id FROM {table} WHERE {column}=?", (value,)).fetchone()
    assert row is not None
    ident = int(row[0])
    if cache is not None:
        cache[value] = ident
    return ident


def _intern_digest(
    connection: sqlite3.Connection,
    value: str,
    cache: dict[str, int] | None = None,
) -> int:
    if cache is not None and value in cache:
        return cache[value]
    packed = _pack_digest(value)
    row = connection.execute("SELECT id FROM intern_digests WHERE digest=?", (packed,)).fetchone()
    if row is None:
        connection.execute("INSERT OR IGNORE INTO intern_digests(digest) VALUES (?)", (packed,))
        row = connection.execute(
            "SELECT id FROM intern_digests WHERE digest=?", (packed,)
        ).fetchone()
    assert row is not None
    ident = int(row[0])
    if cache is not None:
        cache[value] = ident
    return ident


def _lookup_id(connection: sqlite3.Connection, table: str, column: str, value: str) -> int | None:
    row = connection.execute(f"SELECT id FROM {table} WHERE {column}=?", (value,)).fetchone()
    return None if row is None else int(row[0])


def _lookup_ids(
    connection: sqlite3.Connection, table: str, column: str, values: Sequence[str]
) -> dict[str, int]:
    if not values:
        return {}
    return {
        str(row[0]): int(row[1])
        for row in _rows(
            connection, f"SELECT {column},id FROM {table} WHERE {column} IN ({{marks}})", values
        )
    }


def _lookup_digest_ids(connection: sqlite3.Connection, values: Sequence[str]) -> dict[str, int]:
    if not values:
        return {}
    packed = [_pack_digest(item) for item in values]
    found: dict[str, int] = {}
    for start in range(0, len(packed), 500):
        chunk = tuple(packed[start : start + 500])
        marks = ",".join("?" for _ in chunk)
        for row in connection.execute(
            f"SELECT digest,id FROM intern_digests WHERE digest IN ({marks})",
            chunk,
        ):
            found[_unpack_digest(row[0])] = int(row[1])
    return found


def _int_rows(
    connection: sqlite3.Connection, sql: str, keys: Sequence[int]
) -> list[tuple[Any, ...]]:
    """Run an ``IN (...)`` query over integer keys in bounded chunks."""

    found: list[tuple[Any, ...]] = []
    for start in range(0, len(keys), 500):
        chunk = tuple(keys[start : start + 500])
        found.extend(
            connection.execute(sql.format(marks=",".join("?" for _ in chunk)), chunk).fetchall()
        )
    return found


def _error_code(exc: BaseException) -> str:
    """An error compared by class and code (R4), never by its message."""

    code = getattr(exc, "code", None) or getattr(exc, "error_code", None)
    return type(exc).__name__ if not isinstance(code, str) else f"{type(exc).__name__}:{code}"


# -- heads and cursors -------------------------------------------------------------


@dataclass(frozen=True)
class ReadHeads:
    """Where every log this part follows stood when one read or pass recorded it.

    A read answers, and a pass derives, as of exactly these positions.
    """

    coordinate: AcceptedProjectionCoordinate
    generation: int
    generation_oid: str
    compiler: str
    door_root: str
    landing_log: str
    landing: int
    reobs_journal: str
    reobs: int
    expire: int
    sweep: int

    def key(self) -> str:
        return _json(
            [
                self.generation,
                self.generation_oid,
                self.compiler,
                self.door_root,
                self.landing_log,
                self.landing,
                self.reobs_journal,
                self.reobs,
                self.expire,
                self.sweep,
            ]
        )

    @property
    def positions(self) -> ReadPositions:
        """The positions outside the accepted coordinate that body and re-observation
        reads answer as of."""

        return ReadPositions(self.landing_log, self.landing, self.reobs)


@dataclass(frozen=True)
class _Cursors:
    heads: str
    generation: int
    generation_oid: str
    compiler: str
    door_root: str
    landing_log: str
    landing: int
    reobs_journal: str
    reobs: int
    expire: int
    sweep: int


def read_positions(instance: Any) -> ReadPositions:
    """Record where the re-observation journal and then the landing log stand: the
    positions a read outside the accepted coordinate and the door answers as of."""

    from cruxible_core.storage.read_positions import read_positions as sample

    return sample(instance)


def read_heads(
    instance: Any,
    *,
    coordinate: AcceptedProjectionCoordinate | None = None,
    door_head: str | None = None,
) -> ReadHeads:
    """Record where each log stands: at a pinned coordinate or door head, else the current one.

    The landing log is read last: whatever the accepted state, the door or the
    re-observations recorded here cite landed before them, so it has landed by
    the recorded landing position.
    """

    from cruxible_core.evidence.claim_reobservations import (
        ClaimReobservationStore,
        ReobservationReader,
        reobservation_journal_identity,
    )

    coordinate = instance.accepted_coordinate() if coordinate is None else coordinate
    public = AcceptedCoordinate.from_internal(coordinate)
    with instance.accepted_history_reader(at=public) as history:
        generation = history.sequence
    door = instance.claim_attestation_evidence_store().head() if door_head is None else door_head
    # The journal's name includes the projection's last recovery from a journal
    # it had not applied: let that happen before the name is recorded.
    ReobservationReader.of(instance).follow()
    journal = reobservation_journal_identity(
        instance.root,
        exhaust=instance.descriptor.storage.exhaust,
        instance_id=instance.descriptor.instance_id,
    )
    reobs = 0 if journal is None else ClaimReobservationStore(instance).head_sequence()
    expire = latest_sequence(instance, action=NEXT_EXPIRE)
    sweep = latest_sequence(instance, action=EVIDENCE_SWEEP)
    from cruxible_core.storage.read_positions import current_positions

    positions = current_positions()
    if positions is None:
        landing = instance.body_store().landings.head()
        landing_identity, landing_sequence = landing.identity, landing.sequence
    else:
        landing_identity, landing_sequence = positions.landing_log, positions.landing
    return ReadHeads(
        coordinate=coordinate,
        generation=generation,
        generation_oid=public.git_oid,
        compiler=public.compiler_digest,
        door_root=door,
        landing_log=landing_identity,
        landing=landing_sequence,
        reobs_journal="" if journal is None else journal[0],
        reobs=reobs if positions is None else positions.reobs,
        expire=expire,
        sweep=sweep,
    )


def _read_cursors(connection: sqlite3.Connection) -> _Cursors | None:
    row = connection.execute(
        "SELECT heads,generation,generation_oid,compiler,door_root,landing_log,landing,"
        "reobs_journal,reobs,expire,sweep FROM cursors"
    ).fetchone()
    return None if row is None else _Cursors(*row)


def _cursors_hold(instance: Any, cursors: _Cursors, heads: ReadHeads) -> bool:
    """Whether stored cursors still name positions in the logs they follow."""

    if cursors.compiler != heads.compiler or cursors.generation > heads.generation:
        return False
    with instance.accepted_history_reader(
        at=AcceptedCoordinate.from_internal(heads.coordinate)
    ) as history:
        if history.generation(cursors.generation).git_oid != cursors.generation_oid:
            return False
    if (cursors.landing_log, cursors.landing) != ("", 0) and (
        cursors.landing_log != heads.landing_log or cursors.landing > heads.landing
    ):
        return False
    if cursors.reobs_journal and cursors.reobs_journal != heads.reobs_journal:
        return False
    if cursors.reobs > heads.reobs:
        return False
    return cursors.expire <= heads.expire and cursors.sweep <= heads.sweep


# -- one Claim's facts ---------------------------------------------------------------


@dataclass(frozen=True)
class _AttachmentChange:
    """Live ClaimEvidenceAttachment additions and retirements for one Claim in a pass."""

    added: tuple[tuple[str, Any], ...] = ()
    retired: tuple[tuple[str, Any], ...] = ()
    #: Added Capture digests already recorded in ``capture_bodies`` for this Claim.
    existing_captures: frozenset[str] = frozenset()
    #: Prefetched ``claim_freshness`` entries for retired Captures:
    #: (capture_digest, observed_at_us, expires_at_us, lead_start_us).
    retired_freshness: tuple[tuple[str, int, int, int], ...] = ()
    #: Per-Claim ``(reobs_seq, evaluated_at_us)`` watermark from ``claim_reobs_sync``.
    reobs_sync: tuple[int, int] | None = None


@dataclass(frozen=True)
class _RevisionState:
    """O(1) prefetched state for a single-Claim revision fast path."""

    #: Up to 4 existing citation_commitments entries: (citation_id, section, source_id).
    existing_citations: tuple[tuple[str, str | None, str | None], ...] = ()
    #: True when the Claim has more than 4 stored citation_commitments rows.
    has_more_citations: bool = False
    #: True when the Claim has any stored citation_unavailable row.
    has_unavailable: bool = False
    #: Per-Claim ``(reobs_seq, evaluated_at_us)`` watermark from ``claim_reobs_sync``.
    reobs_sync: tuple[int, int] | None = None


@dataclass(frozen=True)
class _IncrementalPatch:
    """O(1) Layer 1 row-level delta for one Claim's citations, reads, and lineage."""

    add_reads: tuple[str, ...] = ()
    remove_reads: tuple[str, ...] = ()
    add_citations: tuple[tuple[Any, ...], ...] = ()
    remove_citation_ids: tuple[str, ...] = ()
    add_unavailable: tuple[tuple[str, str], ...] = ()
    remove_unavailable_ids: tuple[str, ...] = ()
    add_capture_bodies: tuple[tuple[str, str, tuple[int, ...] | None], ...] = ()
    remove_capture_digests: tuple[str, ...] = ()
    add_freshness: tuple[_FreshnessRow, ...] = ()
    remove_freshness_captures: tuple[str, ...] = ()
    add_lineage_digests: tuple[str, ...] = ()
    skip_fact_update: bool = False
    update_artifact_and_set_args: bool = False


@dataclass
class _Facts:
    """One Claim's facts at one instant, and everything they read."""

    claim: ClaimArtifact
    row: dict[str, Any]
    reads: frozenset[str]
    capture_bodies: dict[str, dict[str, Any] | None]
    citations: tuple[tuple[Any, ...], ...]
    #: Citations this Claim effectively cites whose Capture envelope could not
    #: be read: (citation_id, capture_digest). Named in a row, never raised.
    unavailable_citations: tuple[tuple[str, str], ...]
    verdict: ClaimVerdictResult | None
    #: Per-Capture freshness rows for freshness-enabled Claims.
    freshness: tuple[_FreshnessRow, ...] = ()
    #: Per-Claim ``(reobs_seq, evaluated_at_us)`` watermark.
    reobs_sync: tuple[int, int] | None = None
    #: When set, ``_apply_facts`` applies this surgical O(1) patch in place instead
    #: of deleting and rewriting all citation/read/capture-body/freshness rows.
    incremental_patch: _IncrementalPatch | None = None
    #: When set, ``claim_lineage`` extended ``stored`` by this one new digest in O(1).
    lineage_extended_digest: str | None = None

    @property
    def claim_id(self) -> str:
        return str(self.row["claim_id"])


def _read_key(read: tuple[str, ...]) -> str:
    kind, *values = read
    return f"{kind}:{'|'.join(values)}"


def _max_support_expiry(verdict: ClaimVerdictResult, at: datetime) -> int | None:
    """The latest current support expiry: an expiring row is due once it is within the lead."""

    if verdict.verdict not in {
        "supported",
        "contradicted",
        "unresolved",
    }:
        return None
    supporting = set(verdict.supporting_evidence_digests)
    current = [
        item.expires_at
        for item in verdict.freshness_expirations
        if item.capture_digest in supporting and at < item.expires_at
    ]
    return utc_microseconds(max(current)) if current else None


def _citation_row(claim_id: str, commitment: Any) -> tuple[Any, ...]:
    return (
        claim_id,
        commitment.citation_id,
        commitment.commitment_digest,
        commitment.byte_length,
        commitment.source_id,
        commitment.source_digest,
        commitment.original_start,
        commitment.original_end,
        commitment.lineage_note,
        int(commitment.set_arguments is not None),
        None if commitment.section is None else _json(list(commitment.section)),
        commitment.source_kind,
        commitment.selector_json,
        1 if commitment.whole else 0,
    )


_SUBJECT_KIND_UNPARSEABLE = object()


def _subject_kind_semantic_state(raw: bytes | None, *, path: str) -> object:
    """The fields of a ``SubjectKind`` that ``facts.py`` reads: lifecycle + identity_rule.

    Cosmetic-only edits (such as changing ``description``) leave this value equal,
    avoiding O(N) Claim dirtying across every Claim of that SubjectKind.
    """

    from cruxible_client.contracts.subject_kinds import SubjectKindFormatError, parse_subject_kind

    if raw is None:
        return None
    try:
        declared = parse_subject_kind(raw, path=path)
    except SubjectKindFormatError:
        return _SUBJECT_KIND_UNPARSEABLE
    return (declared.lifecycle.state, declared.identity_rule)


def _key_part(
    tree: Mapping[str, bytes], subject_path: str, predicate: str
) -> tuple[bool, str | None]:
    """Whether ``predicate`` is a key part of the Subject's kind, and the kind's path read."""

    from cruxible_client.contracts.subject_kinds import (
        SubjectKindFormatError,
        live_subject_kind,
        subject_kind_path,
    )

    kind = subject_path.removeprefix("subjects/").partition("/")[0]
    try:
        kind_path = subject_kind_path(kind)
        declared = live_subject_kind(tree, kind)
    except SubjectKindFormatError:
        return False, None
    return declared is not None and predicate in declared.keys, kind_path


def _many_claim_status(claim_type: Any, verdict: ClaimVerdictResult | None) -> str | None:
    """Resolve one live Claim's status in O(1) when its ClaimType has ``cardinality == 'many'``.

    Many-valued ClaimTypes enforce ``resolution_policy.selector == 'all'`` and never
    conflict across sibling Claims, so each Claim's status depends solely on its own
    verdict and ClaimType resolution policy (matching ``resolve_playbill_claim_group`` +
    ``_apply_resolution_statuses`` identically).
    """

    if verdict is None:
        return None
    if verdict.verdict not in {"supported", "uncovered"}:
        return "ineligible"
    policy = claim_type.resolution_policy
    contender_verdict = "stale" if verdict.verdict == "stale_evidence" else verdict.verdict
    current = verdict.currency != "stale"
    if (
        contender_verdict in policy.eligible_verdicts
        and (not policy.require_current or current)
        and set(policy.required_basis_kinds).issubset(verdict.basis_kinds)
    ):
        return "accepted"
    return "ineligible"


def _try_incremental_attachment_facts(
    instance: Any,
    context: ClaimVerdictReadContext,
    claim: ClaimArtifact,
    *,
    at: datetime,
    stored: Mapping[str, Any] | None,
    attachment_change: _AttachmentChange,
    prev_generation: int | None,
    prev_evaluated_at: datetime | None,
    door_captures: Iterable[str] = (),
    history_reader: Any = None,
    new_capture_attestations: Mapping[str, tuple[str, ...]] | None = None,
) -> _Facts | None:
    """Apply an O(1) attachment add/retire delta onto a healthy stored Claim fact row.

    Maintains only the O(1) verdict summary in ``claim_facts.verdict_json`` and the
    changed rows in ``citation_commitments``, ``citation_unavailable``, ``capture_bodies``,
    ``fact_reads``, and ``claim_freshness`` — never decoding, sorting, or rewriting
    unchanged evidence entries. Returns ``None`` whenever any invariant requires full
    Claim recomputation (e.g., Claim revised/retired, visibility/verdict transition,
    shared re-observation drift on a freshness-enabled Claim, duplicate Capture overlap,
    accepted attestations on the Claim version, or retirement hitting an active
    invariance or max-expiry boundary).
    """

    from cruxible_client.contracts.claim_types import claim_type_digest, claim_type_path
    from cruxible_client.contracts.claim_verdicts import (
        _admitted_kinds,
        _capture_current,
        _expiration,
    )
    from cruxible_core.evidence.claim_reobservations import (
        ReobservationReader,
        ReobservationReading,
        reobservations_at,
    )
    from cruxible_core.runtime.instance import PlaybillInstance
    from cruxible_core.service.claims.verdict_memo import invariance_interval
    from cruxible_core.service.discovery.next import (
        DEFAULT_EXPIRING_WITHIN_MICROSECONDS,
        _citation_commitment_for_use,
        _claim_predecessor_citation_filter,
        _expiring_lead,
    )
    from cruxible_core.service.evidence.attachments import (
        _read_attachment_law_evidence_at,
        claim_has_capture_digest_sql,
        claim_has_citation_id_sql,
    )
    from cruxible_core.service.evidence.evidence import (
        _UNKNOWN_BODIES,
        _current_replay_available,
        _record_verdict_time_boundaries,
        _referent_digests,
        _reproduced_claim_adjudication_rule,
    )

    if not isinstance(instance, PlaybillInstance) or stored is None:
        return None
    if not attachment_change.added and not attachment_change.retired:
        return None
    if claim.lifecycle.state != "live" or stored["lifecycle"] != "live":
        return None
    digest = claim_artifact_digest(claim).tagged
    if stored["artifact_digest"] != digest:
        return None
    if (
        stored["error_code"] is not None
        or stored["citation_error"] is not None
        or stored["visible"] != 1
        or stored["verdict_json"] is None
        or stored["verdict"] != "supported"
        or stored["currency"] != "current"
    ):
        return None
    at_us = utc_microseconds(at)
    if at_us is None or not _holds_at(stored, at_us):
        return None

    # Parse only the O(1) verdict summary; never decode N evidence digests.
    summary = json.loads(str(stored["verdict_json"]))
    dc_raw = summary.get("dc")
    if (
        summary.get("fmt") != _VERDICT_SUMMARY_FORMAT
        or summary.get("v") != "supported"
        or summary.get("c") != "current"
        or summary.get("co")
        or summary.get("un")
        or summary.get("a")
        or not isinstance(dc_raw, dict)
        or not (1 <= len(dc_raw) <= _MAX_SUMMARY_DOMAINS)
    ):
        return None
    domain_counts: dict[str, list[int]] = {}
    for dom, counts in dc_raw.items():
        if (
            not isinstance(dom, str)
            or not isinstance(counts, list)
            or len(counts) != 2
            or not isinstance(counts[0], int)
            or not isinstance(counts[1], int)
            or counts[0] < 0
            or counts[1] < 1
            or counts[0] > counts[1]
        ):
            return None
        domain_counts[dom] = [counts[0], counts[1]]

    identity = claim.identity.qualified
    path = claim_path(claim.identity.name)
    coordinate = context.coordinate
    type_path = claim_type_path(claim.statement.predicate)
    try:
        claim_type = context.claim_type(type_path)
        type_digest = claim_type_digest(claim_type).tagged
        if stored["claim_type_digest"] != type_digest:
            return None
        history = context.history()
        law_evidence = history.law_evidence.get(path)
        if law_evidence is None:
            return None
        rule = _reproduced_claim_adjudication_rule(
            claim_type=claim_type,
            evidence_digest=law_evidence.adjudication_rule_digest,
            history=history,
            law_digest=law_evidence.law_digest,
        )
    except CruxibleError:
        return None

    has_freshness = rule.max_evidence_age is not None
    if bool(summary.get("fe")) != has_freshness:
        return None
    if has_freshness and prev_evaluated_at is not None and at < prev_evaluated_at:
        return None
    if rule.shell_sensitive:
        try:
            subj_d, obj_d = _referent_digests(context.tree, claim)
        except CruxibleError:
            return None
        if (
            claim.backing.referent_context.subject_content_digest != subj_d
            or claim.backing.referent_context.object_content_digest != obj_d
        ):
            return None

    # Check re-observations unconditionally (even on horizon-free Claims, whose
    # time boundaries still include re-observation instants). Reuse the stored
    # watermark whenever the re-observation sequence has not advanced and ``at_us``
    # stays forward inside the stored invariance interval (checked above via
    # ``_holds_at``); fall back only when a new re-observation arrived, time moved
    # before the watermark, or a citation is retired while re-observations exist.
    reobs_reader = ReobservationReader.of(instance)
    has_reobs = bool(reobs_reader.sequence(claim.identity.name) or reobs_reader.content_observed())
    positions = current_positions()
    if has_reobs:
        if attachment_change.retired:
            return None
        if (
            positions is None
            or attachment_change.reobs_sync is None
            or attachment_change.reobs_sync[0] != positions.reobs
            or at_us < attachment_change.reobs_sync[1]
        ):
            return None

    door_reads, _account_captures = _door_reads(
        instance,
        context,
        claim,
        door_captures=door_captures,
        stored=stored,
        digest=digest,
        new_capture_attestations=new_capture_attestations,
    )
    if door_reads:
        return None
    inline_captures = set(claim.backing.capture_digests)
    inline_cit_ids = {ref.citation_id for ref in claim_citation_references(claim)}

    added_backing_list = [
        d for _att_path, att in attachment_change.added for d in att.backing.capture_digests
    ]
    retired_backing_list = [
        d for _att_path, att in attachment_change.retired for d in att.backing.capture_digests
    ]
    added_backing_set = set(added_backing_list)
    retired_backing_set = set(retired_backing_list)
    if (
        len(added_backing_list) != len(added_backing_set)
        or len(retired_backing_list) != len(retired_backing_set)
        or (added_backing_set & retired_backing_set)
        or (added_backing_set & (inline_captures | attachment_change.existing_captures))
        or (retired_backing_set & inline_captures)
    ):
        return None
    added_cit_ids = [
        cit.citation_id
        for _att_path, att in attachment_change.added
        for cit in att.backing.citations
    ]
    if len(added_cit_ids) != len(set(added_cit_ids)) or (set(added_cit_ids) & inline_cit_ids):
        return None

    # O(1) indexed checks on the accepted projection: no accepted attestations on this
    # Claim version, no overlapping citation/capture uses with remaining attachments.
    added_cit_counts: dict[str, int] = defaultdict(int)
    for _att_path, att in attachment_change.added:
        for cit in att.backing.citations:
            added_cit_counts[cit.capture_digest] += 1
    with instance.bind_accepted_projection(coordinate) as projection:
        proj_conn = projection.typed.connection
        if projection.typed.claim_attestations(identity, digest):
            return None
        for cap_d in retired_backing_set:
            if claim_has_capture_digest_sql(proj_conn, identity, cap_d):
                return None
        for _att_path, prev_att in attachment_change.retired:
            for cit in prev_att.backing.citations:
                if claim_has_citation_id_sql(proj_conn, identity, cit.citation_id):
                    return None
        for cap_d, expected_uses in added_cit_counts.items():
            row_count = proj_conn.execute(
                "SELECT count(*) FROM citation_uses INDEXED BY citations_by_capture "
                "WHERE capture_digest=? AND owner_kind='Claim' AND owner_key=?",
                (cap_d, identity),
            ).fetchone()
            if row_count is None or int(row_count[0]) != expected_uses:
                return None

    # Resolve ClaimEvidenceLawEvidence for ONLY the changed attachment path(s).
    changed_paths = tuple(
        sorted(
            {p for p, _att in attachment_change.added}
            | {p for p, _att in attachment_change.retired}
        )
    )
    records = instance.retained_record_reader()

    def _resolve_laws(
        hist: Any,
    ) -> tuple[list[tuple[str, Any, Any]], list[tuple[str, Any, Any]]] | None:
        locs_by_path = hist.member_locations(changed_paths)
        added_with_law: list[tuple[str, Any, Any]] = []
        for att_path, att in attachment_change.added:
            locs = locs_by_path.get(att_path, ())
            latest = locs[-1] if locs else None
            try:
                att_law = _read_attachment_law_evidence_at(
                    instance, hist, records, att_path, latest
                )
            except CruxibleError:
                return None
            if att_law.lifecycle != "live":
                return None
            added_with_law.append((att_path, att, att_law))
        retired_with_law: list[tuple[str, Any, Any]] = []
        for att_path, prev_att in attachment_change.retired:
            locs = locs_by_path.get(att_path, ())
            live_law = None
            for loc in reversed(locs):
                if prev_generation is not None and loc.sequence > prev_generation:
                    continue
                try:
                    candidate = _read_attachment_law_evidence_at(
                        instance, hist, records, att_path, loc
                    )
                except CruxibleError:
                    return None
                if candidate.lifecycle == "live":
                    live_law = candidate
                    break
            if live_law is None:
                return None
            retired_with_law.append((att_path, prev_att, live_law))
        return added_with_law, retired_with_law

    if history_reader is not None:
        resolved_laws = _resolve_laws(history_reader)
    else:
        with instance.accepted_history_reader(
            at=AcceptedCoordinate.from_internal(coordinate)
        ) as opened_hist:
            resolved_laws = _resolve_laws(opened_hist)
    if resolved_laws is None:
        return None
    added_with_law, retired_with_law = resolved_laws

    # Verify verdict-capture digests are disjoint and covered by prefetched checks.
    added_vc_digests = [
        vc.capture_digest for _p, _att, add_law in added_with_law for vc in add_law.verdict_captures
    ]
    retired_vc_digests = [
        vc.capture_digest
        for _p, _att, ret_law in retired_with_law
        for vc in ret_law.verdict_captures
    ]
    if (
        len(added_vc_digests) != len(set(added_vc_digests))
        or len(retired_vc_digests) != len(set(retired_vc_digests))
        or (set(added_vc_digests) & set(retired_vc_digests))
        or not set(added_vc_digests).issubset(added_backing_set)
        or not set(retired_vc_digests).issubset(retired_backing_set)
    ):
        return None

    within = CanonicalDuration(microseconds=DEFAULT_EXPIRING_WITHIN_MICROSECONDS)
    admitted_kinds = _admitted_kinds(rule)
    basis_kinds: set[str] = set(summary.get("b", ()))
    provenance_grades: set[str] = set(summary.get("p", ()))
    epistemic_grades: set[str] = set(summary.get("e", ()))
    lower_us: int | None = stored["lower_us"]
    upper_us: int | None = stored["upper_us"]
    max_support_expiry_us: int | None = stored["max_support_expiry_us"]
    retired_freshness_map = {
        cap_d: (obs_us, exp_us, lead_us)
        for cap_d, obs_us, exp_us, lead_us in attachment_change.retired_freshness
    }

    add_reads: set[str] = set()
    remove_reads: set[str] = set()
    add_citations: list[tuple[Any, ...]] = []
    remove_citation_ids: list[str] = []
    add_unavailable: list[tuple[str, str]] = []
    remove_unavailable_ids: list[str] = []
    add_capture_bodies: list[tuple[str, str, tuple[int, ...] | None]] = []
    remove_capture_digests: list[str] = []
    add_freshness: list[_FreshnessRow] = []
    remove_freshness_captures: list[str] = []

    store = context.body_store()

    # 1. Apply retired attachment(s) in O(1) if safe without losing boundary accuracy.
    for att_path, prev_att, ret_law in retired_with_law:
        for vc in ret_law.verdict_captures:
            if vc.upstream_provenance:
                return None
            ret_boundaries: set[datetime] = {vc.observed_at}
            if vc.source_effective_until is not None:
                ret_boundaries.add(vc.source_effective_until)
            is_admitted = vc.admission in admitted_kinds
            ret_us: set[int | None] = {utc_microseconds(b) for b in ret_boundaries}
            if has_freshness:
                # Every Capture (admitted or non-admitted) contributes observed_at + horizon
                # to ``_record_verdict_time_boundaries``.
                assert rule.max_evidence_age is not None
                ret_us.add(
                    utc_microseconds(
                        vc.observed_at + timedelta(microseconds=rule.max_evidence_age.microseconds)
                    )
                )
                if is_admitted:
                    fresh_entry = retired_freshness_map.get(vc.capture_digest)
                    if fresh_entry is None:
                        return None
                    _f_obs_us, f_exp_us, f_lead_us = fresh_entry
                    if max_support_expiry_us is not None and f_exp_us == max_support_expiry_us:
                        return None
                    ret_us.add(f_exp_us)
                    if f_lead_us > at_us:
                        ret_us.add(f_lead_us)
                    remove_freshness_captures.append(vc.capture_digest)
            if (lower_us is not None and lower_us in ret_us) or (
                upper_us is not None and upper_us in ret_us
            ):
                return None
            was_avail = _current_replay_available(
                instance, vc.capture_digest, readers={}, store=store
            )
            was_current = _capture_current(
                vc.model_copy(update={"current_replay_available": was_avail}),
                rule=rule,
                evaluation_time=at,
            )
            if was_current:
                if is_admitted and (
                    len(basis_kinds) != 1
                    or len(provenance_grades) != 1
                    or len(epistemic_grades) != 1
                ):
                    return None
                dom_pair = domain_counts.get(vc.control_domain)
                if dom_pair is None:
                    return None
                dom_pair[1] -= 1
                if is_admitted:
                    dom_pair[0] -= 1
                if dom_pair[0] < 0 or dom_pair[1] < 0:
                    return None
                if dom_pair[1] == 0:
                    del domain_counts[vc.control_domain]
        remove_reads.add(f"path:{att_path}")
        for cap_d in prev_att.backing.capture_digests:
            remove_reads.add(f"backing:{cap_d}")
        for vc in ret_law.verdict_captures:
            remove_reads.add(f"capture:{vc.capture_digest}")
            remove_capture_digests.append(vc.capture_digest)
        for cit in prev_att.backing.citations:
            remove_citation_ids.append(cit.citation_id)
            remove_unavailable_ids.append(cit.citation_id)

    # 2. Apply added attachment(s) incrementally (O(1) per added citation/capture).
    if added_with_law:
        try:
            lineage_note, excluded_predecessor = _claim_predecessor_citation_filter(
                instance,
                claim=claim,
                coordinate=coordinate,
                history_reader=history_reader,
            )
        except Exception:  # noqa: BLE001 - fall back to full path for identical error handling
            return None
        claim_set_arguments: tuple[tuple[str, object], ...] | None = (
            None
            if stored["set_args_json"] is None
            else tuple(sorted(json.loads(str(stored["set_args_json"])).items()))
        )
        added_vcs_with_avail: list[Any] = []
        added_effective_captures: set[str] = set()
        for att_path, att, add_law in added_with_law:
            add_reads.add(f"path:{att_path}")
            for cap_d in att.backing.capture_digests:
                add_reads.add(f"backing:{cap_d}")
            for vc in add_law.verdict_captures:
                if vc.upstream_provenance:
                    return None
                used: dict[str, Any] = {}
                available = _current_replay_available(
                    instance,
                    vc.capture_digest,
                    readers={},
                    store=store,
                    bodies=used,
                )
                if _UNKNOWN_BODIES in used:
                    return None
                add_reads.add(f"capture:{vc.capture_digest}")
                for body_d, found_ident in sorted(used.items()):
                    add_capture_bodies.append((body_d, vc.capture_digest, found_ident))
                added_vcs_with_avail.append(
                    vc.model_copy(update={"current_replay_available": available})
                )
                if vc.capture_digest not in excluded_predecessor:
                    added_effective_captures.add(vc.capture_digest)

        added_reobs_reading = (
            reobservations_at(
                instance,
                coordinate=coordinate,
                claim=claim,
                captures=added_vcs_with_avail,
                at=at,
            )
            if (has_reobs and added_vcs_with_avail)
            else ReobservationReading()
        )
        added_reobs = added_reobs_reading.evidence
        added_boundaries: set[datetime] = set(added_reobs_reading.boundaries)
        _record_verdict_time_boundaries(
            added_boundaries,
            rule=rule,
            claim=claim,
            captures=tuple(added_vcs_with_avail),
            attestations=(),
            reobservations=added_reobs,
        )

        for vc in added_vcs_with_avail:
            is_admitted = vc.admission in admitted_kinds
            is_current = _capture_current(
                vc, rule=rule, evaluation_time=at, reobservations=added_reobs
            )
            if is_admitted and has_freshness:
                exp_item = _expiration(
                    vc, rule=rule, reobservations=added_reobs, evaluation_time=at
                )
                fresh_row = _freshness_row_from_expiration(exp_item, within=within)
                add_freshness.append(fresh_row)
                f_exp_us, f_lead_us = fresh_row[2], fresh_row[3]
                if f_lead_us > at_us:
                    added_boundaries.add(exp_item.expires_at - _expiring_lead(exp_item, within))
                if f_exp_us > at_us and (
                    max_support_expiry_us is None or f_exp_us > max_support_expiry_us
                ):
                    max_support_expiry_us = f_exp_us
            if is_current:
                dom_pair = domain_counts.get(vc.control_domain)
                if dom_pair is None:
                    if len(domain_counts) >= _MAX_SUMMARY_DOMAINS:
                        return None
                    domain_counts[vc.control_domain] = [1 if is_admitted else 0, 1]
                else:
                    dom_pair[1] += 1
                    if is_admitted:
                        dom_pair[0] += 1
                if is_admitted:
                    basis_kinds.add(vc.basis_kind)
                    provenance_grades.add(vc.provenance_grade)
                    epistemic_grades.add(vc.epistemic_grade)

        add_lower, add_upper = invariance_interval(added_boundaries, evaluation_time=at)
        add_lower_us = utc_microseconds(add_lower)
        add_upper_us = utc_microseconds(add_upper)
        if add_lower_us is not None and (lower_us is None or add_lower_us > lower_us):
            lower_us = add_lower_us
        if add_upper_us is not None and (upper_us is None or add_upper_us < upper_us):
            upper_us = add_upper_us

        def _get_set_args() -> tuple[tuple[str, object], ...] | None:
            return claim_set_arguments

        for _att_path, att, _add_law in added_with_law:
            for cit in att.backing.citations:
                try:
                    commitment, missing = _citation_commitment_for_use(
                        claim,
                        citation_id=cit.citation_id,
                        cap_digest=cit.capture_digest,
                        citation_role=cit.role,
                        effective_captures=added_effective_captures,
                        lineage_note=lineage_note,
                        store=store,
                        get_set_arguments=_get_set_args,
                    )
                except Exception:  # noqa: BLE001 - fall back to full path for identical error handling
                    return None
                if commitment is not None:
                    add_citations.append(_citation_row(identity, commitment))
                elif missing is not None:
                    add_unavailable.append((missing.citation_id, missing.capture_digest))

    total_current = sum(cur for _sup, cur in domain_counts.values())
    supporting_components = sum(1 for sup, _cur in domain_counts.values() if sup > 0)
    if (
        not domain_counts
        or len(domain_counts) > _MAX_SUMMARY_DOMAINS
        or total_current < 1
        or supporting_components < max(1, rule.minimum_supporting_control_domains)
    ):
        return None

    sorted_basis = tuple(sorted(basis_kinds))
    sorted_prov = tuple(sorted(provenance_grades))
    sorted_epist = tuple(sorted(epistemic_grades))
    new_verdict_json = _encode_verdict_summary_fields(
        statement_digest=str(summary["s"]),
        rule_digest=str(summary["r"]),
        verdict="supported",
        currency="current",
        basis_kinds=sorted_basis,
        authority_basis=(),
        provenance_grades=sorted_prov,
        epistemic_grades=sorted_epist,
        refusal_codes=tuple(summary.get("rc", ())),
        contradicting_count=0,
        unsure_count=0,
        supporting_components=supporting_components,
        domain_counts={dom: (pair[0], pair[1]) for dom, pair in domain_counts.items()},
        has_freshness=has_freshness,
    )
    new_summary = _summary_to_verdict(
        {
            "s": summary["s"],
            "r": summary["r"],
            "v": "supported",
            "c": "current",
            "b": sorted_basis,
            "p": sorted_prov,
            "e": sorted_epist,
            "rc": tuple(summary.get("rc", ())),
        },
        evaluation_time=at,
    )

    row = dict(stored)
    row["verdict_json"] = new_verdict_json
    row["verdict"] = "supported"
    row["currency"] = "current"
    row["cardinality"] = claim_type.cardinality
    row["status"] = (
        _many_claim_status(claim_type, new_summary) if claim_type.cardinality == "many" else None
    )
    row["visible"] = 1
    row["max_support_expiry_us"] = max_support_expiry_us
    row["lower_us"] = lower_us
    row["upper_us"] = upper_us
    row["error_code"] = None
    row["error_detail"] = None
    row["citation_error"] = None

    new_reobs_sync = (
        (positions.reobs, at_us)
        if positions is not None and (has_freshness or positions.reobs > 0)
        else None
    )
    remove_reads.difference_update(add_reads)
    patch = _IncrementalPatch(
        add_reads=tuple(sorted(add_reads)),
        remove_reads=tuple(sorted(remove_reads)),
        add_citations=tuple(add_citations),
        remove_citation_ids=tuple(sorted(set(remove_citation_ids))),
        add_unavailable=tuple(add_unavailable),
        remove_unavailable_ids=tuple(sorted(set(remove_unavailable_ids))),
        add_capture_bodies=tuple(add_capture_bodies),
        remove_capture_digests=tuple(sorted(set(remove_capture_digests))),
        add_freshness=tuple(add_freshness),
        remove_freshness_captures=tuple(sorted(set(remove_freshness_captures))),
    )
    return _Facts(
        claim=claim,
        row=row,
        reads=frozenset(),
        capture_bodies={},
        citations=(),
        unavailable_citations=(),
        verdict=new_summary,
        reobs_sync=new_reobs_sync,
        incremental_patch=patch,
    )


def _try_incremental_revision_facts(
    instance: Any,
    context: ClaimVerdictReadContext,
    claim: ClaimArtifact,
    *,
    at: datetime,
    stored: Mapping[str, Any] | None,
    revision_state: _RevisionState,
    door_captures: Iterable[str] = (),
    history_reader: Any = None,
    new_capture_attestations: Mapping[str, tuple[str, ...]] | None = None,
) -> _Facts | None:
    """Apply an O(1) incremental revision delta onto a healthy stored Claim fact row.

    For a direct revision (``predecessor_digest == stored['artifact_digest']``) of a
    healthy ``revision_evidence == 'accumulate'`` horizon-free Claim without live
    attachments, evaluates ONLY the newly added backing Capture(s) and citation(s) and
    extends ``claim_lineage`` by the single new artifact digest — avoiding O(H)
    ``body_identity`` stats, O(H) citation scans, and O(H) predecessor walks. Falls
    back cleanly to full ``_claim_facts`` whenever any invariant requires full derivation.
    """

    from cruxible_client.contracts.claim_types import claim_type_digest, claim_type_path
    from cruxible_client.contracts.claim_verdicts import _admitted_kinds, _capture_current
    from cruxible_client.contracts.claims import (
        _statement_with_claim_type_digest,
        claim_statement_digest,
    )
    from cruxible_core.evidence.claim_reobservations import (
        ReobservationReader,
        ReobservationReading,
        reobservations_at,
    )
    from cruxible_core.runtime.instance import PlaybillInstance
    from cruxible_core.service.claims.verdict_memo import invariance_interval
    from cruxible_core.service.discovery.next import (
        MAX_DEPENDENCY_LINEAGE_NODES,
        _citation_commitment_for_use,
        _claim_set_arguments,
        _historical_claim_artifact,
    )
    from cruxible_core.service.evidence.evidence import (
        _UNKNOWN_BODIES,
        _current_replay_available,
        _record_verdict_time_boundaries,
        _referent_digests,
        _reproduced_claim_adjudication_rule,
    )

    if not isinstance(instance, PlaybillInstance) or stored is None:
        return None
    if claim.lifecycle.state != "live" or stored["lifecycle"] != "live":
        return None
    if revision_state.has_unavailable:
        return None
    if claim.lifecycle.predecessor_digest != stored["artifact_digest"]:
        return None
    digest = claim_artifact_digest(claim).tagged
    if digest == stored["artifact_digest"]:
        return None
    if (
        stored["error_code"] is not None
        or stored["citation_error"] is not None
        or stored["visible"] != 1
        or stored["verdict_json"] is None
        or stored["verdict"] != "supported"
        or stored["currency"] != "current"
        or stored["lineage_complete"] != 1
    ):
        return None
    at_us = utc_microseconds(at)
    if at_us is None or not _holds_at(stored, at_us):
        return None

    statement = claim.statement
    object_path = (
        statement.object.address.artifact_path
        if isinstance(statement.object, SubjectClaimObject)
        else None
    )
    if (
        statement.predicate != stored["predicate"]
        or statement.subject.artifact_path != stored["subject_path"]
        or statement.qualifier != stored["qualifier"]
        or object_path != stored["object_path"]
        or statement.effective_from is not None
        or statement.effective_until is not None
    ):
        return None

    prev_lineage_count = int(stored.get("lineage_count") or 0)
    if not (1 <= prev_lineage_count <= MAX_DEPENDENCY_LINEAGE_NODES):
        return None

    summary = json.loads(str(stored["verdict_json"]))
    dc_raw = summary.get("dc")
    if (
        summary.get("fmt") != _VERDICT_SUMMARY_FORMAT
        or summary.get("v") != "supported"
        or summary.get("c") != "current"
        or summary.get("co")
        or summary.get("un")
        or summary.get("a")
        or summary.get("rc")
        or summary.get("fe")
        or not isinstance(dc_raw, dict)
        or not (1 <= len(dc_raw) <= _MAX_SUMMARY_DOMAINS)
    ):
        return None
    domain_counts: dict[str, list[int]] = {}
    for dom, counts in dc_raw.items():
        if (
            not isinstance(dom, str)
            or not isinstance(counts, list)
            or len(counts) != 2
            or not isinstance(counts[0], int)
            or not isinstance(counts[1], int)
            or counts[0] < 0
            or counts[1] < 1
            or counts[0] > counts[1]
        ):
            return None
        domain_counts[dom] = [counts[0], counts[1]]

    identity = claim.identity.qualified
    path = claim_path(claim.identity.name)
    coordinate = context.coordinate
    type_path = claim_type_path(statement.predicate)
    try:
        claim_type = context.claim_type(type_path)
        type_digest = claim_type_digest(claim_type).tagged
        if stored["claim_type_digest"] != type_digest:
            return None
        if claim_type.revision_evidence != "accumulate":
            return None
        history = context.history()
        law_evidence = history.law_evidence.get(path)
        if law_evidence is None:
            return None
        rule = _reproduced_claim_adjudication_rule(
            claim_type=claim_type,
            evidence_digest=law_evidence.adjudication_rule_digest,
            history=history,
            law_digest=law_evidence.law_digest,
        )
    except CruxibleError:
        return None

    if rule.max_evidence_age is not None:
        return None
    if law_evidence.adjudication_rule_digest != _restore_sha256(str(summary["r"])):
        return None
    if (
        law_evidence.verdict_result is not None
        and law_evidence.verdict_result.freshness_expirations
    ):
        return None
    if rule.shell_sensitive:
        try:
            subj_d, obj_d = _referent_digests(context.tree, claim)
        except CruxibleError:
            return None
        if (
            claim.backing.referent_context.subject_content_digest != subj_d
            or claim.backing.referent_context.object_content_digest != obj_d
        ):
            return None

    reobs_reader = ReobservationReader.of(instance)
    has_reobs = bool(reobs_reader.sequence(claim.identity.name) or reobs_reader.content_observed())
    positions = current_positions()
    if has_reobs and (
        positions is None
        or revision_state.reobs_sync is None
        or revision_state.reobs_sync[0] != positions.reobs
        or at_us < revision_state.reobs_sync[1]
    ):
        return None

    door_reads, _account_captures = _door_reads(
        instance,
        context,
        claim,
        door_captures=door_captures,
        stored=stored,
        digest=digest,
        new_capture_attestations=new_capture_attestations,
    )
    if door_reads:
        return None

    predecessor = _historical_claim_artifact(
        instance,
        coordinate=coordinate,
        identity=identity,
        digest=str(stored["artifact_digest"]),
        history_reader=history_reader,
    )
    if predecessor is None:
        return None
    prev_sm = predecessor.backing.source_mappings
    curr_sm = claim.backing.source_mappings
    if (
        predecessor.statement.effective_from is not None
        or predecessor.statement.effective_until is not None
        or statement.role != predecessor.statement.role
        or statement.subject != predecessor.statement.subject
        or claim_polarity(statement) != claim_polarity(predecessor.statement)
        or (rule.origin_replay_exempt and curr_sm != prev_sm)
        or len(curr_sm) < len(prev_sm)
        or (curr_sm[: len(prev_sm)] != prev_sm and not set(prev_sm).issubset(curr_sm))
        or claim.backing.reducer_digest != predecessor.backing.reducer_digest
        or claim.backing.input_claim_digests != predecessor.backing.input_claim_digests
        or claim.backing.procedure_evidence != predecessor.backing.procedure_evidence
        or claim.backing.attestation_digests != predecessor.backing.attestation_digests
        or bool(law_evidence.verified_attestations)
        or claim.pins != predecessor.pins
        or (bool(stored.get("is_key")) and predecessor.lifecycle.predecessor_digest is None)
    ):
        return None

    prev_caps = set(predecessor.backing.capture_digests)
    curr_caps = set(claim.backing.capture_digests)
    if not prev_caps.issubset(curr_caps):
        return None
    added_caps = curr_caps - prev_caps
    if not (1 <= len(added_caps) <= 4):
        return None
    prev_current_total = sum(cur for _sup, cur in domain_counts.values())
    if len(law_evidence.verdict_captures) != len(curr_caps) or prev_current_total != len(prev_caps):
        return None
    added_vcs = [vc for vc in law_evidence.verdict_captures if vc.capture_digest in added_caps]
    if len(added_vcs) != len(added_caps) or any(vc.upstream_provenance for vc in added_vcs):
        return None

    with instance.bind_accepted_projection(coordinate) as projection:
        proj_conn = projection.typed.connection
        if projection.typed.claim_attestations(identity, digest):
            return None
        if projection.typed.claim_attestations(identity, str(stored["artifact_digest"])):
            return None
        if (
            proj_conn.execute(
                "SELECT 1 FROM claim_evidence WHERE claim_identity=? AND lifecycle='live' LIMIT 1",
                (identity,),
            ).fetchone()
            is not None
        ):
            return None

    statement_changed = statement != _statement_with_claim_type_digest(
        predecessor.statement, statement.claim_type_digest
    )
    prev_cit_refs = claim_citation_references(predecessor)
    prev_cit_ids = {ref.citation_id for ref in prev_cit_refs}
    curr_cit_refs = claim_citation_references(claim)
    curr_cit_ids = {ref.citation_id for ref in curr_cit_refs}
    if not prev_cit_ids.issubset(curr_cit_ids):
        return None
    added_cit_refs = [ref for ref in curr_cit_refs if ref.citation_id not in prev_cit_ids]
    if any(ref.capture_digest not in added_caps for ref in added_cit_refs):
        return None

    remove_citation_ids: list[str] = []
    if statement_changed:
        if (
            revision_state.has_more_citations
            or any(ref.capture_digest not in prev_caps for ref in prev_cit_refs)
            or any(sec is not None for _cid, sec, _sid in revision_state.existing_citations)
        ):
            return None
        remove_citation_ids = [cid for cid, _sec, _sid in revision_state.existing_citations]
    elif predecessor.lifecycle.predecessor_digest is not None:
        # When the statement is unchanged, excluded_predecessor drops to empty; only
        # reuse existing citations unchanged if predecessor itself had no excluded
        # predecessor captures (i.e., grandparent resolved with the same statement).
        grandparent = _historical_claim_artifact(
            instance,
            coordinate=coordinate,
            identity=identity,
            digest=predecessor.lifecycle.predecessor_digest,
            history_reader=history_reader,
        )
        if grandparent is None or predecessor.statement != _statement_with_claim_type_digest(
            grandparent.statement, predecessor.statement.claim_type_digest
        ):
            return None

    try:
        restated = _claim_set_arguments(claim, claim_type)
    except CruxibleError:
        return None
    set_args_json = None if restated is None else _json(restated)
    claim_set_arguments = None if restated is None else tuple(sorted(restated.items()))

    store = context.body_store()
    add_reads: set[str] = {f"backing:{cap_d}" for cap_d in added_caps} | {
        f"attestations:{identity}|{digest}"
    }
    remove_reads = (f"attestations:{identity}|{stored['artifact_digest']}",)
    add_capture_bodies: list[tuple[str, str, tuple[int, ...] | None]] = []
    added_vcs_with_avail: list[Any] = []
    for vc in added_vcs:
        used: dict[str, Any] = {}
        available = _current_replay_available(
            instance,
            vc.capture_digest,
            readers={},
            store=store,
            bodies=used,
        )
        if not available or _UNKNOWN_BODIES in used:
            return None
        add_reads.add(f"capture:{vc.capture_digest}")
        for body_d, found_ident in sorted(used.items()):
            add_capture_bodies.append((body_d, vc.capture_digest, found_ident))
        added_vcs_with_avail.append(vc.model_copy(update={"current_replay_available": available}))

    added_reobs_reading = (
        reobservations_at(
            instance,
            coordinate=coordinate,
            claim=claim,
            captures=added_vcs_with_avail,
            at=at,
        )
        if has_reobs
        else ReobservationReading()
    )
    added_reobs = added_reobs_reading.evidence
    added_boundaries: set[datetime] = set(added_reobs_reading.boundaries)
    _record_verdict_time_boundaries(
        added_boundaries,
        rule=rule,
        claim=claim,
        captures=tuple(added_vcs_with_avail),
        attestations=(),
        reobservations=added_reobs,
    )

    admitted_kinds = _admitted_kinds(rule)
    basis_kinds: set[str] = set(summary.get("b", ()))
    provenance_grades: set[str] = set(summary.get("p", ()))
    epistemic_grades: set[str] = set(summary.get("e", ()))
    for vc in added_vcs_with_avail:
        if not _capture_current(vc, rule=rule, evaluation_time=at, reobservations=added_reobs):
            return None
        is_admitted = vc.admission in admitted_kinds
        dom_pair = domain_counts.get(vc.control_domain)
        if dom_pair is None:
            if len(domain_counts) >= _MAX_SUMMARY_DOMAINS:
                return None
            domain_counts[vc.control_domain] = [1 if is_admitted else 0, 1]
        else:
            dom_pair[1] += 1
            if is_admitted:
                dom_pair[0] += 1
        if is_admitted:
            basis_kinds.add(vc.basis_kind)
            provenance_grades.add(vc.provenance_grade)
            epistemic_grades.add(vc.epistemic_grade)

    supporting_components = sum(1 for sup, _cur in domain_counts.values() if sup > 0)
    if supporting_components < max(1, rule.minimum_supporting_control_domains):
        return None

    lower_us: int | None = stored["lower_us"]
    upper_us: int | None = stored["upper_us"]
    add_lower, add_upper = invariance_interval(added_boundaries, evaluation_time=at)
    add_lower_us = utc_microseconds(add_lower)
    add_upper_us = utc_microseconds(add_upper)
    if add_lower_us is not None and (lower_us is None or add_lower_us > lower_us):
        lower_us = add_lower_us
    if add_upper_us is not None and (upper_us is None or add_upper_us < upper_us):
        upper_us = add_upper_us

    def _get_set_args() -> tuple[tuple[str, object], ...] | None:
        return claim_set_arguments

    add_citations: list[tuple[Any, ...]] = []
    add_unavailable: list[tuple[str, str]] = []
    for ref in added_cit_refs:
        try:
            commitment, missing = _citation_commitment_for_use(
                claim,
                citation_id=ref.citation_id,
                cap_digest=ref.capture_digest,
                citation_role=getattr(ref, "role", None),
                effective_captures=added_caps,
                lineage_note=None,
                store=store,
                get_set_arguments=_get_set_args,
            )
        except Exception:  # noqa: BLE001 - fall back to full path for identical error handling
            return None
        if commitment is not None:
            add_citations.append(_citation_row(identity, commitment))
        elif missing is not None:
            add_unavailable.append((missing.citation_id, missing.capture_digest))

    new_statement_digest = claim_statement_digest(statement).tagged
    sorted_basis = tuple(sorted(basis_kinds))
    sorted_prov = tuple(sorted(provenance_grades))
    sorted_epist = tuple(sorted(epistemic_grades))
    supporting_total = sum(sup for sup, _cur in domain_counts.values())
    law_verdict = law_evidence.verdict_result
    if law_verdict is not None and (
        law_verdict.verdict != "supported"
        or law_verdict.currency != "current"
        or law_verdict.basis_kinds != sorted_basis
        or law_verdict.authority_basis != ()
        or law_verdict.provenance_grades != sorted_prov
        or law_verdict.epistemic_grades != sorted_epist
        or law_verdict.refusal_codes != ()
        or len(law_verdict.control_components) != supporting_components
        or len(law_verdict.supporting_evidence_digests) != supporting_total
        or law_verdict.contradicting_evidence_digests != ()
        or law_verdict.unsure_evidence_digests != ()
    ):
        return None
    new_verdict_json = _encode_verdict_summary_fields(
        statement_digest=new_statement_digest,
        rule_digest=law_evidence.adjudication_rule_digest,
        verdict="supported",
        currency="current",
        basis_kinds=sorted_basis,
        authority_basis=(),
        provenance_grades=sorted_prov,
        epistemic_grades=sorted_epist,
        refusal_codes=(),
        contradicting_count=0,
        unsure_count=0,
        supporting_components=supporting_components,
        domain_counts={dom: (pair[0], pair[1]) for dom, pair in domain_counts.items()},
        has_freshness=False,
    )
    new_summary = _summary_to_verdict(
        {
            "s": _strip_sha256(new_statement_digest),
            "r": _strip_sha256(law_evidence.adjudication_rule_digest),
            "v": "supported",
            "c": "current",
            "b": sorted_basis,
            "p": sorted_prov,
            "e": sorted_epist,
            "rc": (),
        },
        evaluation_time=at,
    )

    row = dict(stored)
    row["artifact_digest"] = digest
    row["lineage_digests"] = None
    row["lineage_count"] = prev_lineage_count + 1
    row["lineage_complete"] = 1
    row["verdict_json"] = new_verdict_json
    row["verdict"] = "supported"
    row["currency"] = "current"
    row["cardinality"] = claim_type.cardinality
    row["status"] = (
        _many_claim_status(claim_type, new_summary) if claim_type.cardinality == "many" else None
    )
    row["visible"] = 1
    row["max_support_expiry_us"] = None
    row["set_args_json"] = set_args_json
    row["lower_us"] = lower_us
    row["upper_us"] = upper_us
    row["error_code"] = None
    row["error_detail"] = None
    row["citation_error"] = None

    new_reobs_sync = (
        (positions.reobs, at_us) if positions is not None and positions.reobs > 0 else None
    )
    patch = _IncrementalPatch(
        add_reads=tuple(sorted(add_reads)),
        remove_reads=remove_reads,
        add_citations=tuple(add_citations),
        remove_citation_ids=tuple(sorted(set(remove_citation_ids))),
        add_unavailable=tuple(add_unavailable),
        add_capture_bodies=tuple(add_capture_bodies),
        add_lineage_digests=(digest,),
        update_artifact_and_set_args=True,
    )
    return _Facts(
        claim=claim,
        row=row,
        reads=frozenset(),
        capture_bodies={},
        citations=(),
        unavailable_citations=(),
        verdict=new_summary,
        reobs_sync=new_reobs_sync,
        incremental_patch=patch,
        lineage_extended_digest=digest,
    )


def _claim_facts(
    instance: Any,
    context: ClaimVerdictReadContext,
    claim: ClaimArtifact,
    *,
    at: datetime,
    stored: Mapping[str, Any] | None,
    claim_types: dict[str, Any],
    door_captures: Iterable[str] = (),
    strict: bool = False,
    history_reader: Any = None,
    new_capture_attestations: Mapping[str, tuple[str, ...]] | None = None,
    attachment_change: _AttachmentChange | None = None,
    attachment_changed: bool = False,
    revision_state: _RevisionState | None = None,
    examined_door_only: bool = False,
    prev_generation: int | None = None,
    prev_evaluated_at: datetime | None = None,
) -> _Facts:
    """Derive one Claim's facts at ``at``, recording every read they made.

    ``stored`` is the Claim's previous row: an unchanged artifact keeps its
    lineage, which reads only immutable history. ``door_captures`` are the
    Captures this Claim's new-capture door events cite: with its accepted
    new-capture attestations and its lineage's admission accounts, they are
    read for the door's rows, so their bodies are this Claim's reads too.
    ``strict`` raises the first error instead of recording it, as a read
    refusing like the fold does.
    """

    if examined_door_only and not strict and stored is not None:
        at_us_fast = utc_microseconds(at)
        if (
            stored["lifecycle"] == claim.lifecycle.state
            and stored["artifact_digest"] == claim_artifact_digest(claim).tagged
            and stored["error_code"] is None
            and stored["citation_error"] is None
            and at_us_fast is not None
            and _holds_at(stored, at_us_fast)
        ):
            return _Facts(
                claim=claim,
                row=dict(stored),
                reads=frozenset(),
                capture_bodies={},
                citations=(),
                unavailable_citations=(),
                verdict=(
                    None
                    if stored["verdict_json"] is None
                    else decode_verdict(str(stored["verdict_json"]), evaluation_time=at)
                ),
                reobs_sync=None,
                incremental_patch=_IncrementalPatch(skip_fact_update=True),
            )

    if revision_state is not None and not strict:
        incremental_rev = _try_incremental_revision_facts(
            instance,
            context,
            claim,
            at=at,
            stored=stored,
            revision_state=revision_state,
            door_captures=door_captures,
            history_reader=history_reader,
            new_capture_attestations=new_capture_attestations,
        )
        if incremental_rev is not None:
            return incremental_rev

    if attachment_change is not None and not strict:
        incremental = _try_incremental_attachment_facts(
            instance,
            context,
            claim,
            at=at,
            stored=stored,
            attachment_change=attachment_change,
            prev_generation=prev_generation,
            prev_evaluated_at=prev_evaluated_at,
            door_captures=door_captures,
            history_reader=history_reader,
            new_capture_attestations=new_capture_attestations,
        )
        if incremental is not None:
            return incremental

    from cruxible_client.contracts.claim_types import claim_type_digest, claim_type_path
    from cruxible_core.service.authoring.projection_sync import PROJECTION_VISIBILITY_POLICY
    from cruxible_core.service.claims.verdict_memo import invariance_interval
    from cruxible_core.service.discovery.next import (
        MAX_DEPENDENCY_LINEAGE_NODES,
        _bounded_claim_lineages,
        _claim_set_arguments,
        _claim_type_at,
        claim_citation_commitments,
    )
    from cruxible_core.service.evidence.evidence import service_evaluate_playbill_claim_verdict

    statement = claim.statement
    identity = claim.identity.qualified
    path = claim_path(claim.identity.name)
    type_path = claim_type_path(statement.predicate)
    subject_path = statement.subject.artifact_path
    object_path = (
        statement.object.address.artifact_path
        if isinstance(statement.object, SubjectClaimObject)
        else None
    )
    from cruxible_core.runtime.instance import PlaybillInstance

    digest = claim_artifact_digest(claim).tagged
    coordinate = context.coordinate
    backing_captures: set[str] = set(claim.backing.capture_digests)
    if isinstance(instance, PlaybillInstance):
        with instance.bind_accepted_projection(coordinate) as projection:
            backing_captures.update(
                str(row[0])
                for row in projection.typed.connection.execute(
                    "SELECT DISTINCT capture_digest FROM citation_uses "
                    "WHERE owner_kind='Claim' AND owner_key=?",
                    (identity,),
                )
            )
    reads = {
        f"path:{path}",
        f"law:{path}",
        f"attachments:{identity}",
        f"path:{type_path}",
        f"path:{subject_path}",
        f"reobserved:{claim.identity.name}",
        # Every Capture the Claim cites, consulted or not: a landing of one
        # reaches the Claim even when its availability was never read.
        *(f"backing:{capture}" for capture in backing_captures),
    }
    if object_path is not None:
        reads.add(f"path:{object_path}")
    is_key, kind_path = _key_part(context.tree, subject_path, statement.predicate)
    if kind_path is not None:
        reads.add(f"path:{kind_path}")
    door_reads, account_captures = _door_reads(
        instance,
        context,
        claim,
        door_captures=door_captures,
        stored=stored,
        digest=digest,
        new_capture_attestations=new_capture_attestations,
        recompute_accounts=attachment_changed or attachment_change is not None,
    )
    reads.update(f"capture:{capture}" for capture in door_reads)
    errors: list[tuple[str, str]] = []
    raised: list[BaseException] = []
    boundaries: set[datetime] = set()
    verdict: ClaimVerdictResult | None = None
    claim_type_obj: Any = None
    type_digest: str | None = None
    type_cardinality: str | None = None
    recording = context.record()
    try:
        try:
            claim_type_obj = context.claim_type(type_path)
            type_digest = claim_type_digest(claim_type_obj).tagged
            type_cardinality = claim_type_obj.cardinality
        except CruxibleError:
            claim_type_obj = None
            type_digest = None
            type_cardinality = None
        verdict = service_evaluate_playbill_claim_verdict(
            instance,
            claim_identity=identity,
            evaluation_time=at,
            at=AcceptedCoordinate.from_internal(coordinate),
            time_boundaries=boundaries,
            read_context=context,
        ).verdict
    except CruxibleError as exc:
        errors.append((_error_code(exc), str(exc)))
        raised.append(exc)
    finally:
        context.stop()
    if strict and raised:
        raise raised[0]
    reads.update(_read_key(read) for read in recording.keys())
    if verdict is not None and verdict.freshness_expirations:
        # A current Claim is not derived again on each observation of its
        # content: its facts hold until its expiry nears next's lead, when it
        # is derived again and reads every observation recorded by then. The
        # lead is the one evidence_expiring itself uses (clamped to a quarter
        # of the horizon), so the row never starts from facts that predate an
        # observation recorded before it.
        from cruxible_core.service.discovery.next import (
            DEFAULT_EXPIRING_WITHIN_MICROSECONDS,
            _expiring_lead,
        )

        within = CanonicalDuration(microseconds=DEFAULT_EXPIRING_WITHIN_MICROSECONDS)
        boundaries.update(
            start
            for item in verdict.freshness_expirations
            if (start := item.expires_at - _expiring_lead(item, within)) > at
        )
        # A verdict that read freshness reads every observation of the keys
        # it depends on (its contents, its row, its enumeration). Only a Claim
        # whose stored verdict an observation can change keeps the edge: one
        # not supported-and-current (a current one is re-derived at its lead
        # boundary). So an observation reaches exactly the stale readers, by
        # index, never filtering the current population (review 2b F-007).
        if verdict.verdict != "supported" or verdict.currency != "current":
            reads.update(
                f"observed:{key.contract_digest}|{key.observed_content_digest}"
                for key in recording.reobservation_keys.get(claim.identity.name, ())
                if key.observed_content_digest  # a row its maps now disagree on reads none
            )
            # A repeated observation of a set holding them reaches this Claim
            # by the set alone (review 2c #6): no expansion of its members.
            reads.update(
                f"observedset:{digest}"
                for digest in recording.reobservation_sets.get(claim.identity.name, ())
            )
    lower, upper = (
        invariance_interval(boundaries, evaluation_time=at) if verdict is not None else (None, None)
    )
    visible: int | None = None
    if verdict is not None:
        reported = reported_claim_verdict(verdict)
        visible = int(
            context.tree.get(subject_path) is not None
            and reported in PROJECTION_VISIBILITY_POLICY.visible_verdicts
            and verdict.currency in PROJECTION_VISIBILITY_POLICY.visible_currency
        )
    lineage_digests: str | None = None
    lineage_complete: int | None = None
    lineage_extended_digest: str | None = None
    lineage_count: int | None = None
    if (
        stored is not None
        and stored["artifact_digest"] == digest
        and stored["lineage_complete"] is not None
        and int(stored.get("lineage_count") or 0) > 0
    ):
        lineage_digests = stored["lineage_digests"]
        lineage_complete = stored["lineage_complete"]
        lineage_count = int(stored["lineage_count"])
    elif (
        stored is not None
        and stored["lineage_complete"] == 1
        and claim.lifecycle.predecessor_digest == stored["artifact_digest"]
        and digest != stored["artifact_digest"]
    ):
        prev_count = int(stored.get("lineage_count") or 0)
        if 1 <= prev_count <= MAX_DEPENDENCY_LINEAGE_NODES:
            lineage_complete = 1
            lineage_extended_digest = digest
            lineage_count = prev_count + 1
    if lineage_complete is None:
        try:
            lineages, incomplete = _bounded_claim_lineages(
                instance,
                coordinate=coordinate,
                current_claims={path: claim},
                history_reader=history_reader,
            )
            lineage_list = sorted(set(lineages[path]))
            lineage_digests = _json(lineage_list)
            lineage_complete = int(path not in incomplete)
            lineage_count = len(lineage_list)
        except CruxibleError as exc:
            errors.append((_error_code(exc), str(exc)))
            raised.append(exc)
    set_args_json: str | None = None
    restated: Mapping[str, object] | None = None
    set_args_ok = False
    try:
        restated = _claim_set_arguments(
            claim, _claim_type_at(instance, coordinate.git_oid, statement.predicate, claim_types)
        )
        set_args_json = None if restated is None else _json(restated)
        set_args_ok = True
    except CruxibleError as exc:
        errors.append((_error_code(exc), str(exc)))
        raised.append(exc)
    citations: tuple[tuple[Any, ...], ...] = ()
    unavailable_citations: tuple[tuple[str, str], ...] = ()
    citation_error: str | None = None
    if claim.lifecycle.state == "live" and visible:
        try:
            commitment_kwargs: dict[str, Any] = {}
            if set_args_ok:
                commitment_kwargs["set_arguments"] = (
                    None if restated is None else tuple(sorted(restated.items()))
                )
            commitments, unavailable = claim_citation_commitments(
                instance,
                claim=claim,
                coordinate=coordinate,
                store=context.body_store(),
                claim_types=claim_types,
                read_context=context,
                history_reader=history_reader,
                **commitment_kwargs,
            )
            citations = tuple(_citation_row(identity, commitment) for commitment in commitments)
            unavailable_citations = tuple(
                (item.citation_id, item.capture_digest) for item in unavailable
            )
        except Exception as exc:  # noqa: BLE001 - mirrors the inventory's own refusal
            citation_error = _error_code(exc)
    if strict and raised:
        raise raised[0]
    verdict_json: str | None = None if verdict is None else _encode_verdict_summary(verdict)
    freshness = () if verdict is None else _freshness_rows_from_verdict(verdict)
    positions = current_positions()
    at_us = utc_microseconds(at)
    reobs_sync = (
        (positions.reobs, at_us)
        if positions is not None
        and at_us is not None
        and (freshness or positions.reobs > 0)
        and claim.lifecycle.state == "live"
        and verdict is not None
        else None
    )
    # Self-claim path/law/reobserved keys are always reached directly from the
    # generation path and reobservation lineage without occupying fact_reads.
    reads.difference_update((f"path:{path}", f"law:{path}", f"reobserved:{claim.identity.name}"))
    if claim.lifecycle.state == "retired":
        fact_status: str | None = "retired"
    elif type_cardinality == "many" and claim_type_obj is not None:
        fact_status = _many_claim_status(claim_type_obj, verdict)
    else:
        fact_status = None
    row = {
        "claim_id": identity,
        "path": path,
        "artifact_digest": digest,
        "lifecycle": claim.lifecycle.state,
        "predicate": statement.predicate,
        "qualifier": statement.qualifier,
        "subject_path": subject_path,
        "object_path": object_path,
        "res_slot": rows.slot_key(claim, qualifier=False),
        "conflict_slot": rows.slot_key(claim, qualifier=True),
        "claim_type_digest": type_digest,
        "input_digests": _json(sorted(claim.backing.input_claim_digests)),
        "lineage_digests": lineage_digests,
        "lineage_count": 0 if lineage_count is None else lineage_count,
        "lineage_complete": lineage_complete,
        "verdict_json": verdict_json,
        "verdict": None if verdict is None else verdict.verdict,
        "currency": None if verdict is None else verdict.currency,
        "status": fact_status,
        "visible": visible,
        "max_support_expiry_us": None if verdict is None else _max_support_expiry(verdict, at),
        "set_args_json": set_args_json,
        "lower_us": utc_microseconds(lower),
        "upper_us": utc_microseconds(upper),
        "error_code": errors[0][0] if errors else None,
        "error_detail": errors[0][1] if errors else None,
        "citation_error": citation_error,
        "account_captures": None if account_captures is None else _json(account_captures),
        "pin_targets": _json(sorted({pin.target.qualified for pin in claim.pins})),
        "is_key": int(is_key),
        "cardinality": type_cardinality,
    }
    capture_bodies = dict(recording.capture_bodies)
    store = context.body_store()
    for capture in door_reads:
        consulted = capture_bodies.get(capture, {})
        if consulted is not None and capture not in consulted:
            # The door reads the Capture envelope itself.
            capture_bodies[capture] = {**consulted, capture: body_identity(store, capture)}
    return _Facts(
        claim=claim,
        row=row,
        reads=frozenset(reads),
        capture_bodies=capture_bodies,
        citations=citations,
        unavailable_citations=unavailable_citations,
        verdict=verdict,
        freshness=freshness,
        reobs_sync=reobs_sync,
        lineage_extended_digest=lineage_extended_digest,
    )


def _door_reads(
    instance: Any,
    context: ClaimVerdictReadContext,
    claim: ClaimArtifact,
    *,
    door_captures: Iterable[str],
    stored: Mapping[str, Any] | None,
    digest: str,
    new_capture_attestations: Mapping[str, tuple[str, ...]] | None = None,
    recompute_accounts: bool = False,
) -> tuple[tuple[str, ...], list[str] | None]:
    """The Captures the door reads for this Claim, and its lineage's account Captures.

    A Claim with new-capture observations (door events or accepted
    attestations) has its observed contents read and its lineage's admission
    accounts read from their citation envelopes. Accounts rest on immutable
    history plus active live ClaimEvidenceAttachments, so an unchanged artifact
    without attachment changes keeps the ones it found.
    """

    from cruxible_core.service.discovery.next import _attestation_claim_lineage

    cited = set(door_captures)
    if new_capture_attestations is not None:
        cited.update(new_capture_attestations.get(claim.identity.qualified, ()))
    else:
        with instance.bind_accepted_projection(context.coordinate) as projection:
            for envelope in projection.typed.claim_attestations(
                basis="new_capture", claim_identities=(claim.identity.qualified,)
            ):
                cited.update(envelope.statement.cited_capture_digests)
    if not cited:
        return (), None
    if (
        not recompute_accounts
        and stored is not None
        and stored["artifact_digest"] == digest
        and stored["account_captures"] is not None
    ):
        accounts = [str(item) for item in json.loads(stored["account_captures"])]
    else:
        lineage, _incomplete = _attestation_claim_lineage(
            instance, coordinate=context.coordinate, claim_identity=claim.identity.name
        )
        accounts = sorted(
            {
                citation.capture_digest
                for artifact in lineage
                for citation in claim_citation_references(
                    artifact.effective_claim or artifact.claim
                )
            }
        )
    return tuple(sorted(cited | set(accounts))), accounts


def _slot_inputs(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """What a slot's resolution reads from one member: early cutoff compares this."""

    return (
        row["lifecycle"],
        row["res_slot"],
        row["artifact_digest"],
        row["verdict_json"],
        row["claim_type_digest"],
        row["error_code"],
    )


def _holds_at(row: Mapping[str, Any], at_us: int) -> bool:
    lower, upper = row["lower_us"], row["upper_us"]
    return (lower is None or lower <= at_us) and (upper is None or at_us < upper)


@dataclass
class _SlotResult:
    members: tuple[str, ...]
    cardinality: str | None
    claim_type_digest: str | None
    statuses: dict[str, str] | None
    error: tuple[str, str] | None


def _resolve_slot(
    instance: Any,
    context: ClaimVerdictReadContext,
    members: Sequence[ClaimArtifact],
    verdicts: Mapping[str, ClaimVerdictResult | None],
    type_digests: Mapping[str, str | None],
    *,
    at: datetime,
) -> _SlotResult:
    """Resolve one (predicate, Subject) slot exactly as the status derivation does."""

    from cruxible_core.claims.claim_slots import classify_claim_slot
    from cruxible_core.service.claims.claims import resolve_playbill_claim_group
    from cruxible_core.service.discovery.claim_status import _apply_resolution_statuses

    names = tuple(claim.identity.qualified for claim in members)
    first = members[0]
    type_digest = type_digests.get(first.identity.qualified)
    missing = [identity for identity in names if verdicts.get(identity) is None]
    if missing:
        return _SlotResult(
            names, None, type_digest, None, ("member_unresolved", ",".join(sorted(missing)))
        )
    try:
        resolution = resolve_playbill_claim_group(
            instance,
            subject=first.statement.subject,
            predicate=first.statement.predicate,
            coordinate=context.coordinate,
            evaluated_at=at,
            claims=tuple(members),
            verdicts_by_identity={
                identity: verdict for identity, verdict in verdicts.items() if verdict is not None
            },
            read_context=context,
        )
    except CruxibleError as exc:
        return _SlotResult(names, None, type_digest, None, (_error_code(exc), str(exc)))
    by_qualifier: dict[str | None, list[ClaimArtifact]] = defaultdict(list)
    for claim in members:
        by_qualifier[claim.statement.qualifier].append(claim)
    slots = {
        claim.identity.name: classification
        for group in by_qualifier.values()
        for classification in (classify_claim_slot(group),)
        for claim in group
    }
    statuses: dict[str, Any] = {}
    _apply_resolution_statuses(resolution, statuses, slots=slots)
    return _SlotResult(
        names,
        resolution.cardinality,
        type_digest,
        {f"Claim:{name}": status for name, status in statuses.items()},
        None,
    )


def _prefetch(context: ClaimVerdictReadContext, claims: Iterable[ClaimArtifact]) -> None:
    from cruxible_client.contracts.claim_types import claim_type_path

    batch = tuple(claims)
    context.prefetch(
        tuple(
            path
            for claim in batch
            for path in (
                claim_path(claim.identity.name),
                claim_type_path(claim.statement.predicate),
                claim.statement.subject.artifact_path,
                *(
                    (claim.statement.object.address.artifact_path,)
                    if isinstance(claim.statement.object, SubjectClaimObject)
                    else ()
                ),
            )
        )
    )
    for claim in batch:
        context.claim(claim.identity.qualified)
    context.prefetch_law_evidence(tuple(claim_path(claim.identity.name) for claim in batch))


def _door_row(position: int, event: Any, payload: Any) -> tuple[Any, ...]:
    statement = payload.attestation.statement
    return (
        event.event_digest,
        position,
        statement.claim_identity.qualified,
        event.partition_digest,
        event.sequence,
        statement.claim_artifact_digest,
        statement.attestation_basis,
        payload.attesting_principal_id,
        statement.stance,
        utc_microseconds(statement.attested_at),
        utc_microseconds(statement.valid_until),
        int(bool(payload.current_at_append)),
        _json(statement.referent_coordinate.model_dump(mode="json")),
        _json(list(statement.cited_capture_digests)),
    )


# -- the change set -----------------------------------------------------------------


@dataclass
class _Delta:
    """What one pass replaces in Layer 1: Claims, resolved slots, new door events."""

    facts: dict[str, _Facts] = field(default_factory=dict)
    removed: set[str] = field(default_factory=set)
    #: Every replaced or removed Claim's previous row (None when it had none).
    before: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    statuses: dict[str, str | None] = field(default_factory=dict)
    slots: dict[str, _SlotResult] = field(default_factory=dict)
    emptied_slots: set[str] = field(default_factory=set)
    interval_slots: set[str] = field(default_factory=set)
    door: list[tuple[Any, ...]] = field(default_factory=list)
    door_root: str = ""
    reobs: int = 0
    #: Objects that landed, left or moved in place since the last pass, with the
    #: Captures that consulted them: what a door row may have read.
    landed: set[str] = field(default_factory=set)
    #: Accepted attestation members added or removed since the last pass, as
    #: (Claim, basis, Claim artifact digest): a threshold reads its version's
    #: members, a door every new-capture member of its Claim.
    members: set[tuple[str, str, str]] = field(default_factory=set)
    #: Subject and ClaimType member paths the generations changed: a threshold
    #: reads its Claim's referents at them.
    referents: set[str] = field(default_factory=set)
    #: Governed SourceRegistration source_ids changed in the accepted generations.
    sources: set[str] = field(default_factory=set)
    #: ``(source_id, claim_id)`` snapshot drift keys dirtied by Claim citation changes.
    snapshot_source_claims: set[tuple[str, str]] = field(default_factory=set)
    #: Governed SourceRegistration non-workspace status by source_id (True = live remote/snapshot).
    non_workspace_sources: dict[str, bool] = field(default_factory=dict)
    #: Live Subjects by path (their kind), None for one no longer live (R9).
    subjects: dict[str, str | None] = field(default_factory=dict)
    #: Live ProcedureMandates by path (identity, expiry), None for one no longer live.
    mandates: dict[str, tuple[str, int] | None] = field(default_factory=dict)
    #: Claims whose ``claim_freshness`` rows changed in ``_apply_facts``.
    freshness_changed: set[str] = field(default_factory=set)
    #: Accepted ``examined_existing`` ``unsure`` holds by attestation path (None = removed).
    accepted_holds: dict[str, tuple[str, str] | None] = field(default_factory=dict)
    #: Claims whose ``claim_lineage`` rows changed in ``_apply_facts``.
    lineage_changed: set[str] = field(default_factory=set)
    #: Claims with any ``claim-evidence/`` attachment added, retired, or modified in this pass.
    attachment_claims: set[str] = field(default_factory=set)
    #: Pre-apply ``source -> {dep}`` edges from ``source_dependents`` for replaced Claims.
    old_source_dependents: dict[str, set[str]] = field(default_factory=dict)
    #: Pre-apply ``dep -> {source}`` edges from ``source_dependents`` for replaced Claims.
    old_dep_sources: dict[str, set[str]] = field(default_factory=dict)


def _rows(connection: sqlite3.Connection, sql: str, keys: Sequence[str]) -> list[tuple[Any, ...]]:
    """Run an ``IN (...)`` query over ``keys`` in bounded chunks."""

    found: list[tuple[Any, ...]] = []
    for start in range(0, len(keys), 500):
        chunk = tuple(keys[start : start + 500])
        found.extend(
            connection.execute(sql.format(marks=",".join("?" for _ in chunk)), chunk).fetchall()
        )
    return found


def _stored_facts(
    connection: sqlite3.Connection,
    claim_ids: Iterable[str],
    *,
    include_lineage: bool = True,
) -> dict[str, dict[str, Any]]:
    wanted = tuple(sorted(set(claim_ids)))
    if not wanted:
        return {}
    found = _rows(
        connection,
        "SELECT f.id,f.claim_id,f.path,ad.digest,f.lifecycle,f.predicate,f.qualifier,"
        "f.subject_path,f.object_path,rs.slot,ct.digest,f.lineage_complete,"
        "f.verdict_json,f.verdict,f.currency,f.status,f.visible,f.max_support_expiry_us,"
        "f.set_args_json,f.lower_us,f.upper_us,f.error_code,f.error_detail,"
        "f.citation_error,f.account_captures,f.is_key,ctc.cardinality,clc.count "
        "FROM claim_facts f "
        "JOIN intern_digests ad ON ad.id=f.artifact_digest_id "
        "JOIN intern_slots rs ON rs.id=f.res_slot_id "
        "LEFT JOIN intern_digests ct ON ct.id=f.claim_type_id "
        "LEFT JOIN claim_type_cardinality ctc ON ctc.claim_type_id=f.claim_type_id "
        "LEFT JOIN claim_lineage_counts clc ON clc.claim_rowid=f.id "
        "WHERE f.claim_id IN ({marks})",
        wanted,
    )
    if not found:
        return {}
    rowids = [int(row[0]) for row in found]
    inputs_by_rowid: dict[int, list[str]] = defaultdict(list)
    for rowid, raw_digest in _int_rows(
        connection,
        "SELECT ci.claim_rowid,d.digest FROM claim_inputs ci "
        "JOIN intern_digests d ON d.id=ci.digest_id WHERE ci.claim_rowid IN ({marks})",
        rowids,
    ):
        inputs_by_rowid[int(rowid)].append(_unpack_digest(raw_digest))
    lineage_by_rowid: dict[int, list[str]] = defaultdict(list)
    if include_lineage:
        for rowid, raw_digest in _int_rows(
            connection,
            "SELECT cl.claim_rowid,d.digest FROM claim_lineage cl "
            "JOIN intern_digests d ON d.id=cl.digest_id WHERE cl.claim_rowid IN ({marks})",
            rowids,
        ):
            lineage_by_rowid[int(rowid)].append(_unpack_digest(raw_digest))
    pins_by_rowid: dict[int, list[str]] = defaultdict(list)
    for rowid, target in _int_rows(
        connection,
        "SELECT claim_rowid,target FROM claim_pins WHERE claim_rowid IN ({marks})",
        rowids,
    ):
        pins_by_rowid[int(rowid)].append(str(target))
    result: dict[str, dict[str, Any]] = {}
    for row in found:
        rowid = int(row[0])
        res_slot = str(row[9])
        qualifier = row[6]
        lineage_complete = row[11]
        result[str(row[1])] = {
            "_rowid": rowid,
            "claim_id": str(row[1]),
            "path": str(row[2]),
            "artifact_digest": _unpack_digest(row[3]),
            "lifecycle": str(row[4]),
            "predicate": str(row[5]),
            "qualifier": qualifier,
            "subject_path": str(row[7]),
            "object_path": row[8],
            "res_slot": res_slot,
            "conflict_slot": _conflict_slot(res_slot, qualifier),
            "claim_type_digest": None if row[10] is None else _unpack_digest(row[10]),
            "input_digests": _json(sorted(inputs_by_rowid.get(rowid, ()))),
            "lineage_digests": (
                None
                if (not include_lineage or lineage_complete is None)
                else _json(sorted(lineage_by_rowid.get(rowid, ())))
            ),
            "lineage_count": 0 if row[27] is None else int(row[27]),
            "lineage_complete": lineage_complete,
            "verdict_json": row[12],
            "verdict": row[13],
            "currency": row[14],
            "status": row[15],
            "visible": row[16],
            "max_support_expiry_us": row[17],
            "set_args_json": row[18],
            "lower_us": row[19],
            "upper_us": row[20],
            "error_code": row[21],
            "error_detail": row[22],
            "citation_error": row[23],
            "account_captures": row[24],
            "pin_targets": _json(sorted(pins_by_rowid.get(rowid, ()))),
            "is_key": row[25],
            "cardinality": None if row[26] is None else str(row[26]),
        }
    return result


def _prefetch_attachment_state(
    connection: sqlite3.Connection,
    stored: Mapping[str, Mapping[str, Any]],
    attachment_changes: Mapping[str, _AttachmentChange],
) -> dict[str, _AttachmentChange]:
    """Attach O(1) stored capture-existence, retired-freshness, and reobs-sync probes."""

    if not attachment_changes:
        return {}
    enriched: dict[str, _AttachmentChange] = {}
    for claim_id, change in attachment_changes.items():
        fact = stored.get(claim_id)
        if fact is None or fact.get("_rowid") is None:
            enriched[claim_id] = change
            continue
        claim_rowid = int(fact["_rowid"])
        existing_caps: set[str] = set()
        added_caps = tuple(
            sorted({d for _p, att in change.added for d in att.backing.capture_digests})
        )
        if added_caps:
            added_read_keys = tuple(
                sorted(
                    {k for cap_d in added_caps for k in (f"backing:{cap_d}", f"capture:{cap_d}")}
                )
            )
            rk_ids = _lookup_ids(connection, "intern_read_keys", "read_key", added_read_keys)
            if rk_ids:
                for cap_d in added_caps:
                    for rk in (f"backing:{cap_d}", f"capture:{cap_d}"):
                        rk_id = rk_ids.get(rk)
                        if rk_id is not None:
                            row = connection.execute(
                                "SELECT 1 FROM fact_reads WHERE read_key_id=? AND claim_rowid=?",
                                (rk_id, claim_rowid),
                            ).fetchone()
                            if row is not None:
                                existing_caps.add(cap_d)
                                break
        retired_fresh: list[tuple[str, int, int, int]] = []
        if change.retired:
            retired_caps = tuple(
                sorted({d for _p, att in change.retired for d in att.backing.capture_digests})
            )
            if retired_caps:
                ret_ids = _lookup_digest_ids(connection, retired_caps)
                for cap_d, cap_id in sorted(ret_ids.items()):
                    f_row = connection.execute(
                        "SELECT observed_at_us,expires_at_us,lead_start_us "
                        "FROM claim_freshness WHERE claim_rowid=? AND capture_id=?",
                        (claim_rowid, cap_id),
                    ).fetchone()
                    if f_row is not None:
                        retired_fresh.append((cap_d, int(f_row[0]), int(f_row[1]), int(f_row[2])))
        sync_row = connection.execute(
            "SELECT reobs_seq,evaluated_at_us FROM claim_reobs_sync WHERE claim_rowid=?",
            (claim_rowid,),
        ).fetchone()
        reobs_sync = None if sync_row is None else (int(sync_row[0]), int(sync_row[1]))
        enriched[claim_id] = replace(
            change,
            existing_captures=frozenset(existing_caps),
            retired_freshness=tuple(retired_fresh),
            reobs_sync=reobs_sync,
        )
    return enriched


def _prefetch_revision_state(
    connection: sqlite3.Connection,
    stored: Mapping[str, Mapping[str, Any]],
    revision_claims: Iterable[str],
) -> dict[str, _RevisionState]:
    """Attach O(1) citation and reobs-sync probes for direct single-Claim revisions."""

    states: dict[str, _RevisionState] = {}
    for claim_id in sorted(revision_claims):
        fact = stored.get(claim_id)
        if fact is None or fact.get("_rowid") is None:
            continue
        claim_rowid = int(fact["_rowid"])
        cit_rows = connection.execute(
            "SELECT citation_id,section,source_id FROM citation_commitments "
            "WHERE claim_rowid=? LIMIT 5",
            (claim_rowid,),
        ).fetchall()
        has_more = len(cit_rows) > 4
        existing_citations = tuple(
            (
                str(r[0]),
                None if r[1] is None else str(r[1]),
                None if r[2] is None else str(r[2]),
            )
            for r in cit_rows[:4]
        )
        has_unavailable = (
            connection.execute(
                "SELECT 1 FROM citation_unavailable WHERE claim_rowid=? LIMIT 1",
                (claim_rowid,),
            ).fetchone()
            is not None
        )
        sync_row = connection.execute(
            "SELECT reobs_seq,evaluated_at_us FROM claim_reobs_sync WHERE claim_rowid=?",
            (claim_rowid,),
        ).fetchone()
        reobs_sync = None if sync_row is None else (int(sync_row[0]), int(sync_row[1]))
        states[claim_id] = _RevisionState(
            existing_citations=existing_citations,
            has_more_citations=has_more,
            has_unavailable=has_unavailable,
            reobs_sync=reobs_sync,
        )
    return states


def _claim_of_path(path: str) -> str | None:
    match = _CLAIM_PATH.fullmatch(path)
    return None if match is None else f"Claim:{match.group(1)}"


def _attestation_changes(
    instance: Any,
    paths: Iterable[str],
    *,
    head_oid: str,
    prev_oid: str,
) -> tuple[set[tuple[str, str, str]], dict[str, tuple[str, str] | None]]:
    """Accepted attestation members and ``examined_existing`` ``unsure`` holds at ``paths``."""

    from cruxible_client.contracts.accepted_attestations import parse_accepted_attestation

    members: set[tuple[str, str, str]] = set()
    accepted_holds: dict[str, tuple[str, str] | None] = {}
    for path in paths:
        head_raw = instance.blob_at(head_oid, path)
        prev_raw = instance.blob_at(prev_oid, path) if prev_oid else None
        if head_raw is not None:
            head_stmt = parse_accepted_attestation(head_raw, path=path).statement
            members.add(
                (
                    head_stmt.claim_identity.qualified,
                    head_stmt.attestation_basis,
                    head_stmt.claim_artifact_digest,
                )
            )
            if head_stmt.attestation_basis == "examined_existing" and head_stmt.stance == "unsure":
                accepted_holds[path] = (
                    head_stmt.claim_identity.qualified,
                    head_stmt.claim_artifact_digest,
                )
            else:
                accepted_holds[path] = None
        else:
            accepted_holds[path] = None
        if prev_raw is not None and prev_raw != head_raw:
            prev_stmt = parse_accepted_attestation(prev_raw, path=path).statement
            members.add(
                (
                    prev_stmt.claim_identity.qualified,
                    prev_stmt.attestation_basis,
                    prev_stmt.claim_artifact_digest,
                )
            )
    return members, accepted_holds


def _accepted_unsure_holds(
    instance: Any, coordinate: AcceptedProjectionCoordinate
) -> dict[str, tuple[str, str] | None]:
    """Every accepted ``examined_existing`` ``unsure`` attestation at ``coordinate`` (rebuild)."""

    holds: dict[str, tuple[str, str] | None] = {}
    with instance.bind_accepted_projection(coordinate) as projection:
        for path, claim_id, artifact_digest in projection.typed.connection.execute(
            "SELECT path,claim_identity,claim_artifact_digest FROM attestations "
            "WHERE basis='examined_existing' AND stance='unsure'"
        ):
            holds[str(path)] = (str(claim_id), str(artifact_digest))
    return holds


def _door_captures(
    pending: Sequence[tuple[Any, ...]],
    stored: Callable[[Sequence[str]], dict[str, set[str]]],
) -> Callable[[Sequence[str]], dict[str, tuple[str, ...]]]:
    """Each Claim's door-cited Captures: its stored new-capture events and these new ones."""

    fresh: dict[str, set[str]] = {}
    for row in pending:
        if row[6] == "new_capture":
            fresh.setdefault(str(row[2]), set()).update(json.loads(row[13]))

    def captures(claim_ids: Sequence[str]) -> dict[str, tuple[str, ...]]:
        found = stored(claim_ids)
        return {
            claim_id: tuple(sorted(found.get(claim_id, set()) | fresh.get(claim_id, set())))
            for claim_id in claim_ids
        }

    return captures


def _stored_door_captures(
    connection: sqlite3.Connection, claim_ids: Sequence[str]
) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for claim_id, cited in _rows(
        connection,
        "SELECT claim_identity,cited_captures FROM door_events WHERE basis='new_capture' "
        "AND claim_identity IN ({marks})",
        tuple(sorted(set(claim_ids))),
    ):
        found.setdefault(str(claim_id), set()).update(json.loads(cited))
    return found


class _StateGone(Exception):
    """The state a derivation reads vanished or was replaced under it (a rebuild)."""


def _load_door_captures(instance: Any, claim_ids: Sequence[str]) -> dict[str, set[str]]:
    with _STATE.open(instance, create=False) as connection:
        if connection is None:
            raise _StateGone
        return _stored_door_captures(connection, claim_ids)


def _landing_rows(instance: Any, after: int, through: int) -> set[str]:
    """The digests the landing rows past ``after`` (through ``through``) name.

    Presence is a digest's last completion, so an intent whose completion comes
    later changes nothing yet: its completion is a later row naming the digest,
    which the pass that reads it follows.
    """

    return {row.digest for row in instance.body_store().landings.after(after, through=through)}


_SUBJECTS = "subjects/"
_MANDATES = "procedure-mandates/"
_SHELL_PREFIXES = (_SUBJECTS, _MANDATES)
#: The paths a Claim's statement can name as its subject or object referent.
_REFERENT_PREFIXES = (_SUBJECTS, "claim-types/")


def _shells(
    instance: Any, coordinate: AcceptedProjectionCoordinate, paths: Iterable[str] | None
) -> tuple[dict[str, str | None], dict[str, tuple[str, int] | None]]:
    """Live Subjects' kinds and live ProcedureMandates' expiries at these paths (all on None).

    One indexed read per changed path; the whole population only on a rebuild.
    """

    subjects: dict[str, str | None] = {}
    mandates: dict[str, tuple[str, int] | None] = {}
    with instance.bind_accepted_projection(coordinate) as projection:
        connection = projection.typed.connection
        if paths is None:
            subjects.update(
                (str(path), str(kind))
                for path, kind in connection.execute(
                    "SELECT path,subject_kind FROM subjects WHERE lifecycle='live'"
                )
            )
            mandates.update(
                (str(path), (str(identity), int(expires)))
                for path, identity, expires in connection.execute(
                    "SELECT path,identity,expires_at_us FROM procedure_mandates "
                    "WHERE lifecycle='live'"
                )
            )
            return subjects, mandates
        for path in sorted(paths):
            if path.startswith(_SUBJECTS):
                row = connection.execute(
                    "SELECT subject_kind FROM subjects WHERE path=? AND lifecycle='live'", (path,)
                ).fetchone()
                subjects[path] = None if row is None else str(row[0])
            else:
                row = connection.execute(
                    "SELECT identity,expires_at_us FROM procedure_mandates "
                    "WHERE path=? AND lifecycle='live'",
                    (path,),
                ).fetchone()
                mandates[path] = None if row is None else (str(row[0]), int(row[1]))
    return subjects, mandates


def _non_workspace_sources(
    instance: Any,
    coordinate: AcceptedProjectionCoordinate,
    source_ids: Iterable[str] | None,
) -> dict[str, bool]:
    """Live remote/snapshot SourceRegistration membership for these source_ids (all on None).

    One primary-key lookup per changed ``sources/<id>.json`` on incremental catch-up;
    one covering scan of ``sources_by_class`` only on a full rebuild.
    """

    result: dict[str, bool] = {}
    with instance.bind_accepted_projection(coordinate) as projection:
        connection = projection.typed.connection
        if source_ids is None:
            for (identity,) in connection.execute(
                "SELECT identity FROM sources "
                "WHERE source_class IN ('remote','snapshot') AND lifecycle='live'"
            ):
                result[str(identity).removeprefix("Source:")] = True
            return result
        for source_id in sorted(set(source_ids), key=lambda item: item.encode("utf-8")):
            row = connection.execute(
                "SELECT source_class FROM sources WHERE identity=? AND lifecycle='live'",
                (f"Source:{source_id}",),
            ).fetchone()
            result[source_id] = row is not None and str(row[0]) in ("remote", "snapshot")
    return result


@dataclass(frozen=True)
class _Rewritten:
    """What one sweep's identity comparison found, against the cursors it compared from."""

    cursors: _Cursors
    sweep: int
    claims: set[str]
    moved: set[str]


def _rewritten(
    instance: Any, connection: sqlite3.Connection
) -> tuple[set[str], set[str], set[str]]:
    """The Claims that consulted a body whose file identity no longer matches, the
    objects that moved (those bodies and the Captures that consulted them), and the
    bodies alone.

    The landing log sees bodies arrive and leave, not a body rewritten in
    place; the daily sweep closes that gap by comparing every consulted
    object's identity (one stat each), the one whole-table pass this part
    makes, and only on an ``evidence.sweep`` fire. Each fact whose derivation
    failed is retried there too, since a failed read may have recorded nothing.
    """

    store = instance.body_store()
    recorded: dict[str, set[str | None]] = defaultdict(set)
    consulted: dict[str, set[str]] = defaultdict(set)
    captures: dict[str, set[str]] = defaultdict(set)
    for raw_body, raw_capture, claim_id, identity in connection.execute(
        "SELECT bd.digest,cd.digest,f.claim_id,cb.identity FROM capture_bodies cb "
        "JOIN intern_digests bd ON bd.id=cb.body_id "
        "JOIN intern_digests cd ON cd.id=cb.capture_id "
        "JOIN claim_facts f ON f.id=cb.claim_rowid"
    ):
        body = _unpack_digest(raw_body)
        capture = _unpack_digest(raw_capture)
        recorded[body].add(None if identity is None else str(identity))
        consulted[body].add(str(claim_id))
        captures[body].add(capture)
    claims: set[str] = set()
    moved: set[str] = set()
    bodies: set[str] = set()
    for body, identities in recorded.items():
        found = store.file_identity(body)
        current = None if found is None else _json(list(found))
        if identities != {current}:
            claims |= consulted[body]
            moved |= {body, *captures[body]}
            bodies.add(body)
    return claims, moved, bodies


def _sweep_damage(instance: Any) -> _Rewritten | None:
    """On a sweep fire the worker has not followed: compare identities, and hash each
    body that moved so the store records the damaged (or repaired) ones.

    Run before the pass records its heads, so the damage records are at or before
    its landing position and the Claims it re-derives read them absent, as a fold
    at that position does. Only the worker records; a read catching up over a
    pending sweep compares identities in memory and writes nothing.
    """

    sweep = latest_sequence(instance, action=EVIDENCE_SWEEP)
    with _STATE.open(instance) as connection:
        assert connection is not None
        cursors = _read_cursors(connection)
        if cursors is None or cursors.sweep == sweep:
            return None
        claims, moved, bodies = _rewritten(instance, connection)
    store = instance.body_store()
    for body in sorted(bodies):
        store.availability(body)
    return _Rewritten(cursors=cursors, sweep=sweep, claims=claims, moved=moved)


def _expired_facts(connection: sqlite3.Connection, at: datetime) -> set[str]:
    """Claims whose stored facts do not hold at ``at``: one range on each bound's index."""

    at_us = utc_microseconds(at)
    return {str(row[0]) for row in connection.execute(_EXPIRED_FACTS, (at_us, at_us))}


@dataclass
class _Touched:
    """The Claims a pass derives again, where it leaves its cursors, and its instant."""

    claims: set[str]
    reobs: int
    at: datetime
    landed: set[str]
    #: Subject and ProcedureMandate member paths the generations changed.
    shells: set[str] = field(default_factory=set)
    #: Accepted attestation members the generations added or removed.
    members: set[tuple[str, str, str]] = field(default_factory=set)
    #: Accepted ``examined_existing`` ``unsure`` hold updates by attestation path.
    accepted_holds: dict[str, tuple[str, str] | None] = field(default_factory=dict)
    #: Subject and ClaimType member paths the generations changed.
    referents: set[str] = field(default_factory=set)
    #: Governed SourceRegistration source_ids the generations changed.
    sources: set[str] = field(default_factory=set)
    #: Claims whose only trigger in this pass is live ClaimEvidenceAttachment add/retire.
    attachment_changes: dict[str, _AttachmentChange] = field(default_factory=dict)
    #: All Claims with any ``claim-evidence/`` attachment added, retired, or modified in this pass.
    attachment_claims: frozenset[str] = frozenset()
    #: Claims whose only trigger in this pass is their own Claim path changing.
    revision_only_claims: set[str] = field(default_factory=set)
    #: Claims whose only trigger in this pass is examined_existing door event(s).
    examined_door_claims: set[str] = field(default_factory=set)
    #: Previous pass's evaluated_at timestamp from ``cursors``.
    prev_evaluated_at: datetime | None = None


def _touched(
    instance: Any,
    connection: sqlite3.Connection,
    cursors: _Cursors,
    heads: ReadHeads,
    door_rows: Sequence[tuple[Any, ...]] = (),
    *,
    now: datetime,
    swept: _Rewritten | None = None,
) -> _Touched:
    """The Claims the records past each cursor touch, and the instant to evaluate them at.

    A door event touches its statement's Claim. Every term is a range read
    sized by what changed, mapped to Claims through ``fact_reads`` (and
    ``capture_bodies`` for a body some Capture consulted). Time reaches the
    facts through the trigger log: a pass that follows a deadline fire
    evaluates at the fire's instant, as the fold does, never the worker's
    clock; every stored fact that does not hold then is derived again.
    ``swept`` is the worker's own comparison for this sweep (``_sweep_damage``).
    """

    from cruxible_core.evidence.claim_reobservations import ClaimReobservationStore

    claims: set[str] = set()
    full_claims: set[str] = set()
    claim_path_claims: set[str] = set()
    other_full_claims: set[str] = set()
    examined_door_claims: set[str] = set()
    att_added: dict[str, list[tuple[str, Any]]] = defaultdict(list)
    att_retired: dict[str, list[tuple[str, Any]]] = defaultdict(list)
    att_touched: set[str] = set()
    keys: set[str] = set()
    shells: set[str] = set()
    members: set[tuple[str, str, str]] = set()
    accepted_holds: dict[str, tuple[str, str] | None] = {}
    referents: set[str] = set()
    sources: set[str] = set()
    eval_row = connection.execute("SELECT evaluated_at FROM cursors").fetchone()
    prev_evaluated_at = None if eval_row is None else parse_datetime(str(eval_row[0]))
    if cursors.generation != heads.generation:
        with instance.accepted_history_reader(
            at=AcceptedCoordinate.from_internal(heads.coordinate)
        ) as history:
            paths = history.member_paths_between(cursors.generation, heads.generation)
        attested: list[str] = []
        for path in paths:
            if path.startswith("claim-evidence/") and path.endswith(".json"):
                from cruxible_client.contracts.claim_evidence_attachments import (
                    parse_claim_evidence,
                )

                head_raw = instance.blob_at(heads.generation_oid, path)
                prev_raw = (
                    instance.blob_at(cursors.generation_oid, path)
                    if cursors.generation_oid
                    else None
                )
                head_att = None if head_raw is None else parse_claim_evidence(head_raw, path=path)
                prev_att = None if prev_raw is None else parse_claim_evidence(prev_raw, path=path)
                if head_att is None and prev_att is None:
                    keys.add(f"path:{path}")
                    continue
                target_att = head_att if head_att is not None else prev_att
                assert target_att is not None
                target_claim = target_att.claim.qualified
                was_live = prev_att is not None and prev_att.lifecycle.state == "live"
                is_live = head_att is not None and head_att.lifecycle.state == "live"
                if not was_live and is_live:
                    att_added[target_claim].append((path, head_att))
                    att_touched.add(target_claim)
                    claims.add(target_claim)
                elif was_live and not is_live:
                    att_retired[target_claim].append((path, prev_att))
                    att_touched.add(target_claim)
                    claims.add(target_claim)
                elif was_live and is_live and prev_raw != head_raw:
                    att_touched.add(target_claim)
                    claims.add(target_claim)
                    full_claims.add(target_claim)
                    other_full_claims.add(target_claim)
                continue
            if path.startswith("subject-kinds/") and path.endswith(".json"):
                head_sk_raw = instance.blob_at(heads.generation_oid, path)
                prev_sk_raw = (
                    instance.blob_at(cursors.generation_oid, path)
                    if cursors.generation_oid
                    else None
                )
                prev_sem = _subject_kind_semantic_state(prev_sk_raw, path=path)
                head_sem = _subject_kind_semantic_state(head_sk_raw, path=path)
                if (
                    prev_sem is _SUBJECT_KIND_UNPARSEABLE
                    or head_sem is _SUBJECT_KIND_UNPARSEABLE
                    or prev_sem != head_sem
                ):
                    keys.add(f"path:{path}")
                continue
            keys.add(f"path:{path}")
            if path.startswith(_SHELL_PREFIXES):
                shells.add(path)
            if path.startswith(_REFERENT_PREFIXES):
                referents.add(path)
            claim = _claim_of_path(path)
            if claim is not None:
                claims.add(claim)
                full_claims.add(claim)
                claim_path_claims.add(claim)
                keys.add(f"law:{path}")
            elif path.startswith("providers/") and path.endswith(".json"):
                keys.add(f"provider:Provider:{path.removeprefix('providers/')[:-5]}")
            elif path.startswith("sources/") and path.endswith(".json"):
                sources.add(path.removeprefix("sources/")[:-5])
            elif path.startswith("attestations/"):
                attested.append(path)
        members, accepted_holds = _attestation_changes(
            instance,
            attested,
            head_oid=heads.generation_oid,
            prev_oid=cursors.generation_oid,
        )
        # A member is a verdict input of its Claim's version.
        for claim_id, _basis, _digest in members:
            claims.add(claim_id)
            full_claims.add(claim_id)
            other_full_claims.add(claim_id)
    landed: set[str] = set()
    if heads.landing != cursors.landing:
        landed = _landing_rows(instance, cursors.landing, heads.landing)
        landed_ids = tuple(sorted(_lookup_digest_ids(connection, tuple(sorted(landed))).values()))
        consulting = (
            {
                _unpack_digest(row[0])
                for row in _int_rows(
                    connection,
                    "SELECT cd.digest FROM capture_bodies cb "
                    "JOIN intern_digests cd ON cd.id=cb.capture_id "
                    "WHERE cb.body_id IN ({marks})",
                    landed_ids,
                )
            }
            if landed_ids
            else set()
        )
        keys.update(f"capture:{digest}" for digest in landed | consulting)
        keys.update(f"backing:{digest}" for digest in landed)
        # A door row reads Captures: a landed body reaches it through the
        # Capture that consulted the body, as it reaches the Claim's facts.
        landed |= consulting
    reobs = heads.reobs
    if heads.reobs != cursors.reobs:
        store = ClaimReobservationStore(instance)
        lineages, observed, observed_sets = store.observed_after(cursors.reobs, through=heads.reobs)
        for claim_id in lineages:
            qualified = f"Claim:{claim_id}"
            claims.add(qualified)
            full_claims.add(qualified)
            other_full_claims.add(qualified)
        # A new row map of a Capture changes which row its extracted records
        # are (none, when its maps disagree): it can withdraw the row evidence
        # of a supported, current Claim, which keeps no ``observed:`` edge. An
        # extracted record's Capture is a backing Capture of its Claim, so the
        # Claims citing that Capture are derived again: bounded by them, and
        # only when a map not recorded before lands.
        keys.update(
            f"backing:{capture}" for capture in store.maps_after(cursors.reobs, through=heads.reobs)
        )
        # Keyed by what the Claims depend on (content, row or enumeration),
        # and only where the observation changes a stored fact: the facts
        # writer keeps an ``observed:`` edge only for a Claim whose stored
        # verdict is not supported-and-current, so this is one index range
        # over those readers alone. A current Claim's stored facts still hold
        # (its verdict only lasts longer); it is derived again when its stored
        # expiry nears (its facts' upper bound includes the expiry less next's
        # lead), reading the observation then. One write per stale period.
        obs_keys = tuple(
            sorted(
                {f"observed:{contract}|{content}" for contract, content in observed}
                | {f"observedset:{digest}" for digest in observed_sets}
            )
        )
        obs_key_ids = tuple(
            sorted(_lookup_ids(connection, "intern_read_keys", "read_key", obs_keys).values())
        )
        if obs_key_ids:
            for row in _int_rows(
                connection,
                "SELECT f.claim_id FROM fact_reads fr "
                "JOIN claim_facts f ON f.id=fr.claim_rowid "
                "WHERE fr.read_key_id IN ({marks})",
                obs_key_ids,
            ):
                reached_id = str(row[0])
                claims.add(reached_id)
                full_claims.add(reached_id)
                other_full_claims.add(reached_id)
    fired_at: datetime | None = None
    if heads.expire != cursors.expire:
        after = cursors.expire
        while True:
            fires = trigger_events(instance, after=after, action=NEXT_EXPIRE, limit=_FIRES_PAGE)
            for fire in fires:
                if fire.sequence > heads.expire:
                    break
                if fired_at is None or fire.fired_at > fired_at:
                    fired_at = fire.fired_at
            if len(fires) < _FIRES_PAGE or fires[-1].sequence >= heads.expire:
                break
            after = fires[-1].sequence
    if heads.sweep != cursors.sweep:
        if swept is not None and swept.cursors == cursors and swept.sweep == heads.sweep:
            rewritten_claims, rewritten = swept.claims, swept.moved
        else:
            rewritten_claims, rewritten, _bodies = _rewritten(instance, connection)
        claims |= rewritten_claims
        full_claims |= rewritten_claims
        other_full_claims |= rewritten_claims
        landed |= rewritten
        # A derivation that failed may have read nothing to compare: retry it.
        broken = {str(row[0]) for row in connection.execute(_BROKEN_FACTS)}
        claims |= broken
        full_claims |= broken
        other_full_claims |= broken
    at = now if fired_at is None else fired_at
    expired = _expired_facts(connection, at)
    claims |= expired
    full_claims |= expired
    other_full_claims |= expired
    read_key_ids = tuple(
        sorted(
            _lookup_ids(connection, "intern_read_keys", "read_key", tuple(sorted(keys))).values()
        )
    )
    if read_key_ids:
        reached = _int_rows(
            connection,
            "SELECT f.claim_id FROM fact_reads fr "
            "JOIN claim_facts f ON f.id=fr.claim_rowid "
            "WHERE fr.read_key_id IN ({marks})",
            read_key_ids,
        )
        for row in reached:
            reached_id = str(row[0])
            claims.add(reached_id)
            full_claims.add(reached_id)
            other_full_claims.add(reached_id)
    for row in door_rows:
        door_claim = str(row[2])
        claims.add(door_claim)
        full_claims.add(door_claim)
        if row[6] == "examined_existing":
            examined_door_claims.add(door_claim)
        else:
            other_full_claims.add(door_claim)
    att_claims = set(att_added) | set(att_retired)
    attachment_changes = {
        cid: _AttachmentChange(
            added=tuple(sorted(att_added.get(cid, ()), key=lambda item: item[0])),
            retired=tuple(sorted(att_retired.get(cid, ()), key=lambda item: item[0])),
        )
        for cid in att_claims - full_claims
    }
    examined_only = examined_door_claims - other_full_claims - claim_path_claims - att_claims
    revision_only = claim_path_claims - other_full_claims - att_claims - examined_door_claims
    return _Touched(
        claims=claims,
        reobs=reobs,
        at=at,
        landed=landed,
        shells=shells,
        members=members,
        accepted_holds=accepted_holds,
        referents=referents,
        sources=sources,
        attachment_changes=attachment_changes,
        attachment_claims=frozenset(att_touched),
        revision_only_claims=revision_only,
        examined_door_claims=examined_only,
        prev_evaluated_at=prev_evaluated_at,
    )


def _slot_members(
    instance: Any, context: ClaimVerdictReadContext, res_slot: str
) -> list[ClaimArtifact]:
    """The live Claims in one (predicate, Subject) slot at the coordinate: one index seek."""

    key = json.loads(res_slot)
    subject = SemanticAddress.model_validate(key["subject"])
    with instance.bind_accepted_projection(context.coordinate) as projection:
        identities = tuple(
            str(row[0])
            for row in projection.typed.connection.execute(
                LIVE_SELECTED_SLOT_CLAIMS_SQL,
                (
                    subject.artifact_path,
                    key["predicate"],
                    subject.selector.scheme,
                    subject.selector.value,
                ),
            )
        )
    members = [context.claim(identity) for identity in identities]
    # The index only locates rows; the parsed statement is the authority.
    return [claim for claim in members if rows.slot_key(claim, qualifier=False) == res_slot]


def _resolve_slots(
    instance: Any,
    context: ClaimVerdictReadContext,
    slots: Iterable[str],
    delta: _Delta,
    stored: dict[str, dict[str, Any]],
    *,
    at: datetime,
    claim_types: dict[str, Any],
    load: Callable[[Sequence[str]], dict[str, dict[str, Any]]],
    door: Callable[[Sequence[str]], dict[str, tuple[str, ...]]],
) -> None:
    """Resolve each slot from its members' facts, recomputing any that no longer hold."""

    at_us = utc_microseconds(at)
    assert at_us is not None
    for res_slot in sorted(slots):
        members = _slot_members(instance, context, res_slot)
        if not members:
            delta.emptied_slots.add(res_slot)
            continue
        unread = [
            claim.identity.qualified
            for claim in members
            if claim.identity.qualified not in stored
            and claim.identity.qualified not in delta.facts
        ]
        if unread:
            stored.update(load(unread))
        verdicts: dict[str, ClaimVerdictResult | None] = {}
        type_digests: dict[str, str | None] = {}
        for claim in members:
            identity = claim.identity.qualified
            facts = delta.facts.get(identity)
            row = stored.get(identity)
            if facts is None and (row is None or not _holds_at(row, at_us)):
                facts = _claim_facts(
                    instance,
                    context,
                    claim,
                    at=at,
                    stored=row,
                    claim_types=claim_types,
                    door_captures=door((identity,)).get(identity, ()),
                )
                delta.facts[identity] = facts
                delta.before.setdefault(identity, row)
                delta.interval_slots.add(res_slot)
            if facts is not None:
                verdicts[identity] = facts.verdict
                type_digests[identity] = facts.row["claim_type_digest"]
            else:
                assert row is not None
                verdicts[identity] = (
                    None
                    if row["verdict_json"] is None
                    else decode_verdict(row["verdict_json"], evaluation_time=at)
                )
                type_digests[identity] = row["claim_type_digest"]
        result = _resolve_slot(instance, context, members, verdicts, type_digests, at=at)
        delta.slots[res_slot] = result
        for identity in result.members:
            delta.statuses[identity] = (
                None if result.statuses is None else result.statuses.get(identity)
            )


def _derive(
    instance: Any,
    context: ClaimVerdictReadContext,
    claim_ids: Iterable[str],
    stored: dict[str, dict[str, Any]],
    *,
    at: datetime,
    every_slot: bool,
    load: Callable[[Sequence[str]], dict[str, dict[str, Any]]],
    door: Callable[[Sequence[str]], dict[str, tuple[str, ...]]],
    attachment_changes: Mapping[str, _AttachmentChange] | None = None,
    attachment_claims: Iterable[str] = (),
    revision_states: Mapping[str, _RevisionState] | None = None,
    examined_door_claims: Iterable[str] = (),
    prev_generation: int | None = None,
    prev_evaluated_at: datetime | None = None,
) -> _Delta:
    """Recompute these Claims' facts and resolve every slot whose inputs moved.

    ``stored`` holds the previous rows read so far; ``load`` reads more of them
    when a slot needs a member nothing touched; ``door`` gives each Claim's
    door-cited Captures.
    """

    from contextlib import ExitStack

    from cruxible_client.contracts.content_memo import artifact_request
    from cruxible_client.contracts.errors import ClaimNotFoundError

    delta = _Delta()
    claim_types: dict[str, Any] = {}
    present: list[ClaimArtifact] = []
    for identity in sorted(set(claim_ids)):
        try:
            present.append(context.claim(identity))
        except ClaimNotFoundError:
            delta.removed.add(identity)
            delta.before[identity] = stored.get(identity)
    with ExitStack() as stack:
        stack.enter_context(artifact_request())
        scope = getattr(instance, "projection_scope", None)
        if callable(scope):
            stack.enter_context(scope())
        history_reader = None
        if present and hasattr(instance, "accepted_history_reader"):
            history_reader = stack.enter_context(
                instance.accepted_history_reader(
                    at=AcceptedCoordinate.from_internal(context.coordinate)
                )
            )
        _prefetch(context, present)
        present_ids = tuple(claim.identity.qualified for claim in present)
        cited = door(present_ids)
        new_capture_attestations: dict[str, tuple[str, ...]] | None = None
        if present_ids and hasattr(instance, "bind_accepted_projection"):
            grouped_atts: dict[str, set[str]] = {}
            with instance.bind_accepted_projection(context.coordinate) as projection:
                for start in range(0, len(present_ids), 400):
                    chunk = present_ids[start : start + 400]
                    for envelope in projection.typed.claim_attestations(
                        basis="new_capture", claim_identities=chunk
                    ):
                        grouped_atts.setdefault(
                            envelope.statement.claim_identity.qualified, set()
                        ).update(envelope.statement.cited_capture_digests)
            new_capture_attestations = {
                cid: tuple(sorted(digests)) for cid, digests in grouped_atts.items()
            }
        examined_set = frozenset(examined_door_claims)
        attachment_claim_set = frozenset(attachment_claims)
        for claim in present:
            identity = claim.identity.qualified
            delta.before[identity] = stored.get(identity)
            att_change = None if attachment_changes is None else attachment_changes.get(identity)
            rev_state = None if revision_states is None else revision_states.get(identity)
            delta.facts[identity] = _claim_facts(
                instance,
                context,
                claim,
                at=at,
                stored=stored.get(identity),
                claim_types=claim_types,
                door_captures=cited.get(identity, ()),
                history_reader=history_reader,
                new_capture_attestations=new_capture_attestations,
                attachment_change=att_change,
                attachment_changed=identity in attachment_claim_set,
                revision_state=rev_state,
                examined_door_only=identity in examined_set,
                prev_generation=prev_generation,
                prev_evaluated_at=prev_evaluated_at,
            )
        slots: set[str] = set()
        many_res_slots: set[str] = set()
        for identity in sorted(delta.removed | set(delta.facts)):
            before = stored.get(identity)
            after = delta.facts.get(identity)
            moved = (
                every_slot
                or before is None
                or after is None
                or _slot_inputs(before) != _slot_inputs(after.row)
            )
            before_many = before is not None and before.get("cardinality") == "many"
            after_many = after is not None and after.row.get("cardinality") == "many"
            if after is not None and after.row["lifecycle"] == "live" and after_many:
                delta.statuses[identity] = after.row["status"]
                many_res_slots.add(str(after.row["res_slot"]))
                if before is not None and not before_many:
                    delta.emptied_slots.add(str(after.row["res_slot"]))
            if before is not None and before["lifecycle"] == "live":
                if moved:
                    if not before_many:
                        slots.add(str(before["res_slot"]))
                elif not before_many and (before["lower_us"], before["upper_us"]) != (
                    after.row["lower_us"] if after else None,
                    after.row["upper_us"] if after else None,
                ):
                    delta.interval_slots.add(str(before["res_slot"]))
            if after is not None and after.row["lifecycle"] == "live" and moved and not after_many:
                slots.add(str(after.row["res_slot"]))
        slots -= many_res_slots
        delta.interval_slots -= many_res_slots
        _resolve_slots(
            instance,
            context,
            slots,
            delta,
            stored,
            at=at,
            claim_types=claim_types,
            load=load,
            door=door,
        )
    delta.interval_slots |= set(delta.slots)
    return delta


def _rebuild(instance: Any, heads: ReadHeads, *, at: datetime) -> _Delta:
    """Every Claim's facts from nothing: a cold start, a format or compiler change, a repair."""

    from cruxible_core.service.evidence.evidence import ClaimVerdictReadContext

    context = ClaimVerdictReadContext(instance, heads.coordinate)
    identities = tuple(claim.identity.qualified for claim in context.claims())
    door_root, events = instance.claim_attestation_evidence_store().events_after(
        None, through=heads.door_root
    )
    door_rows = [_door_row(*event) for event in events]
    delta = _derive(
        instance,
        context,
        identities,
        {},
        at=at,
        every_slot=True,
        load=lambda _ids: {},
        door=_door_captures(door_rows, lambda _ids: {}),
    )
    delta.door = door_rows
    delta.door_root = door_root
    delta.reobs = heads.reobs
    delta.subjects, delta.mandates = _shells(instance, heads.coordinate, None)
    delta.non_workspace_sources = _non_workspace_sources(instance, heads.coordinate, None)
    delta.accepted_holds = _accepted_unsure_holds(instance, heads.coordinate)
    return delta


# -- writing -----------------------------------------------------------------------


def _json_list(value: str | None) -> list[str]:
    return [] if value is None else [str(item) for item in json.loads(value)]


def _snapshot_source_digest_lookup(
    instance: Any, coordinate: AcceptedProjectionCoordinate
) -> Callable[[str], str | None]:
    """Cached O(1) lookup of a live ``SnapshotSourceSpec``'s ``body_digest`` at ``coordinate``."""

    cache: dict[str, str | None] = {}

    def _lookup(source_id: str) -> str | None:
        if source_id in cache:
            return cache[source_id]
        if not hasattr(instance, "bind_accepted_projection"):
            cache[source_id] = None
            return None
        with instance.bind_accepted_projection(coordinate) as projection:
            row = projection.typed.connection.execute(
                "SELECT snapshot_digest FROM sources "
                "WHERE identity=? AND source_class='snapshot' AND lifecycle='live'",
                (f"Source:{source_id}",),
            ).fetchone()
        digest = None if row is None or row[0] is None else str(row[0])
        cache[source_id] = digest
        return digest

    return _lookup


def _apply_facts(
    connection: sqlite3.Connection,
    delta: _Delta,
    *,
    snapshot_digest: Callable[[str], str | None] | None = None,
) -> set[str]:
    """Apply one Layer 1 change set in the caller's transaction.

    Returns the Claims whose stored status moved: a slot's rows read its
    members' statuses, so each moved status dirties its slot. Also records any
    governed snapshot ``source_id``s on ``delta.sources`` when an added or
    removed commitment may affect drift (i.e., its ``source_digest`` disagrees
    with the live ``SnapshotSourceSpec``'s current ``body_digest``, or no live
    snapshot digest can be confirmed).
    """

    def _maybe_dirty_snapshot(
        claim_id: str,
        source_id: Any,
        source_digest: str | None,
        source_kind: Any,
        *,
        removed: bool = False,
    ) -> None:
        if source_id is None or source_kind != "snapshot":
            return
        sid = str(source_id)
        if (
            snapshot_digest is None
            or source_digest is None
            or snapshot_digest(sid) != source_digest
            or (
                removed
                and (
                    sid in delta.sources
                    or connection.execute(
                        "SELECT 1 FROM row_keys WHERE family=? AND key=?",
                        (rows.SNAPSHOT_SOURCE, rows.snapshot_source_claim_key(sid, claim_id)),
                    ).fetchone()
                    is not None
                )
            )
        ):
            delta.snapshot_source_claims.add((sid, claim_id))

    moved: set[str] = set()
    delta.lineage_changed.clear()
    delta.old_source_dependents.clear()
    delta.old_dep_sources.clear()
    replaced = sorted(delta.removed | set(delta.facts))
    stored_meta = {
        str(row[0]): (int(row[1]), row[2], int(row[3]), int(row[4]), row[5], row[6], row[7], row[8])
        for row in _rows(
            connection,
            "SELECT claim_id,id,status,artifact_digest_id,res_slot_id,claim_type_id,"
            "error_code,lineage_complete,lifecycle FROM claim_facts WHERE claim_id IN ({marks})",
            replaced,
        )
    }
    stored_statuses = {claim_id: meta[1] for claim_id, meta in stored_meta.items()}

    # Classify each Claim in ``delta.facts`` into:
    # - Path 1 (incremental patch): O(1) surgical update in place with zero scans of unchanged rows.
    # - Path 2 (in-place diff): full recompute on any existing Claim row; updates claim_facts
    #   in place preserving claim_rowid and diffs secondary tables without 2H churn.
    # - Path 3 (full replace): removed or newly added Claims.
    patch_ids: list[str] = []
    diff_ids: list[str] = []
    full_delete_rowids: list[int] = [
        stored_meta[identity][0] for identity in delta.removed if identity in stored_meta
    ]
    full_insert_ids: list[str] = []
    for identity, facts in sorted(delta.facts.items()):
        meta = stored_meta.get(identity)
        if meta is None:
            full_insert_ids.append(identity)
            continue
        if facts.incremental_patch is not None:
            patch_ids.append(identity)
            continue
        diff_ids.append(identity)

    # Snapshot pre-apply source-dependent edges for any existing Claim whose
    # lineage/inputs/facts may actually change (skipping pure skip_fact_update patches).
    mutating_rowids = sorted(
        {
            *full_delete_rowids,
            *(stored_meta[identity][0] for identity in diff_ids),
            *(
                stored_meta[identity][0]
                for identity in patch_ids
                if not (
                    (p := delta.facts[identity].incremental_patch) is not None
                    and p.skip_fact_update
                )
            ),
        }
    )
    if mutating_rowids:
        for src_id, dep_id in _int_rows(
            connection,
            "SELECT DISTINCT sf.claim_id,df.claim_id "
            "FROM source_dependents sd "
            "JOIN claim_facts sf ON sf.id=sd.source_rowid "
            "JOIN claim_facts df ON df.id=sd.dep_rowid "
            "WHERE sd.source_rowid IN ({marks})",
            mutating_rowids,
        ):
            delta.old_source_dependents.setdefault(str(src_id), set()).add(str(dep_id))
        for src_id, dep_id in _int_rows(
            connection,
            "SELECT DISTINCT sf.claim_id,df.claim_id "
            "FROM source_dependents sd INDEXED BY source_dependents_by_dep "
            "JOIN claim_facts sf ON sf.id=sd.source_rowid "
            "JOIN claim_facts df ON df.id=sd.dep_rowid "
            "WHERE sd.dep_rowid IN ({marks})",
            mutating_rowids,
        ):
            delta.old_dep_sources.setdefault(str(dep_id), set()).add(str(src_id))

    # Run all deletes BEFORE interning new keys/digests so zero-ref reclamation triggers
    # never invalidate an intern cache entry used by a subsequent insert.
    full_delete_rowids.sort()
    if full_delete_rowids:
        for snap_row in _int_rows(
            connection,
            "SELECT f.claim_id,c.source_id,sd.digest FROM citation_commitments c "
            "JOIN claim_facts f ON f.id=c.claim_rowid "
            "LEFT JOIN intern_digests sd ON sd.id=c.source_digest_id "
            "WHERE c.claim_rowid IN ({marks}) AND c.source_kind='snapshot' "
            "AND c.source_id IS NOT NULL",
            full_delete_rowids,
        ):
            _maybe_dirty_snapshot(
                str(snap_row[0]),
                snap_row[1],
                None if snap_row[2] is None else _unpack_digest(snap_row[2]),
                "snapshot",
                removed=True,
            )
        for table in (
            "fact_reads",
            "citation_commitments",
            "citation_unavailable",
            "capture_bodies",
            "claim_inputs",
            "claim_lineage",
            "claim_pins",
            "claim_freshness",
        ):
            connection.executemany(
                f"DELETE FROM {table} WHERE claim_rowid=?",
                ((rowid,) for rowid in full_delete_rowids),
            )
        connection.executemany(
            "DELETE FROM claim_facts WHERE id=?", ((rowid,) for rowid in full_delete_rowids)
        )

    # Path 1 deletes (O(1) per changed citation/read/capture/freshness entry).
    for identity in patch_ids:
        claim_rowid = stored_meta[identity][0]
        patch = delta.facts[identity].incremental_patch
        assert patch is not None
        cit_ids_to_delete = tuple(
            sorted(set(patch.remove_citation_ids) | {str(c[1]) for c in patch.add_citations})
        )
        for cit_id in cit_ids_to_delete:
            snap_row = connection.execute(
                "SELECT c.source_id,sd.digest FROM citation_commitments c "
                "LEFT JOIN intern_digests sd ON sd.id=c.source_digest_id "
                "WHERE c.claim_rowid=? AND c.citation_id=? AND c.source_kind='snapshot' "
                "AND c.source_id IS NOT NULL",
                (claim_rowid, cit_id),
            ).fetchone()
            if snap_row is not None:
                _maybe_dirty_snapshot(
                    identity,
                    snap_row[0],
                    None if snap_row[1] is None else _unpack_digest(snap_row[1]),
                    "snapshot",
                    removed=True,
                )
            connection.execute(
                "DELETE FROM citation_commitments WHERE claim_rowid=? AND citation_id=?",
                (claim_rowid, cit_id),
            )
        unavail_to_delete = tuple(
            sorted(
                set(patch.remove_unavailable_ids) | {cit_id for cit_id, _ in patch.add_unavailable}
            )
        )
        if unavail_to_delete:
            connection.executemany(
                "DELETE FROM citation_unavailable WHERE claim_rowid=? AND citation_id=?",
                ((claim_rowid, cit_id) for cit_id in unavail_to_delete),
            )
        if patch.remove_reads:
            rk_ids = _lookup_ids(connection, "intern_read_keys", "read_key", patch.remove_reads)
            if rk_ids:
                connection.executemany(
                    "DELETE FROM fact_reads WHERE read_key_id=? AND claim_rowid=?",
                    ((rk_id, claim_rowid) for rk_id in sorted(rk_ids.values())),
                )
        caps_to_delete = tuple(
            sorted(
                set(patch.remove_capture_digests)
                | {cap_d for _body_d, cap_d, _ident in patch.add_capture_bodies}
            )
        )
        if caps_to_delete:
            cap_ids = _lookup_digest_ids(connection, caps_to_delete)
            if cap_ids:
                connection.executemany(
                    "DELETE FROM capture_bodies WHERE claim_rowid=? AND capture_id=?",
                    ((claim_rowid, cap_id) for cap_id in sorted(cap_ids.values())),
                )
        fresh_to_delete = tuple(
            sorted(
                set(patch.remove_freshness_captures) | {f_item[0] for f_item in patch.add_freshness}
            )
        )
        if fresh_to_delete:
            delta.freshness_changed.add(identity)
            fresh_cap_ids = _lookup_digest_ids(connection, fresh_to_delete)
            if fresh_cap_ids:
                connection.executemany(
                    "DELETE FROM claim_freshness WHERE claim_rowid=? AND capture_id=?",
                    ((claim_rowid, cap_id) for cap_id in sorted(fresh_cap_ids.values())),
                )

    # Path 2 deletes + staging of only the changed rows for in-place full-recompute Claims.
    diff_add_reads: list[tuple[int, str]] = []
    diff_add_citations: list[tuple[int, tuple[Any, ...]]] = []
    diff_add_unavailable: list[tuple[int, str, str]] = []
    diff_add_capture_bodies: list[tuple[int, str, str, str | None]] = []
    diff_add_freshness: list[tuple[int, _FreshnessRow]] = []
    diff_add_lineage: list[tuple[int, str]] = []
    diff_add_inputs: list[tuple[int, str]] = []
    diff_add_pins: list[tuple[str, int]] = []
    for identity in diff_ids:
        claim_rowid, _old_st, old_art_id, _old_sl, _old_ct, old_err, old_lc, _old_lf = stored_meta[
            identity
        ]
        facts = delta.facts[identity]
        row = facts.row
        new_art_id_lookup = _lookup_digest_ids(connection, (str(row["artifact_digest"]),)).get(
            str(row["artifact_digest"])
        )
        same_artifact = new_art_id_lookup == old_art_id
        if facts.lineage_extended_digest is not None:
            diff_add_lineage.append((claim_rowid, facts.lineage_extended_digest))
            delta.lineage_changed.add(identity)
        elif row["lineage_digests"] is not None:
            existing_lineage = {
                _unpack_digest(l_row[0]): int(l_row[1])
                for l_row in connection.execute(
                    "SELECT d.digest,cl.digest_id FROM claim_lineage cl "
                    "JOIN intern_digests d ON d.id=cl.digest_id WHERE cl.claim_rowid=?",
                    (claim_rowid,),
                )
            }
            desired_lineage = set(_json_list(row["lineage_digests"]))
            remove_lin_ids = [
                d_id for d_str, d_id in existing_lineage.items() if d_str not in desired_lineage
            ]
            if remove_lin_ids:
                connection.executemany(
                    "DELETE FROM claim_lineage WHERE digest_id=? AND claim_rowid=?",
                    ((d_id, claim_rowid) for d_id in sorted(remove_lin_ids)),
                )
                delta.lineage_changed.add(identity)
            for d_str in sorted(desired_lineage):
                if d_str not in existing_lineage:
                    diff_add_lineage.append((claim_rowid, d_str))
                    delta.lineage_changed.add(identity)
        elif row["lineage_complete"] is None and old_lc is not None:
            if connection.execute(
                "DELETE FROM claim_lineage WHERE claim_rowid=?", (claim_rowid,)
            ).rowcount:
                delta.lineage_changed.add(identity)
        if not (same_artifact and old_err is None and row["error_code"] is None):
            existing_inputs = {
                _unpack_digest(i_row[0]): int(i_row[1])
                for i_row in connection.execute(
                    "SELECT d.digest,ci.digest_id FROM claim_inputs ci "
                    "JOIN intern_digests d ON d.id=ci.digest_id WHERE ci.claim_rowid=?",
                    (claim_rowid,),
                )
            }
            desired_inputs = set(_json_list(row["input_digests"]))
            remove_in_ids = [
                d_id for d_str, d_id in existing_inputs.items() if d_str not in desired_inputs
            ]
            if remove_in_ids:
                connection.executemany(
                    "DELETE FROM claim_inputs WHERE digest_id=? AND claim_rowid=?",
                    ((d_id, claim_rowid) for d_id in sorted(remove_in_ids)),
                )
            for d_str in sorted(desired_inputs):
                if d_str not in existing_inputs:
                    diff_add_inputs.append((claim_rowid, d_str))
            existing_pins = {
                str(p_row[0])
                for p_row in connection.execute(
                    "SELECT target FROM claim_pins WHERE claim_rowid=?", (claim_rowid,)
                )
            }
            desired_pins = set(_json_list(row["pin_targets"]))
            remove_pins = sorted(existing_pins - desired_pins)
            if remove_pins:
                connection.executemany(
                    "DELETE FROM claim_pins WHERE target=? AND claim_rowid=?",
                    ((target, claim_rowid) for target in remove_pins),
                )
            for target in sorted(desired_pins - existing_pins):
                diff_add_pins.append((target, claim_rowid))
        existing_cits: dict[str, tuple[Any, ...]] = {}
        for c_row in connection.execute(
            "SELECT c.citation_id,c.commitment_digest,c.byte_length,c.source_id,sd.digest,"
            "c.original_start,c.original_end,c.lineage_note,c.restatable,c.section,"
            "c.source_kind,c.selector_json,c.whole "
            "FROM citation_commitments c "
            "LEFT JOIN intern_digests sd ON sd.id=c.source_digest_id "
            "WHERE c.claim_rowid=?",
            (claim_rowid,),
        ):
            existing_cits[str(c_row[0])] = (
                str(c_row[0]),
                _unpack_digest(c_row[1]),
                int(c_row[2]),
                c_row[3],
                None if c_row[4] is None else _unpack_digest(c_row[4]),
                c_row[5],
                c_row[6],
                c_row[7],
                c_row[8],
                c_row[9],
                c_row[10],
                c_row[11],
                c_row[12],
            )
        desired_cits = {str(c[1]): c[1:] for c in facts.citations}
        for cit_id, old_cit in existing_cits.items():
            if desired_cits.get(cit_id) != old_cit:
                _maybe_dirty_snapshot(
                    identity,
                    old_cit[3],
                    None if old_cit[4] is None else str(old_cit[4]),
                    old_cit[10],
                    removed=True,
                )
                connection.execute(
                    "DELETE FROM citation_commitments WHERE claim_rowid=? AND citation_id=?",
                    (claim_rowid, cit_id),
                )
        for c_full in facts.citations:
            cit_id = str(c_full[1])
            if existing_cits.get(cit_id) != c_full[1:]:
                diff_add_citations.append((claim_rowid, c_full))

        existing_unavail = {
            str(u_row[0]): str(u_row[1])
            for u_row in connection.execute(
                "SELECT citation_id,capture_digest FROM citation_unavailable WHERE claim_rowid=?",
                (claim_rowid,),
            )
        }
        desired_unavail = {cit_id: cap_d for cit_id, cap_d in facts.unavailable_citations}
        for cit_id, old_cap in existing_unavail.items():
            if desired_unavail.get(cit_id) != old_cap:
                connection.execute(
                    "DELETE FROM citation_unavailable WHERE claim_rowid=? AND citation_id=?",
                    (claim_rowid, cit_id),
                )
        for cit_id, cap_d in facts.unavailable_citations:
            if existing_unavail.get(cit_id) != cap_d:
                diff_add_unavailable.append((claim_rowid, cit_id, cap_d))

        existing_reads = {
            str(r_row[0]): int(r_row[1])
            for r_row in connection.execute(
                "SELECT rk.read_key,fr.read_key_id FROM fact_reads fr "
                "JOIN intern_read_keys rk ON rk.id=fr.read_key_id WHERE fr.claim_rowid=?",
                (claim_rowid,),
            )
        }
        remove_rk_ids = [rk_id for key, rk_id in existing_reads.items() if key not in facts.reads]
        if remove_rk_ids:
            connection.executemany(
                "DELETE FROM fact_reads WHERE read_key_id=? AND claim_rowid=?",
                ((rk_id, claim_rowid) for rk_id in sorted(remove_rk_ids)),
            )
        for key in sorted(facts.reads):
            if key not in existing_reads:
                diff_add_reads.append((claim_rowid, key))

        existing_cb: dict[tuple[str, str], tuple[int, int, str | None]] = {}
        for cb_row in connection.execute(
            "SELECT bd.digest,cd.digest,cb.body_id,cb.capture_id,cb.identity "
            "FROM capture_bodies cb "
            "JOIN intern_digests bd ON bd.id=cb.body_id "
            "JOIN intern_digests cd ON cd.id=cb.capture_id "
            "WHERE cb.claim_rowid=?",
            (claim_rowid,),
        ):
            existing_cb[(_unpack_digest(cb_row[0]), _unpack_digest(cb_row[1]))] = (
                int(cb_row[2]),
                int(cb_row[3]),
                None if cb_row[4] is None else str(cb_row[4]),
            )
        desired_cb: dict[tuple[str, str], str | None] = {}
        for capture, bodies in sorted(facts.capture_bodies.items()):
            if bodies is not None:
                for body, found in sorted(bodies.items()):
                    desired_cb[(body, capture)] = None if found is None else _json(list(found))
        remove_cb_keys = [
            (body_id, cap_id, claim_rowid)
            for pair, (body_id, cap_id, old_ident) in existing_cb.items()
            if pair not in desired_cb or desired_cb[pair] != old_ident
        ]
        if remove_cb_keys:
            connection.executemany(
                "DELETE FROM capture_bodies WHERE body_id=? AND capture_id=? AND claim_rowid=?",
                remove_cb_keys,
            )
        for (body, capture), desired_ident in sorted(desired_cb.items()):
            prev_cb = existing_cb.get((body, capture))
            if prev_cb is None or prev_cb[2] != desired_ident:
                diff_add_capture_bodies.append((claim_rowid, body, capture, desired_ident))

        existing_fresh: dict[
            str, tuple[int, int, int, int, str | None, int | None, int | None, int | None]
        ] = {}
        for f_row in connection.execute(
            "SELECT cd.digest,cf.capture_id,cf.observed_at_us,cf.expires_at_us,"
            "cf.lead_start_us,rd.digest,cf.reobserved_at_us,"
            "cf.observed_tz_offset_s,cf.reobserved_tz_offset_s "
            "FROM claim_freshness cf "
            "JOIN intern_digests cd ON cd.id=cf.capture_id "
            "LEFT JOIN intern_digests rd ON rd.id=cf.reobserved_by_id "
            "WHERE cf.claim_rowid=?",
            (claim_rowid,),
        ):
            existing_fresh[_unpack_digest(f_row[0])] = (
                int(f_row[1]),
                int(f_row[2]),
                int(f_row[3]),
                int(f_row[4]),
                None if f_row[5] is None else _unpack_digest(f_row[5]),
                None if f_row[6] is None else int(f_row[6]),
                None if f_row[7] is None else int(f_row[7]),
                None if f_row[8] is None else int(f_row[8]),
            )
        desired_fresh = {item[0]: item[1:] for item in facts.freshness}
        remove_fresh_ids = [
            old[0] for cap_d, old in existing_fresh.items() if desired_fresh.get(cap_d) != old[1:]
        ]
        if remove_fresh_ids:
            delta.freshness_changed.add(identity)
            connection.executemany(
                "DELETE FROM claim_freshness WHERE claim_rowid=? AND capture_id=?",
                ((claim_rowid, cap_id) for cap_id in sorted(remove_fresh_ids)),
            )
        for f_item in facts.freshness:
            old_f = existing_fresh.get(f_item[0])
            if old_f is None or old_f[1:] != f_item[1:]:
                delta.freshness_changed.add(identity)
                diff_add_freshness.append((claim_rowid, f_item))

    moved.update(identity for identity in delta.removed if identity in stored_statuses)
    for source_id, is_non_workspace in sorted(delta.non_workspace_sources.items()):
        if is_non_workspace:
            connection.execute(
                "INSERT OR IGNORE INTO non_workspace_sources VALUES (?)", (source_id,)
            )
        else:
            connection.execute("DELETE FROM non_workspace_sources WHERE source_id=?", (source_id,))
    # Run all claim_facts UPDATEs (Path 1 & Path 2) BEFORE creating intern caches, so
    # claim_facts_intern_updated's zero-ref reclamation never invalidates a cached id.
    reobs_sync_upserts: list[tuple[int, int, int]] = []
    reobs_sync_deletes: list[tuple[int]] = []
    claim_type_cardinalities: dict[int, str] = {}

    def _new_status(identity: str, row: dict[str, Any]) -> Any:
        if row["lifecycle"] == "live":
            row["status"] = (
                delta.statuses[identity]
                if identity in delta.statuses
                else stored_statuses.get(identity)
            )
        if identity not in stored_statuses or stored_statuses[identity] != row["status"]:
            moved.add(identity)
        return row["status"]

    for identity in patch_ids:
        claim_rowid = stored_meta[identity][0]
        facts = delta.facts[identity]
        patch = facts.incremental_patch
        assert patch is not None
        row = dict(facts.row)
        _new_status(identity, row)
        if not (
            patch.skip_fact_update
            and stored_statuses.get(identity) == row["status"]
            and facts.reobs_sync is None
        ):
            if patch.update_artifact_and_set_args:
                new_art_id = _intern_digest(connection, str(row["artifact_digest"]))
                connection.execute(
                    "UPDATE claim_facts SET artifact_digest_id=?,set_args_json=?,"
                    "verdict_json=?,verdict=?,currency=?,status=?,visible=?,"
                    "max_support_expiry_us=?,lower_us=?,upper_us=?,error_code=?,"
                    "error_detail=?,citation_error=? WHERE id=?",
                    (
                        new_art_id,
                        row["set_args_json"],
                        row["verdict_json"],
                        row["verdict"],
                        row["currency"],
                        row["status"],
                        row["visible"],
                        row["max_support_expiry_us"],
                        row["lower_us"],
                        row["upper_us"],
                        row["error_code"],
                        row["error_detail"],
                        row["citation_error"],
                        claim_rowid,
                    ),
                )
            else:
                connection.execute(
                    "UPDATE claim_facts SET verdict_json=?,verdict=?,currency=?,status=?,visible=?,"
                    "max_support_expiry_us=?,lower_us=?,upper_us=?,error_code=?,error_detail=?,"
                    "citation_error=? WHERE id=?",
                    (
                        row["verdict_json"],
                        row["verdict"],
                        row["currency"],
                        row["status"],
                        row["visible"],
                        row["max_support_expiry_us"],
                        row["lower_us"],
                        row["upper_us"],
                        row["error_code"],
                        row["error_detail"],
                        row["citation_error"],
                        claim_rowid,
                    ),
                )
        if stored_meta[identity][4] is not None and row.get("cardinality") is not None:
            claim_type_cardinalities[int(stored_meta[identity][4])] = str(row["cardinality"])
        if facts.reobs_sync is not None:
            reobs_sync_upserts.append((claim_rowid, facts.reobs_sync[0], facts.reobs_sync[1]))

    for identity in diff_ids:
        claim_rowid = stored_meta[identity][0]
        facts = delta.facts[identity]
        row = dict(facts.row)
        _new_status(identity, row)
        new_art_id = _intern_digest(connection, str(row["artifact_digest"]))
        new_slot_id = _intern(connection, "intern_slots", "slot", str(row["res_slot"]))
        new_ct_id = (
            None
            if row["claim_type_digest"] is None
            else _intern_digest(connection, str(row["claim_type_digest"]))
        )
        connection.execute(
            "UPDATE claim_facts SET artifact_digest_id=?,res_slot_id=?,claim_type_id=?,"
            "lifecycle=?,predicate=?,qualifier=?,subject_path=?,object_path=?,"
            "lineage_complete=?,verdict_json=?,verdict=?,currency=?,status=?,"
            "visible=?,max_support_expiry_us=?,set_args_json=?,lower_us=?,upper_us=?,"
            "error_code=?,error_detail=?,citation_error=?,account_captures=?,is_key=? WHERE id=?",
            (
                new_art_id,
                new_slot_id,
                new_ct_id,
                row["lifecycle"],
                row["predicate"],
                row["qualifier"],
                row["subject_path"],
                row["object_path"],
                row["lineage_complete"],
                row["verdict_json"],
                row["verdict"],
                row["currency"],
                row["status"],
                row["visible"],
                row["max_support_expiry_us"],
                row["set_args_json"],
                row["lower_us"],
                row["upper_us"],
                row["error_code"],
                row["error_detail"],
                row["citation_error"],
                row["account_captures"],
                row["is_key"],
                claim_rowid,
            ),
        )
        if new_ct_id is not None and row.get("cardinality") is not None:
            claim_type_cardinalities[new_ct_id] = str(row["cardinality"])
        if facts.reobs_sync is None:
            reobs_sync_deletes.append((claim_rowid,))
        else:
            reobs_sync_upserts.append((claim_rowid, facts.reobs_sync[0], facts.reobs_sync[1]))

    slot_cache: dict[str, int] = {}
    read_key_cache: dict[str, int] = {}
    digest_cache: dict[str, int] = {}
    insert_fact_sql = (
        f"INSERT INTO claim_facts({','.join(_CLAIM_FACTS_COLUMNS)}) "
        f"VALUES ({','.join('?' for _ in _CLAIM_FACTS_COLUMNS)})"
    )
    fact_read_rows: list[tuple[int, int]] = []
    citation_rows: list[tuple[Any, ...]] = []
    unavailable_rows: list[tuple[int, str, str]] = []
    capture_body_rows: list[tuple[int, int, int, str | None]] = []
    claim_input_rows: list[tuple[int, int]] = []
    claim_lineage_rows: list[tuple[int, int]] = []
    claim_pin_rows: list[tuple[str, int]] = []
    freshness_rows: list[
        tuple[int, int, int, int, int, int | None, int | None, int | None, int | None]
    ] = []

    def _stage_freshness(claim_rowid: int, item: _FreshnessRow) -> None:
        cap_d, obs_us, exp_us, lead_us, reobs_by, reobs_at_us, obs_tz_s, reobs_tz_s = item
        freshness_rows.append(
            (
                claim_rowid,
                _intern_digest(connection, cap_d, digest_cache),
                obs_us,
                exp_us,
                lead_us,
                (None if reobs_by is None else _intern_digest(connection, reobs_by, digest_cache)),
                reobs_at_us,
                obs_tz_s,
                reobs_tz_s,
            )
        )

    # Path 1 staged inserts (O(1)).
    for identity in patch_ids:
        claim_rowid = stored_meta[identity][0]
        facts = delta.facts[identity]
        patch = facts.incremental_patch
        assert patch is not None
        for key in patch.add_reads:
            fact_read_rows.append(
                (
                    _intern(connection, "intern_read_keys", "read_key", key, read_key_cache),
                    claim_rowid,
                )
            )
        for citation in patch.add_citations:
            citation_rows.append(
                (
                    claim_rowid,
                    citation[1],
                    _pack_digest(str(citation[2])),
                    citation[3],
                    citation[4],
                    (
                        None
                        if citation[5] is None
                        else _intern_digest(connection, str(citation[5]), digest_cache)
                    ),
                    citation[6],
                    citation[7],
                    citation[8],
                    citation[9],
                    citation[10],
                    citation[11],
                    citation[12],
                    citation[13],
                )
            )
            _maybe_dirty_snapshot(
                identity,
                citation[4],
                None if citation[5] is None else str(citation[5]),
                citation[11],
            )
        for citation_id, capture_digest in patch.add_unavailable:
            unavailable_rows.append((claim_rowid, citation_id, capture_digest))
        for body_d, cap_d, found in patch.add_capture_bodies:
            capture_body_rows.append(
                (
                    _intern_digest(connection, body_d, digest_cache),
                    _intern_digest(connection, cap_d, digest_cache),
                    claim_rowid,
                    None if found is None else _json(list(found)),
                )
            )
        for f_item in patch.add_freshness:
            _stage_freshness(claim_rowid, f_item)
        if patch.add_lineage_digests:
            delta.lineage_changed.add(identity)
            for lin_digest in patch.add_lineage_digests:
                claim_lineage_rows.append(
                    (_intern_digest(connection, lin_digest, digest_cache), claim_rowid)
                )

    # Path 2 staged inserts.
    for claim_rowid, key in diff_add_reads:
        fact_read_rows.append(
            (_intern(connection, "intern_read_keys", "read_key", key, read_key_cache), claim_rowid)
        )
    for claim_rowid, lin_digest in diff_add_lineage:
        claim_lineage_rows.append(
            (_intern_digest(connection, lin_digest, digest_cache), claim_rowid)
        )
    for claim_rowid, in_digest in diff_add_inputs:
        claim_input_rows.append((_intern_digest(connection, in_digest, digest_cache), claim_rowid))
    claim_pin_rows.extend(diff_add_pins)
    for claim_rowid, citation in diff_add_citations:
        citation_rows.append(
            (
                claim_rowid,
                citation[1],
                _pack_digest(str(citation[2])),
                citation[3],
                citation[4],
                (
                    None
                    if citation[5] is None
                    else _intern_digest(connection, str(citation[5]), digest_cache)
                ),
                citation[6],
                citation[7],
                citation[8],
                citation[9],
                citation[10],
                citation[11],
                citation[12],
                citation[13],
            )
        )
        _maybe_dirty_snapshot(
            str(citation[0]),
            citation[4],
            None if citation[5] is None else str(citation[5]),
            citation[11],
        )
    unavailable_rows.extend(diff_add_unavailable)
    for claim_rowid, body_d, cap_d, ident_json in diff_add_capture_bodies:
        capture_body_rows.append(
            (
                _intern_digest(connection, body_d, digest_cache),
                _intern_digest(connection, cap_d, digest_cache),
                claim_rowid,
                ident_json,
            )
        )
    for claim_rowid, f_item in diff_add_freshness:
        _stage_freshness(claim_rowid, f_item)

    # Path 3 full inserts.
    for identity in full_insert_ids:
        facts = delta.facts[identity]
        row = dict(facts.row)
        _new_status(identity, row)
        artifact_digest_id = _intern_digest(connection, str(row["artifact_digest"]), digest_cache)
        res_slot_id = _intern(connection, "intern_slots", "slot", str(row["res_slot"]), slot_cache)
        claim_type_id = (
            None
            if row["claim_type_digest"] is None
            else _intern_digest(connection, str(row["claim_type_digest"]), digest_cache)
        )
        if claim_type_id is not None and row.get("cardinality") is not None:
            claim_type_cardinalities[claim_type_id] = str(row["cardinality"])
        cursor = connection.execute(
            insert_fact_sql,
            (
                row["claim_id"],
                row["path"],
                artifact_digest_id,
                row["lifecycle"],
                row["predicate"],
                row["qualifier"],
                row["subject_path"],
                row["object_path"],
                res_slot_id,
                claim_type_id,
                row["lineage_complete"],
                row["verdict_json"],
                row["verdict"],
                row["currency"],
                row["status"],
                row["visible"],
                row["max_support_expiry_us"],
                row["set_args_json"],
                row["lower_us"],
                row["upper_us"],
                row["error_code"],
                row["error_detail"],
                row["citation_error"],
                row["account_captures"],
                row["is_key"],
            ),
        )
        new_rowid = cursor.lastrowid
        assert isinstance(new_rowid, int)
        claim_rowid = new_rowid
        for key in sorted(facts.reads):
            fact_read_rows.append(
                (
                    _intern(connection, "intern_read_keys", "read_key", key, read_key_cache),
                    claim_rowid,
                )
            )
        for citation in facts.citations:
            citation_rows.append(
                (
                    claim_rowid,
                    citation[1],
                    _pack_digest(str(citation[2])),
                    citation[3],
                    citation[4],
                    (
                        None
                        if citation[5] is None
                        else _intern_digest(connection, str(citation[5]), digest_cache)
                    ),
                    citation[6],
                    citation[7],
                    citation[8],
                    citation[9],
                    citation[10],
                    citation[11],
                    citation[12],
                    citation[13],
                )
            )
            _maybe_dirty_snapshot(
                identity,
                citation[4],
                None if citation[5] is None else str(citation[5]),
                citation[11],
            )
        for citation_id, capture_digest in facts.unavailable_citations:
            unavailable_rows.append((claim_rowid, citation_id, capture_digest))
        for capture, bodies in sorted(facts.capture_bodies.items()):
            if bodies is not None:
                capture_id = _intern_digest(connection, capture, digest_cache)
                for body, found in sorted(bodies.items()):
                    capture_body_rows.append(
                        (
                            _intern_digest(connection, body, digest_cache),
                            capture_id,
                            claim_rowid,
                            None if found is None else _json(list(found)),
                        )
                    )
        for f_item in facts.freshness:
            _stage_freshness(claim_rowid, f_item)
        if facts.freshness:
            delta.freshness_changed.add(identity)
        if facts.reobs_sync is not None:
            reobs_sync_upserts.append((claim_rowid, facts.reobs_sync[0], facts.reobs_sync[1]))
        for value in _json_list(row["input_digests"]):
            claim_input_rows.append((_intern_digest(connection, value, digest_cache), claim_rowid))
        for value in _json_list(row["lineage_digests"]):
            claim_lineage_rows.append(
                (_intern_digest(connection, value, digest_cache), claim_rowid)
            )
        for value in _json_list(row["pin_targets"]):
            claim_pin_rows.append((value, claim_rowid))
    if fact_read_rows:
        connection.executemany("INSERT OR IGNORE INTO fact_reads VALUES (?,?)", fact_read_rows)
    if citation_rows:
        connection.executemany(
            "INSERT INTO citation_commitments VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            citation_rows,
        )
    if unavailable_rows:
        connection.executemany("INSERT INTO citation_unavailable VALUES (?,?,?)", unavailable_rows)
    if capture_body_rows:
        connection.executemany("INSERT INTO capture_bodies VALUES (?,?,?,?)", capture_body_rows)
    if claim_input_rows:
        connection.executemany("INSERT OR IGNORE INTO claim_inputs VALUES (?,?)", claim_input_rows)
    if claim_lineage_rows:
        connection.executemany(
            "INSERT OR IGNORE INTO claim_lineage VALUES (?,?)", claim_lineage_rows
        )
    if claim_pin_rows:
        connection.executemany("INSERT OR IGNORE INTO claim_pins VALUES (?,?)", claim_pin_rows)
    if freshness_rows:
        connection.executemany(
            "INSERT INTO claim_freshness VALUES (?,?,?,?,?,?,?,?,?)", freshness_rows
        )
    if reobs_sync_deletes:
        connection.executemany(
            "DELETE FROM claim_reobs_sync WHERE claim_rowid=?", reobs_sync_deletes
        )
    if reobs_sync_upserts:
        connection.executemany(
            "INSERT INTO claim_reobs_sync VALUES (?,?,?) "
            "ON CONFLICT(claim_rowid) DO UPDATE SET "
            "reobs_seq=excluded.reobs_seq,evaluated_at_us=excluded.evaluated_at_us",
            reobs_sync_upserts,
        )
    if claim_type_cardinalities:
        connection.executemany(
            "INSERT OR REPLACE INTO claim_type_cardinality VALUES (?,?)",
            sorted(claim_type_cardinalities.items()),
        )
    for identity, status in delta.statuses.items():
        if identity not in delta.facts:
            changed = connection.execute(
                "UPDATE claim_facts SET status=? WHERE claim_id=? AND status IS NOT ?",
                (status, identity, status),
            ).rowcount
            if changed:
                moved.add(identity)
    for res_slot in sorted(delta.emptied_slots):
        emptied_id = _lookup_id(connection, "intern_slots", "slot", res_slot)
        if emptied_id is not None:
            connection.execute("DELETE FROM slot_status WHERE res_slot_id=?", (emptied_id,))
    for res_slot, result in sorted(delta.slots.items()):
        # Do not reuse per-delta intern caches here: emptied_slots or an
        # earlier slot_status claim_type_id update may reclaim an unreferenced
        # intern id mid-loop.
        res_slot_id = _intern(connection, "intern_slots", "slot", res_slot)
        slot_type_id = (
            None
            if result.claim_type_digest is None
            else _intern_digest(connection, result.claim_type_digest)
        )
        connection.execute(
            "INSERT INTO slot_status VALUES (?,?,?,?,?,NULL,NULL,?,?) ON CONFLICT(res_slot_id) "
            "DO UPDATE SET members=excluded.members,cardinality=excluded.cardinality,"
            "claim_type_id=excluded.claim_type_id,statuses=excluded.statuses,"
            "error_code=excluded.error_code,error_detail=excluded.error_detail",
            (
                res_slot_id,
                _json(list(result.members)),
                result.cardinality,
                slot_type_id,
                None if result.statuses is None else _json(result.statuses),
                None if result.error is None else result.error[0],
                None if result.error is None else result.error[1],
            ),
        )
    # A slot holds while every member's verdict does: the intersection of their intervals.
    for res_slot in sorted(delta.interval_slots - delta.emptied_slots):
        interval_id = _lookup_id(connection, "intern_slots", "slot", res_slot)
        if interval_id is not None:
            connection.execute(
                "UPDATE slot_status SET (lower_us,upper_us)=(SELECT max(lower_us),min(upper_us) "
                "FROM claim_facts WHERE res_slot_id=? AND lifecycle='live') WHERE res_slot_id=?",
                (interval_id, interval_id),
            )
    connection.executemany(
        "INSERT OR IGNORE INTO door_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", delta.door
    )
    for path, kind in sorted(delta.subjects.items()):
        connection.execute("DELETE FROM subject_shells WHERE path=?", (path,))
        if kind is not None:
            connection.execute("INSERT INTO subject_shells VALUES (?,?)", (path, kind))
    for path, mandate in sorted(delta.mandates.items()):
        connection.execute("DELETE FROM mandate_expiries WHERE path=?", (path,))
        if mandate is not None:
            connection.execute("INSERT INTO mandate_expiries VALUES (?,?,?)", (path, *mandate))
    for path, hold in sorted(delta.accepted_holds.items()):
        connection.execute("DELETE FROM accepted_unsure_holds WHERE path=?", (path,))
        if hold is not None:
            connection.execute(
                "INSERT INTO accepted_unsure_holds VALUES (?,?,?)", (path, hold[0], hold[1])
            )
    return moved


def _write_cursors(
    connection: sqlite3.Connection,
    delta: _Delta,
    *,
    heads: ReadHeads,
    at: datetime,
) -> None:
    """Record where this pass reached (``heads``), in the caller's one transaction."""

    connection.execute(
        "INSERT INTO cursors VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(singleton) DO UPDATE "
        "SET heads=excluded.heads,generation=excluded.generation,"
        "generation_oid=excluded.generation_oid,compiler=excluded.compiler,"
        "door_root=excluded.door_root,landing_log=excluded.landing_log,"
        "landing=excluded.landing,reobs_journal=excluded.reobs_journal,"
        "reobs=excluded.reobs,expire=excluded.expire,"
        "sweep=excluded.sweep,evaluated_at=excluded.evaluated_at",
        (
            heads.key(),
            heads.generation,
            heads.generation_oid,
            heads.compiler,
            delta.door_root,
            heads.landing_log,
            heads.landing,
            heads.reobs_journal,
            delta.reobs,
            heads.expire,
            heads.sweep,
            format_datetime(at),
        ),
    )


def _clear(connection: sqlite3.Connection) -> None:
    for table in (
        *TABLES,
        *_INTERN_TABLES,
        "claim_lineage_counts",
        "source_dependents",
        "claim_reobs_sync",
        "claim_type_cardinality",
        "cursors",
    ):
        if table != "tally":
            connection.execute(f"DELETE FROM {table}")
    connection.execute("UPDATE tally SET count=0")


# -- Layer 2 -----------------------------------------------------------------------


#: The fact columns each Layer 2 family reads of a Claim. A replaced fact whose
#: columns for a family are unchanged does not dirty that family's keys (early
#: cutoff); what a family reads besides facts arrives by its own subscription.
_THRESHOLD_READS = ("path", "artifact_digest", "lifecycle", "claim_type_digest")
_DOOR_READS = ("path", "artifact_digest", "lifecycle", "claim_type_digest")
_SLOT_READS = (
    "lifecycle",
    "res_slot",
    "conflict_slot",
    "artifact_digest",
    "claim_type_digest",
    "verdict_json",
    "status",
    "set_args_json",
    "error_code",
    "lower_us",
    "upper_us",
    "cardinality",
)
_SOURCE_READS = (
    "path",
    "artifact_digest",
    "lifecycle",
    "lineage_count",
    "lineage_complete",
    "visible",
    "verdict",
    "currency",
    "error_code",
    "lower_us",
    "upper_us",
)
_DEPENDENT_READS = (
    "path",
    "artifact_digest",
    "lifecycle",
    "input_digests",
    "pin_targets",
    "visible",
    "verdict",
    "currency",
    "lower_us",
    "upper_us",
)


def _moved(
    before: Mapping[str, Any] | None, after: Mapping[str, Any] | None, reads: tuple[str, ...]
) -> bool:
    return (None if before is None else tuple(before[c] for c in reads)) != (
        None if after is None else tuple(after[c] for c in reads)
    )


def _dirty_keys(
    connection: sqlite3.Connection, delta: _Delta, moved: set[str]
) -> set[tuple[str, str]]:
    """The Layer 2 keys a Layer 1 change set reaches, read through the post-change indexes.

    A replaced Claim dirties a family's keys only when the fact columns that
    family reads moved: its threshold and door keys, its own source key, every
    slot of the (predicate, Subject) it left or joined (a slot's interval spans
    all its contenders), and every source its inputs or pins name. Besides
    facts, each family is reached only by the records it reads (design 3): a
    live Claim's threshold by an examined door event or an accepted
    attestation member of its current version and by a change at one of its
    referents; a door by a new-capture door event or accepted member of its
    Claim; and every key by a landing of an object it read.
    """

    keys: set[tuple[str, str]] = set()
    replaced = set(delta.facts) | delta.removed
    after = _stored_facts(connection, replaced, include_lineage=False)
    res_slots: set[str] = set()
    conflict_slots: set[str] = set()
    source_ids: set[str] = set()
    dep_ids: set[str] = set()
    for identity in replaced:
        old, new = delta.before.get(identity), after.get(identity)
        if _moved(old, new, _THRESHOLD_READS) or (
            new is not None
            and new["lifecycle"] == "live"
            and (new["subject_path"] in delta.referents or new["object_path"] in delta.referents)
        ):
            keys.add((rows.THRESHOLD, identity))
        if _moved(old, new, _DOOR_READS) or (
            identity in delta.attachment_claims
            and (
                (old is not None and old.get("account_captures") is not None)
                or (new is not None and new.get("account_captures") is not None)
            )
        ):
            keys.add((rows.DOOR, identity))
        if _moved(old, new, _SOURCE_READS) or identity in delta.lineage_changed:
            source_ids.add(identity)
        if _moved(old, new, _SLOT_READS) or identity in delta.freshness_changed:
            for side in (old, new):
                if side is not None and side["lifecycle"] == "live":
                    if side.get("cardinality") == "many":
                        keys.add((rows.SLOT_CLAIM, identity))
                    else:
                        res_slots.add(str(side["res_slot"]))
                        conflict_slots.add(str(side["conflict_slot"]))
        if _moved(old, new, _DEPENDENT_READS):
            dep_ids.add(identity)
            for side in (old, new):
                if side is not None:
                    for target in _json_list(side["pin_targets"]):
                        if target.startswith("Claim:") and target != identity:
                            keys.add((rows.SOURCE, rows.source_edge_key(target, identity)))
    for row in _stored_facts(connection, moved - replaced, include_lineage=False).values():
        if row["lifecycle"] == "live":
            if row.get("cardinality") == "many":
                keys.add((rows.SLOT_CLAIM, str(row["claim_id"])))
            else:
                res_slots.add(str(row["res_slot"]))
    keys.update((rows.SLOT, slot) for slot in conflict_slots)
    res_slot_ids = tuple(
        sorted(_lookup_ids(connection, "intern_slots", "slot", tuple(sorted(res_slots))).values())
    )
    if res_slot_ids:
        keys.update(
            (rows.SLOT, _conflict_slot(str(row[0]), row[1]))
            for row in _int_rows(
                connection,
                "SELECT DISTINCT s.slot,f.qualifier FROM claim_facts f "
                "JOIN intern_slots s ON s.id=f.res_slot_id "
                "LEFT JOIN claim_type_cardinality ctc ON ctc.claim_type_id=f.claim_type_id "
                "WHERE f.lifecycle='live' AND coalesce(ctc.cardinality,'')!='many' "
                "AND f.res_slot_id IN ({marks})",
                res_slot_ids,
            )
        )

    def current_version(claim_id: str, artifact_digest: str) -> bool:
        fact = after.get(claim_id)
        return (
            fact is not None
            and fact["lifecycle"] == "live"
            and fact["artifact_digest"] == artifact_digest
        )

    for event in delta.door:
        claim_id, artifact_digest, basis = str(event[2]), str(event[5]), event[6]
        if basis == "new_capture":
            keys.add((rows.DOOR, claim_id))
        elif current_version(claim_id, artifact_digest):
            keys.add((rows.THRESHOLD, claim_id))
    for claim_id, basis, artifact_digest in delta.members:
        if basis == "new_capture":
            keys.add((rows.DOOR, claim_id))
        if current_version(claim_id, artifact_digest):
            keys.add((rows.THRESHOLD, claim_id))
    keys.update(
        (str(row[0]), str(row[1]))
        for row in _rows(
            connection,
            "SELECT family,key FROM row_reads WHERE read_key IN ({marks})",
            tuple(sorted(f"capture:{digest}" for digest in delta.landed)),
        )
    )
    if source_ids:
        for src in source_ids:
            for dep in delta.old_source_dependents.get(src, ()):
                if src != dep:
                    keys.add((rows.SOURCE, rows.source_edge_key(src, dep)))
        post_source_rowids = sorted(int(after[src]["_rowid"]) for src in source_ids if src in after)
        if post_source_rowids:
            for src_id, dep_id in _int_rows(
                connection,
                "SELECT DISTINCT sf.claim_id,df.claim_id "
                "FROM source_dependents sd "
                "JOIN claim_facts sf ON sf.id=sd.source_rowid "
                "JOIN claim_facts df ON df.id=sd.dep_rowid "
                "WHERE sd.source_rowid IN ({marks})",
                post_source_rowids,
            ):
                src, dep = str(src_id), str(dep_id)
                if src != dep:
                    keys.add((rows.SOURCE, rows.source_edge_key(src, dep)))
        for target, dep_id in _rows(
            connection,
            "SELECT cp.target,f.claim_id FROM claim_pins cp "
            "JOIN claim_facts f ON f.id=cp.claim_rowid "
            "WHERE cp.target IN ({marks})",
            tuple(sorted(source_ids)),
        ):
            src, dep = str(target), str(dep_id)
            if src != dep:
                keys.add((rows.SOURCE, rows.source_edge_key(src, dep)))
    if dep_ids:
        for dep in dep_ids:
            for src in delta.old_dep_sources.get(dep, ()):
                if src != dep:
                    keys.add((rows.SOURCE, rows.source_edge_key(src, dep)))
        post_dep_rowids = sorted(int(after[dep]["_rowid"]) for dep in dep_ids if dep in after)
        if post_dep_rowids:
            for src_id, dep_id in _int_rows(
                connection,
                "SELECT DISTINCT sf.claim_id,df.claim_id "
                "FROM source_dependents sd INDEXED BY source_dependents_by_dep "
                "JOIN claim_facts sf ON sf.id=sd.source_rowid "
                "JOIN claim_facts df ON df.id=sd.dep_rowid "
                "WHERE sd.dep_rowid IN ({marks})",
                post_dep_rowids,
            ):
                src, dep = str(src_id), str(dep_id)
                if src != dep:
                    keys.add((rows.SOURCE, rows.source_edge_key(src, dep)))
    keys.update(
        _subject_end_keys(
            connection, [(delta.before.get(identity), after.get(identity)) for identity in replaced]
        )
    )
    if delta.sources:
        keys.update(
            (rows.SNAPSHOT_SOURCE, rows.snapshot_source_claim_key(str(row[0]), str(row[1])))
            for row in _rows(
                connection,
                "SELECT DISTINCT c.source_id,f.claim_id "
                "FROM citation_commitments c INDEXED BY citation_commitments_by_snapshot_source "
                "JOIN claim_facts f ON f.id=c.claim_rowid "
                "WHERE c.source_id IN ({marks}) AND c.source_kind='snapshot'",
                tuple(sorted(delta.sources)),
            )
        )
    keys.update(
        (rows.SNAPSHOT_SOURCE, rows.snapshot_source_claim_key(source_id, claim_id))
        for source_id, claim_id in delta.snapshot_source_claims
    )
    return keys


#: What the subject-end rule reads of a Claim (``subject_end_entries``).
_END_READS = ("lifecycle", "visible", "is_key", "subject_path", "object_path")


def _subject_end_keys(
    connection: sqlite3.Connection,
    changes: Sequence[tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]],
) -> set[tuple[str, str]]:
    """The (end, pair) keys whose subject-end entries these Claim changes can move.

    - A Claim about a Subject moves that Subject's own links (its pair Claims,
      or a key part naming an end): only those keys, never an end's other pairs.
    - A Claim about an end moves every pair of that end only when the end's
      entries can change: its observation appears or disappears, or, while it
      stays unobserved, its retired observations change. An end observed
      before and after reaches nothing.

    Each probe is an indexed read sized by the Subjects the change names.
    """

    links: set[tuple[str, str]] = set()
    by_subject: dict[str, dict[str, tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]]]
    by_subject = {}
    for old, new in changes:
        if not _moved(old, new, _END_READS):
            continue
        for side in (old, new):
            if side is None:
                continue
            subject = str(side["subject_path"])
            by_subject.setdefault(subject, {})[str(side["claim_id"])] = (old, new)
            if side["is_key"] and side["object_path"] is not None:
                links.add((str(side["object_path"]), subject))
    if not by_subject:
        return set()
    subjects = tuple(sorted(by_subject))
    links.update(
        (str(row[0]), str(row[1]))
        for row in _rows(
            connection,
            "SELECT object_path,subject_path FROM claim_facts "
            "INDEXED BY claim_facts_by_key_subject "
            "WHERE is_key=1 AND lifecycle='live' "
            "AND object_path IS NOT NULL AND subject_path IN ({marks})",
            subjects,
        )
    )
    # Whether each changed Subject's entries as an end can move is decided first,
    # from its own Claims (bounded probes); only then are its pairs read, and an
    # end observed before and after never touches them.
    for subject in subjects:
        if _end_entries_moved(connection, subject, by_subject[subject]):
            links.update(
                (subject, str(row[0]))
                for row in connection.execute(
                    "SELECT subject_path FROM claim_facts INDEXED BY claim_facts_by_key_object "
                    "WHERE object_path=? AND lifecycle='live' AND is_key=1",
                    (subject,),
                )
            )
    return {(rows.END, rows.end_key(end, pair)) for end, pair in links}


def _end_entries_moved(
    connection: sqlite3.Connection,
    end: str,
    changed: Mapping[str, tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]],
) -> bool:
    """Whether changing these Claims about ``end`` can move its pairs' entries."""

    def observes(side: Mapping[str, Any] | None) -> bool:
        return side is not None and side["lifecycle"] == "live" and not side["is_key"]

    def retired(side: Mapping[str, Any] | None) -> bool:
        return side is not None and side["lifecycle"] == "retired" and not side["is_key"]

    # A live observation the change did not touch: observed before and after.
    live = connection.execute(
        "SELECT claim_id FROM claim_facts WHERE subject_path=? AND lifecycle='live' AND is_key=0 "
        "LIMIT ?",
        (end, len(changed) + 1),
    ).fetchall()
    if any(str(row[0]) not in changed for row in live):
        return False
    before = any(observes(old) for old, _new in changed.values())
    after = any(observes(new) for _old, new in changed.values())
    if before != after:
        return True
    if after:
        return False
    return any(retired(old) or retired(new) for old, new in changed.values())


def _expired_keys(connection: sqlite3.Connection, at: datetime) -> set[tuple[str, str]]:
    """Keys whose stored rows do not hold at ``at``: one range on each bound's index."""

    at_us = utc_microseconds(at)
    return {(str(row[0]), str(row[1])) for row in connection.execute(_EXPIRED_KEYS, (at_us, at_us))}


def _all_keys(
    instance: Any, connection: sqlite3.Connection, coordinate: AcceptedProjectionCoordinate
) -> set[tuple[str, str]]:
    """Every key a rebuild derives: each live Claim's threshold and slot, each door, each source."""

    keys: set[tuple[str, str]] = {
        (rows.END, rows.end_key(str(row[0]), str(row[1])))
        for row in connection.execute(
            "SELECT DISTINCT object_path,subject_path FROM claim_facts WHERE is_key=1 "
            "AND lifecycle='live' AND object_path IS NOT NULL"
        )
    }
    for claim_id, lifecycle, res_slot, qualifier, cardinality in connection.execute(
        "SELECT f.claim_id,f.lifecycle,s.slot,f.qualifier,ctc.cardinality FROM claim_facts f "
        "JOIN intern_slots s ON s.id=f.res_slot_id "
        "LEFT JOIN claim_type_cardinality ctc ON ctc.claim_type_id=f.claim_type_id"
    ):
        if lifecycle == "live":
            cid = str(claim_id)
            keys.add((rows.THRESHOLD, cid))
            if cardinality == "many":
                keys.add((rows.SLOT_CLAIM, cid))
            else:
                keys.add((rows.SLOT, _conflict_slot(str(res_slot), qualifier)))
    keys.update(
        (rows.SOURCE, rows.source_edge_key(str(row[0]), str(row[1])))
        for row in connection.execute(
            "SELECT DISTINCT lf.claim_id,inf.claim_id FROM claim_lineage AS l "
            "JOIN claim_inputs AS i ON i.digest_id=l.digest_id "
            "JOIN claim_facts AS lf ON lf.id=l.claim_rowid "
            "JOIN claim_facts AS inf ON inf.id=i.claim_rowid "
            "WHERE l.claim_rowid!=i.claim_rowid "
            "UNION "
            "SELECT cp.target,f.claim_id FROM claim_pins cp "
            "JOIN claim_facts f ON f.id=cp.claim_rowid "
            "WHERE cp.target LIKE 'Claim:%' AND cp.target!=f.claim_id"
        )
    )
    keys.update(
        (rows.DOOR, str(row[0]))
        for row in connection.execute(
            "SELECT DISTINCT claim_identity FROM door_events WHERE basis='new_capture'"
        )
    )
    with instance.bind_accepted_projection(coordinate) as projection:
        keys.update(
            (rows.DOOR, str(envelope.statement.claim_identity.qualified))
            for envelope in projection.typed.claim_attestations(basis="new_capture")
        )
    keys.update(
        (rows.SNAPSHOT_SOURCE, rows.snapshot_source_claim_key(str(row[0]), str(row[1])))
        for row in connection.execute(
            "SELECT DISTINCT c.source_id,f.claim_id "
            "FROM citation_commitments c INDEXED BY citation_commitments_by_snapshot_source "
            "JOIN claim_facts f ON f.id=c.claim_rowid "
            "WHERE c.source_id IS NOT NULL AND c.source_kind='snapshot'"
        )
    )
    return keys


@dataclass
class _Settlement:
    """What one settle wrote: its Layer 1 change sets in order, then its derived keys.

    Replaying it on the same stored state writes the same rows without
    deriving anything.
    """

    facts: list[_Delta] = field(default_factory=list)
    keys: rows.RowsDelta = field(default_factory=rows.RowsDelta)


def _replay(connection: sqlite3.Connection, settlement: _Settlement) -> None:
    for delta in settlement.facts:
        _apply_facts(connection, delta)
    rows.apply_dependents(connection, rows.apply(connection, settlement.keys))


def _settle(
    instance: Any,
    connection: sqlite3.Connection,
    *,
    coordinate: AcceptedProjectionCoordinate,
    at: datetime,
    delta: _Delta | None,
    rebuild: bool = False,
) -> _Settlement:
    """Apply a Layer 1 change set, bring every fact and key to ``at``, derive the keys it moved.

    Runs inside the caller's one transaction: the worker commits it, a read
    rolls it back. Every derivation reads Layer 1 through ``connection``, so
    it sees the facts exactly as this transaction leaves them.
    """

    from cruxible_core.service.discovery.next import DEFAULT_EXPIRING_WITHIN_MICROSECONDS
    from cruxible_core.service.evidence.evidence import ClaimVerdictReadContext

    settlement = _Settlement()
    keys: set[tuple[str, str]] = set()
    snap_lookup = _snapshot_source_digest_lookup(instance, coordinate)
    if rebuild:
        _clear(connection)
    if delta is not None:
        keys |= _dirty_keys(
            connection, delta, _apply_facts(connection, delta, snapshot_digest=snap_lookup)
        )
        settlement.facts.append(delta)
    again = _expired_facts(connection, at)
    if again:
        later = _derive(
            instance,
            ClaimVerdictReadContext(instance, coordinate),
            again,
            _stored_facts(connection, again, include_lineage=False),
            at=at,
            every_slot=False,
            load=lambda claim_ids: _stored_facts(connection, claim_ids, include_lineage=False),
            door=_door_captures((), lambda claim_ids: _stored_door_captures(connection, claim_ids)),
        )
        keys |= _dirty_keys(
            connection, later, _apply_facts(connection, later, snapshot_digest=snap_lookup)
        )
        settlement.facts.append(later)
    if rebuild:
        keys |= _all_keys(instance, connection, coordinate)
    keys |= _expired_keys(connection, at)
    context = rows.RowContext(
        instance,
        coordinate,
        connection,
        at=at,
        expiring_within=CanonicalDuration(microseconds=DEFAULT_EXPIRING_WITHIN_MICROSECONDS),
    )
    rows.derive(context, keys, settlement.keys)
    rows.apply_dependents(connection, rows.apply(connection, settlement.keys))
    return settlement


#: Every probe a pass or a read makes of the stored state: each one seek or one
#: range on a partial index, sized by its answer (pinned by plan tests).
#: The two interval unions name their indexes: to feed the UNION's merge in key
#: order, some SQLite builds (3.45 on Ubuntu) otherwise walk the whole table by
#: its primary key for the ``lower_us`` arm instead of sorting the few matches.
_EXPIRED_FACTS = (
    "SELECT claim_id FROM claim_facts INDEXED BY claim_facts_by_upper "
    "WHERE upper_us IS NOT NULL AND upper_us<=? "
    "UNION SELECT claim_id FROM claim_facts INDEXED BY claim_facts_by_lower "
    "WHERE lower_us IS NOT NULL AND lower_us>?"
)
_EXPIRED_KEYS = (
    "SELECT family,key FROM row_keys INDEXED BY row_keys_by_upper "
    "WHERE upper_us IS NOT NULL AND upper_us<=? "
    "UNION SELECT family,key FROM row_keys INDEXED BY row_keys_by_lower "
    "WHERE lower_us IS NOT NULL AND lower_us>?"
)
_BROKEN_KEYS = "SELECT family,key FROM row_keys WHERE error_code IS NOT NULL"
_BROKEN_OF_KEYS = (
    "SELECT key FROM row_keys WHERE family=? AND key IN ({marks}) AND error_code IS NOT NULL"
)
_BROKEN_FACTS = "SELECT claim_id FROM claim_facts WHERE error_code IS NOT NULL"
_BROKEN_RETIRED = (
    "SELECT claim_id FROM claim_facts WHERE lifecycle='retired' AND error_code IS NOT NULL "
    "ORDER BY path LIMIT 1"
)
_EXPIRING_SLOTS = (
    "SELECT s.slot,f.qualifier,f.claim_id,ctc.cardinality "
    "FROM claim_facts f INDEXED BY claim_facts_by_support_expiry "
    "JOIN intern_slots s ON s.id=f.res_slot_id "
    "LEFT JOIN claim_type_cardinality ctc ON ctc.claim_type_id=f.claim_type_id "
    "WHERE f.max_support_expiry_us IS NOT NULL "
    "AND f.max_support_expiry_us>? AND f.max_support_expiry_us<=? AND f.lifecycle='live'"
)
_KIND_COUNTS = "SELECT kind,live FROM subject_kind_counts ORDER BY kind"
_CITATION_ERROR = "SELECT 1 FROM claim_facts WHERE citation_error IS NOT NULL LIMIT 1"
_FIRST_OF_KIND = "SELECT path FROM subject_shells WHERE kind=? ORDER BY path LIMIT 1"
_EXPIRING_MANDATES = (
    "SELECT identity FROM mandate_expiries WHERE expires_at_us>? AND expires_at_us<=? "
    "ORDER BY identity"
)
_EARLIEST_END = (
    "SELECT upper_us FROM claim_facts WHERE upper_us IS NOT NULL ORDER BY upper_us LIMIT 1"
)
_KEYS_EARLIEST_END = (
    "SELECT upper_us FROM row_keys WHERE upper_us IS NOT NULL ORDER BY upper_us LIMIT 1"
)


def _earliest_end(connection: sqlite3.Connection) -> int | None:
    """The earliest instant a stored fact or key stops holding: one seek on each index."""

    ends = [
        int(row[0])
        for query in (_EARLIEST_END, _KEYS_EARLIEST_END)
        for row in (connection.execute(query).fetchone(),)
        if row is not None
    ]
    return min(ends) if ends else None


def _arm(instance: Any, upper_us: int | None) -> None:
    from datetime import UTC, timedelta

    if upper_us is None:
        cancel_deadline(instance, NEXT_EXPIRE)
    else:
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        schedule_deadline(instance, NEXT_EXPIRE, epoch + timedelta(microseconds=upper_us))


def _load_facts(instance: Any, claim_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    with _STATE.open(instance, create=False) as connection:
        if connection is None:
            raise _StateGone
        return _stored_facts(connection, claim_ids, include_lineage=False)


@dataclass(frozen=True)
class _Change:
    """One Layer 1 change set past the stored cursors, and its instant."""

    delta: _Delta
    at: datetime


def _changes(
    instance: Any,
    original: _Cursors,
    heads: ReadHeads,
    *,
    now: datetime,
    connection: sqlite3.Connection | None = None,
    swept: _Rewritten | None = None,
) -> _Change | None:
    """The Layer 1 change set from the stored cursors to ``heads``, or None when they
    cannot reach it (only a rebuild, or a fold at ``heads``, will do).

    A read passes the ``connection`` it holds, so the stored state stands still
    throughout. The worker derives outside any lock (verdicts are the expensive
    part), and ``_StateGone`` says the stored state moved or vanished meanwhile.
    """

    from cruxible_core.evidence.claim_attestation_store import ClaimAttestationStoreError
    from cruxible_core.service.evidence.evidence import ClaimVerdictReadContext

    if not _cursors_hold(instance, original, heads):
        return None
    try:
        door_root, events = instance.claim_attestation_evidence_store().events_after(
            original.door_root, through=heads.door_root
        )
    except ClaimAttestationStoreError as exc:
        if exc.error_code != "cruxible.claim_attestation.attestation_head_unknown":
            raise
        return None
    door_rows = [_door_row(*event) for event in events]
    load: Callable[[Sequence[str]], dict[str, dict[str, Any]]]
    door_stored: Callable[[Sequence[str]], dict[str, set[str]]]
    if connection is not None:
        touched = _touched(instance, connection, original, heads, door_rows, now=now)
        stored = _stored_facts(connection, touched.claims, include_lineage=False)
        attachment_changes = _prefetch_attachment_state(
            connection, stored, touched.attachment_changes
        )
        revision_states = _prefetch_revision_state(connection, stored, touched.revision_only_claims)
        load = partial(_stored_facts, connection, include_lineage=False)
        door_stored = partial(_stored_door_captures, connection)
    else:
        with _STATE.open(instance, create=False) as opened:
            if opened is None or _read_cursors(opened) != original:
                raise _StateGone
            touched = _touched(instance, opened, original, heads, door_rows, now=now, swept=swept)
            stored = _stored_facts(opened, touched.claims, include_lineage=False)
            attachment_changes = _prefetch_attachment_state(
                opened, stored, touched.attachment_changes
            )
            revision_states = _prefetch_revision_state(opened, stored, touched.revision_only_claims)
        load = partial(_load_facts, instance)
        door_stored = partial(_load_door_captures, instance)
    delta = _derive(
        instance,
        ClaimVerdictReadContext(instance, heads.coordinate),
        touched.claims,
        stored,
        at=touched.at,
        every_slot=False,
        load=load,
        door=_door_captures(door_rows, door_stored),
        attachment_changes=attachment_changes,
        attachment_claims=touched.attachment_claims,
        revision_states=revision_states,
        examined_door_claims=touched.examined_door_claims,
        prev_generation=original.generation,
        prev_evaluated_at=touched.prev_evaluated_at,
    )
    delta.door = door_rows
    delta.door_root = door_root
    delta.reobs = touched.reobs
    delta.landed = touched.landed
    delta.members = touched.members
    delta.accepted_holds = touched.accepted_holds
    delta.referents = touched.referents
    delta.sources = touched.sources
    delta.attachment_claims = set(touched.attachment_claims)
    if touched.shells:
        delta.subjects, delta.mandates = _shells(instance, heads.coordinate, touched.shells)
    if touched.sources:
        delta.non_workspace_sources = _non_workspace_sources(
            instance, heads.coordinate, touched.sources
        )
    return _Change(delta, touched.at)


@unpositioned_operation
def catch_up(instance: Any, *, now: datetime) -> None:
    """Move facts and rows to the current heads: from the records past each cursor, else rebuild."""

    # Settle any landing a writer left unfinished, so its completion is a row to follow.
    instance.body_store().landings.reconcile()
    # A sweep's damage records land before the heads, so this pass derives with them.
    swept = _sweep_damage(instance)
    heads = read_heads(instance)
    with _STATE.open(instance) as connection:
        assert connection is not None
        original = _read_cursors(connection)
    if original is not None and original.heads == heads.key():
        return
    # One catch-up step reads the accepted head hundreds of times (per derived
    # Claim, per resolved slot): inside the scope each read reuses one bound
    # projection instead of binding and verifying the piece again. Bind-only: a
    # cold catch-up derives every Claim, and a request scope would hold every
    # parse and derivation it made until the pass ends.
    scope = getattr(instance, "projection_bind_scope", None)
    with (
        nullcontext() if scope is None else scope(),
        reading_at(heads.positions),
        recording_body_identities(),
    ):
        _catch_up_to(instance, heads, original, now=now, swept=swept)


def _catch_up_to(
    instance: Any,
    heads: ReadHeads,
    original: _Cursors | None,
    *,
    now: datetime,
    swept: _Rewritten | None = None,
) -> None:
    try:
        change = (
            None if original is None else _changes(instance, original, heads, now=now, swept=swept)
        )
    except _StateGone:
        return  # another pass moved the state; the next pass starts from there
    rebuild = change is None
    # A build from nothing derives every Claim: say so where the daemon logs it.
    progress = (
        slow_step(
            "next_facts_build",
            instance_id=instance.descriptor.instance_id,
            reason="cold_start" if original is None else "cursors_not_followable",
        )
        if rebuild
        else nullcontext()
    )
    with progress as step:
        if change is None:
            change = _Change(_rebuild(instance, heads, at=now), now)
        with _STATE.open(instance) as connection:
            assert connection is not None
            if _read_cursors(connection) != original:
                return  # another catch-up moved the state; the next pass starts from there
            _settle(
                instance,
                connection,
                coordinate=heads.coordinate,
                at=change.at,
                delta=change.delta,
                rebuild=rebuild,
            )
            _write_cursors(connection, change.delta, heads=heads, at=change.at)
            # Armed before the commit: no published fact or row is left without its
            # refresh signal. An early fire is a no-op pass that arms again.
            _arm(instance, _earliest_end(connection))
            if step is not None:
                step.set(claims=len(change.delta.facts), slots=len(change.delta.slots))
    # The persisted heads are the worker revision. A sweep alone is housekeeping.
    if (
        original is None
        or original.heads != replace(heads, sweep=original.sweep).key()
        or (swept and (swept.claims or swept.moved))
    ):
        emit_event(
            instance,
            "next_changed",
            generation_git_oid=heads.generation_oid,
            detail={"generation": heads.generation},
        )


@dataclass(frozen=True)
class Rebuilt:
    """What a repair rebuilt: Claims with facts, row keys and stored rows."""

    claims: int
    keys: int
    rows: int


def rebuild(instance: Any, *, now: datetime) -> Rebuilt:
    """Drop every next table and derive them again from nothing (R6).

    The operator's repair for state the worker cannot follow forward: the
    whole population is derived, as on a cold start, and the part's error is
    cleared. Reads fold until it lands.
    """

    _STATE.reset(instance)
    with _OVERLAYS_LOCK:
        for key in [key for key in _OVERLAYS if key[0] == str(instance.root)]:
            del _OVERLAYS[key]
    catch_up(instance, now=now)
    _PART.match(instance, now=now, daemon_id="rebuild")
    with _STATE.open(instance) as connection:
        assert connection is not None
        counts = [
            int(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
            for table in ("claim_facts", "row_keys", "claim_rows")
        ]
    return Rebuilt(*counts)


# -- reads -------------------------------------------------------------------------


@dataclass(frozen=True)
class ServedRows:
    """Stored Claim rows at the head, caught up to one read's instant, in the fold's order.

    ``holds`` decides each row's ``unsure`` hold over exactly these rows' Claims.
    """

    rows: tuple[PlaybillNextItemV1, ...]
    holds: _Holds
    #: Each kind with live Subjects: (kind, live count, first path), in kind order.
    #: None on a read of a few Claims' keys.
    subject_kinds: tuple[tuple[str, int, str], ...] | None = None
    #: Live ProcedureMandates expiring within the read's lead, in identity order.
    expiring_mandates: tuple[str, ...] | None = None
    #: The citation commitments the read asked for, by id: of these citation ids,
    #: or every one that names a workspace source (live visible Claims only).
    citations: dict[str, Any] | None = None
    #: Of the same citations, the ones whose cited Capture envelope could not be
    #: read: (citation_id, capture_digest, claim_id). Named in a row, never raised.
    citations_unavailable: tuple[tuple[str, str, str], ...] | None = None
    #: Whether some live visible Claim's citations failed for another reason
    #: entirely (the fold refuses, as this read does too).
    citation_error: bool = False
    #: True when ``citations`` was a ``SourceCitationRequest`` and at least one
    #: live visible cited workspace source exists outside ``source_ids``.
    unobserved_sources_omitted: bool = False
    #: The projection-backed Claims the read asked for, by qualified identity:
    #: (resolution status, visible), or None for a Claim whose facts failed.
    backed: dict[str, tuple[str, bool] | None] | None = None
    #: The heads the rows were read at: the read's recorded positions.
    heads: ReadHeads | None = None


@dataclass(frozen=True)
class SourceCitationRequest:
    """Commitments for an explicit UTF-8 sorted set of workspace ``source_id``s."""

    source_ids: tuple[str, ...]


@dataclass(frozen=True)
class ClaimCitationRequest:
    """Commitments for specific Claim identities, optionally limited to ``source_ids``."""

    claim_ids: tuple[str, ...]
    source_ids: tuple[str, ...] | None = None


#: The citation commitments a workspace read asks for: those of these citation ids,
#: those of an explicit sorted set of workspace source ids, those of specific Claims,
#: every one naming a workspace source ("sources"), or none.
CitationRequest = (
    Literal["sources"] | SourceCitationRequest | ClaimCitationRequest | tuple[str, ...] | None
)

#: Recent read settlements, by (instance, stored heads, read heads).
_OVERLAYS: OrderedDict[tuple[str, str, str], "_Settlement"] = OrderedDict()
_OVERLAYS_LOCK = threading.Lock()
_OVERLAY_CAPACITY = 8


def _overlay(
    instance: Any,
    connection: sqlite3.Connection,
    original: _Cursors,
    heads: ReadHeads,
    *,
    now: datetime,
) -> bool:
    """Settle, in the read's held transaction, what the worker has not followed up to
    ``heads``; False when the stored cursors cannot reach them.

    The first read of a (stored, read) heads pair derives the Layer 1 change set
    and settles it and the Layer 2 keys it dirties; every later read of the pair
    replays that settlement and derives nothing. A read at another instant then
    derives only what does not hold at its instant.
    """

    key = (str(instance.root), original.heads, heads.key())
    with _OVERLAYS_LOCK:
        cached = _OVERLAYS.get(key)
        if cached is not None:
            _OVERLAYS.move_to_end(key)
    if cached is not None:
        _replay(connection, cached)
        return True
    change = _changes(instance, original, heads, now=now, connection=connection)
    if change is None:
        return False
    settlement = _settle(
        instance, connection, coordinate=heads.coordinate, at=change.at, delta=change.delta
    )
    with _OVERLAYS_LOCK:
        _OVERLAYS[key] = settlement
        while len(_OVERLAYS) > _OVERLAY_CAPACITY:
            _OVERLAYS.popitem(last=False)
    return True


_T = TypeVar("_T")


def _serving(
    instance: Any,
    *,
    coordinate: AcceptedProjectionCoordinate | None,
    door_head: str | None,
    evaluation_time: datetime,
    read: Callable[[sqlite3.Connection, AcceptedProjectionCoordinate], _T],
    heads: ReadHeads | None = None,
) -> tuple[_T, ReadHeads] | None:
    """Run ``read`` on the stored state brought to one recorded set of heads and to
    ``evaluation_time``: a point-in-time read.

    Holding the state (the worker cannot move it meanwhile), the read records
    once where every log stands -- at ``coordinate`` or ``door_head`` when the
    caller pins one, else where it is now -- and answers as of exactly those
    heads, which it returns with the answer. Whatever the worker has not
    followed up to them is replayed from the overlay and every fact or key that
    does not hold at the instant is derived again, at those heads, all in a
    transaction rolled back after ``read`` (reads never write this state).
    Writes that land meanwhile are not in the answer; nothing retries or refuses.
    ``heads`` already recorded by an encompassing read are read at instead, so
    every part of that read answers as of one set of heads.

    None means fold, at the same heads: the worker disabled, its state cold or
    of another format, or stored cursors that cannot reach the heads (a rebuild
    due, or a pin the worker has already passed, R8).
    """

    if not _PART.active(instance):
        return None
    with _STATE.open(instance, create=False) as connection:
        if connection is None:
            return None
        # The stored state stands still from here to the rollback.
        connection.execute("SAVEPOINT served")
        try:
            original = _read_cursors(connection)
            if original is None:
                return None
            # Recorded after the cursors, so current heads are never behind them;
            # heads recorded earlier may be, and then the cursors cannot reach them.
            if heads is None:
                heads = read_heads(instance, coordinate=coordinate, door_head=door_head)
            with reading_at(heads.positions):
                if original.heads != heads.key() and not _overlay(
                    instance, connection, original, heads, now=evaluation_time
                ):
                    return None
                _settle(
                    instance,
                    connection,
                    coordinate=heads.coordinate,
                    at=evaluation_time,
                    delta=None,
                )
                result = read(connection, heads.coordinate)
        finally:
            connection.execute("ROLLBACK TO served")
            connection.execute("RELEASE served")
    return result, heads


def served_cited_source_digests(
    instance: Any,
    *,
    coordinate: AcceptedProjectionCoordinate | None,
    source_ids: Sequence[str] | None = None,
) -> dict[str, str] | None:
    """Unique recorded ``source_digest`` per cited non-snapshot source, from Layer 1.

    Reads the maintained ``citation_commitments`` table via
    ``citation_commitments_by_source`` (no new store or persisted format).
    A ``source_id`` is returned ONLY when every live citation to it records a
    non-null ``source_digest_id`` and all of them share one exact digest; a
    multi-version source cited at two or more digests is omitted so the client
    must send its contents for coverage resolution. Returns ``None`` when the
    worker state is cold, disabled, or cannot serve ``coordinate``.
    """

    from datetime import UTC, datetime

    def _read_digests(
        connection: sqlite3.Connection, _at_coordinate: AcceptedProjectionCoordinate
    ) -> dict[str, str]:
        if source_ids is not None:
            wanted = tuple(sorted(set(source_ids), key=lambda item: item.encode("utf-8")))
            if not wanted:
                return {}
            rows_found = _rows(
                connection,
                "SELECT c.source_id,"
                " count(DISTINCT c.source_digest_id),"
                " sum(CASE WHEN c.source_digest_id IS NULL THEN 1 ELSE 0 END),"
                " min(sd.digest) "
                "FROM citation_commitments c "
                "INDEXED BY citation_commitments_by_source "
                "LEFT JOIN intern_digests sd ON sd.id = c.source_digest_id "
                "WHERE c.source_id IN ({marks}) "
                "AND (c.source_kind IS NULL OR c.source_kind != 'snapshot') "
                "GROUP BY c.source_id",
                wanted,
            )
        else:
            rows_found = connection.execute(
                "SELECT c.source_id,"
                " count(DISTINCT c.source_digest_id),"
                " sum(CASE WHEN c.source_digest_id IS NULL THEN 1 ELSE 0 END),"
                " min(sd.digest) "
                "FROM citation_commitments c "
                "INDEXED BY citation_commitments_by_source "
                "LEFT JOIN intern_digests sd ON sd.id = c.source_digest_id "
                "WHERE c.source_id IS NOT NULL "
                "AND (c.source_kind IS NULL OR c.source_kind != 'snapshot') "
                "GROUP BY c.source_id"
            ).fetchall()
        digests: dict[str, str] = {}
        for source_id, distinct_count, null_count, min_digest in sorted(
            rows_found, key=lambda item: str(item[0]).encode("utf-8")
        ):
            if int(null_count) == 0 and int(distinct_count) == 1 and min_digest is not None:
                digests[str(source_id)] = _unpack_digest(min_digest)
        return digests

    served = _serving(
        instance,
        coordinate=coordinate,
        door_head=None,
        evaluation_time=datetime.now(UTC),
        read=_read_digests,
    )
    if served is None:
        return None
    found, _heads = served
    return found


def served_stale_based_on_claims(
    instance: Any,
    *,
    coordinate: AcceptedProjectionCoordinate | None,
    door_head: str | None,
    evaluation_time: datetime,
) -> tuple[str, ...] | None:
    """Stale ``based-on`` dependent Claim identities served from Layer 2, or None if cold.

    Reads only the ``dependency`` row family (seeking ``claim_rows`` on its
    primary-key prefix ``family='dependency'``), never scanning unrelated
    finding families or computing full-queue holds.
    """

    from cruxible_client.contracts.claims import BASED_ON_CLAIM_PIN_ROLE

    def _read_based_on_seeds(
        connection: sqlite3.Connection, _at_coordinate: AcceptedProjectionCoordinate
    ) -> tuple[str, ...]:
        seeds: set[str] = set()
        for key, raw_json in connection.execute(
            "SELECT key, row_json FROM claim_rows WHERE family=? ORDER BY key, ordinal",
            (rows.DEPENDENCY,),
        ):
            payload = json.loads(str(raw_json))
            detail = payload.get("detail") if isinstance(payload, Mapping) else None
            stale_inputs = detail.get("stale_inputs") if isinstance(detail, Mapping) else None
            if not isinstance(stale_inputs, list):
                continue
            if any(
                isinstance(entry, Mapping) and entry.get("pin_role") == BASED_ON_CLAIM_PIN_ROLE
                for entry in stale_inputs
            ):
                seeds.add(str(key).removeprefix("Claim:"))
        return tuple(sorted(seeds, key=lambda item: item.encode("ascii")))

    served = _serving(
        instance,
        coordinate=coordinate,
        door_head=door_head,
        evaluation_time=evaluation_time,
        read=_read_based_on_seeds,
    )
    if served is None:
        return None
    found, _heads = served
    return found


def served_claim_rows(
    instance: Any,
    *,
    coordinate: AcceptedProjectionCoordinate | None,
    door_head: str | None,
    evaluation_time: datetime,
    expiring_within: CanonicalDuration,
    claims: Iterable[str] | None = None,
    holds_only: bool = True,
    citations: CitationRequest = None,
    backed: Iterable[str] = (),
    heads: ReadHeads | None = None,
) -> ServedRows | None:
    """The Claim rows next would fold, served from Layer 2, or None to fold.

    The read records its heads once (``_serving``): a ``coordinate`` or
    ``door_head`` given is where it reads, one left None is where that log
    stands now; the rows carry the heads they were served at (``heads``), and
    the caller reads the rest of its answer at them.
    ``claims`` reads only those Claims' keys -- their threshold, door and
    dependency rows and their slots' -- instead of the whole queue. When
    ``holds_only`` is True (the default for ``claim_unsure_holds``), the read
    short-circuits with empty rows if none of the Claims or their slot
    contenders have an active unsure hold; when False, it returns their Claim
    rows, holds, and any requested ``citations``.
    ``citations`` also reads the maintained citation commitments a workspace
    observation asks about, and ``backed`` the resolution status and
    visibility of the Claims its projection markers are backed by.
    ``heads`` an encompassing read already recorded are read at instead.
    """

    selected = None if claims is None else tuple(claims)
    wanted = tuple(sorted(set(backed)))
    served = _serving(
        instance,
        coordinate=coordinate,
        door_head=door_head,
        heads=heads,
        evaluation_time=evaluation_time,
        read=lambda connection, at_coordinate: _read_served(
            instance,
            connection,
            coordinate=at_coordinate,
            evaluation_time=evaluation_time,
            expiring_within=expiring_within,
            claims=selected,
            holds_only=holds_only,
            citations=citations,
            backed=wanted,
        ),
    )
    if served is None:
        return None
    found, heads = served
    return replace(found, heads=heads)


def _selected_keys(connection: sqlite3.Connection, claims: Sequence[str]) -> set[tuple[str, str]]:
    """These Claims' own keys and their slots': what a hold over them reads."""

    keys: set[tuple[str, str]] = set()
    for claim_id in claims:
        keys.update(
            ((rows.THRESHOLD, claim_id), (rows.DOOR, claim_id), (rows.DEPENDENCY, claim_id))
        )
    wanted = tuple(sorted(set(claims)))
    for row in _rows(
        connection,
        "SELECT f.claim_id,s.slot,f.qualifier,ctc.cardinality FROM claim_facts f "
        "JOIN intern_slots s ON s.id=f.res_slot_id "
        "LEFT JOIN claim_type_cardinality ctc ON ctc.claim_type_id=f.claim_type_id "
        "WHERE f.lifecycle='live' AND f.claim_id IN ({marks})",
        wanted,
    ):
        if row[3] == "many":
            keys.add((rows.SLOT_CLAIM, str(row[0])))
        else:
            keys.add((rows.SLOT, _conflict_slot(str(row[1]), row[2])))
    keys.update(
        (rows.SNAPSHOT_SOURCE, rows.snapshot_source_claim_key(str(row[0]), str(row[1])))
        for row in _rows(
            connection,
            "SELECT DISTINCT c.source_id,f.claim_id FROM citation_commitments c "
            "JOIN claim_facts f ON f.id=c.claim_rowid "
            "WHERE f.claim_id IN ({marks}) AND c.source_kind='snapshot' "
            "AND c.source_id IS NOT NULL",
            wanted,
        )
    )
    return keys


def _broken_keys(
    connection: sqlite3.Connection, keys: set[tuple[str, str]] | None
) -> set[tuple[str, str]]:
    """The keys whose stored derivation failed: of these keys (one seek each), or all."""

    if keys is None:
        return {(str(row[0]), str(row[1])) for row in connection.execute(_BROKEN_KEYS)}
    broken: set[tuple[str, str]] = set()
    for family in sorted({family for family, _key in keys}):
        wanted = sorted(key for found, key in keys if found == family)
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            broken.update(
                (family, str(row[0]))
                for row in connection.execute(
                    _BROKEN_OF_KEYS.format(marks=",".join("?" for _ in chunk)), (family, *chunk)
                )
            )
    return broken


def _slot_order(connection: sqlite3.Connection, slot: str) -> bytes:
    """Where the fold reaches a slot: at its first live member, in identity order."""

    parsed = json.loads(slot)
    qualifier = parsed.pop("qualifier", None)
    res_slot_id = _lookup_id(connection, "intern_slots", "slot", _json(parsed))
    if res_slot_id is None:
        return slot.encode()
    row = connection.execute(
        "SELECT min(claim_id) FROM claim_facts "
        "WHERE res_slot_id=? AND qualifier IS ? AND lifecycle='live'",
        (res_slot_id, qualifier),
    ).fetchone()
    return (slot if row is None or row[0] is None else str(row[0])).encode()


def _refuse_errors(
    instance: Any,
    connection: sqlite3.Connection,
    *,
    coordinate: AcceptedProjectionCoordinate,
    evaluation_time: datetime,
    keys: set[tuple[str, str]] | None,
) -> None:
    """Refuse as the fold refuses (R4): its first failure among the broken keys, strictly.

    The fold takes its families in order -- thresholds by Claim identity,
    slots by their first member, the door's observations in one sequence
    across every Claim, then dependency sources -- and stops at the first
    failure, so the broken keys are derived again strictly in that order: the
    door's together, observation by observation (``rows.door_keys``). A key
    whose strict derivation now succeeds is applied in its place. A whole read
    also refuses a broken retired Claim, which the dependency fold reads with
    every Claim's facts.
    """

    from cruxible_core.service.discovery.next import DEFAULT_EXPIRING_WITHIN_MICROSECONDS

    broken = _broken_keys(connection, keys)
    if broken:
        context = rows.RowContext(
            instance,
            coordinate,
            connection,
            at=evaluation_time,
            expiring_within=CanonicalDuration(microseconds=DEFAULT_EXPIRING_WITHIN_MICROSECONDS),
        )
        context.strict = True
        derived = rows.RowsDelta()

        def of(family: str) -> list[str]:
            return sorted(
                (key for found, key in broken if found == family), key=lambda key: key.encode()
            )

        for key in of(rows.THRESHOLD):
            derived.keys[(rows.THRESHOLD, key)] = rows.threshold_key(context, key)
        slot_and_claim = [
            (_slot_order(connection, key), rows.SLOT, key) for key in of(rows.SLOT)
        ] + [(key.encode(), rows.SLOT_CLAIM, key) for key in of(rows.SLOT_CLAIM)]
        for _order, family, key in sorted(slot_and_claim):
            derived.keys[(family, key)] = rows.derive_one(context, family, key)
        for key, result in rows.door_keys(context, of(rows.DOOR)).items():
            derived.keys[(rows.DOOR, key)] = result
        for key, result in rows.source_keys(context, of(rows.SOURCE)).items():
            derived.keys[(rows.SOURCE, key)] = result
        for key, result in rows.snapshot_source_keys(context, of(rows.SNAPSHOT_SOURCE)).items():
            derived.keys[(rows.SNAPSHOT_SOURCE, key)] = result
        rows.apply_dependents(connection, rows.apply(connection, derived))
    if keys is not None:
        return
    retired = connection.execute(_BROKEN_RETIRED).fetchone()
    if retired is None:
        return
    from cruxible_core.service.discovery.query import verify_retired_claim_adjudication
    from cruxible_core.service.evidence.evidence import service_evaluate_playbill_claim_verdict

    if connection.execute("SELECT 1 FROM claim_inputs LIMIT 1").fetchone() is None:
        # No Claim consumes an input: the fold checks only the retired adjudications.
        verify_retired_claim_adjudication(instance, coordinate=coordinate)
        return
    service_evaluate_playbill_claim_verdict(
        instance,
        claim_identity=str(retired[0]),
        evaluation_time=evaluation_time,
        at=AcceptedCoordinate.from_internal(coordinate),
    )


def _read_served(
    instance: Any,
    connection: sqlite3.Connection,
    *,
    coordinate: AcceptedProjectionCoordinate,
    evaluation_time: datetime,
    expiring_within: CanonicalDuration,
    claims: tuple[str, ...] | None,
    holds_only: bool = True,
    citations: CitationRequest = None,
    backed: tuple[str, ...] = (),
) -> ServedRows:
    from cruxible_core.service.discovery.next import DEFAULT_EXPIRING_WITHIN_MICROSECONDS

    keys = None if claims is None else _selected_keys(connection, claims)
    if claims is not None and holds_only:
        # A hold over a few Claims is decided over their slots' contenders too,
        # and with no hold on any of them nothing is read, as the fold decides.
        population = _with_contenders(connection, claims)
        holds = _served_holds(
            instance,
            connection,
            coordinate=coordinate,
            evaluation_time=evaluation_time,
            named=population,
        )
        if not holds:
            return ServedRows(rows=(), holds=holds)
    _refuse_errors(
        instance, connection, coordinate=coordinate, evaluation_time=evaluation_time, keys=keys
    )
    found = rows.stored_rows(connection, keys)
    if any(order[0] == rows.FAMILY_RANK[rows.SNAPSHOT_SOURCE] for order, _item in found):
        from cruxible_core.service.discovery.next import _refresh_drift_coordinate

        public_coordinate = AcceptedCoordinate.from_internal(coordinate)
        selected_set = None if claims is None else set(claims)
        refreshed: list[tuple[tuple[Any, ...], PlaybillNextItemV1]] = []
        for order, item in found:
            if order[0] == rows.FAMILY_RANK[rows.SNAPSHOT_SOURCE]:
                if selected_set is not None and item.subject_identity not in selected_set:
                    continue
                item = _refresh_drift_coordinate(item, public_coordinate)
            refreshed.append((order, item))
        found = refreshed
    if expiring_within.microseconds != DEFAULT_EXPIRING_WITHIN_MICROSECONDS:
        found = _recomposed(
            instance,
            connection,
            coordinate=coordinate,
            evaluation_time=evaluation_time,
            expiring_within=expiring_within,
            found=found,
            keys=keys,
        )
    items = tuple(item for _order, item in found)
    if claims is not None:
        if holds_only:
            return ServedRows(rows=items, holds=holds)
        selected_set = set(claims)
        items = tuple(
            item
            for item in items
            if item.subject_identity in selected_set
            or (
                item.reason == "claim_conflicted"
                and any(rel in selected_set for rel in item.related_identities)
            )
        )
        holds = _served_holds(
            instance,
            connection,
            coordinate=coordinate,
            evaluation_time=evaluation_time,
            named=_named_in(items),
        )
        commitments, citation_error, citations_unavailable = _served_citations(
            connection, citations
        )
        return ServedRows(
            rows=items,
            holds=holds,
            citations=commitments,
            citations_unavailable=citations_unavailable,
            citation_error=citation_error,
        )
    holds = _served_holds(
        instance,
        connection,
        coordinate=coordinate,
        evaluation_time=evaluation_time,
        named=_named_in(items),
    )
    start = utc_microseconds(evaluation_time)
    assert start is not None
    kinds = tuple(
        (str(kind), int(live), str(first))
        for kind, live in connection.execute(_KIND_COUNTS).fetchall()
        for (first,) in (connection.execute(_FIRST_OF_KIND, (kind,)).fetchone(),)
    )
    mandates = tuple(
        str(row[0])
        for row in connection.execute(
            _EXPIRING_MANDATES, (start, start + expiring_within.microseconds)
        )
    )
    commitments, citation_error, citations_unavailable = _served_citations(connection, citations)
    unobserved_sources_omitted = (
        _has_other_cited_workspace_source(connection, citations.source_ids)
        if isinstance(citations, SourceCitationRequest)
        else False
    )
    return ServedRows(
        rows=items,
        holds=holds,
        subject_kinds=kinds,
        expiring_mandates=mandates,
        citations=commitments,
        citations_unavailable=citations_unavailable,
        citation_error=citation_error,
        unobserved_sources_omitted=unobserved_sources_omitted,
        backed=_served_backings(connection, backed) if backed else None,
    )


def _served_backings(
    connection: sqlite3.Connection, claims: tuple[str, ...]
) -> dict[str, tuple[str, bool] | None]:
    """Each live backed Claim's resolution status and projection visibility, from Layer 1.

    The facts hold at the read's instant, their statuses resolved over every
    contender of each slot, and ``visible`` is the projection visibility rule
    (the Subject accepted, the verdict and currency ones the policy shows), so
    a projection check takes them in place of deriving its backings' verdicts.
    A Claim whose facts or slot failed maps to None: the check derives it.
    """

    found: dict[str, tuple[str, bool] | None] = {}
    for claim_id, status, visible, error in _rows(
        connection,
        "SELECT claim_id,status,visible,error_code FROM claim_facts "
        "WHERE lifecycle='live' AND claim_id IN ({marks})",
        claims,
    ):
        found[str(claim_id)] = (
            None
            if error is not None or status is None or visible is None
            else (str(status), bool(visible))
        )
    return found


def _served_citations(
    connection: sqlite3.Connection, citations: CitationRequest
) -> tuple[dict[str, Any] | None, bool, tuple[tuple[str, str, str], ...]]:
    """The maintained commitments of these citation ids, or of every one naming a source.

    Layer 1 keeps them for exactly the Claims the fold's inventory reads (live,
    and visible at the instant the facts hold for), so a workspace read takes
    them from here, never from every Claim's envelopes. A source observation
    reads only the commitments naming a source, through the source index: each
    one is a row or a check against the observation, and a commitment naming
    none can be neither (an unavailable citation's source is unknown, so every
    one of these is read for a source observation, unfiltered). A citation
    whose cited Capture envelope could not be read is named in the third
    tuple, never raised; a Claim whose citations failed for another reason
    entirely still refuses the inventory, as the fold does.
    """

    from cruxible_core.service.discovery.next import _CitationCommitment

    if citations is None:
        return None, False, ()
    if isinstance(citations, ClaimCitationRequest):
        if not citations.claim_ids:
            return {}, False, ()
        claim_rowids = tuple(
            int(row[0])
            for row in _rows(
                connection,
                "SELECT id FROM claim_facts WHERE claim_id IN ({marks})",
                tuple(sorted(set(citations.claim_ids))),
            )
        )
        if not claim_rowids:
            return {}, False, ()
        error = bool(
            _int_rows(
                connection,
                "SELECT 1 FROM claim_facts WHERE id IN ({marks}) "
                "AND citation_error IS NOT NULL LIMIT 1",
                claim_rowids,
            )
        )
    else:
        claim_rowids = ()
        error = connection.execute(_CITATION_ERROR).fetchone() is not None
    columns = (
        "coalesce(f.claim_id,cast(c.claim_rowid as text)),c.citation_id,c.commitment_digest,"
        "c.byte_length,c.source_id,sd.digest,c.original_start,c.original_end,c.lineage_note,"
        "CASE WHEN c.restatable THEN f.set_args_json END,"
        "c.section,c.source_kind,c.selector_json,c.whole,"
        "f.subject_path,f.predicate"
    )
    if citations == "sources":
        found = connection.execute(
            f"SELECT {columns} FROM citation_commitments c "
            "INDEXED BY citation_commitments_by_source "
            "LEFT JOIN claim_facts f ON f.id = c.claim_rowid "
            "LEFT JOIN intern_digests sd ON sd.id = c.source_digest_id "
            "WHERE c.source_id IS NOT NULL AND c.source_digest_id IS NOT NULL"
        ).fetchall()
    elif isinstance(citations, ClaimCitationRequest):
        found = _int_rows(
            connection,
            f"SELECT {columns} FROM citation_commitments c "
            "LEFT JOIN claim_facts f ON f.id = c.claim_rowid "
            "LEFT JOIN intern_digests sd ON sd.id = c.source_digest_id "
            "WHERE c.claim_rowid IN ({marks}) "
            "AND c.source_id IS NOT NULL AND c.source_digest_id IS NOT NULL",
            claim_rowids,
        )
        if citations.source_ids is not None:
            allowed_sources = frozenset(citations.source_ids)
            found = [row for row in found if row[4] in allowed_sources]
    elif isinstance(citations, SourceCitationRequest):
        found = (
            _rows(
                connection,
                f"SELECT {columns} FROM citation_commitments c "
                "INDEXED BY citation_commitments_by_source "
                "LEFT JOIN claim_facts f ON f.id = c.claim_rowid "
                "LEFT JOIN intern_digests sd ON sd.id = c.source_digest_id "
                "WHERE c.source_id IS NOT NULL AND c.source_digest_id IS NOT NULL "
                "AND c.source_id IN ({marks})",
                citations.source_ids,
            )
            if citations.source_ids
            else []
        )
    else:
        found = _rows(
            connection,
            f"SELECT {columns} FROM citation_commitments c "
            "LEFT JOIN claim_facts f ON f.id = c.claim_rowid "
            "LEFT JOIN intern_digests sd ON sd.id = c.source_digest_id "
            "WHERE c.citation_id IN ({marks})",
            tuple(sorted(set(citations))),
        )
    commitments: dict[str, Any] = {}
    for row in sorted(found, key=lambda item: (str(item[0]), str(item[1]))):
        (claim_id, citation_id, digest, length, source_id, source_digest) = row[:6]
        (
            start,
            end,
            note,
            arguments,
            section,
            source_kind,
            selector_json,
            whole,
            subject_path,
            predicate,
        ) = row[6:]
        commitments[str(citation_id)] = _CitationCommitment(
            citation_id=str(citation_id),
            commitment_digest=_unpack_digest(digest),
            byte_length=int(length),
            claim_identity=str(claim_id),
            source_id=None if source_id is None else str(source_id),
            source_digest=None if source_digest is None else _unpack_digest(source_digest),
            original_start=start,
            original_end=end,
            lineage_note=note,
            set_arguments=(
                None if arguments is None else tuple(sorted(json.loads(arguments).items()))
            ),
            section=None if section is None else tuple(str(item) for item in json.loads(section)),
            subject_path=None if subject_path is None else str(subject_path),
            predicate=None if predicate is None else str(predicate),
            source_kind=source_kind,
            selector_json=None if selector_json is None else str(selector_json),
            whole=bool(whole),
        )
    unavailable_found = (
        _int_rows(
            connection,
            "SELECT u.citation_id,u.capture_digest,"
            "coalesce(f.claim_id,cast(u.claim_rowid as text)) "
            "FROM citation_unavailable u LEFT JOIN claim_facts f ON f.id=u.claim_rowid "
            "WHERE u.claim_rowid IN ({marks})",
            claim_rowids,
        )
        if isinstance(citations, ClaimCitationRequest)
        else connection.execute(
            "SELECT u.citation_id,u.capture_digest,"
            "coalesce(f.claim_id,cast(u.claim_rowid as text)) "
            "FROM citation_unavailable u LEFT JOIN claim_facts f ON f.id=u.claim_rowid"
        ).fetchall()
        if citations == "sources" or isinstance(citations, SourceCitationRequest)
        else _rows(
            connection,
            "SELECT u.citation_id,u.capture_digest,"
            "coalesce(f.claim_id,cast(u.claim_rowid as text)) "
            "FROM citation_unavailable u LEFT JOIN claim_facts f ON f.id=u.claim_rowid "
            "WHERE u.citation_id IN ({marks})",
            tuple(sorted(set(citations))),
        )
    )
    unavailable = tuple(
        sorted(
            (str(citation_id), str(capture_digest), str(claim_id))
            for citation_id, capture_digest, claim_id in unavailable_found
        )
    )
    return commitments, error, unavailable


def _has_other_cited_workspace_source(
    connection: sqlite3.Connection,
    source_ids: tuple[str, ...],
) -> bool:
    """Whether any live visible cited workspace source lies outside ``source_ids``.

    Probes the ``len(source_ids) + 1`` open intervals around the sorted scope
    via ``LIMIT 1`` primary-key seeks on the maintained
    ``eligible_workspace_sources`` set, so the check stays O(len(source_ids) + 1)
    with zero registration lookups regardless of unrelated remote or snapshot
    citations.
    """

    ordered = tuple(sorted(set(source_ids), key=lambda item: item.encode("utf-8")))
    intervals: list[tuple[str | None, str | None]]
    if not ordered:
        intervals = [(None, None)]
    else:
        intervals = [
            (None, ordered[0]),
            *((ordered[i], ordered[i + 1]) for i in range(len(ordered) - 1)),
            (ordered[-1], None),
        ]
    for lo, hi in intervals:
        clauses: list[str] = []
        params: list[str] = []
        if lo is not None:
            clauses.append("source_id > ?")
            params.append(lo)
        if hi is not None:
            clauses.append("source_id < ?")
            params.append(hi)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        row = connection.execute(
            f"SELECT 1 FROM eligible_workspace_sources {where}LIMIT 1",
            tuple(params),
        ).fetchone()
        if row is not None:
            return True
    return False


def _recomposed(
    instance: Any,
    connection: sqlite3.Connection,
    *,
    coordinate: AcceptedProjectionCoordinate,
    evaluation_time: datetime,
    expiring_within: CanonicalDuration,
    found: list[tuple[tuple[Any, ...], PlaybillNextItemV1]],
    keys: set[tuple[str, str]] | None,
) -> list[tuple[tuple[Any, ...], PlaybillNextItemV1]]:
    """Slot rows under a caller's own expiring lead: only the slots a lead can move.

    A member's ``evidence_expiring`` row depends on the lead only through its
    latest current support expiry (the row stands while that expiry is within
    the lead), so only slots holding a member whose latest expiry lies within
    the longer of the two leads are composed again, from the stored facts. No
    verdict is evaluated.
    """

    from cruxible_core.service.discovery.next import DEFAULT_EXPIRING_WITHIN_MICROSECONDS

    at_us = utc_microseconds(evaluation_time)
    assert at_us is not None
    reach = max(expiring_within.microseconds, DEFAULT_EXPIRING_WITHIN_MICROSECONDS)
    slots: set[str] = set()
    slot_claims: set[str] = set()
    for row in connection.execute(_EXPIRING_SLOTS, (at_us, at_us + reach)):
        if row[3] == "many":
            slot_claims.add(str(row[2]))
        else:
            slots.add(_conflict_slot(str(row[0]), row[1]))
    if keys is not None:
        slots &= {key for family, key in keys if family == rows.SLOT}
        slot_claims &= {key for family, key in keys if family == rows.SLOT_CLAIM}
    if not slots and not slot_claims:
        return found
    context = rows.RowContext(
        instance, coordinate, connection, at=evaluation_time, expiring_within=expiring_within
    )
    firsts: set[str] = set()
    replaced: list[tuple[tuple[Any, ...], PlaybillNextItemV1]] = []
    for slot in sorted(slots):
        firsts.update(
            str(json.loads(row[0])[1])
            for row in connection.execute(
                "SELECT emit_order FROM claim_rows WHERE family=? AND key=?", (rows.SLOT, slot)
            )
        )
        result = rows.slot_rows(context, slot, expiring_within=expiring_within)
        if result is not None:
            replaced.extend(result.rows)
    for claim_id in sorted(slot_claims):
        firsts.add(claim_id)
        result = rows.slot_claim_rows(context, claim_id, expiring_within=expiring_within)
        if result is not None:
            replaced.extend(result.rows)
    slot_rank = rows.FAMILY_RANK[rows.SLOT]
    kept = [
        (order, item) for order, item in found if not (order[0] == slot_rank and order[1] in firsts)
    ]
    return sorted((*kept, *replaced), key=lambda pair: pair[0])


def _named_in(items: Iterable[PlaybillNextItemV1]) -> set[str]:
    """The Claims a hold over these rows decides by: each row's subject and its contenders."""

    from cruxible_core.service.discovery.next import _contenders, _hold_members

    named: set[str] = set()
    for item in items:
        for row in _hold_members(item):
            named.add(row.subject_identity)
            named.update(_contenders(row))
    return named


def _with_contenders(connection: sqlite3.Connection, claims: Sequence[str]) -> set[str]:
    """These Claims and every live Claim of their single-valued (predicate, Subject) slots."""

    found = set(claims)
    found.update(
        str(row[0])
        for row in _rows(
            connection,
            "SELECT claim_id FROM claim_facts WHERE lifecycle='live' AND res_slot_id IN "
            "(SELECT f.res_slot_id FROM claim_facts f "
            "LEFT JOIN claim_type_cardinality ctc ON ctc.claim_type_id=f.claim_type_id "
            "WHERE f.claim_id IN ({marks}) AND coalesce(ctc.cardinality,'')!='many')",
            tuple(sorted(set(claims))),
        )
    )
    return found


def _served_holds(
    instance: Any,
    connection: sqlite3.Connection,
    *,
    coordinate: AcceptedProjectionCoordinate,
    evaluation_time: datetime,
    named: set[str],
) -> _Holds:
    """The ``unsure`` holds over these Claims: their examined statements, nothing else.

    A hold covers a row through the row's subject and its conflict's
    contenders, so only those Claims' accepted examined attestations and door
    examined events of their current versions are read. Work is bounded by
    ``min(len(named), holds)`` with zero ``ClaimArtifact`` parses: current
    artifact digests and predicates come directly from Layer 1 ``claim_facts``.
    """

    from cruxible_core.service.discovery.next import _Holds

    named_claims = {name for name in named if name.startswith("Claim:")}
    if not named_claims:
        return _Holds(
            instance,
            coordinate=coordinate,
            claims=(),
            claim_versions={},
            door_events=(),
            evaluation_time=evaluation_time,
            accepted=(),
        )

    limit = len(named_claims) + 1
    candidate_ids: set[str] = set()
    door_scan = connection.execute(
        "SELECT claim_identity FROM door_events INDEXED BY door_events_unsure_holds "
        "WHERE basis='examined_existing' AND stance='unsure' AND current_at_append=1 LIMIT ?",
        (limit,),
    ).fetchall()
    if len(door_scan) >= limit:
        ordered_named = tuple(sorted(named_claims))
        for start in range(0, len(ordered_named), 400):
            chunk = ordered_named[start : start + 400]
            values_sql = ",".join("(?)" for _ in chunk)
            candidate_ids.update(
                str(r[0])
                for r in connection.execute(
                    f"SELECT column1 FROM (VALUES {values_sql}) "
                    "WHERE EXISTS ("
                    "SELECT 1 FROM door_events INDEXED BY door_events_unsure_holds "
                    "WHERE basis='examined_existing' AND stance='unsure' "
                    "AND current_at_append=1 AND claim_identity=column1"
                    ")",
                    chunk,
                )
            )
    else:
        candidate_ids.update(str(r[0]) for r in door_scan if str(r[0]) in named_claims)

    remaining_named = named_claims - candidate_ids
    if remaining_named:
        att_limit = len(remaining_named) + 1
        att_scan = connection.execute(
            "SELECT claim_identity FROM accepted_unsure_holds "
            "INDEXED BY accepted_unsure_holds_by_claim LIMIT ?",
            (att_limit,),
        ).fetchall()
        if len(att_scan) >= att_limit:
            ordered_rem = tuple(sorted(remaining_named))
            for start in range(0, len(ordered_rem), 400):
                chunk = ordered_rem[start : start + 400]
                values_sql = ",".join("(?)" for _ in chunk)
                candidate_ids.update(
                    str(r[0])
                    for r in connection.execute(
                        f"SELECT column1 FROM (VALUES {values_sql}) "
                        "WHERE EXISTS ("
                        "SELECT 1 FROM accepted_unsure_holds "
                        "INDEXED BY accepted_unsure_holds_by_claim "
                        "WHERE claim_identity=column1"
                        ")",
                        chunk,
                    )
                )
        else:
            candidate_ids.update(str(r[0]) for r in att_scan if str(r[0]) in remaining_named)

    if not candidate_ids:
        return _Holds(
            instance,
            coordinate=coordinate,
            claims=(),
            claim_versions={},
            door_events=(),
            evaluation_time=evaluation_time,
            accepted=(),
        )

    claim_versions: dict[str, tuple[str, str]] = {}
    for row in _rows(
        connection,
        "SELECT f.claim_id,ad.digest,f.predicate FROM claim_facts f "
        "JOIN intern_digests ad ON ad.id=f.artifact_digest_id "
        "WHERE f.lifecycle='live' AND f.claim_id IN ({marks})",
        tuple(sorted(candidate_ids)),
    ):
        claim_versions[str(row[0])] = (_unpack_digest(row[1]), str(row[2]))

    if not claim_versions:
        return _Holds(
            instance,
            coordinate=coordinate,
            claims=(),
            claim_versions={},
            door_events=(),
            evaluation_time=evaluation_time,
            accepted=(),
        )

    digests: list[tuple[int, str]] = []
    version_pairs = tuple((cid, art_d) for cid, (art_d, _pred) in sorted(claim_versions.items()))
    for cid, art_d in version_pairs:
        for pos, ev_d in connection.execute(
            "SELECT chain_pos,event_digest FROM door_events "
            "INDEXED BY door_events_examined_by_claim "
            "WHERE basis='examined_existing' AND claim_identity=? AND claim_artifact_digest=?",
            (cid, art_d),
        ):
            digests.append((int(pos), str(ev_d)))

    accepted: list[Any] = []
    with instance.bind_accepted_projection(coordinate) as projection:
        for start in range(0, len(version_pairs), 400):
            accepted.extend(
                projection.typed.claim_attestations(
                    basis="examined_existing",
                    claim_versions=version_pairs[start : start + 400],
                )
            )

    events = (
        instance.claim_attestation_evidence_store().event_pairs(
            digest for _position, digest in sorted(digests)
        )
        if digests
        else ()
    )
    return _Holds(
        instance,
        coordinate=coordinate,
        claims=(),
        claim_versions=claim_versions,
        door_events=tuple(events),
        evaluation_time=evaluation_time,
        accepted=tuple(accepted),
    )


def claim_status_tally(
    instance: Any,
    *,
    coordinate: AcceptedProjectionCoordinate,
    evaluation_time: datetime,
    heads: ReadHeads | None = None,
) -> dict[str, int] | None:
    """Accepted Claims counted by status from the maintained tally, or None to derive live.

    A point-in-time read in the same rolled-back transaction a served next read
    uses: what the worker has not followed up to the read's heads is replayed
    from the overlay and every fact that does not hold at ``evaluation_time`` is
    derived again, so a worker behind or an instant past an interval costs the
    change, not the population. None only where next folds (cold, disabled, a
    coordinate the worker has passed) or a live Claim's slot did not resolve.
    ``heads`` an encompassing read already recorded are read at instead.
    """

    served = _serving(
        instance,
        coordinate=coordinate,
        door_head=None,
        heads=heads,
        evaluation_time=evaluation_time,
        read=lambda connection, _coordinate: dict(
            connection.execute("SELECT status,count FROM tally")
        ),
    )
    if served is None:
        return None
    counts, _heads_read = served
    if counts.get("error"):
        return None
    return {status: int(counts.get(status, 0)) for status in TALLY_STATUSES[:-1]}


def _dump(connection: sqlite3.Connection) -> dict[str, list[tuple[Any, ...]]]:
    """Logical dump of every Layer 1 and Layer 2 table, independent of intern rowids."""

    claim_ids = [str(row[0]) for row in connection.execute("SELECT claim_id FROM claim_facts")]
    fact_dicts = _stored_facts(connection, claim_ids)
    dumped: dict[str, list[tuple[Any, ...]]] = {
        "claim_facts": sorted(
            (tuple(fact[col] for col in _FACT_COLUMNS) for fact in fact_dicts.values()),
            key=repr,
        ),
        "slot_status": sorted(
            (
                (
                    str(row[0]),
                    row[1],
                    row[2],
                    None if row[3] is None else _unpack_digest(row[3]),
                    row[4],
                    row[5],
                    row[6],
                    row[7],
                    row[8],
                )
                for row in connection.execute(
                    "SELECT s.slot,ss.members,ss.cardinality,ct.digest,ss.statuses,"
                    "ss.lower_us,ss.upper_us,ss.error_code,ss.error_detail "
                    "FROM slot_status ss JOIN intern_slots s ON s.id=ss.res_slot_id "
                    "LEFT JOIN intern_digests ct ON ct.id=ss.claim_type_id"
                )
            ),
            key=repr,
        ),
        "fact_reads": sorted(
            (
                (str(row[0]), str(row[1]))
                for row in connection.execute(
                    "SELECT rk.read_key,f.claim_id FROM fact_reads fr "
                    "JOIN intern_read_keys rk ON rk.id=fr.read_key_id "
                    "JOIN claim_facts f ON f.id=fr.claim_rowid"
                )
            ),
            key=repr,
        ),
        "capture_bodies": sorted(
            (
                (_unpack_digest(row[0]), _unpack_digest(row[1]), str(row[2]), row[3])
                for row in connection.execute(
                    "SELECT bd.digest,cd.digest,f.claim_id,cb.identity FROM capture_bodies cb "
                    "JOIN intern_digests bd ON bd.id=cb.body_id "
                    "JOIN intern_digests cd ON cd.id=cb.capture_id "
                    "JOIN claim_facts f ON f.id=cb.claim_rowid"
                )
            ),
            key=repr,
        ),
        "citation_commitments": sorted(
            (
                (
                    str(row[0]),
                    str(row[1]),
                    _unpack_digest(row[2]),
                    row[3],
                    row[4],
                    None if row[5] is None else _unpack_digest(row[5]),
                    row[6],
                    row[7],
                    row[8],
                    row[9],
                    row[10],
                    row[11],
                    row[12],
                    row[13],
                )
                for row in connection.execute(
                    "SELECT f.claim_id,c.citation_id,c.commitment_digest,c.byte_length,"
                    "c.source_id,sd.digest,c.original_start,c.original_end,c.lineage_note,"
                    "c.restatable,c.section,c.source_kind,c.selector_json,c.whole "
                    "FROM citation_commitments c "
                    "JOIN claim_facts f ON f.id=c.claim_rowid "
                    "LEFT JOIN intern_digests sd ON sd.id=c.source_digest_id"
                )
            ),
            key=repr,
        ),
        "citation_unavailable": sorted(
            (
                (str(row[0]), str(row[1]), str(row[2]))
                for row in connection.execute(
                    "SELECT f.claim_id,u.citation_id,u.capture_digest "
                    "FROM citation_unavailable u JOIN claim_facts f ON f.id=u.claim_rowid"
                )
            ),
            key=repr,
        ),
        "claim_inputs": sorted(
            (
                (_unpack_digest(row[0]), str(row[1]))
                for row in connection.execute(
                    "SELECT d.digest,f.claim_id FROM claim_inputs ci "
                    "JOIN intern_digests d ON d.id=ci.digest_id "
                    "JOIN claim_facts f ON f.id=ci.claim_rowid"
                )
            ),
            key=repr,
        ),
        "claim_lineage": sorted(
            (
                (_unpack_digest(row[0]), str(row[1]))
                for row in connection.execute(
                    "SELECT d.digest,f.claim_id FROM claim_lineage cl "
                    "JOIN intern_digests d ON d.id=cl.digest_id "
                    "JOIN claim_facts f ON f.id=cl.claim_rowid"
                )
            ),
            key=repr,
        ),
        "claim_pins": sorted(
            (
                (str(row[0]), str(row[1]))
                for row in connection.execute(
                    "SELECT cp.target,f.claim_id FROM claim_pins cp "
                    "JOIN claim_facts f ON f.id=cp.claim_rowid"
                )
            ),
            key=repr,
        ),
        "claim_freshness": sorted(
            (
                (
                    str(row[0]),
                    _unpack_digest(row[1]),
                    int(row[2]),
                    int(row[3]),
                    int(row[4]),
                    None if row[5] is None else _unpack_digest(row[5]),
                    None if row[6] is None else int(row[6]),
                    None if row[7] is None else int(row[7]),
                    None if row[8] is None else int(row[8]),
                )
                for row in connection.execute(
                    "SELECT f.claim_id,cd.digest,cf.observed_at_us,cf.expires_at_us,"
                    "cf.lead_start_us,rd.digest,cf.reobserved_at_us,"
                    "cf.observed_tz_offset_s,cf.reobserved_tz_offset_s "
                    "FROM claim_freshness cf "
                    "JOIN claim_facts f ON f.id=cf.claim_rowid "
                    "JOIN intern_digests cd ON cd.id=cf.capture_id "
                    "LEFT JOIN intern_digests rd ON rd.id=cf.reobserved_by_id"
                )
            ),
            key=repr,
        ),
    }
    for table in TABLES:
        if table not in dumped:
            dumped[table] = sorted(
                connection.execute(f"SELECT * FROM {table}").fetchall(), key=repr
            )
    return dumped


def stored_tables(instance: Any) -> dict[str, list[tuple[Any, ...]]] | None:
    """Every stored Layer 1 and Layer 2 table, rows sorted: what a fresh rebuild must equal."""

    with _STATE.open(instance, create=False) as connection:
        return None if connection is None else _dump(connection)


def rebuilt_tables(instance: Any, *, at: datetime) -> dict[str, list[tuple[Any, ...]]]:
    """The tables a full rebuild at ``at`` writes, built apart from the stored state."""

    heads = read_heads(instance)
    connection = sqlite3.connect(":memory:")
    try:
        with reading_at(heads.positions), recording_body_identities():
            delta = _rebuild(instance, heads, at=at)
            connection.executescript(_SCHEMA)
            _settle(
                instance, connection, coordinate=heads.coordinate, at=at, delta=delta, rebuild=True
            )
        return _dump(connection)
    finally:
        connection.close()


# -- the part ----------------------------------------------------------------------


#: The states whose failed target this process has already tried again (``match``).
_RETRIED: set[Path] = set()


class ClaimFactsPart:
    name = "next"

    def active(self, instance: Any) -> bool:
        return self.name not in get_disabled_consumers()

    def match(self, instance: Any, *, now: datetime, daemon_id: str) -> None:
        target = read_heads(instance).key()
        with _STATE.open(instance) as connection:
            assert connection is not None
            path = _STATE.path(instance)
            if path not in _RETRIED:
                # A target that failed under an earlier process (an earlier
                # build, for one) is tried once more by this one: what failed
                # it may be repaired, and no head has to move for that.
                _RETRIED.add(path)
                connection.execute("UPDATE progress SET failed=NULL WHERE failed IS NOT NULL")
            row = connection.execute("SELECT target FROM progress").fetchone()
            if row is not None and row[0] == target:
                return
            connection.execute(
                "INSERT INTO progress(singleton,target) VALUES (1,?) "
                "ON CONFLICT(singleton) DO UPDATE SET target=excluded.target",
                (target,),
            )

    def due(self, instance: Any, *, now: datetime) -> Iterable[ConsumerWork]:
        with _STATE.open(instance, create=False) as connection:
            if connection is None:
                return ()
            row = connection.execute(
                "SELECT p.target FROM progress p LEFT JOIN cursors c ON c.singleton=1 "
                "WHERE (c.heads IS NULL OR c.heads IS NOT p.target) "
                "AND (p.failed IS NULL OR p.failed IS NOT p.target)"
            ).fetchone()
        return () if row is None else (ConsumerWork(key="facts", item=row[0]),)

    def run(self, manager: Any, instance_id: str, work: ConsumerWork, *, now: datetime) -> None:
        instance = manager.get(instance_id)
        try:
            catch_up(instance, now=now)
        except Exception as exc:
            with _STATE.open(instance) as connection:
                assert connection is not None
                connection.execute(
                    "UPDATE progress SET failed=?,last_error=?,last_error_at=?",
                    (work.item, f"{type(exc).__name__}: {exc}", format_datetime(now)),
                )
            raise
        with _STATE.open(instance) as connection:
            assert connection is not None
            # The heads this pass reached are the target until matching sees new
            # ones; a target matched while the pass ran stays, and stays due.
            connection.execute(
                "UPDATE progress SET target=coalesce((SELECT heads FROM cursors),target) "
                "WHERE target=?",
                (work.item,),
            )
            connection.execute("UPDATE progress SET failed=NULL,last_error=NULL,last_error_at=NULL")

    def health(self, instance: Any, *, now: datetime) -> tuple[ConsumerHealth, ...]:
        """Lag against the live heads, so a change no tick has matched yet shows at once."""

        with _STATE.open(instance, create=False) as connection:
            if connection is None:
                return ()
            progress = connection.execute("SELECT last_error FROM progress").fetchone()
            cursors = _read_cursors(connection)
        if progress is None:
            return ()
        (error,) = progress
        heads = read_heads(instance)
        generation = None if cursors is None else cursors.generation
        behind = heads.generation - (0 if generation is None else generation)
        return (
            ConsumerHealth(
                kind=self.name,
                consumer_id="consumer:next",
                # A pending sweep is scheduled work, not lag: the evidence part
                # reports the sweep's own lag.
                state="stalled"
                if error is not None
                else "running"
                if cursors is not None
                and cursors.heads == replace(heads, sweep=cursors.sweep).key()
                else "lagging",
                detail={
                    "format": FORMAT,
                    "generation": generation,
                    "generations_behind": max(0, behind),
                    "attestations_behind": cursors is None or cursors.door_root != heads.door_root,
                    "inputs_changed": cursors is None
                    or (cursors.landing_log, cursors.landing, cursors.reobs)
                    != (heads.landing_log, heads.landing, heads.reobs),
                    "pending_expiry": cursors is None or cursors.expire != heads.expire,
                    "sweep_pending": cursors is None or cursors.sweep != heads.sweep,
                    "last_error": error,
                },
                repair=(
                    ConsumerRepair(
                        operation="hand_edit",
                        required_change=(
                            "resolve_the_worker_error_then_run_cruxible_instance_rebuild_next"
                        ),
                        arguments={},
                    )
                    if error is not None
                    else None
                ),
            ),
        )


_PART = ClaimFactsPart()


__all__ = [
    "FORMAT",
    "LAYER1_TABLES",
    "NEXT_EXPIRE",
    "TABLES",
    "TALLY_STATUSES",
    "ClaimFactsPart",
    "ReadHeads",
    "ServedRows",
    "SourceCitationRequest",
    "catch_up",
    "claim_status_tally",
    "Rebuilt",
    "read_heads",
    "read_positions",
    "rebuild",
    "rebuilt_tables",
    "served_claim_rows",
    "stored_tables",
]
