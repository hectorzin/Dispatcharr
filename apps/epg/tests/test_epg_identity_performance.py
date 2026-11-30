"""Opt-in representative XMLTV signature benchmark (set RUN_EPG_IDENTITY_PERF=1)."""

import ast
import importlib
import os
import subprocess
import tempfile
import threading
import time
from datetime import timedelta, timezone as dt_timezone
from unittest import skipUnless
from unittest.mock import patch

import psutil
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.channels.epg_matching import build_epg_name_matching_indexes
from apps.channels.models import Channel
from apps.epg.models import EPGData, EPGProgramSignature, EPGSource, ProgramData
from apps.epg.tasks import parse_programs_for_source


BASE_COMMIT = 'fd5e2ffb8330eb78bb9af808cff35dfdfb1077f0'


def _load_base_parser():
    """Compile only the real base parser function against current shared helpers."""
    repository = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
    source = subprocess.check_output(
        ['git', '-C', repository, 'show', f'{BASE_COMMIT}:apps/epg/tasks.py'],
        text=True,
    )
    tree = ast.parse(source)
    node = next(
        item for item in tree.body
        if isinstance(item, ast.FunctionDef) and item.name == 'parse_programs_for_source'
    )
    node.decorator_list = []
    namespace = dict(vars(importlib.import_module('apps.epg.tasks')))
    exec(compile(ast.Module(body=[node], type_ignores=[]), 'base_epg_tasks.py', 'exec'), namespace)
    return namespace['parse_programs_for_source']


