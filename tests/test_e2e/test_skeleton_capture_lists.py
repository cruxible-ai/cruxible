"""The template over a list of Captures (D-R37 a): fetch-list -> (derive) -> extract -> claims.

One fetch returns the KEV catalog as three pages, a ``list<capture<*>>`` whose
members are each a Capture under the KEV kind. Extract over the list merges
the pages' records; each Claim cites the one page its record came from (a5).
Absence over the list retires only when every page is complete, with a
witness citing all of them (a6). A failed page (here: off the permitted
origins) is dropped, the list is incomplete, and absence never retires (a4).
A derive over the list (b4) narrows the pages to one derived view; its
incompleteness follows the list's.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.claim_evidence import CaptureBasis
from tests.core_support._identity_support import accept_tree
from tests.support.capabilities import ensure_capabilities
from tests.support.layouts import grown_kind_members
from tests.support.operation_world import NOW, Invoker, author_line, author_procedure, build_files
from tests.support.procedures import boundary_contract, contract_files, procedure_limits
from tests.support.procedures import procedure_spec as build_spec
from tests.support.provider_checkout import require_provider_checkout
from tests.test_e2e.test_skeleton_kev_epss import (
    CATALOG,
    DATE_ADDED,
    DELISTED,
    EXCHANGES,
    FIXTURES,
    KEV_KIND,
    KEV_VIEW_KIND,
    LISTED_IN,
    UNLISTED,
    VULN,
    WATCH_ROW,
    WATCHED,
    _by,
    _cve,
    _envelope,
    _manifest,
    _summaries,
    _web_contracts,
    activate,
    kev_records,
    pinned_extract_digest,
    proposed,
    run,
    skeleton_world,
)

PAGES_PROVIDER = "test-pages"
ORIGIN = "https://pages.test"
LOGICAL_SOURCE = "cisa.kev.catalog"
PAGES_REQUEST = boundary_contract("test.pages.request", {"feed": "string"})
PAGES_RESULT = boundary_contract("test.pages.result", {"pages": "list<capture<*>>{max_items: 32}"})
PAGES_DERIVE = boundary_contract(
    "test.pages-derive.request",
    {
        "sources": "list<capture<*>>{max_items: 32}",
        "watched": "list<test.watched-row@1>{max_items: 100}",
    },
    WATCH_ROW,
)
VIEW_URL = "https://derive.test/kev-pages-view"


def _pages_build(checkout: Path) -> Any:
    """A core test-double provider: a paged fetch and a pure derive over its pages."""

    from cruxible_client.contracts.providers import (
        ProviderDistributionRef,
        ProviderImplementationManifest,
        ProviderLocalDistributionPin,
        ProviderLocalEnvBackendPin,
        ProviderRuntimeManifest,
    )
    from tests.support.declared_operations import declared_operation, registration_document

    served = tuple(
        declared_operation(
            {
                "name": name,
                "serves": [
                    {"fetch_pages": "test.pages", "derive_pages": "test.pages-derive"}[name]
                ],
                "in": request,
                "out": result,
                "effect": effect,
                "refusals": {},
                "entrypoint": "demo.runtime:Pages",
            }
        )
        for name, request, result, effect in (
            ("fetch_pages", "test.pages.request@1", "test.pages.result@1", "external_read"),
            ("derive_pages", "test.pages-derive.request@1", "web.fetch.result@1", "pure"),
        )
    )
    manifest = ProviderRuntimeManifest(
        provider_id=PAGES_PROVIDER,
        distribution=ProviderDistributionRef(name=PAGES_PROVIDER, version="1.0.0"),
        supported_protocol_majors=(2,),
        implementations=(
            ProviderImplementationManifest(
                entrypoint="demo.runtime:Pages", backends=("local_env",), deterministic=True
            ),
        ),
    )
    document = registration_document(
        manifest,
        served,
        (PAGES_REQUEST, PAGES_RESULT, PAGES_DERIVE, WATCH_ROW, *_web_contracts(checkout)),
    )
    return document.provider_definition(
        distribution=ProviderLocalDistributionPin(
            name=PAGES_PROVIDER,
            version="1.0.0",
            filename="test_pages-1.0.0-py3-none-any.whl",
            sha256="sha256:" + "e" * 64,
        ),
        local_env=ProviderLocalEnvBackendPin(
            lock_sha256="sha256:" + "b" * 64,
            materialization_digests={"linux-cp311": "sha256:" + "c" * 64},
        ),
        control_domain=PAGES_PROVIDER,
        operations=document.pinned_operations(),
    )


def pages_world(tmp_path: Path) -> Any:
    instance = skeleton_world(tmp_path)
    accept_tree(
        instance, contract_files(PAGES_REQUEST, PAGES_RESULT, PAGES_DERIVE), name="pages-contracts"
    )
    ensure_capabilities(
        instance,
        ("test.pages", "test.pages.request@1", "test.pages.result@1", "external_read"),
        ("test.pages-derive", "test.pages-derive.request@1", "web.fetch.result@1", "pure"),
        name="pages-capabilities",
    )
    accept_tree(instance, build_files(_pages_build(require_provider_checkout())), name="pages")
    return instance


def catalog(exchange: str = "kev-catalog") -> list[dict[str, Any]]:
    body = (FIXTURES / EXCHANGES[exchange]["body"]).read_bytes()
    return list(json.loads(body)["vulnerabilities"])


def split(entries: list[dict[str, Any]]) -> list[bytes]:
    """The catalog as three pages, round-robin."""

    return [
        json.dumps({"vulnerabilities": entries[index::3]}, sort_keys=True).encode()
        for index in range(3)
    ]


def _wire(
    content: bytes, url: str, *, source: str = LOGICAL_SOURCE, observed: Any = None
) -> dict[str, Any]:
    return {
        "source_identity": source,
        "coordinate_type": "http-response-v1",
        "coordinate": {
            "url": url,
            "final_url": url,
            "content_type": "application/json",
            "request_digest": "sha256:" + hashlib.sha256(url.encode()).hexdigest(),
            "source": "packaged-recording",
            "status": 200,
        },
        "selector_type": "whole-response-v1",
        "selector": {},
        "replayability": "attested_only",
        "content_base64": base64.b64encode(content).decode("ascii"),
        "content_encoding": "base64",
        "byte_length": len(content),
        "bytes_digest": "sha256:" + hashlib.sha256(content).hexdigest(),
        "observed_at": (NOW if observed is None else observed).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def view(sources: list[dict[str, Any]], watched: list[dict[str, Any]]) -> bytes:
    """The derive: every page's watched entries, as one canonical document."""

    wanted = {row["cve_id"] for row in watched}
    rows = [
        {"cveID": item["cveID"], "dateAdded": item["dateAdded"]}
        for source in sources
        for item in json.loads(base64.b64decode(source["content_base64"]))["vulnerabilities"]
        if item["cveID"] in wanted
    ]
    document = {"vulnerabilities": sorted(rows, key=lambda row: row["cveID"])}
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")


class Pages:
    """Answers the paged fetch with ``pages`` (one URL each) and the derive over them."""

    def __init__(
        self,
        pages: list[bytes],
        *,
        urls: list[str] | None = None,
        sources: list[str] | None = None,
        incomplete_captures: list[str] | None = None,
        observed: Any = None,
    ) -> None:
        self.pages = pages
        self.observed = observed
        self.incomplete_captures = incomplete_captures or []
        self.urls = urls or [f"{ORIGIN}/kev/{index}" for index in range(len(pages))]
        self.sources = sources or [LOGICAL_SOURCE] * len(pages)
        self.derive_inputs: list[dict[str, Any]] = []

    def invoker(self) -> Invoker:
        def output(context: Any) -> dict[str, Any]:
            if "feed" in context.input:
                return {
                    "pages": [
                        _wire(body, url, source=source, observed=self.observed)
                        for body, url, source in zip(
                            self.pages, self.urls, self.sources, strict=True
                        )
                    ]
                }
            self.derive_inputs.append(dict(context.input))
            body = view(context.input["sources"], context.input["watched"])
            wire = _wire(body, VIEW_URL, source="test.kev-view")
            # A Capture is a named field of the result: web.fetch.result's ``capture``.
            return {"capture": {**wire, "tag": "playbill-provider-result-to-external-capture-v1"}}

        return Invoker(output=output, incomplete_captures=self.incomplete_captures)


