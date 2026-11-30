import os
import tempfile
import threading
from datetime import timedelta, timezone as dt_timezone
from unittest.mock import patch

from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from apps.channels.epg_matching import build_epg_name_matching_indexes
from apps.epg.identity import (
    IDENTITY_CONTRADICTORY,
    IDENTITY_EQUIVALENT,
    IDENTITY_SAME,
    IDENTITY_UNKNOWN,
    add_programme_to_signature,
    compare_epg_identity_pairs,
    ensure_covered_signature_windows,
    finalize_programme_signatures,
    persist_programme_signatures,
    signature_window_start,
)
from apps.epg.models import EPGData, EPGProgramSignature, EPGSource
from apps.epg.tasks import parse_programs_for_source


class EPGIdentityEvidenceTests(TestCase):
    def setUp(self):
        self.source_a = EPGSource.objects.create(name='Guide A', source_type='xmltv')
        self.source_b = EPGSource.objects.create(name='Guide B', source_type='xmltv')
        self.left = EPGData.objects.create(
            epg_source=self.source_a, tvg_id='signal-a', name='Universal Channel',
            alternative_names=['Universal HD'],
        )
        self.right = EPGData.objects.create(
            epg_source=self.source_b, tvg_id='signal-b', name='Universal Channel',
            alternative_names=['Universal HD'],
        )
        self.now = timezone.now()
        utc_today = self.now.astimezone(dt_timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
        self.windows = [
            utc_today - timedelta(days=4 - day) + timedelta(hours=half_day)
            for day in range(4)
            for half_day in (0, 12)
        ]

    def _persist_schedule(
        self, epg, windows, *, title_prefix='Program', shift=timedelta(0), observed_at=None,
    ):
        accumulators = {}
        for window_index, window_start in enumerate(windows):
            for program_index in range(18):
                start = window_start + timedelta(minutes=program_index * 40) + shift
                add_programme_to_signature(
                    accumulators,
                    epg.id,
                    start,
                    start + timedelta(minutes=40),
                    f'{title_prefix} {window_start.isoformat()} {program_index}',
                )
        return persist_programme_signatures(
            epg.epg_source_id,
            finalize_programme_signatures(accumulators),
            observed_at=observed_at or self.now,
        )

    def test_distinct_tvg_ids_are_equivalent_only_after_multiday_direct_evidence(self):
        self._persist_schedule(self.left, self.windows)
        self._persist_schedule(self.right, self.windows)

        result = compare_epg_identity_pairs([(self.left.id, self.right.id)], as_of=self.now)[
            tuple(sorted((self.left.id, self.right.id)))
        ]

        self.assertEqual(result['status'], IDENTITY_EQUIVALENT)
        self.assertEqual(result['matching_windows'], 8)
        self.assertEqual(result['matching_days'], 4)
        self.assertEqual(result['matching_programs'], 144)
        self.assertEqual(result['minimum_matching_coverage_ratio'], 1.0)

    def test_repeated_refresh_of_same_intervals_does_not_multiply_evidence(self):
        rows = finalize_programme_signatures({})
        self.assertEqual(rows, [])
        self._persist_schedule(self.left, self.windows)
        first_count = EPGProgramSignature.objects.filter(epg=self.left).count()
        self._persist_schedule(self.left, self.windows)

        self.assertEqual(first_count, 8)
        self.assertEqual(EPGProgramSignature.objects.filter(epg=self.left).count(), 8)

    def test_short_simulcast_is_insufficient_evidence(self):
        short_guide = self.windows[-2:]
        self._persist_schedule(self.left, short_guide)
        self._persist_schedule(self.right, short_guide)

        result = compare_epg_identity_pairs([(self.left.id, self.right.id)], as_of=self.now)[
            tuple(sorted((self.left.id, self.right.id)))
        ]

        self.assertEqual(result['status'], IDENTITY_UNKNOWN)
        self.assertEqual(result['matching_windows'], 2)

    def test_eight_windows_with_very_sparse_programmes_do_not_prove_equivalence(self):
        sparse_windows = self.windows
        for epg in (self.left, self.right):
            accumulators = {}
            for window in sparse_windows:
                start = window + timedelta(minutes=10)
                add_programme_to_signature(
                    accumulators, epg.id, start, start + timedelta(minutes=20),
                    f'One short show {window.date()}',
                )
            persist_programme_signatures(
                epg.epg_source_id, finalize_programme_signatures(accumulators),
                observed_at=self.now,
            )

        result = compare_epg_identity_pairs([(self.left.id, self.right.id)], as_of=self.now)[
            tuple(sorted((self.left.id, self.right.id)))
        ]

        self.assertEqual(result['status'], IDENTITY_UNKNOWN)
        self.assertEqual(result['matching_windows'], 0)

    def test_overlaps_duplicates_and_boundary_crossing_use_union_coverage(self):
        accumulators = {}
        start = self.windows[0] + timedelta(hours=11, minutes=55)
        end = start + timedelta(minutes=20)
        add_programme_to_signature(
            accumulators, self.left.id, start, end, 'Boundary programme',
        )
        add_programme_to_signature(
            accumulators, self.left.id, start, end, 'Boundary programme',
        )
        add_programme_to_signature(
            accumulators, self.left.id, start + timedelta(minutes=5),
            end + timedelta(minutes=5), 'Overlapping programme',
        )
        rows = {
            row['window_start']: row
            for row in finalize_programme_signatures(accumulators)
        }

        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(row['program_count'] for row in rows.values()), 2)
        self.assertGreater(int(rows[self.windows[0]]['coverage_bitmap'], 16).bit_count(), 0)
        self.assertGreater(
            int(rows[self.windows[1]]['coverage_bitmap'], 16).bit_count(), 0,
        )

    def test_today_tomorrow_guide_accumulates_unique_windows_across_refreshes(self):
        refreshes = [
            (self.windows[:4], self.now - timedelta(days=2)),
            (self.windows[2:6], self.now - timedelta(days=1)),
            (self.windows[4:8], self.now),
        ]
        paths = []
        try:
            for epg in (self.left, self.right):
                handle = tempfile.NamedTemporaryFile(
                    mode='w', suffix='.xml', delete=False, encoding='utf-8',
                )
                handle.write('<?xml version="1.0"?><tv></tv>')
                handle.close()
                paths.append(handle.name)
                epg.epg_source.file_path = handle.name
                epg.epg_source.save(update_fields=['file_path'])

            for windows, _observed_at in refreshes:
                for epg in (self.left, self.right):
                    programmes = []
                    for window in windows:
                        for index in range(18):
                            start = window + timedelta(minutes=index * 40)
                            end = start + timedelta(minutes=40)
                            programmes.append(
                                f'<programme start="{start:%Y%m%d%H%M%S} +0000" '
                                f'stop="{end:%Y%m%d%H%M%S} +0000" channel="{epg.tvg_id}">'
                                f'<title>Rolling show {window.date()} {index}</title></programme>'
                            )
                    with open(epg.epg_source.file_path, 'w', encoding='utf-8') as guide:
                        guide.write('<?xml version="1.0"?><tv>')
                        guide.write(''.join(programmes))
                        guide.write('</tv>')
                    with patch('apps.epg.tasks.send_epg_update'), patch(
                        'apps.epg.tasks.log_system_event'
                    ):
                        self.assertTrue(parse_programs_for_source(epg.epg_source))

            result = compare_epg_identity_pairs([(self.left.id, self.right.id)], as_of=timezone.now())[
                tuple(sorted((self.left.id, self.right.id)))
            ]
            self.assertEqual(result['status'], IDENTITY_EQUIVALENT)
            self.assertEqual(EPGProgramSignature.objects.filter(epg=self.left).count(), 8)
        finally:
            for path in paths:
                if os.path.exists(path):
                    os.unlink(path)

    def test_empty_window_inside_successful_coverage_invalidates_old_programme(self):
        middle_window = self.windows[2]
        self._persist_schedule(self.left, [middle_window])
        self._persist_schedule(self.right, [middle_window])

        accumulators = {}
        first_start = middle_window - timedelta(hours=12)
        last_end = middle_window + timedelta(hours=24)
        ensure_covered_signature_windows(
            accumulators, self.right.id, first_start, last_end,
        )
        persist_programme_signatures(
            self.source_b.id, finalize_programme_signatures(accumulators),
            observed_at=self.now,
        )

        result = compare_epg_identity_pairs([(self.left.id, self.right.id)], as_of=self.now)[
            tuple(sorted((self.left.id, self.right.id)))
        ]
        self.assertEqual(result['status'], IDENTITY_UNKNOWN)
        self.assertGreaterEqual(result['conflicting_windows'], 1)

    def test_old_matching_windows_without_recent_overlap_remain_unknown(self):
        self._persist_schedule(self.left, self.windows, observed_at=self.now - timedelta(days=6))
        self._persist_schedule(self.right, self.windows, observed_at=self.now - timedelta(days=6))

        result = compare_epg_identity_pairs([(self.left.id, self.right.id)], as_of=self.now)[
            tuple(sorted((self.left.id, self.right.id)))
        ]

        self.assertEqual(result['status'], IDENTITY_UNKNOWN)
        self.assertEqual(result['recent_matching_days'], 0)

    def test_persistent_schedule_differences_are_contradictory(self):
        self._persist_schedule(self.left, self.windows)
        self._persist_schedule(self.right, self.windows, title_prefix='Different')

        result = compare_epg_identity_pairs([(self.left.id, self.right.id)], as_of=self.now)[
            tuple(sorted((self.left.id, self.right.id)))
        ]

        self.assertEqual(result['status'], IDENTITY_CONTRADICTORY)
        self.assertEqual(result['conflicting_windows'], 8)

    def test_shifted_schedule_does_not_become_equivalent(self):
        self._persist_schedule(self.left, self.windows)
        self._persist_schedule(self.right, self.windows, shift=timedelta(hours=1))

        result = compare_epg_identity_pairs([(self.left.id, self.right.id)], as_of=self.now)[
            tuple(sorted((self.left.id, self.right.id)))
        ]

        self.assertEqual(result['status'], IDENTITY_CONTRADICTORY)

    def test_one_changed_window_blocks_equivalence_but_is_not_yet_contradictory(self):
        self._persist_schedule(self.left, self.windows)
        self._persist_schedule(self.right, self.windows)
        one_window = self.windows[:1]
        self._persist_schedule(self.right, one_window, title_prefix='Revised')

        result = compare_epg_identity_pairs([(self.left.id, self.right.id)], as_of=self.now)[
            tuple(sorted((self.left.id, self.right.id)))
        ]

        self.assertEqual(result['status'], IDENTITY_UNKNOWN)
        self.assertEqual(result['matching_windows'], 7)
        self.assertEqual(result['conflicting_windows'], 1)

    def test_old_evidence_expires_and_does_not_create_a_relation(self):
        old = self.now - timedelta(days=20)
        accumulators = {}
        for epg in (self.left, self.right):
            for window in self.windows[:4]:
                for program_index in range(3):
                    start = window + timedelta(minutes=10 + program_index * 50)
                    add_programme_to_signature(
                        accumulators, epg.id, start, start + timedelta(minutes=40),
                        f'Old {window.date()} {program_index}',
                    )
        persist_programme_signatures(
            self.source_a.id,
            [row for row in finalize_programme_signatures(accumulators) if row['epg_id'] == self.left.id],
            observed_at=old,
        )
        persist_programme_signatures(
            self.source_b.id,
            [row for row in finalize_programme_signatures(accumulators) if row['epg_id'] == self.right.id],
            observed_at=old,
        )

        result = compare_epg_identity_pairs([(self.left.id, self.right.id)], as_of=self.now)[
            tuple(sorted((self.left.id, self.right.id)))
        ]

        self.assertEqual(result['status'], IDENTITY_UNKNOWN)

    def test_successful_refresh_prunes_old_windows_and_bounds_signature_history(self):
        first_window = signature_window_start(self.now - timedelta(days=35))
        rows = [
            {
                'epg_id': self.left.id,
                'window_start': first_window + timedelta(hours=12 * index),
                'fingerprint': f'{index:064x}',
                'program_count': 2,
                'coverage_bitmap': '0' * 36,
            }
            for index in range(100)
        ]

        persist_programme_signatures(
            self.source_a.id, rows, observed_at=self.now,
        )
        first_count = EPGProgramSignature.objects.filter(epg=self.left).count()
        persist_programme_signatures(
            self.source_a.id, rows, observed_at=self.now,
        )
        repeated_count = EPGProgramSignature.objects.filter(epg=self.left).count()

        self.assertLessEqual(first_count, 56)
        self.assertEqual(repeated_count, first_count)

        persist_programme_signatures(
            self.source_a.id, [], observed_at=self.now + timedelta(days=30),
        )
        self.assertEqual(EPGProgramSignature.objects.filter(epg=self.left).count(), 0)

    def test_same_tvg_id_remains_same_identity_without_schedule_data(self):
        same_id_copy = EPGData.objects.create(
            epg_source=self.source_b, tvg_id='signal-a', name='Different label',
        )

        result = compare_epg_identity_pairs([(self.left.id, same_id_copy.id)], as_of=self.now)[
            tuple(sorted((self.left.id, same_id_copy.id)))
        ]

        self.assertEqual(result['status'], IDENTITY_SAME)

    def test_equivalence_does_not_hide_direct_contradiction_with_third_identity(self):
        third = EPGData.objects.create(
            epg_source=self.source_b, tvg_id='signal-c', name='Universal Channel',
        )
        self._persist_schedule(self.left, self.windows)
        self._persist_schedule(self.right, self.windows)
        self._persist_schedule(third, self.windows[4:])
        self._persist_schedule(third, self.windows[:4], title_prefix='Different schedule')

        pair_results = compare_epg_identity_pairs(
            [(self.left.id, self.right.id), (self.left.id, third.id), (self.right.id, third.id)],
            as_of=self.now,
        )
        self.assertEqual(
            pair_results[tuple(sorted((self.left.id, self.right.id)))]['status'],
            IDENTITY_EQUIVALENT,
        )
        self.assertEqual(
            pair_results[tuple(sorted((self.left.id, third.id)))]['status'],
            IDENTITY_CONTRADICTORY,
        )

        rows = [
            {'id': epg.id, 'tvg_id': epg.tvg_id, 'name': epg.name,
             'alternative_names': [], 'epg_source_id': epg.epg_source_id,
             'epg_source_priority': 0}
            for epg in (self.left, self.right, third)
        ]

        exact_names, ambiguous_names = build_epg_name_matching_indexes(rows)

        # Exact assignment is independent from fusion evidence: it deterministically
        # chooses a row, while approximate fallback remains ambiguous because A~B
        # cannot mask the contradictory A-C and B-C pairs.
        self.assertEqual(exact_names['universal channel']['id'], self.left.id)
        self.assertIn('universal', ambiguous_names)

    def test_alias_name_is_a_candidate_but_missing_evidence_stays_unknown(self):
        other = EPGData.objects.create(
            epg_source=self.source_b, tvg_id='signal-c', name='Other label',
            alternative_names=['Universal HD'],
        )

        result = compare_epg_identity_pairs([(self.left.id, other.id)], as_of=self.now)[
            tuple(sorted((self.left.id, other.id)))
        ]

        self.assertEqual(result['status'], IDENTITY_UNKNOWN)

    def test_pair_limit_rejects_batches_larger_than_500(self):
        with self.assertRaises(ValueError):
            compare_epg_identity_pairs([(index, index + 1) for index in range(501)])


