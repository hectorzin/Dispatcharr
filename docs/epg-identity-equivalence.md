# EPG identity equivalence

Dispatcharr stores original `EPGData` rows and TVG-ID values. It recognizes a
same-TVG-ID copy using the existing rule and uses compact schedule evidence to
resolve only ambiguous name candidates with different TVG-ID values.

## Evidence model

During the normal XMLTV programme parse, Dispatcharr reads each programme once.
The parser already has its XMLTV channel ID, start, stop, and title. It creates
no additional `ProgramData` rows for unmapped EPG channels. It builds an
order-independent digest and a 720-bit union-coverage bitmap for each 12-hour
UTC window. Each bit represents one minute. Programme intervals are clipped to
their intersecting windows and unioned with bitwise OR, so overlaps and exact
duplicate intervals do not add coverage twice. A programme crossing a window
boundary contributes coverage to both windows, but its identity/count is
assigned only to its start window. Single programme coverage is capped at 48
hours to bound work on malformed intervals.

Digest tokens include exact start/stop instants and a Unicode, case,
punctuation, and spacing normalized title. Descriptions, subtitles, categories,
and provider-specific metadata are omitted because they vary between guides.
Exact times make time-shifted services fail agreement rather than being aligned
artificially. The distinct programme count uses up to 20 per-window hashes, so
repeated XMLTV records cannot inflate the minimum programme threshold. The
content digest still includes every parsed record; differing duplicate counts
can therefore conservatively prevent a match.

One `EPGProgramSignature` row is stored per EPG row and time window. Its bitmap
records union coverage and its digest records programmes starting in that
window. Empty windows between the first and last valid programmes in a
channel's current import are materialized too, replacing earlier signatures
when a schedule gap appears. Windows before or after that observed envelope
are historical and remain available until expiry. A channel with no valid
programme at all has no per-channel coverage envelope, so an entirely empty
guide cannot by itself distinguish a real blackout from missing coverage.

A unique constraint makes repeated downloads of the same interval replace
the signature instead of adding another vote. Signatures are retained for 14
days behind and 14 days ahead of the import start. An equivalent result also
requires signatures observed within the last five days in at least two recent
UTC dates; retained old evidence alone cannot establish a new equivalence.
Successful complete imports upsert and prune in one transaction. Parse
failures and incomplete XML files do not update or prune evidence. Dispatcharr's
existing per-source refresh/file locks serialize normal imports, and a database
row lock plus observation timestamp rejects a late older persistence attempt.
Inactive sources are ignored; deleting an EPG row cascades to its signatures.

Two different TVG-ID values are **equivalent** only when they share at least
one normalized primary or alternative name and have at least 8 matching
programme-start windows across at least 4 UTC dates. Each matching window must
have identical digests and bitmaps, at least 75% union coverage (9 hours of 12)
for both identities, and at least one distinct programme start. Across those
windows there must be at least 20 distinct programme starts and at least two
recent UTC dates observed within five days. No informative shared window may
contradict the other identity. Four or more conflicting windows across two or
more dates are **contradictory**. A single conflicting window blocks
equivalence immediately but remains **unknown** until the contradiction
threshold is reached. All other pairs are **unknown**. Same normalized TVG-ID
values remain **same identity** under the existing rule.

These are deliberately conservative thresholds, not a claim that schedule
equality proves broadcast ownership. A temporary simulcast cannot pass the
multi-day and two-recent-date thresholds by itself. Regional splits, changing
schedules, clock offsets, sparse feeds, changed titles, and slight timing
differences may remain unknown or contradictory. No pair is inferred from an
A-to-B-to-C chain: every pair in a candidate name group must independently be
equivalent.

## Matching behavior

The bulk matcher computes direct pair results once while building name indexes,
then reuses those indexes for every channel in the batch. It does not compare
all EPG rows against each other: only rows in a shared exact or normalized name
group are candidates. Name groups larger than 24 distinct identities remain
ambiguous. The individual matcher uses the same comparison service.

An equivalent ambiguous group selects a row by source priority descending,
then source ID and EPG row ID ascending. Exact TVG-ID matching remains first.
Unresolved normalized-name collisions still block fuzzy and ML fallback. EPG
rows, their programmes, and existing/manual channel assignments are not
consolidated or rewritten by equivalence detection.

## Internal batch comparator

The matcher uses the shared internal function
`apps.epg.identity.compare_epg_identity_pairs(pairs, *, as_of=None)` so each
candidate pair is evaluated once per matching batch. `pairs` is an iterable of
`(left_epg_id, right_epg_id)` integer pairs. The result maps each sorted pair
tuple to a dictionary containing its status, reason, direct evidence counts,
agreement ratio, and a SHA-256 evidence token. Supported statuses are
`same_identity`, `equivalent`, `contradictory`, and `unknown`. The function is
an internal Dispatcharr implementation detail, not a stable plugin/API
contract.

## Storage and performance

Storage scales with EPG-row/time-window pairs, not programme count.
The theoretical retained maximum is about 56 rows per EPG channel (28 days at
12 hours); actual storage depends on guide coverage. Parsing keeps one
count/sum/xor, a bounded set of distinct hashes, and a 720-bit bitmap per active
window in memory; it never retains programme text. An opt-in benchmark was run
on Python 3.13/PostgreSQL in WSL against the baseline parser loaded from commit
`fd5e2ffb8330eb78bb9af808cff35dfdfb1077f0` and the current parser, with the
same 5,000-entry, 100,000-programme XMLTV fixture. With no mapped entries,
baseline parsing took 0.980 s and current parsing took 7.605 s; the current run
added 82.19 MiB peak RSS and stored 40,000 signature rows (17,039,360 bytes
including indexes). With 2,500 mapped entries, baseline took 9.564 s and
current took 16.388 s; both imported the same 50,000 `ProgramData` rows, and
current added 76.73 MiB peak RSS plus 40,000 signature rows. The bulk
comparison stage took 0.742 s. The fixture's full signature table occupied
33,923,072 bytes across the two current-parser sources. The query-capture
wrapper reported zero parser queries for both runs, so query counts should not
be interpreted as a reliable measure here. The synthetic run shows the CPU
and memory cost of building signatures, especially when every entry is
unmapped; real-world cost depends on XML size, guide sparsity, and database
characteristics.