def _claims_step(entries: str, *, absence: bool) -> dict[str, Any]:
    """The KEV claims; with ``absence``, over the watched CVEs (inverse + mirror)."""

    listed: dict[str, Any] = {
        "type": LISTED_IN,
        "value": {"kind": CATALOG, "key": {"catalog_id": "cisa-kev"}},
        "rationale": "A KEV catalog page lists this vulnerability.",
    }
    dated: dict[str, Any] = {"type": DATE_ADDED, "value": "$item.fields.date_added"}
    step: dict[str, Any] = {
        "id": "write",
        "for_each": entries,
        "subject": {
            "kind": VULN,
            "key": {"cve_id": "$item.key.cve_id"},
            "create": "never",
            "within": "$steps.watched.rows",
        },
        "claims": [listed, dated],
    }
    if absence:
        step["expect"] = {"$ref": "step", "step": "watched", "path": ["rows"]}
        listed["when_absent"] = "inverse"
        dated["when_absent"] = "mirror"
    return step


def _extract_step(capture: str, **changes: Any) -> dict[str, Any]:
    """The KEV kind's ``vulnerabilities`` record set (declared on the kind's layout)."""

    return {
        "extract": "entries",
        "capture": capture,
        "records": "vulnerabilities",
        "duplicates": "refuse_key",
        **changes,
    }


def list_spec(
    *,
    absence: bool = True,
    derive: bool = False,
    narrow: bool = False,
    extract: dict[str, Any] | None = None,
) -> Any:
    """fetch-list (-> derive) -> extract -> claims; ``narrow`` puts a filter before claims."""

    steps: list[dict[str, Any]] = [
        {
            "call": "pages",
            "slot": "pages",
            "captures": {"pages": KEV_KIND},
            "input": {"feed": "kev"},
        },
        {"read": "watched", "query": "test.watched-vulnerabilities"},
    ]
    if derive:
        steps.append(
            {
                "call": "view",
                "slot": "derive",
                "captures": {"capture": KEV_VIEW_KIND},
                "input": {"sources": "$steps.pages.pages", "watched": "$steps.watched.rows"},
            }
        )
    steps.append(
        _extract_step("$steps.view.capture" if derive else "$steps.pages.pages", **(extract or {}))
    )
    entries = "$steps.entries.records"
    if narrow:
        steps.append(
            {
                "transform": "selected",
                "kind": "filter",
                "spec": {
                    "input": "$steps.entries.records",
                    "where": {"op": "eq", "left": {"literal": 1}, "right": {"literal": 1}},
                },
            }
        )
        entries = "$steps.selected.records"
    steps.append(_claims_step(entries, absence=absence))
    slots = {"pages": {"capability": "test.pages@1"}}
    if derive:
        slots["derive"] = {"capability": "test.pages-derive@1"}
    name = (
        "test.kev-pages"
        + ("" if absence else "-present")
        + ("-derive" if derive else "")
        + ("-narrow" if narrow else "")
    )
    return build_spec(
        name,
        reference_text=True,
        input={},
        output={},
        slots=slots,
        hard_caps=procedure_limits(provider_calls=2, capture_bytes=1_048_576, read_rows=500),
        steps=steps,
    )


def install(instance: Any, spec: Any, *, line: str, origins: bool = False) -> None:
    from cruxible_client.contracts.artifacts import ArtifactPin
    from cruxible_client.contracts.procedure_mandates import (
        procedure_mandate_path,
        render_procedure_mandate,
    )
    from cruxible_client.contracts.procedures.line_specs import (
        line_spec_digest,
        line_spec_path,
        parse_line_spec,
    )
    from tests.support.mandates import procedure_mandate

    author_procedure(instance, spec, name=line + "-procedure")
    author_line(
        instance,
        name=line,
        procedure=spec.procedure,
        parameters={},
        max_authority="propose",
        acquisition={"pages.pages": {"origins": [ORIGIN]}} if origins else None,
        label=line,
    )
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    path = line_spec_path(line)
    accepted = parse_line_spec(tree[path], path=path)
    mandate = procedure_mandate(
        line,
        namespace=("claims", "subjects"),
        line=ArtifactPin(
            role="line", target=accepted.identity, artifact_digest=line_spec_digest(accepted).tagged
        ),
    )
    accept_tree(
        instance,
        {procedure_mandate_path(mandate.identity.name): render_procedure_mandate(mandate)},
        name=line + "-mandate",
    )


def run_pages(instance: Any, pages: Pages, *, line: str, minute: int = 0) -> Any:
    return run(instance, pages, line=line, minute=minute)  # type: ignore[arg-type]


def page_of(page_bodies: list[bytes]) -> dict[str, int]:
    return {
        item["cveID"]: index
        for index, body in enumerate(page_bodies)
        for item in json.loads(body)["vulnerabilities"]
    }


def listed_watched() -> list[str]:
    return [cve for cve in WATCHED if cve != UNLISTED]


def test_extract_over_a_list_cites_each_records_page(tmp_path: Path) -> None:
    """a5: records merge across pages; each Claim cites its own page, page-local locator."""

    instance = pages_world(tmp_path)
    install(instance, list_spec(absence=False), line="test.kev-pages-line")
    page_bodies = split(catalog())
    state = run_pages(instance, Pages(page_bodies), line="test.kev-pages-line")
    assert state.status == "succeeded", state.terminal
    assert state.completeness is None
    claims = _by(proposed(instance, state))
    listed = listed_watched()
    assert set(claims) == {(_cve(c), p) for c in listed for p in (LISTED_IN, DATE_ADDED)}
    (call,) = (node for node in state.nodes if node.node == "pages")
    members = list(call.summary.capture_digests)
    assert len(members) == 3
    where = page_of(page_bodies)
    spec_digest = pinned_extract_digest(instance, "test.kev-pages-present", "entries")
    for cve in listed:
        for predicate in (DATE_ADDED, LISTED_IN):
            receipt = claims[(_cve(cve), predicate)].backing.procedure_evidence.value
            assert receipt.capture_digest == members[where[cve]]
            assert receipt.extract_spec_digest == spec_digest
            page = json.loads(page_bodies[where[cve]])["vulnerabilities"]
            position = [item["cveID"] for item in page].index(cve)
            assert receipt.record_locator == f"/vulnerabilities/{position}"
        assert claims[(_cve(cve), LISTED_IN)].backing.capture_digests == (members[where[cve]],)
    (extracted,) = _summaries(state, "extract")
    assert extracted.complete and extracted.records == sum(
        len(json.loads(body)["vulnerabilities"]) for body in page_bodies
    )


def test_absence_over_a_complete_list_cites_every_page_and_retires(tmp_path: Path) -> None:
    """a6: every page complete, so absence infers and retires; the witness cites all pages."""

    instance = pages_world(tmp_path)
    install(instance, list_spec(), line="test.kev-pages-line")
    first = run_pages(instance, Pages(split(catalog())), line="test.kev-pages-line")
    assert first.status == "succeeded", first.terminal
    assert first.completeness is None
    claims = _by(proposed(instance, first))
    assert set(claims) == {
        *((_cve(c), LISTED_IN) for c in WATCHED),
        *((_cve(c), DATE_ADDED) for c in listed_watched()),
    }
    (call,) = (node for node in first.nodes if node.node == "pages")
    members = tuple(call.summary.capture_digests)
    unlisted = claims[(_cve(UNLISTED), LISTED_IN)].backing.procedure_evidence
    assert isinstance(unlisted.value, CaptureBasis)
    assert unlisted.absence is not None
    assert unlisted.absence.captures == unlisted.absence.members == members
    assert unlisted.value.capture_digest == members[0] == unlisted.absence.capture
    assert unlisted.absence.logical_source == LOGICAL_SOURCE
    activate(instance, first)

    # The catalog delists one CVE: its date retires and its listing inverts, on a
    # witness citing all three pages of the second run.
    delisted = split(catalog("kev-catalog-delisted"))
    second = run_pages(instance, Pages(delisted), line="test.kev-pages-line", minute=1)
    assert second.status == "succeeded", second.terminal
    changed = _by(proposed(instance, second))
    assert set(changed) == {(_cve(DELISTED), LISTED_IN), (_cve(DELISTED), DATE_ADDED)}
    retired = changed[(_cve(DELISTED), DATE_ADDED)]
    assert retired.lifecycle.state == "retired" and retired.retirement.absence is not None
    (second_call,) = (node for node in second.nodes if node.node == "pages")
    second_members = tuple(second_call.summary.capture_digests)
    assert retired.retirement.absence.captures == second_members
    inverse = changed[(_cve(DELISTED), LISTED_IN)].backing.procedure_evidence
    assert inverse.absence is not None and inverse.absence.captures == second_members
    # Acceptance verifies the witness page by page.
    activate(instance, second)


