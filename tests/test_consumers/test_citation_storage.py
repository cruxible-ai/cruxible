"""A Claim's repair value occupies the same space at one and many citations."""

import sqlite3
from pathlib import Path

from cruxible_core.consumers.next import facts
from cruxible_core.service.discovery.next import _CitationCommitment


def test_citations_store_the_claim_repair_value_once(tmp_path: Path) -> None:
    size_delta = []
    for count in (1, 16):
        sizes = []
        for length in (16, 65536):
            database = tmp_path / f"{count}-{length}.sqlite3"
            conn = sqlite3.connect(database)
            try:
                conn.executescript(facts._SCHEMA)
                arguments = {"field": "title", "subject": "work/one", "value": "x" * length}
                conn.execute(
                    "INSERT INTO claim_facts(claim_id,path,artifact_digest,lifecycle,predicate,"
                    "subject_path,res_slot,conflict_slot,input_digests,pin_targets,set_args_json)"
                    " VALUES ('one','p','d','live','title','work/one','r','c','[]','[]',?)",
                    (facts._json(arguments),),
                )
                citations = [f"cite-{i}" for i in range(count)]
                for citation in citations:
                    commitment = _CitationCommitment(
                        citation,
                        "digest",
                        10,
                        "one",
                        None,
                        None,
                        set_arguments=tuple(sorted(arguments.items())),
                    )
                    row = facts._citation_row("one", commitment)
                    conn.execute(
                        f"INSERT INTO citation_commitments VALUES ({','.join('?' for _ in row)})",
                        row,
                    )
                found, error, missing = facts._served_citations(conn, tuple(citations))
                assert not error and not missing and found is not None
                assert len(found) == count
                assert all(
                    item.set_arguments == commitment.set_arguments for item in found.values()
                )
                conn.commit()
            finally:
                conn.close()
            sizes.append(database.stat().st_size)
        size_delta.append(sizes[1] - sizes[0])
    assert size_delta[0] == size_delta[1]
    assert 60 * 1024 <= size_delta[0] <= 68 * 1024, size_delta