class EPGIdentityConcurrentRefreshTests(TransactionTestCase):
    def test_concurrent_refresh_upserts_one_signature_per_window(self):
        source = EPGSource.objects.create(name='Concurrent Guide', source_type='xmltv')
        epg = EPGData.objects.create(
            epg_source=source, tvg_id='concurrent', name='Concurrent Channel',
        )
        row = {
            'epg_id': epg.id,
            'window_start': signature_window_start(timezone.now()),
            'fingerprint': 'a' * 64,
            'program_count': 3,
            'coverage_bitmap': 'f' * 36,
        }
        barrier = threading.Barrier(2)
        errors = []

        def refresh(fingerprint):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                persist_programme_signatures(
                    source.id,
                    [{**row, 'fingerprint': fingerprint}],
                )
            except Exception as exc:  # surface worker failures in the test thread
                errors.append(exc)
            finally:
                close_old_connections()

        workers = [
            threading.Thread(target=refresh, args=(fingerprint,))
            for fingerprint in ('a' * 64, 'b' * 64)
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=10)

        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertEqual(errors, [])
        self.assertEqual(
            EPGProgramSignature.objects.filter(epg=epg, window_start=row['window_start']).count(),
            1,
        )

    def test_late_older_refresh_cannot_overwrite_newer_evidence(self):
        source = EPGSource.objects.create(name='Ordered Guide', source_type='xmltv')
        epg = EPGData.objects.create(
            epg_source=source, tvg_id='ordered', name='Ordered Channel',
        )
        window = signature_window_start(timezone.now())
        newer_at = timezone.now()
        base = {
            'epg_id': epg.id,
            'window_start': window,
            'program_count': 1,
            'coverage_bitmap': 'f' * 36,
        }
        persist_programme_signatures(
            source.id, [{**base, 'fingerprint': 'b' * 64}], observed_at=newer_at,
        )
        inserted = persist_programme_signatures(
            source.id,
            [{**base, 'fingerprint': 'a' * 64}],
            observed_at=newer_at - timedelta(minutes=1),
        )

        self.assertEqual(inserted, 0)
        self.assertEqual(
            EPGProgramSignature.objects.get(epg=epg, window_start=window).fingerprint,
            'b' * 64,
        )
