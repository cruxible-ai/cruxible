# Editing shared state

Carry what was read into the write: guard value or section edits with the
observed expectation or absence check, and guard previewed operations with the
previewed coordinate. Use the guard the operation supports; these are not
interchangeable with an approval's candidate digest.

A compare-and-set or stale-coordinate refusal means someone may have changed
the input. Read the current state and reconcile the intended edit. Do not
remove the guard or blindly retry against a newer head.

For proposals, review the exact candidate and approve its exact candidate
digest. The readback coordinate in the acceptance receipt identifies what
landed; a preview or submitted intent alone does not establish acceptance.

For Document section replacement, guard against the current section
observation, not the whole file's assumed old contents. Pair Subject ends are
immutable; editing a relationship's facts cannot retarget its ends.

For a declared projection block, use `cruxible block repin FILE ID`: `FILE` is
a workspace file path or catalog name, not a Source identity.