def test_a_failed_page_leaves_the_list_incomplete_and_absence_suppressed(
    tmp_path: Path,
) -> None:
    """a4 + a6: the off-origin page is dropped; present records still write."""

    instance = pages_world(tmp_path)
    install(instance, list_spec(), line="test.kev-pages-line", origins=True)
    page_bodies = split(catalog())
    urls = [f"{ORIGIN}/kev/0", "https://elsewhere.test/kev/1", f"{ORIGIN}/kev/2"]
    state = run_pages(instance, Pages(page_bodies, urls=urls), line="test.kev-pages-line")
    assert state.status == "succeeded", state.terminal
    assert state.completeness is not None and not state.completeness.complete
    claims = _by(proposed(instance, state))
    where = page_of(page_bodies)
    kept = [cve for cve in listed_watched() if where[cve] != 1]
    assert kept and len(kept) < len(listed_watched())
    # Only the kept pages' records write; nothing is inferred absent.
    assert set(claims) == {
        *((_cve(c), LISTED_IN) for c in kept),
        *((_cve(c), DATE_ADDED) for c in kept),
    }
    (written,) = _summaries(state, "claims")
    assert written.inverse_written == 0


@pytest.mark.parametrize("absence", [False, True])
def test_a_key_in_two_pages_writes_nothing_for_it(tmp_path: Path, absence: bool) -> None:
    """a5: a cross-member duplicate is a duplicate: no Claim for it, and no absence."""

    instance = pages_world(tmp_path)
    install(instance, list_spec(absence=absence), line="test.kev-pages-line")
    entries = catalog()
    page_bodies = split(entries)
    where = page_of(page_bodies)
    twice = listed_watched()[0]
    other = (where[twice] + 1) % 3
    page = json.loads(page_bodies[other])
    page["vulnerabilities"].append(next(item for item in entries if item["cveID"] == twice))
    page_bodies[other] = json.dumps(page, sort_keys=True).encode()
    state = run_pages(instance, Pages(page_bodies), line="test.kev-pages-line")
    assert state.status == "succeeded", state.terminal
    claims = _by(proposed(instance, state))
    assert (_cve(twice), LISTED_IN) not in claims and (_cve(twice), DATE_ADDED) not in claims
    # The duplicate makes the merged records incomplete: nothing is inferred absent.
    assert {c for c, _ in claims} == {_cve(c) for c in listed_watched() if c != twice}
    assert state.completeness is not None and not state.completeness.complete
    (extracted,) = _summaries(state, "extract")
    assert not extracted.complete and extracted.duplicates == 2
    assert any(item.kind == "duplicate_key" for item in state.findings)


def test_a_list_extract_narrowed_before_claims_stays_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Filter TransformNode before claims refuses at authoring and at historical admission."""
    from cruxible_client.contracts.authoring.inputs import AuthoringInputError
    from cruxible_core.procedures import claims_typing
    from tests.support.procedures import executor_only_steps

    instance = pages_world(tmp_path)
    spec = list_spec(narrow=True)
    with pytest.raises(AuthoringInputError) as refused:
        install(instance, spec, line="test.kev-pages-narrow-line")
    assert refused.value.code == "cruxible.authoring.procedure_step_closed", refused.value

    # Simulate a historical Procedure accepted before TransformNode retirement and prove
    # admission still refuses it rather than running or inferring absence.
    with executor_only_steps(), monkeypatch.context() as old_acceptance:
        old_acceptance.setattr(claims_typing, "validate_claims_templates", lambda _d, _l: None)
        install(instance, spec, line="test.kev-pages-narrow-line")
    state = run_pages(instance, Pages(split(catalog())), line="test.kev-pages-narrow-line")
    assert state.status == "admission_refused"
    assert state.terminal is not None and state.terminal.code == "unsupported_node", state.terminal


@pytest.mark.parametrize("declared", ["header", "complete_when"])
def test_an_extract_over_a_list_declares_no_header_or_complete_when(
    tmp_path: Path, declared: str
) -> None:
    instance = pages_world(tmp_path)
    if declared == "header":
        # The KEV kind's layout declares the header field; a list cannot select it.
        changes: dict[str, Any] = {"header": ["catalog_version"]}
    else:
        # A record set with a count (complete_when): the kind's successor declares one.
        accept_tree(
            instance,
            grown_kind_members(
                instance, KEV_KIND, {"vulnerabilities_counted": kev_records("/count")}
            ),
            name="kev-counted",
        )
        changes = {"records": "vulnerabilities_counted"}
    # Authoring resolves the thin step against the kind's layout and refuses it there.
    from cruxible_core.authoring.lowering import AuthoringLoweringError

    with pytest.raises(AuthoringLoweringError) as refused:
        author_procedure(
            instance, list_spec(absence=False, extract=changes), name="refused-procedure"
        )
    assert refused.value.code == "cruxible.authoring.extract_format_unsupported", refused.value


@pytest.mark.parametrize("failed", [False, True])
def test_a_derive_over_the_list_follows_its_completeness(tmp_path: Path, failed: bool) -> None:
    """fetch-list -> derive -> extract -> claims: the view's absence is the list's."""

    instance = pages_world(tmp_path)
    install(instance, list_spec(derive=True), line="test.kev-pages-derive-line", origins=True)
    page_bodies = split(catalog())
    urls = [f"{ORIGIN}/kev/{index}" for index in range(3)]
    if failed:
        urls[1] = "https://elsewhere.test/kev/1"
    pages = Pages(page_bodies, urls=urls)
    first = run_pages(instance, pages, line="test.kev-pages-derive-line")
    assert first.status == "succeeded", first.terminal
    (call,) = (node for node in first.nodes if node.node == "pages")
    members = tuple(call.summary.capture_digests)
    assert len(members) == (2 if failed else 3)
    # The derive received every kept page as its exact bytes.
    (derive_input,) = pages.derive_inputs
    assert [base64.b64decode(item["content_base64"]) for item in derive_input["sources"]] == [
        body for index, body in enumerate(page_bodies) if not (failed and index == 1)
    ]
    claims = _by(proposed(instance, first))
    where = page_of(page_bodies)
    kept = [cve for cve in listed_watched() if not (failed and where[cve] == 1)]
    root = claims[(_cve(kept[0]), DATE_ADDED)].backing.procedure_evidence.value.capture_digest
    # The view records every page it read; each Claim cites the view, its one root.
    assert set(_manifest(instance, root).input_capture_digests) == set(members)
    assert (
        _envelope(instance, root).capture_contract_digest
        != _envelope(instance, members[0]).capture_contract_digest
    )
    if failed:
        # The list was incomplete, so the view is: nothing is inferred absent.
        assert first.completeness is not None and not first.completeness.complete
        assert set(claims) == {
            *((_cve(c), LISTED_IN) for c in kept),
            *((_cve(c), DATE_ADDED) for c in kept),
        }
        return
    assert first.completeness is None
    unlisted = claims[(_cve(UNLISTED), LISTED_IN)].backing.procedure_evidence
    assert unlisted.absence is not None and unlisted.absence.captures == (root,)
    activate(instance, first)

    # Every page complete: the delisting retires, cited to the view over all pages.
    second = run_pages(
        instance,
        Pages(split(catalog("kev-catalog-delisted")), urls=urls),
        line="test.kev-pages-derive-line",
        minute=1,
    )
    assert second.status == "succeeded", second.terminal
    changed = _by(proposed(instance, second))
    retired = changed[(_cve(DELISTED), DATE_ADDED)]
    assert retired.lifecycle.state == "retired"
    witness = retired.retirement.absence
    (second_call,) = (node for node in second.nodes if node.node == "pages")
    assert set(_manifest(instance, witness.capture).input_capture_digests) == set(
        second_call.summary.capture_digests
    )
    activate(instance, second)


# -- Every member of a witness is owed proof (review-template-b, finding 1) ----------


def _delisting(instance: Any, *, line: str = "test.kev-pages-line", **pages: Any) -> Any:
    """Run the complete catalog, activate it, then run the delisted catalog."""

    first = run_pages(instance, Pages(split(catalog())), line=line)
    assert first.status == "succeeded", first.terminal
    activate(instance, first)
    second = run_pages(
        instance, Pages(split(catalog("kev-catalog-delisted")), **pages), line=line, minute=1
    )
    return second


def _absence_paths(instance: Any, state: Any) -> tuple[Any, Any]:
    """The delisting's inverse (backing witness) and retirement (retirement witness)."""

    from cruxible_client.contracts.claims import claim_path

    changed = _by(proposed(instance, state))
    inverse = changed[(_cve(DELISTED), LISTED_IN)]
    retired = changed[(_cve(DELISTED), DATE_ADDED)]
    assert inverse.backing.procedure_evidence.absence.members
    assert retired.retirement.absence.members
    return claim_path(inverse.identity.name), claim_path(retired.identity.name)


