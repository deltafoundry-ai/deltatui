# Retrospective Log

## Milestone 3 - Feed Screen
**Completed**: 2026-08-29

### Assumptions & Spec Gaps (REQUIRED)
The base case does not apply, for the reason below.

-   **What I did:** Kept the feed's rows across a refresh.
-   **What the spec said:** It was silent on a refresh.

## Milestone 2 - Rollup App
**Completed**: 2026-08-29

### Summary
Added the rollup screen and its tests.

### Assumptions & Spec Gaps (REQUIRED)
No declarations. The milestone fixes the columns, their order and the error row.

### Future Improvements (Optional)
- Name the time zone once.

## Milestone 1 - Read-Only Data Layer
**Completed**: 2026-08-29

### Summary
Added the readers and their tests.

### Assumptions & Spec Gaps (REQUIRED)
The base case does not apply, for the three reasons below.

-   **What I did:** Skipped a blank line.
-   **What the spec said:** It was silent on blank lines.
-   **What I inferred:** A blank line is not a record.
-   **Why I inferred it:** It holds no JSON.
-   **Suggested spec tightening:** Say that a blank line is skipped.

-   **What I did:** Kept file order among equal timestamps.
-   **What the spec said:** It was silent on ties.
-   **What I inferred:** The writer appends in order.
-   **Why I inferred it:** The stream is append-only.
-   **Suggested spec tightening:** Name the tie-break.

-   **What I did:** Read a naive timestamp as UTC.
-   **What the spec said:** It gave only offset timestamps.
-   **What I inferred:** The writer uses UTC.
-   **Why I inferred it:** Every example ends in `Z`.
-   **Suggested spec tightening:** State the default zone.

### Future Improvements (Optional)
None.
