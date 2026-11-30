"""EPG identity comparison backed by compact XMLTV programme signatures."""

from __future__ import annotations

import hashlib
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta, timezone as dt_timezone
from itertools import combinations

from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from .models import EPGData, EPGProgramSignature


SIGNATURE_WINDOW = timedelta(hours=12)
SIGNATURE_COVERAGE_BUCKET = timedelta(minutes=1)
SIGNATURE_RETENTION = timedelta(days=14)
SIGNATURE_FUTURE_LIMIT = timedelta(days=14)
MAX_EQUIVALENCE_EVIDENCE_AGE = timedelta(days=5)
MIN_EQUIVALENT_WINDOWS = 8
MIN_EQUIVALENT_DAYS = 4
MIN_EQUIVALENT_PROGRAMS = 20
MIN_EQUIVALENT_RECENT_DAYS = 2
MIN_COVERAGE_RATIO = 0.75
MIN_CONFLICTING_WINDOWS = 4
MIN_CONFLICTING_DAYS = 2
MAX_CANDIDATES_PER_NAME = 24
MAX_IDENTITY_PAIRS_PER_REQUEST = 500
MAX_DISTINCT_PROGRAMS_PER_WINDOW = 20

IDENTITY_SAME = "same_identity"
IDENTITY_EQUIVALENT = "equivalent"
IDENTITY_CONTRADICTORY = "contradictory"
IDENTITY_UNKNOWN = "unknown"

_HASH_MODULUS = 1 << 128
_COVERAGE_BUCKETS = int(SIGNATURE_WINDOW / SIGNATURE_COVERAGE_BUCKET)
_COVERAGE_MASK_WIDTH = (_COVERAGE_BUCKETS + 3) // 4


def normalize_program_title(value: str | None) -> str:
    """Normalize title text without provider-specific or locale-specific rules."""
    if not value:
        return ""
    value = unicodedata.normalize("NFKD", value).casefold()
    value = "".join(char for char in value if not unicodedata.combining(char))
    chars = [char if char.isalnum() else " " for char in value]
    return " ".join("".join(chars).split())


def signature_window_start(start_time: datetime) -> datetime:
    """Return the UTC-aligned 12-hour window containing ``start_time``."""
    if timezone.is_naive(start_time):
        start_time = start_time.replace(tzinfo=dt_timezone.utc)
    timestamp = int(start_time.timestamp())
    width = int(SIGNATURE_WINDOW.total_seconds())
    return datetime.fromtimestamp(timestamp - timestamp % width, tz=dt_timezone.utc)