def _later_member(state: Any) -> str:
    (call,) = (node for node in state.nodes if node.node == "pages")
    members = tuple(call.summary.capture_digests)
    assert len(members) == 3
    return members[-1]


def _law_refusals(monkeypatch: pytest.MonkeyPatch) -> dict[str, set[str]]:
    """Every Claim path the Claim law refuses from here on, with its codes.

    Recorded at the law itself, so a refusal at delivery's evaluation and one
    at settlement's re-evaluation read alike.
    """

    from cruxible_core.proposals import proposals

    refused: dict[str, set[str]] = {}
    evaluate = proposals.evaluate_claim_law

    def recording(claim: Any, **kwargs: Any) -> Any:
        result = evaluate(claim, **kwargs)
        for item in result.diagnostics if result.verdict == "refused" else ():
            refused.setdefault(kwargs["path"], set()).add(item.code)
        return result

    monkeypatch.setattr(proposals, "evaluate_claim_law", recording)
    return refused


@pytest.mark.parametrize("defect", ["missing", "corrupt", "unproduced"])
def test_acceptance_verifies_every_member_of_an_inverse_and_a_retirement_witness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defect: str
) -> None:
    """Only the LAST page is missing, corrupt or unproduced: the inverse and the retirement
    both refuse, though the receipt each carries cites the first page."""

    instance = pages_world(tmp_path)
    install(instance, list_spec(), line="test.kev-pages-line")
    second = _delisting(instance)
    assert second.status == "succeeded", second.terminal
    inverse_path, retired_path = _absence_paths(instance, second)
    later = _later_member(second)
    store = instance.body_store()
    envelope = _envelope(instance, later)
    if defect == "missing":
        assert store.erase(envelope.commitment.digest)
    elif defect == "corrupt":
        target = store._path(envelope.commitment.digest)
        target.chmod(0o644)
        target.write_bytes(b"not the page")
    else:
        from cruxible_core.exhaust.producer_receipts import JournalProducerReceiptResolver

        produced = JournalProducerReceiptResolver.produced_capture

        def unproduced(self: Any, capture_digest: str, *, run_id: str) -> Any:
            return () if capture_digest == later else produced(self, capture_digest, run_id=run_id)

        monkeypatch.setattr(JournalProducerReceiptResolver, "produced_capture", unproduced)
    refused = _law_refusals(monkeypatch)
    from cruxible_client.contracts.errors import SettlementIntegrityError

    with pytest.raises(SettlementIntegrityError):
        activate(instance, second)
    assert refused.get(inverse_path) == {"cruxible.claim.evidence_unavailable"}, refused
    assert refused.get(retired_path) == {"cruxible.claim.evidence_unavailable"}, refused


def test_acceptance_refuses_a_witness_whose_later_member_names_another_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last page names another logical source. A run that (here, wrongly) let it into
    the enumeration still cannot land the inverse or the retirement: the law reads every
    member's own envelope."""

    from cruxible_client.contracts.claims import claim_path
    from cruxible_core.procedures.claims_context import AcceptedClaimsContext

    instance = pages_world(tmp_path)
    install(instance, list_spec(), line="test.kev-pages-line")
    first = run_pages(instance, Pages(split(catalog())), line="test.kev-pages-line")
    held = _by(proposed(instance, first))
    activate(instance, first)
    real = AcceptedClaimsContext.logical_source

    def blind(self: Any, capture: str) -> str | None:
        found = real(self, capture)
        return LOGICAL_SOURCE if found == "other.source" else found

    monkeypatch.setattr(AcceptedClaimsContext, "logical_source", blind)
    refused = _law_refusals(monkeypatch)
    sources = [LOGICAL_SOURCE, LOGICAL_SOURCE, "other.source"]
    second = run_pages(
        instance,
        Pages(split(catalog("kev-catalog-delisted")), sources=sources),
        line="test.kev-pages-line",
        minute=1,
    )
    assert second.status != "succeeded"
    # The inverse revises the held listing; the retirement retires the held date.
    assert refused == {
        claim_path(held[(_cve(DELISTED), predicate)].identity.name): {
            "cruxible.claim.evidence_unavailable"
        }
        for predicate in (LISTED_IN, DATE_ADDED)
    }, refused


def test_an_absence_is_reconfirmed_per_claim_by_every_complete_run(tmp_path: Path) -> None:
    """The 0.5.0 absence fallback (maintainer ruling 2026-11-16): every complete
    run reconfirms each held absence with one small per-Claim record at that
    run's call, which its live freshness reads (review 2d #8), whether the
    pages' bytes changed or are the held Captures again."""

    from datetime import timedelta

    from cruxible_core.evidence.claim_reobservations import ClaimReobservationStore

    instance = pages_world(tmp_path)
    install(instance, list_spec(), line="test.kev-pages-line")
    first = run_pages(instance, Pages(split(catalog())), line="test.kev-pages-line")
    held = _by(proposed(instance, first))
    activate(instance, first)
    delisted = split(catalog("kev-catalog-delisted"))
    second = run_pages(instance, Pages(delisted), line="test.kev-pages-line", minute=1)
    activate(instance, second)
    inverse = held[(_cve(DELISTED), LISTED_IN)].identity.name
    before = _inverse_freshness(instance, inverse)
    restated = [
        json.dumps({**json.loads(page), "fetched": "again"}, sort_keys=True).encode()
        for page in delisted
    ]
    store = ClaimReobservationStore(instance)

    for minute, pages in ((2, restated), (3, restated), (4, delisted)):
        state = run_pages(
            instance,
            Pages(pages, observed=NOW + timedelta(minutes=minute)),
            line="test.kev-pages-line",
            minute=minute,
        )
        assert state.status == "succeeded", state.terminal
        after = _inverse_freshness(instance, inverse)
        assert after is not None and (before is None or after > before)
        before = after
    records = store.history(inverse)
    assert len(records) == 3  # one per complete run