@skipUnless(os.environ.get('RUN_EPG_IDENTITY_PERF') == '1', 'opt-in 100k-program benchmark')
class EPGIdentityPerformanceTests(TestCase):
    def test_5000_channels_and_100000_programmes(self):
        channel_count = 5000
        programs_per_channel = 20
        base_parser = _load_base_parser()
        source = EPGSource.objects.create(name='Identity benchmark unassigned', source_type='xmltv')
        epgs = self._create_epgs(source, channel_count)

        utc_today = timezone.now().astimezone(dt_timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
        # Keep the same eight-window horizon inside the future programme
        # retention range used by the base importer.
        first_day = utc_today + timedelta(days=1)
        windows = [
            first_day + timedelta(days=day, hours=half_day)
            for day in range(4)
            for half_day in (0, 12)
        ]
        handle = tempfile.NamedTemporaryFile(mode='w', suffix='.xml', delete=False, encoding='utf-8')
        path = handle.name
        try:
            handle.write('<?xml version="1.0" encoding="UTF-8"?><tv>\n')
            for channel_index, epg in enumerate(epgs):
                for program_index in range(programs_per_channel):
                    if program_index < 12:
                        window_index = program_index % 4
                        within_window = program_index // 4
                        duration_hours = 4
                    else:
                        remaining_index = program_index - 12
                        window_index = 4 + remaining_index % 4
                        within_window = remaining_index // 4
                        duration_hours = 6
                    window = windows[window_index]
                    start = window + timedelta(hours=duration_hours * within_window)
                    end = start + timedelta(hours=duration_hours)
                    title = (
                        f'Programme group {channel_index // 2} '
                        f'window {window_index} slot {within_window}'
                    )
                    handle.write(
                        f'<programme start="{start:%Y%m%d%H%M%S} +0000" '
                        f'stop="{end:%Y%m%d%H%M%S} +0000" channel="{epg["tvg_id"]}">'
                        f'<title>{title}</title></programme>\n'
                    )
            handle.write('</tv>')
            handle.close()
            source.file_path = path
            source.save(update_fields=['file_path'])

            process = psutil.Process()
            baseline_unmapped = self._measure_parse(base_parser, source, process)
            current_unmapped = self._measure_parse(parse_programs_for_source, source, process)

            self.assertEqual(ProgramData.objects.filter(epg__epg_source=source).count(), 0)
            signature_count = EPGProgramSignature.objects.filter(epg__epg_source=source).count()
            self.assertGreater(signature_count, channel_count)
            unmapped_signature_bytes = self._signature_table_bytes()

            catalog = [
                {
                    **row,
                    'original_tvg_id': row['tvg_id'],
                    'alternative_names': [],
                    'epg_source_id': source.id,
                    'epg_source_priority': 0,
                }
                for row in EPGData.objects.filter(epg_source=source).values('id', 'tvg_id', 'name')
            ]
            started = time.perf_counter()
            with CaptureQueriesContext(connection) as compare_queries:
                exact_index, ambiguous = build_epg_name_matching_indexes(
                    catalog,
                    [f'Benchmark channel {index}' for index in range(channel_count // 2)],
                )
            compare_seconds = time.perf_counter() - started
            self.assertTrue(exact_index)
            self.assertFalse(ambiguous)

            # Repeat the same guide with half the EPG entries associated. This
            # compares the base and current parsers on the same 50k retained
            # programme workload plus signatures for all 5k EPG entries.
            mixed_base_source = EPGSource.objects.create(
                name='Identity benchmark base mixed', source_type='xmltv', file_path=path,
            )
            mixed_base_epgs = self._create_epgs(mixed_base_source, channel_count)
            self._associate_half(mixed_base_epgs, offset=100_000)
            base_mixed = self._measure_parse(base_parser, mixed_base_source, process)
            self.assertEqual(
                ProgramData.objects.filter(epg__epg_source=mixed_base_source).count(),
                channel_count // 2 * programs_per_channel,
            )

            mixed_current_source = EPGSource.objects.create(
                name='Identity benchmark current mixed', source_type='xmltv', file_path=path,
            )
            mixed_current_epgs = self._create_epgs(mixed_current_source, channel_count)
            self._associate_half(mixed_current_epgs, offset=200_000)
            current_mixed = self._measure_parse(
                parse_programs_for_source, mixed_current_source, process,
            )
            mixed_signature_count = EPGProgramSignature.objects.filter(
                epg__epg_source=mixed_current_source,
            ).count()
            self.assertEqual(
                ProgramData.objects.filter(epg__epg_source=mixed_current_source).count(),
                channel_count // 2 * programs_per_channel,
            )
            self.assertGreater(mixed_signature_count, channel_count)

            total_signature_bytes = self._signature_table_bytes()

            print(
                'EPG_IDENTITY_BENCHMARK '
                f'channels={channel_count} programmes={channel_count * programs_per_channel} '
                f'baseline_unmapped_seconds={baseline_unmapped["seconds"]:.3f} '
                f'current_unmapped_seconds={current_unmapped["seconds"]:.3f} '
                f'current_unmapped_peak_rss_delta_mb={current_unmapped["rss_delta_mb"]:.2f} '
                f'current_unmapped_signature_rows={signature_count} '
                f'unmapped_signature_table_bytes={unmapped_signature_bytes} '
                f'baseline_mixed_seconds={base_mixed["seconds"]:.3f} '
                f'current_mixed_seconds={current_mixed["seconds"]:.3f} '
                f'current_mixed_peak_rss_delta_mb={current_mixed["rss_delta_mb"]:.2f} '
                f'current_mixed_signature_rows={mixed_signature_count} '
                f'total_signature_table_bytes={total_signature_bytes} '
                f'baseline_mixed_queries={base_mixed["queries"]} '
                f'current_mixed_queries={current_mixed["queries"]} '
                f'compare_seconds={compare_seconds:.3f} compare_queries={len(compare_queries)}'
            )
        finally:
            if not handle.closed:
                handle.close()
            if os.path.exists(path):
                os.unlink(path)

    def _create_epgs(self, source, count):
        EPGData.objects.bulk_create([
            EPGData(
                epg_source=source,
                tvg_id=f'bench-{index}',
                name=f'Benchmark channel {index // 2}',
            )
            for index in range(count)
        ], batch_size=1000)
        return list(
            EPGData.objects.filter(epg_source=source)
            .order_by('id').values('id', 'tvg_id', 'name')
        )

    def _signature_table_bytes(self):
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT pg_total_relation_size(%s::regclass)',
                [EPGProgramSignature._meta.db_table],
            )
            return cursor.fetchone()[0]

    def _associate_half(self, epgs, *, offset):
        Channel.objects.bulk_create([
            Channel(
                channel_number=offset + index,
                name=row['name'],
                epg_data_id=row['id'],
            )
            for index, row in enumerate(epgs[:len(epgs) // 2])
        ], batch_size=1000)

    def _measure_parse(self, parser, source, process):
        rss_before = process.memory_info().rss
        peak_rss = [rss_before]
        stop_sampler = threading.Event()

        def sample_rss():
            while not stop_sampler.wait(0.05):
                peak_rss[0] = max(peak_rss[0], process.memory_info().rss)

        sampler = threading.Thread(target=sample_rss, daemon=True)
        sampler.start()
        started = time.perf_counter()
        try:
            with CaptureQueriesContext(connection) as queries:
                with patch('apps.epg.tasks.send_epg_update'), patch('apps.epg.tasks.log_system_event'):
                    self.assertTrue(parser(source))
            elapsed = time.perf_counter() - started
        finally:
            stop_sampler.set()
            sampler.join(timeout=2)
        peak_rss[0] = max(peak_rss[0], process.memory_info().rss)
        return {
            'seconds': elapsed,
            'rss_delta_mb': (peak_rss[0] - rss_before) / (1024 * 1024),
            'queries': len(queries),
        }