def add_programme_to_signature(accumulators, epg_id, start_time, end_time, title):
    """Accumulate a programme token and union-coverage bitmap for its windows.

    Programme identity/count is assigned only to the start window. Coverage is
    split at window boundaries, so long programmes do not get counted twice.
    A bounded set of token hashes prevents duplicate XMLTV rows inflating the
    distinct programme count.
    """
    normalized_title = normalize_program_title(title)
    if len(normalized_title) < 2 or normalized_title == "no title" or end_time <= start_time:
        return False
    start_epoch = int(start_time.timestamp())
    end_epoch = int(end_time.timestamp())
    token = hashlib.blake2b(
        f"{start_epoch}:{end_epoch}:{normalized_title}".encode("utf-8"),
        digest_size=16,
    ).digest()
    token_int = int.from_bytes(token, "big")

    def accumulator(window_start):
        return accumulators.setdefault((epg_id, window_start), {
            "raw_count": 0,
            "total": 0,
            "xor": 0,
            "distinct_tokens": set(),
            "coverage": 0,
        })

    start_window = signature_window_start(start_time)
    start_accumulator = accumulator(start_window)
    start_accumulator["raw_count"] += 1
    start_accumulator["total"] = (
        start_accumulator["total"] + token_int
    ) % _HASH_MODULUS
    start_accumulator["xor"] ^= token_int
    distinct_tokens = start_accumulator["distinct_tokens"]
    if (
        token not in distinct_tokens
        and len(distinct_tokens) < MAX_DISTINCT_PROGRAMS_PER_WINDOW
    ):
        distinct_tokens.add(token)

    # A malformed multi-day programme must not create an unbounded number of
    # per-window updates. XMLTV schedules rarely contain a single event over 48h.
    coverage_end = min(end_time, start_time + timedelta(days=2))
    window_start = start_window
    bucket_seconds = int(SIGNATURE_COVERAGE_BUCKET.total_seconds())
    while window_start < coverage_end:
        window_end = window_start + SIGNATURE_WINDOW
        clipped_start = max(start_time, window_start)
        clipped_end = min(coverage_end, window_end)
        first_bucket = max(0, int((clipped_start - window_start).total_seconds()) // bucket_seconds)
        last_bucket = min(
            _COVERAGE_BUCKETS,
            int(((clipped_end - window_start).total_seconds() + bucket_seconds - 1) // bucket_seconds),
        )
        if last_bucket > first_bucket:
            width = last_bucket - first_bucket
            coverage_mask = ((1 << width) - 1) << first_bucket
            accumulator(window_start)["coverage"] |= coverage_mask
        window_start += SIGNATURE_WINDOW
    return True


def ensure_covered_signature_windows(accumulators, epg_id, first_start, last_end):
    """Materialize empty windows inside this import's observed channel span.

    This lets a successful refresh replace a previously populated window when
    programming disappears inside the currently advertised schedule envelope.
    Windows outside this envelope are historical coverage and remain intact.
    """
    if first_start is None or last_end is None or last_end <= first_start:
        return
    window_start = signature_window_start(first_start)
    while window_start < last_end:
        accumulators.setdefault((epg_id, window_start), {
            "raw_count": 0,
            "total": 0,
            "xor": 0,
            "distinct_tokens": set(),
            "coverage": 0,
        })
        window_start += SIGNATURE_WINDOW


def finalize_programme_signatures(accumulators):
    """Convert per-window accumulators into compact fixed-length digests."""
    rows = []
    for (epg_id, window_start), accumulator in accumulators.items():
        payload = (
            f"{accumulator['raw_count']}:{accumulator['total']:032x}:"
            f"{accumulator['xor']:032x}:{accumulator['coverage']:0{_COVERAGE_MASK_WIDTH}x}"
        ).encode("ascii")
        rows.append({
            "epg_id": epg_id,
            "window_start": window_start,
            "fingerprint": hashlib.sha256(payload).hexdigest(),
            "program_count": len(accumulator["distinct_tokens"]),
            "coverage_bitmap": f"{accumulator['coverage']:0{_COVERAGE_MASK_WIDTH}x}",
        })
    return rows


def persist_programme_signatures(epg_source_id, signature_rows, *, observed_at=None):
    """Upsert observed windows and prune this source's bounded history.

    Call only after a complete, successful XMLTV parse. Repeated downloads of
    the same interval overwrite its row, so they never increase evidence.
    """
    now = observed_at or timezone.now()
    cutoff = now - SIGNATURE_RETENTION
    future_limit = now + SIGNATURE_FUTURE_LIMIT
    objects = []
    for row in signature_rows:
        window_start = row["window_start"]
        if not cutoff <= window_start < future_limit:
            continue
        objects.append(EPGProgramSignature(
            epg_id=row["epg_id"],
            window_start=window_start,
            fingerprint=row["fingerprint"],
            program_count=row["program_count"],
            coverage_bitmap=row["coverage_bitmap"],
            observed_at=now,
        ))

    # Existing refresh tasks already hold a per-source task/file lock from
    # download through parse. The row lock also serializes this final commit and
    # rejects a late result if a newer import committed first.
    from .models import EPGSource

    with transaction.atomic():
        EPGSource.objects.select_for_update().only("id").get(pk=epg_source_id)
        newest_observation = EPGProgramSignature.objects.filter(
            epg__epg_source_id=epg_source_id,
        ).aggregate(newest=Max("observed_at"))["newest"]
        if newest_observation and now < newest_observation:
            return 0

        if objects:
            EPGProgramSignature.objects.bulk_create(
                objects,
                batch_size=2000,
                update_conflicts=True,
                unique_fields=("epg", "window_start"),
                update_fields=("fingerprint", "program_count", "coverage_bitmap", "observed_at"),
            )

        # Only a committed complete import prunes history or replaces current
        # window signatures. An exception before here leaves the old evidence.
        EPGProgramSignature.objects.filter(
            epg__epg_source_id=epg_source_id,
        ).filter(
            Q(window_start__lt=cutoff) | Q(window_start__gte=future_limit)
        ).delete()
    return len(objects)


def _normalized_names(epg_row):
    from apps.channels.epg_matching import normalize_name

    alternatives = epg_row.get("alternative_names")
    if not isinstance(alternatives, list):
        alternatives = []
    result = set()
    for value in [epg_row.get("name"), *alternatives]:
        if isinstance(value, str):
            normalized = normalize_name(value)
            if normalized:
                result.add(normalized)
    return result


def _identity_key(epg_row):
    tvg_id = (epg_row.get("tvg_id") or "").strip().casefold()
    return ("tvg_id", tvg_id) if tvg_id else ("epg_id", epg_row["id"])


def _unknown(pair, reason, token=""):
    return {
        "epg_ids": pair,
        "status": IDENTITY_UNKNOWN,
        "reason": reason,
        "matching_windows": 0,
        "conflicting_windows": 0,
        "matching_days": 0,
        "conflicting_days": 0,
        "matching_programs": 0,
        "agreement_ratio": None,
        "minimum_matching_coverage_ratio": None,
        "recent_matching_days": 0,
        "evidence_token": token,
    }


def compare_epg_identity_pairs(pairs, *, as_of=None):
    """Compare EPG row ID pairs in bulk, returning a result for every pair.

    Equivalent means direct, recent schedule agreement over multiple days with
    no contradictory shared windows. This function never performs transitive
    closure. Candidate discovery by normalized channel names is left to the
    caller; pairs without a shared normalized name remain unknown.
    """
    as_of = as_of or timezone.now()
    normalized_pairs = []
    for left, right in pairs:
        if left is None or right is None:
            continue
        normalized_pairs.append(tuple(sorted((int(left), int(right)))))
    normalized_pairs = list(dict.fromkeys(normalized_pairs))
    if len(normalized_pairs) > MAX_IDENTITY_PAIRS_PER_REQUEST:
        raise ValueError(f"At most {MAX_IDENTITY_PAIRS_PER_REQUEST} EPG identity pairs may be compared at once")
    if not normalized_pairs:
        return {}

    epg_ids = {epg_id for pair in normalized_pairs for epg_id in pair}
    epg_rows = {
        row["id"]: row
        for row in EPGData.objects.filter(id__in=epg_ids).values(
            "id", "tvg_id", "name", "alternative_names", "epg_source_id",
            "epg_source__name", "epg_source__priority", "epg_source__is_active",
        )
    }
    lower_bound = as_of - SIGNATURE_RETENTION
    upper_bound = as_of + SIGNATURE_FUTURE_LIMIT
    signatures = defaultdict(dict)
    for epg_id, window_start, fingerprint, count, observed_at, coverage_bitmap in (
        EPGProgramSignature.objects.filter(
            epg_id__in=epg_ids,
            epg__epg_source__is_active=True,
            window_start__gte=lower_bound,
            window_start__lt=upper_bound,
            observed_at__gte=lower_bound,
        ).values_list(
            "epg_id", "window_start", "fingerprint", "program_count",
            "observed_at", "coverage_bitmap",
        )
    ):
        signatures[epg_id][window_start] = (
            fingerprint, count, observed_at, int(coverage_bitmap or "0", 16),
        )

    results = {}
    for pair in normalized_pairs:
        left_id, right_id = pair
        left = epg_rows.get(left_id)
        right = epg_rows.get(right_id)
        if not left or not right:
            results[pair] = _unknown(pair, "epg_row_missing")
            continue
        if left_id == right_id or _identity_key(left) == _identity_key(right):
            payload = (
                f"same:{_identity_key(left)}:{left_id}:{right_id}:"
                f"{left.get('epg_source_id')}:{right.get('epg_source_id')}:"
                f"{left.get('epg_source__priority')}:{right.get('epg_source__priority')}"
            )
            results[pair] = {
                **_unknown(pair, "same_tvg_id"),
                "status": IDENTITY_SAME,
                "evidence_token": hashlib.sha256(payload.encode()).hexdigest(),
            }
            continue
        if not left.get("epg_source__is_active") or not right.get("epg_source__is_active"):
            results[pair] = _unknown(pair, "inactive_source")
            continue
        if not (_normalized_names(left) & _normalized_names(right)):
            results[pair] = _unknown(pair, "no_shared_normalized_name")
            continue

        left_signatures = signatures.get(left_id, {})
        right_signatures = signatures.get(right_id, {})
        shared_windows = sorted(left_signatures.keys() & right_signatures.keys())
        matching = []
        conflicting = []
        informative_windows = []
        min_coverage = 1.0
        min_coverage_bits = int(_COVERAGE_BUCKETS * MIN_COVERAGE_RATIO + 0.999999)
        for window in shared_windows:
            left_signature = left_signatures[window]
            right_signature = right_signatures[window]
            same = left_signature[0] == right_signature[0]
            left_coverage = left_signature[3]
            right_coverage = right_signature[3]
            left_covered = left_coverage.bit_count()
            right_covered = right_coverage.bit_count()
            if same and left_coverage == right_coverage and not left_signature[1] and not right_signature[1]:
                # Two known-empty/gap windows do not count as positive identity
                # evidence, though their rows can still invalidate older data.
                continue
            informative_windows.append(window)
            if same and left_coverage == right_coverage:
                if (
                    left_signature[1] > 0
                    and left_covered >= min_coverage_bits
                    and right_covered >= min_coverage_bits
                ):
                    matching.append(window)
                    min_coverage = min(
                        min_coverage,
                        left_covered / _COVERAGE_BUCKETS,
                        right_covered / _COVERAGE_BUCKETS,
                    )
                # Low-density agreement is insufficient evidence, but is not a
                # contradiction by itself.
            else:
                conflicting.append(window)
        matching_days = {window.date() for window in matching}
        conflicting_days = {window.date() for window in conflicting}
        matching_programs = sum(
            min(left_signatures[window][1], right_signatures[window][1])
            for window in matching
        )
        ratio = len(matching) / len(informative_windows) if informative_windows else None
        recent_cutoff = as_of - MAX_EQUIVALENCE_EVIDENCE_AGE
        recent_matching_days = {
            window.date()
            for window in matching
            if window >= recent_cutoff
            and left_signatures[window][2] >= recent_cutoff
            and right_signatures[window][2] >= recent_cutoff
        }

        evidence_parts = [f"{left_id}:{right_id}"]
        for epg_id in pair:
            row = epg_rows[epg_id]
            evidence_parts.append(f"names:{epg_id}:{sorted(_normalized_names(row))}")
            evidence_parts.append(
                f"source:{epg_id}:{row.get('epg_source_id')}:{row.get('epg_source__name')}:"
                f"{row.get('epg_source__priority')}:{row.get('epg_source__is_active')}"
            )
            evidence_parts.extend(
                f"{epg_id}:{window.isoformat()}:{fingerprint}:{count}:{observed.isoformat()}:{coverage:0{_COVERAGE_MASK_WIDTH}x}"
                for window, (fingerprint, count, observed, coverage) in sorted(signatures.get(epg_id, {}).items())
            )
        token = hashlib.sha256("|".join(evidence_parts).encode("utf-8")).hexdigest()

        status = IDENTITY_UNKNOWN
        reason = "insufficient_schedule_evidence"
        if (
            len(matching) >= MIN_EQUIVALENT_WINDOWS
            and len(matching_days) >= MIN_EQUIVALENT_DAYS
            and matching_programs >= MIN_EQUIVALENT_PROGRAMS
            and len(recent_matching_days) >= MIN_EQUIVALENT_RECENT_DAYS
            and not conflicting
        ):
            status = IDENTITY_EQUIVALENT
            reason = "dense_recent_schedule_signatures_match"
        elif (
            len(conflicting) >= MIN_CONFLICTING_WINDOWS
            and len(conflicting_days) >= MIN_CONFLICTING_DAYS
        ):
            status = IDENTITY_CONTRADICTORY
            reason = "multiple_shared_windows_have_different_schedules"

        results[pair] = {
            "epg_ids": pair,
            "status": status,
            "reason": reason,
            "matching_windows": len(matching),
            "conflicting_windows": len(conflicting),
            "matching_days": len(matching_days),
            "conflicting_days": len(conflicting_days),
            "matching_programs": matching_programs,
            "agreement_ratio": ratio,
            "minimum_matching_coverage_ratio": min_coverage if matching else None,
            "recent_matching_days": len(recent_matching_days),
            "evidence_token": token,
        }
    return results


def candidate_identity_pairs(groups):
    """Build bounded direct pairs for name-candidate groups.

    Each group contains representative EPG row dictionaries. Very large
    generic-name groups deliberately stay unresolved instead of causing an
    unbounded quadratic comparison.
    """
    pairs = set()
    for rows in groups:
        identities = {}
        for row in rows:
            identities.setdefault(_identity_key(row), row)
        if len(identities) < 2 or len(identities) > MAX_CANDIDATES_PER_NAME:
            continue
        representatives = list(identities.values())
        pairs.update(
            tuple(sorted((left["id"], right["id"])))
            for left, right in combinations(representatives, 2)
        )
    return sorted(pairs)