def test_a_recheck_association_is_the_latest_of_its_claim_version(tmp_path: Path) -> None:
    """Review 2e #1-#2: a per-Claim re-check of an extracted Claim in other
    bytes associates that Capture's content with exactly the Claim version it
    checked; only the latest re-check is current (a return to an earlier one is
    re-checked again, so the terminal's skip gate is false for it), and a
    historical read uses the association applicable at its instant."""

    from datetime import UTC, datetime, timedelta

    from cruxible_client.contracts.claims import claim_artifact_digest, claim_path, parse_claim
    from cruxible_client.contracts.temporal import format_datetime
    from cruxible_core.evidence.claim_reobservations import (
        ClaimReobservationStore,
        ObservedContent,
        ReobservationReader,
        cited_content_keys,
        claim_reobservation_keys,
    )
    from cruxible_core.service.procedures.capture_observations import (
        InstanceCaptureObservations,
    )

    instance = pages_world(tmp_path)
    install(instance, list_spec(), line="test.kev-pages-line")
    first = run_pages(instance, Pages(split(catalog())), line="test.kev-pages-line")
    claim_id = _by(proposed(instance, first))[(_cve(WATCHED[0]), LISTED_IN)].identity.name
    activate(instance, first)
    head = instance.accepted_coordinate()
    claim = parse_claim(
        instance.tree_at(head.git_oid)[claim_path(claim_id)], path=claim_path(claim_id)
    )
    cited = claim.backing.procedure_evidence.value.capture_digest
    (cited_key,) = cited_content_keys(instance, coordinate=head, capture_digests=(cited,))
    contract = cited_key.contract_digest
    version = claim_artifact_digest(claim).tagged
    store = ClaimReobservationStore(instance)
    # After the run's own records, which the instance's live clock stamped.
    start = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=1)

    def digest(label: str) -> str:
        return "sha256:" + hashlib.sha256(label.encode()).hexdigest()

    def recheck(minute: int, capture: str, *, of: str = version) -> None:
        at = start + timedelta(minutes=minute)
        instance.recording_clock = lambda: at
        payload = {
            "tag": "cruxible-claim-reobservation-v1",
            "claim_id": claim_id,
            "capture_digest": digest(capture),
            "contract_digest": contract,
            "observed_content_digest": cited_key.observed_content_digest,
            "capture_content_digest": digest("content-" + capture),
            "observed_at": format_datetime(at),
            "claim_artifact_digest": of,
            "latest": format_datetime(at),
        }
        with store._locked(create=True) as conn:  # noqa: SLF001
            journal, bodies, journal_head = store._writer_head()  # noqa: SLF001
            stored = store._append(  # noqa: SLF001
                journal, bodies, journal_head, payload, accepted=head, actor_id="o", now=at
            )
            store._apply(conn, payload, stored.record.sequence, stored.record.recorded_at)  # noqa: SLF001
            conn.commit()

    def fetched(minute: int, capture: str) -> None:
        at = start + timedelta(minutes=minute)
        instance.recording_clock = lambda: at
        store.observe(
            (ObservedContent(contract, digest("content-" + capture), digest(capture)),),
            earliest=at,
            latest=at,
            run_id=f"RUN-{minute}",
            node_id="pages",
            actor_id="o",
        )

    def fresh(minute: int) -> int:
        at = start + timedelta(minutes=minute)
        keys = claim_reobservation_keys(
            instance, coordinate=head, claim=claim, captures=claim.backing.capture_digests
        )
        reading = ReobservationReader(instance).latest(claim_id, keys, at)
        return max(
            (int((item.observed_at - start).total_seconds() // 60) for item in reading.evidence),
            default=-1,
        )

    port = InstanceCaptureObservations(instance)
    recheck(10, "B")
    fetched(12, "B")
    recheck(20, "D")
    assert not port.rechecked(claim_id, version, digest("B"))  # B is re-checked again
    assert port.rechecked(claim_id, version, digest("D"))
    fetched(30, "B")
    assert fresh(40) == 20  # B's fetch is not this version's current association
    assert fresh(15) == 12  # at 15, B was: its fetch at 12 counts
    recheck(30, "B")
    assert fresh(40) == 30
    fetched(35, "B")
    assert fresh(40) == 35
    # Another version's re-check never becomes this version's association.
    recheck(50, "E", of=digest("an-earlier-version"))
    fetched(55, "E")
    assert fresh(60) == 35
    assert port.rechecked(claim_id, version, digest("B"))


def test_a_successor_version_is_reconfirmed_on_a_capture_its_predecessor_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review 2f #1: a re-check recorded for one Claim version never stands for
    its successor's. The same Capture and call reconfirming the next version
    (after a revision) is judged and recorded for that version."""

    from datetime import UTC, datetime, timedelta

    from cruxible_core.evidence.claim_reobservations import (
        ClaimReobservationStore,
        ReobservationReader,
    )

    instance = pages_world(tmp_path)
    install(instance, list_spec(), line="test.kev-pages-line")
    first = run_pages(instance, Pages(split(catalog())), line="test.kev-pages-line")
    held = _by(proposed(instance, first))
    activate(instance, first)
    delisted = split(catalog("kev-catalog-delisted"))
    second = run_pages(instance, Pages(delisted), line="test.kev-pages-line", minute=1)
    activate(instance, second)
    inverse = held[(_cve(DELISTED), LISTED_IN)].identity.name
    seen: list[Any] = []
    batched = ClaimReobservationStore.record_many

    def spy(self: Any, requests: Any, **kwargs: Any) -> Any:
        seen.extend(requests)
        return batched(self, requests, **kwargs)

    monkeypatch.setattr(ClaimReobservationStore, "record_many", spy)
    state = run_pages(
        instance,
        Pages(delisted, observed=NOW + timedelta(minutes=2)),
        line="test.kev-pages-line",
        minute=2,
    )
    assert state.status == "succeeded", state.terminal
    (real,) = [item for item in seen if item.claim_id == inverse]
    store = ClaimReobservationStore(instance)
    assert len(store.history(inverse)) == 1
    current = store._version_at(inverse, instance.accepted_coordinate().git_oid)  # noqa: SLF001
    later = datetime.now(UTC) + timedelta(days=1)
    reader = ReobservationReader(instance)
    assert reader.latest_version_record(inverse, current, observed_by=later) is not None
    # The Claim is revised (its successor version is live); the same Capture
    # and call reconfirm it.
    successor = "sha256:" + "9" * 64
    envelope, cited, _version = store._admissible(  # noqa: SLF001
        claim_id=real.claim_id,
        capture_digest=real.capture_digest,
        coordinate=instance.accepted_coordinate(),
        extraction=real.extraction,
        extracted_value=real.extracted_value,
        repeat=True,
    )
    admitted: list[str] = []

    def admit(**kwargs: Any) -> Any:
        admitted.append(kwargs["claim_id"])
        return envelope, cited, successor

    monkeypatch.setattr(store, "_version_at", lambda _claim, _oid: successor)
    monkeypatch.setattr(store, "_admissible", admit)
    assert store.record_many([real], actor_id="owner") == {}
    assert admitted == [inverse]  # judged for the successor, not taken as known
    assert len(store.history(inverse)) == 2
    assert reader.latest_version_record(inverse, successor, observed_by=later) is not None
    # A repeat for the successor itself is the record it already holds.
    assert store.record_many([real], actor_id="owner") == {}
    assert admitted == [inverse] and len(store.history(inverse)) == 2


def _areas(root: Path) -> dict[str, int]:
    """Apparent bytes under an instance by area (CAS bodies, each exhaust family, rest)."""

    sizes: dict[str, int] = {}
    for path in root.rglob("*"):
        if path.suffix == ".lock":
            continue
        try:
            if not path.is_file():
                continue
            size = path.stat().st_size
        except FileNotFoundError:
            # Transient git ref/pack lockfiles may disappear between rglob() and stat().
            continue
        parts = path.relative_to(root).parts
        area = parts[0] if parts[0] != "exhaust" or len(parts) < 2 else "exhaust/" + parts[1]
        sizes[area] = sizes.get(area, 0) + size
    return sizes


def test_an_unchanged_run_stores_the_same_at_2_and_22_absences(tmp_path: Path) -> None:
    """Round 9 (K and F): the whole unchanged run, every stored byte, at two
    absence counts. Each held absence is reconfirmed every complete run; that
    costs one batch journal record whose entries are each Claim's id and
    version, and nothing else per Claim: the terminal's request items (the
    reconfirmed items, their receipt and changes) and children are the bodies
    stored before, and the projection keeps one current point per Claim."""

    from datetime import timedelta

    from cruxible_client.contracts.authoring.inputs import SubjectInput
    from tests.support.operation_world import author

    grown: dict[int, dict[str, int]] = {}
    for extra in (0, 20):
        root = tmp_path / str(extra)
        root.mkdir()
        instance = pages_world(root)
        for index in range(extra):
            author(
                instance,
                SubjectInput(
                    kind="subject",
                    subject_kind=VULN,
                    key={"cve_id": f"CVE-2099-{index:05d}"},
                    rationale="Watched.",
                ),
                name=f"extra-{index}",
            )
        install(instance, list_spec(), line="test.kev-pages-line")
        delisted = split(catalog("kev-catalog-delisted"))
        first = run_pages(instance, Pages(split(catalog())), line="test.kev-pages-line")
        activate(instance, first)
        second = run_pages(instance, Pages(delisted), line="test.kev-pages-line", minute=1)
        activate(instance, second)
        for minute in (2, 3):  # the first unchanged run warms up
            before = _areas(instance.root)
            state = run_pages(
                instance,
                Pages(delisted, observed=NOW + timedelta(minutes=minute)),
                line="test.kev-pages-line",
                minute=minute,
            )
            assert state.status == "succeeded", state.terminal
            assert state.completeness is None
            after = _areas(instance.root)
        grown[extra] = {
            area: after.get(area, 0) - before.get(area, 0)
            for area in after
            if after.get(area, 0) != before.get(area, 0)
        }
    print("UNCHANGED_RUN", grown)
    # Bodies and journal: one batch entry per reconfirmed absence (its id and
    # version); the terminal's items, receipt and children are reused.
    stored = (grown[20].get("cas", 0) - grown[0].get("cas", 0)) / 20
    assert stored < 400, (stored, grown)
    # The whole run, every byte (round 9 F): the projection holds each run's
    # absences as one point of the set it reconfirmed, never a row per Claim.
    total = (sum(grown[20].values()) - sum(grown[0].values())) / 20
    assert total < 400, (total, grown)


def _cas_files(root: Path) -> dict[str, int]:
    return {
        str(path): path.stat().st_size
        for path in (root / "cas").rglob("*")
        if path.is_file() and len(path.name) == 64
    }


@pytest.mark.parametrize("fixed", [False, True], ids=["run_input_digest", "read_identity"])
def test_an_unchanged_derive_reuses_its_capture_at_3_and_24_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixed: bool
) -> None:
    """Round 6 item 2 (D): a derive over the same pages and the same state read
    of an unchanged generation reuses the Capture it made before.

    Its manifest names the read by its run-free identity (manifest v2), so the
    read's evaluation instant no longer makes a new manifest, envelope,
    consumed lists or row map every run. ``run_input_digest`` is the round 5
    rule (each read named by its run input digest), measured for comparison.
    """

    import cruxible_core.procedures.execution as execution
    from cruxible_core.procedures.input_planes import run_input_digest

    if not fixed:
        monkeypatch.setattr(
            execution,
            "accepted_read_identity",
            lambda run_input, _value: run_input_digest(run_input),
        )
    grown: dict[int, tuple[int, int, int]] = {}
    for count in (3, 24):
        (tmp_path / str(count)).mkdir()
        instance = pages_world(tmp_path / str(count))
        install(instance, list_spec(derive=True), line="test.kev-pages-derive-line", origins=True)
        entries = catalog()
        bodies = [
            json.dumps({"vulnerabilities": entries[index::count]}, sort_keys=True).encode()
            for index in range(count)
        ]
        first = run_pages(instance, Pages(bodies), line="test.kev-pages-derive-line")
        assert first.status == "succeeded", first.terminal
        activate(instance, first)
        roots = []
        held: dict[str, int] = {}
        for minute in (1, 2):
            if minute == 2:
                held = _cas_files(instance.root)
            state = run_pages(
                instance, Pages(bodies), line="test.kev-pages-derive-line", minute=minute
            )
            assert state.status == "succeeded", state.terminal
            (call,) = (node for node in state.nodes if node.node == "view")
            roots.append(tuple(call.summary.capture_digests))
        added = {path: size for path, size in _cas_files(instance.root).items() if path not in held}
        # The terminal's shared dependencies list every page; measured apart
        # (round 7: v2 names the read by identity, so they are reused too).
        from cruxible_core.procedures.terminal_payloads import _decode_compact_body

        shared_stored: dict[str, int] = {}
        shared_logical: dict[str, int] = {}
        for path, size in added.items():
            decoded = _decode_compact_body(Path(path).read_bytes())
            if b'"tag":"playbill-terminal-shared-dependencies-' in decoded:
                shared_stored[path] = size
                shared_logical[path] = len(decoded)
        grown[count] = (
            len(added) - len(shared_stored),
            sum(added.values()) - sum(shared_stored.values()),
            sum(shared_stored.values()),
            sum(shared_logical.values()),
        )
        manifest = _manifest(instance, roots[-1][0])
        assert manifest.tag == "playbill-input-receipt-set-manifest-v2"
        assert len(manifest.input_capture_digests) == count
        from cruxible_core.service.procedures.procedure_runs import _records_for_run

        produced = [
            item
            for item in _records_for_run(instance, state.run_id)
            if item.record.event_kind == "produced_capture"
        ]
        if fixed:
            # The same Capture: whatever cites it (an inbox item, a Claim) cites
            # the same digest every unchanged run, and no Capture lands, so no
            # Capture-landing Trigger fires for a Line (round 6 item 3).
            assert roots[0] == roots[1]
            assert produced == []
        else:
            assert roots[0] != roots[1]
            assert len(produced) == 1
    print("DERIVE_COST", "fixed" if fixed else "before", grown)
    bytes_slope = (grown[24][1] - grown[3][1]) / 21
    shared_logical_slope = (grown[24][3] - grown[3][3]) / 21
    if fixed:
        # Nothing a page adds: no derived envelope, manifest, consumed lists,
        # row map or shared dependency set, only the run's own journal bodies.
        assert grown[24][0] == grown[3][0], grown
        assert bytes_slope < 16, grown
        assert grown[3][2] == grown[24][2] == 0, grown
        # The complete delta, nothing subtracted (review 2f #5).
        total = {size: grown[size][1] + grown[size][2] for size in grown}
        assert (total[24] - total[3]) / 21 < 16, total
    else:
        assert bytes_slope > 100 and shared_logical_slope > 100, grown


def _stored(root: Path) -> tuple[int, int]:
    """Apparent bytes of (journal and bodies, re-observation projection) under one instance."""

    journal = projection = 0
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if path.name.startswith("reobservations.sqlite3"):
            projection += path.stat().st_size
        else:
            journal += path.stat().st_size
    return journal, projection


def test_absence_reconfirmations_store_one_record_per_run_at_12_and_120(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 6 item 1: a run's absence reconfirmations are one journal record.

    The real absence reconfirmation of the delisted CVE (its receipt, value and
    call) is taken from a real run, then recorded for 12 and for 120 Claims,
    once per Claim (the round 5 shape) and once batched. Admission is the real
    record's own, held fixed, so only the storage shape is measured. Each
    Claim still reads back as its own record.
    """

    from dataclasses import replace
    from datetime import timedelta

    from cruxible_core.evidence.claim_reobservations import ClaimReobservationStore

    instance = pages_world(tmp_path)
    install(instance, list_spec(), line="test.kev-pages-line")
    first = run_pages(instance, Pages(split(catalog())), line="test.kev-pages-line")
    held = _by(proposed(instance, first))
    activate(instance, first)
    delisted = split(catalog("kev-catalog-delisted"))
    second = run_pages(instance, Pages(delisted), line="test.kev-pages-line", minute=1)
    activate(instance, second)
    inverse = held[(_cve(DELISTED), LISTED_IN)].identity.name
    seen: list[Any] = []
    batched = ClaimReobservationStore.record_many

    def spy(self: Any, requests: Any, **kwargs: Any) -> Any:
        seen.extend(requests)
        return batched(self, requests, **kwargs)

    monkeypatch.setattr(ClaimReobservationStore, "record_many", spy)
    state = run_pages(
        instance,
        Pages(delisted, observed=NOW + timedelta(minutes=2)),
        line="test.kev-pages-line",
        minute=2,
    )
    assert state.status == "succeeded", state.terminal
    (real,) = [item for item in seen if item.claim_id == inverse]
    assert real.extraction is not None and real.extraction.absence is not None
    store = ClaimReobservationStore(instance)
    admitted = store._admissible(  # noqa: SLF001 - held fixed: only storage is measured
        claim_id=real.claim_id,
        capture_digest=real.capture_digest,
        coordinate=instance.accepted_coordinate(),
        extraction=real.extraction,
        extracted_value=real.extracted_value,
        repeat=True,
    )
    monkeypatch.setattr(store, "_admissible", lambda **_kwargs: admitted)
    monkeypatch.setattr(store, "_version_at", lambda _claim, _oid: admitted[2])
    assert real.call is not None
    measured: dict[tuple[str, int], tuple[int, int]] = {}
    step = 0
    for shape in ("per_claim", "batched"):
        for count in (12, 120):
            step += 1
            call = (real.call[0] + timedelta(seconds=step), real.call[1] + timedelta(seconds=step))
            requests = [
                replace(real, claim_id=f"{inverse}-{shape}-{count}-{index:04d}", call=call)
                for index in range(count)
            ]
            before = _stored(instance.root)
            if shape == "per_claim":
                for item in requests:
                    store.record(
                        claim_id=item.claim_id,
                        capture_digest=item.capture_digest,
                        actor_id="owner",
                        extraction=item.extraction,
                        extracted_value=item.extracted_value,
                        call=item.call,
                    )
            else:
                assert store.record_many(requests, actor_id="owner") == {}
            after = _stored(instance.root)
            measured[(shape, count)] = (after[0] - before[0], after[1] - before[1])
            for item in requests[:: count // 3]:
                (record,) = store.history(item.claim_id)
                assert record.capture_digest == real.capture_digest
    per_claim = {
        shape: (measured[(shape, 120)][0] - measured[(shape, 12)][0]) / 108
        for shape in ("per_claim", "batched")
    }
    print("ABSENCE_COST", measured, per_claim)
    # Round 5 stored a whole record per Claim (~2.3 KB); batched, a Claim
    # costs its id and version in the one record's body.
    assert per_claim["per_claim"] > 1500, measured
    assert per_claim["batched"] < 200, measured


def _inverse_freshness(instance: Any, claim_id: str) -> Any:
    """The latest instant the absence Claim's freshness reads (recorded, observed)."""

    from datetime import UTC, datetime, timedelta

    from cruxible_client.contracts.claims import claim_path, parse_claim
    from cruxible_core.evidence.claim_reobservations import (
        ReobservationReader,
        claim_reobservation_keys,
    )

    head = instance.accepted_coordinate()
    claim = parse_claim(
        instance.tree_at(head.git_oid)[claim_path(claim_id)], path=claim_path(claim_id)
    )
    keys = claim_reobservation_keys(
        instance, coordinate=head, claim=claim, captures=claim.backing.capture_digests
    )
    reading = ReobservationReader.of(instance).latest(
        claim_id, keys, datetime.now(UTC) + timedelta(days=1)
    )
    return max((item.recorded_at for item in reading.evidence), default=None)


@pytest.mark.parametrize("later", ["complete", "failed", "changed"])
def test_an_absence_is_refreshed_only_by_a_complete_enumeration(tmp_path: Path, later: str) -> None:
    """Review 2b F-001 and 2c #3: the first page's contents never refresh an absence.

    After the delisting is accepted, the same first page is fetched again. A
    failed later page leaves the absence where it was; a complete enumeration
    still lacking its Subject refreshes it, whether unchanged or with an
    unrelated key added on a later page (the root page still cited).
    """

    instance = pages_world(tmp_path)
    install(instance, list_spec(), line="test.kev-pages-line")
    first = run_pages(instance, Pages(split(catalog())), line="test.kev-pages-line")
    held = _by(proposed(instance, first))
    activate(instance, first)
    delisted = split(catalog("kev-catalog-delisted"))
    second = run_pages(instance, Pages(delisted), line="test.kev-pages-line", minute=1)
    activate(instance, second)
    inverse = held[(_cve(DELISTED), LISTED_IN)].identity.name
    before = _inverse_freshness(instance, inverse)
    from datetime import timedelta

    # Observed later than the run accepting the delisting.
    observed = NOW + timedelta(minutes=2)
    pages = Pages(list(delisted), observed=observed)
    if later == "failed":
        pages = Pages(list(delisted), incomplete_captures=["pages"], observed=observed)
    elif later == "changed":
        extra = json.loads(delisted[2])
        extra["vulnerabilities"] = [
            *extra["vulnerabilities"],
            {**extra["vulnerabilities"][0], "cveID": "CVE-2099-0001"},
        ]
        pages = Pages(
            [delisted[0], delisted[1], json.dumps(extra, sort_keys=True).encode()],
            observed=observed,
        )
    third = run_pages(instance, pages, line="test.kev-pages-line", minute=2)
    assert third.status == "succeeded", third.terminal
    after = _inverse_freshness(instance, inverse)
    if later == "failed":
        assert after == before
    else:
        # A complete enumeration that still lacks the Subject refreshes it,
        # whether its pages are unchanged or another key was added (#3).
        assert after is not None and (before is None or after > before)


def test_a_list_the_provider_says_is_incomplete_never_retires(tmp_path: Path) -> None:
    """All three pages land, but the provider names ``pages`` incomplete (a page it failed
    itself): the delisting neither retires nor inverts, as for a page core dropped."""

    instance = pages_world(tmp_path)
    install(instance, list_spec(), line="test.kev-pages-line")
    first = run_pages(instance, Pages(split(catalog())), line="test.kev-pages-line")
    activate(instance, first)
    second = run_pages(
        instance,
        Pages(split(catalog("kev-catalog-delisted")), incomplete_captures=["pages"]),
        line="test.kev-pages-line",
        minute=1,
    )
    assert second.status == "succeeded", second.terminal
    (call,) = (node for node in second.nodes if node.node == "pages")
    assert len(call.summary.capture_digests) == 3
    assert second.completeness is not None and not second.completeness.complete
    (written,) = _summaries(second, "claims")
    assert written.inverse_written == 0
    # Nothing changed: no retirement, no inverse, so nothing is proposed.
    assert second.terminal_egress[0].proposal_id is None
    assert any(
        item.kind == "claim_not_in_source" and item.source_incomplete for item in second.findings
    ), second.findings


# -- the real web.fetch.pages adapter (never a double), one page genuinely failed --------

REAL_PAGES_URL = "https://pages.test/kev"
REAL_PAGE_PARAM = "id"
REAL_PAGE_VALUES = ("aaaa", "bbbb")
#: Exactly fits one value's built URL; a second value cannot join it, so the
#: real split (``cruxible_provider_web.pages.split_pages``) always makes two
#: pages, one value each -- confirmed against this checkout's adapter.
REAL_MAX_URL_CHARS = 30


def _web_fetch_pages() -> Any:
    """The providers checkout's own ``web.fetch.pages`` adapter (never a copy of it)."""

    checkout = require_provider_checkout()
    package = checkout / "packages/cruxible-provider-web/src/cruxible_provider_web"
    if not package.is_dir():
        pytest.fail(f"{checkout} carries no cruxible-provider-web package")
    if "cruxible_provider_web" not in sys.modules:
        # Loaded from the checkout by location; the import path is left alone.
        spec = importlib.util.spec_from_file_location(
            "cruxible_provider_web",
            package / "__init__.py",
            submodule_search_locations=[str(package)],
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules["cruxible_provider_web"] = module
        spec.loader.exec_module(module)
    from cruxible_provider_web.pages import WebFetchPages

    return WebFetchPages


def real_pages_spec() -> Any:
    """fetch-pages (real web.fetch.pages) -> extract -> claims, with absence."""

    steps: list[dict[str, Any]] = [
        {
            "call": "pages",
            "slot": "pages",
            "captures": {"captures": KEV_KIND},
            "input": {
                "url": REAL_PAGES_URL,
                "page_param": REAL_PAGE_PARAM,
                "query": [{"name": REAL_PAGE_PARAM, "values": list(REAL_PAGE_VALUES)}],
                "max_url_chars": REAL_MAX_URL_CHARS,
                "expected_format": "json",
                "logical_source": LOGICAL_SOURCE,
            },
        },
        {"read": "watched", "query": "test.watched-vulnerabilities"},
        _extract_step("$steps.pages.captures"),
    ]
    steps.append(_claims_step("$steps.entries.records", absence=True))
    slots = {"pages": {"capability": "web.fetch.pages@1"}}
    return build_spec(
        "test.kev-real-pages",
        reference_text=True,
        input={},
        output={},
        slots=slots,
        hard_caps=procedure_limits(provider_calls=2, capture_bytes=1_048_576, read_rows=500),
        steps=steps,
    )


class RealPages:
    """Answers the "pages" call by running the real ``web.fetch.pages`` adapter
    in-process, over a mocked transport keyed by its own exact built page URLs
    (``REAL_MAX_URL_CHARS`` forces one value, hence one page, per request)."""

    def __init__(self, *, ok: bytes, fail: bool) -> None:
        self.ok_body = ok
        self.fail = fail

    def _urls(self) -> tuple[str, str]:
        from cruxible_provider_web.fetch import with_query

        return tuple(
            with_query(REAL_PAGES_URL, [(REAL_PAGE_PARAM, [value], "repeat")])
            for value in REAL_PAGE_VALUES
        )  # type: ignore[return-value]

    def client_factory(self) -> Any:
        import httpx
        from cruxible_provider_web.http import RecordingClient

        ok_url, fail_url = self._urls()

        def handle(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url == ok_url:
                return httpx.Response(
                    200, headers={"content-type": "application/json"}, content=self.ok_body
                )
            assert url == fail_url, url
            if self.fail:
                return httpx.Response(
                    500, headers={"content-type": "text/plain"}, content=b"internal error"
                )
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=b'{"vulnerabilities": []}',
            )

        def factory(recorder: Any, *, url: str, timeout_seconds: float) -> Any:
            del url
            return RecordingClient(
                recorder, timeout_seconds=timeout_seconds, transport=httpx.MockTransport(handle)
            )

        return factory

    def invoker(self) -> Invoker:
        web_fetch_pages = _web_fetch_pages()
        from cruxible_provider_runtime.egress import EgressRecorder
        from cruxible_provider_runtime.protocol import Budgets
        from cruxible_provider_runtime.provider_api import ProviderRunContext

        holder = Invoker(output=lambda context: {})

        def output(context: Any) -> dict[str, Any]:
            result = web_fetch_pages(client_factory=self.client_factory())(
                ProviderRunContext(
                    run_id=context.run_id,
                    input=dict(context.input),
                    operation="web.fetch.pages",
                    operation_signature_digest="sha256:" + "9" * 64,
                    build_digest="sha256:" + "b" * 64,
                    implementation_digest="sha256:" + "a" * 64,
                    declared_endpoints=("dynamic:target-from-run-input",),
                    budgets=Budgets(wall_clock_seconds=30, output_bytes=4_000_000),
                    coordinates={},
                    capture_contract=None,
                    secrets={},
                    egress=EgressRecorder(),
                )
            )
            assert result.status == "ok", result
            # The real result's own word, not a hand-set flag (a4).
            holder.incomplete_captures = list(result.incomplete_captures)
            return dict(result.output)

        holder.output = output
        return holder


def test_a_real_failed_page_leaves_the_list_incomplete_and_suppresses_retirement(
    tmp_path: Path,
) -> None:
    """The real ``web.fetch.pages`` adapter (never a double): one page's 500
    response leaves ``captures`` with one member and the envelope's own
    ``incomplete_captures`` naming it (a4, read off the real wire, not set by
    hand). A later run whose surviving page no longer lists the watched CVE
    neither retires its date nor inverts its listing, exactly as for a page
    core itself dropped."""

    instance = skeleton_world(tmp_path)
    install(instance, real_pages_spec(), line="test.kev-real-pages-line")
    watched = WATCHED[0]
    listed_body = json.dumps(
        {"vulnerabilities": [{"cveID": watched, "dateAdded": "2024-01-01"}]}
    ).encode()
    first = run(  # type: ignore[arg-type]
        instance, RealPages(ok=listed_body, fail=False), line="test.kev-real-pages-line"
    )
    assert first.status == "succeeded", first.terminal
    assert first.completeness is None
    claims = _by(proposed(instance, first))
    assert set(claims) == {(_cve(c), LISTED_IN) for c in WATCHED} | {(_cve(watched), DATE_ADDED)}
    (call,) = (node for node in first.nodes if node.node == "pages")
    assert len(call.summary.capture_digests) == 2
    activate(instance, first)

    delisted_body = json.dumps({"vulnerabilities": []}).encode()
    second = run(  # type: ignore[arg-type]
        instance,
        RealPages(ok=delisted_body, fail=True),
        line="test.kev-real-pages-line",
        minute=1,
    )
    assert second.status == "succeeded", second.terminal
    (second_call,) = (node for node in second.nodes if node.node == "pages")
    # The failed page is genuinely dropped: one Capture, not two.
    assert len(second_call.summary.capture_digests) == 1
    assert second.completeness is not None and not second.completeness.complete
    (written,) = _summaries(second, "claims")
    assert written.inverse_written == 0
    # Nothing changed: no retirement, no inverse, so nothing is proposed.
    assert second.terminal_egress[0].proposal_id is None
    assert any(
        item.kind == "claim_not_in_source" and item.source_incomplete for item in second.findings
    ), second.findings


def test_a_derived_view_is_observed_only_through_the_pages_it_was_derived_from(
    tmp_path: Path,
) -> None:
    """Review 2c #8: the derive's output is not a fetch. No content observation
    names the view; its rows are observed with the span of the pages it read
    (fetched by this run), never the derive's own instant."""

    import json as _json
    from datetime import timedelta

    from cruxible_core.evidence.claim_reobservations import (
        CONTENT_OBSERVATION_TAG,
        ROW_OBSERVATION_TAG,
        ClaimReobservationStore,
    )
    from cruxible_core.exhaust.records import parse_journal_payload
    from cruxible_core.storage.cas import BodyAccessContext

    instance = pages_world(tmp_path)
    install(instance, list_spec(derive=True), line="test.kev-pages-derive-line", origins=True)
    pages = Pages(split(catalog()), observed=NOW - timedelta(minutes=5))
    state = run_pages(instance, pages, line="test.kev-pages-derive-line")
    assert state.status == "succeeded", state.terminal
    claims = _by(proposed(instance, state))
    view = next(iter(claims.values())).backing.procedure_evidence.value.capture_digest
    store = ClaimReobservationStore(instance)
    journal = store._journal(create=False)  # noqa: SLF001
    assert journal is not None
    access = BodyAccessContext(principal_id="test", can_read_body=True)
    payloads = [
        parse_journal_payload(
            instance.body_store().read(stored.record.payload_digest, access=access)
        )
        for stored in journal.select_records(store.stream, partition_id="reobservations")
    ]
    for payload in payloads:
        if payload["tag"] == CONTENT_OBSERVATION_TAG:
            body = _json.loads(instance.body_store().read(payload["set_digest"], access=access))
            assert view not in {item[2] for item in body["contents"]}
    rows = [payload for payload in payloads if payload["tag"] == ROW_OBSERVATION_TAG]
    # The pages' instant, not the derive's (its wire says NOW).
    from datetime import datetime as _datetime

    assert rows and all(
        _datetime.fromisoformat(payload["latest"]) == NOW - timedelta(minutes=5) for payload in rows
    )
