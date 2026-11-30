from unittest.mock import patch

from django.test import TestCase

from apps.channels.epg_matching import (
    build_epg_matching_catalog,
    match_channels_to_epg,
    normalize_name,
    run_single_channel_epg_match,
    _unattended_variant_compatible,
)
from apps.channels.models import Channel
from apps.epg.models import EPGData, EPGSource
from apps.epg.identity import add_programme_to_signature, finalize_programme_signatures, persist_programme_signatures
from datetime import timedelta, timezone as dt_timezone
from django.utils import timezone


class EPGDisplayNameAliasMatchingTests(TestCase):
    def setUp(self):
        self.source = EPGSource.objects.create(name='Aliases', source_type='xmltv')
        self.epg = EPGData.objects.create(
            epg_source=self.source,
            tvg_id='MovistarPlus.dazmot',
            name='DAZN MotoGP',
            alternative_names=[
                'DAZN MOTO GP FULL HD',
                'DAZN MOTO GP HD',
                'DAZN MOTO GP SD',
                'DAZN MOTO GP FULL',
                'DAZN MOTO',
            ],
        )

    def _channel(self, channel_id, name, **overrides):
        channel = {
            'id': channel_id,
            'name': name,
            'tvg_id': '',
            'gracenote_id': '',
            'fallback_name': name,
            'norm_chan': normalize_name(name),
            'current_epg_data_id': None,
        }
        channel.update(overrides)
        return channel

    def _match(self, channels, use_ml=False, match_profile=None):
        catalog, tvg_index = build_epg_matching_catalog()
        return match_channels_to_epg(
            channels,
            catalog,
            use_ml=use_ml,
            send_progress=False,
            epg_tvg_id_index=tvg_index,
            match_profile=match_profile,
        )

    def test_multiple_iptv_channels_match_one_epg_by_exact_alias(self):
        result = self._match([
            self._channel(1, 'DAZN MOTO'),
            self._channel(2, 'DAZN MOTO GP FULL'),
        ])

        self.assertEqual(
            [channel['epg_data_id'] for channel in result['channels_to_update']],
            [self.epg.id, self.epg.id],
        )
        self.assertEqual(EPGData.objects.count(), 1)

    def test_explicit_alias_resolves_even_with_conservative_automatic_profile(self):
        from core.epg_match_profiles import profile_setting_key
        from core.models import CoreSettings, EPG_SETTINGS_KEY

        settings, _ = CoreSettings.objects.get_or_create(
            key=EPG_SETTINGS_KEY, defaults={"name": "EPG Settings", "value": {}}
        )
        settings.value[profile_setting_key('automatic', 'fuzzy_enabled')] = False
        settings.value[profile_setting_key('automatic', 'ml_enabled')] = False
        settings.save()
        result = self._match([self._channel(1, 'DAZN MOTO')], match_profile='automatic')
        self.assertEqual(result['channels_to_update'][0]['epg_data_id'], self.epg.id)

    def test_automatic_fuzzy_guard_rejects_number_year_and_territory_variants(self):
        row = {'name': 'M+ Drama', 'alternative_names': [], 'norm_name': 'm drama', 'norm_names': ['m drama']}
        self.assertFalse(_unattended_variant_compatible('M+ Drama 2', row))
        self.assertFalse(_unattended_variant_compatible('Estrenos 2026', {'name': 'Estrenos 2025', 'alternative_names': []}))
        self.assertFalse(_unattended_variant_compatible('News UK', {'name': 'News US', 'alternative_names': []}))
        self.assertTrue(_unattended_variant_compatible('M+ Drama 2', {
            'name': 'M+ Drama', 'alternative_names': ['M+ Drama 2 HD'],
        }))

    def test_production_false_positive_examples_are_not_accepted_automatically(self):
        false_pairs = [
            ('Prime Video 2', 'Premier 2 HD'),
            ('M+ Atracos', 'ATOS TV'),
            ('M+ Cine Histórico', 'M+ Estrenos'),
            ('M+ Estrenos 2026', 'M+ Estrenos 2025'),
            ('M+ Drama 2', 'M+ Drama'),
            ('M+ Acción 2', 'M+ Acción'),
            ('M+ Ciencia Ficción', 'Factoría de Ficción'),
            ('M+ Bollywood', 'MBC Bollywood'),
        ]
        for index, (channel_name, epg_name) in enumerate(false_pairs, start=1):
            candidate = EPGData.objects.create(
                epg_source=self.source, tvg_id=f'candidate.{index}', name=epg_name,
            )
            result = self._match(
                [self._channel(index, channel_name)], match_profile='automatic'
            )
            self.assertEqual(
                result['channels_to_update'], [],
                f'{channel_name!r} must not be assigned to {candidate.name!r}',
            )

    @patch("apps.channels.tasks.cleanup_after_matching")
    @patch("core.utils.cleanup_memory")
    @patch("apps.channels.tasks.RedisClient.get_client")
    @patch("apps.channels.tasks.TaskLockRenewer")
    @patch("apps.channels.epg_matching._dispatch_program_parse_for_epg_assignments")
    @patch("core.utils.send_websocket_update")
    def test_global_auto_match_assigns_pending_channel_by_new_alias(
        self, _send_update, _dispatch_parse, _lock_renewer, mock_redis, _cleanup_memory,
        _cleanup_matching,
    ):
        from apps.channels.tasks import match_epg_channels

        channel = Channel.objects.create(channel_number=901, name="DAZN MOTO")
        self.epg.alternative_names = ["DAZN MOTO"]
        self.epg.save(update_fields=["alternative_names"])
        other_source = EPGSource.objects.create(name="Other exact guide", source_type="xmltv")
        EPGData.objects.create(
            epg_source=other_source, tvg_id="dazn.other", name="Other name",
            alternative_names=["DAZN MOTO"],
        )
        mock_redis.return_value.eval.return_value = 0

        result = match_epg_channels.run(_match_lock_reserved=True, _automatic=True)

        channel.refresh_from_db()
        self.assertIn("1 channel(s) updated", result)
        self.assertEqual(channel.epg_data_id, self.epg.id)

    def test_name_matching_ignores_case_and_outer_whitespace(self):
        result = self._match([self._channel(1, '  dazn moto  ')])
        self.assertEqual(result['channels_to_update'][0]['epg_data_id'], self.epg.id)

    @patch('apps.epg.identity.compare_epg_identity_pairs')
    def test_exact_alias_with_different_tvg_ids_matches_without_historical_evidence(
        self, compare_identities,
    ):
        other_source = EPGSource.objects.create(name='Other', source_type='xmltv')
        EPGData.objects.create(
            epg_source=other_source,
            tvg_id='other.dazn',
            name='DAZN One',
            alternative_names=['DAZN MOTO'],
        )

        result = self._match([self._channel(1, 'DAZN MOTO')])
        self.assertEqual(result['channels_to_update'][0]['epg_data_id'], self.epg.id)
        self.assertEqual(len(result['matched_channels']), 1)
        compare_identities.assert_not_called()

    @patch('apps.epg.identity.compare_epg_identity_pairs')
    def test_exact_primary_name_with_different_tvg_ids_uses_source_priority_without_history(
        self, compare_identities,
    ):
        self.epg.name = 'M+ LaLigaTV'
        self.epg.save(update_fields=['name'])
        preferred_source = EPGSource.objects.create(
            name='Higher priority', source_type='xmltv', priority=20,
        )
        preferred = EPGData.objects.create(
            epg_source=preferred_source, tvg_id='mliga', name='M+ LaLigaTV',
        )

        result = self._match([self._channel(1, 'm+ laligatv')])

        self.assertEqual(result['channels_to_update'][0]['epg_data_id'], preferred.id)
        compare_identities.assert_not_called()

    def test_exact_name_ties_break_by_source_id_then_epg_id(self):
        from apps.channels.epg_matching import build_epg_name_matching_indexes

        rows = [
            {'id': 30, 'tvg_id': 'later-source', 'name': 'Tie Channel',
             'alternative_names': [], 'epg_source_id': 9, 'epg_source_priority': 5},
            {'id': 20, 'tvg_id': 'same-source-higher-id', 'name': 'Tie Channel',
             'alternative_names': [], 'epg_source_id': 4, 'epg_source_priority': 5},
            {'id': 10, 'tvg_id': 'same-source-lower-id', 'name': 'Tie Channel',
             'alternative_names': [], 'epg_source_id': 4, 'epg_source_priority': 5},
        ]

        exact_index, _ambiguous = build_epg_name_matching_indexes(
            list(reversed(rows)), ['Tie Channel'],
        )

        self.assertEqual(exact_index['tie channel']['id'], 10)

    def test_exact_uhd_and_hd_names_remain_distinct(self):
        hd = EPGData.objects.create(
            epg_source=self.source, tvg_id='cine.hd', name='M+ Cine HD',
        )
        uhd_source = EPGSource.objects.create(name='UHD guide', source_type='xmltv')
        uhd = EPGData.objects.create(
            epg_source=uhd_source, tvg_id='cine.uhd', name='M+ Cine UHD',
        )

        result = self._match([
            self._channel(1, 'M+ Cine HD'),
            self._channel(2, 'M+ Cine UHD'),
        ])

        self.assertEqual(
            {row['id']: row['epg_data_id'] for row in result['channels_to_update']},
            {1: hd.id, 2: uhd.id},
        )

    @patch('apps.channels.epg_matching.send_single_channel_epg_match_result')
    @patch('apps.channels.epg_matching.send_epg_matching_progress')
    @patch('apps.epg.identity.compare_epg_identity_pairs')
    def test_individual_exact_match_with_different_tvg_ids_needs_no_history(
        self, compare_identities, _send_progress, _send_result,
    ):
        self.epg.name = 'M+ LaLigaTV'
        self.epg.save(update_fields=['name'])
        other_source = EPGSource.objects.create(name='Other LaLiga', source_type='xmltv')
        EPGData.objects.create(
            epg_source=other_source, tvg_id='mlaliga.es', name='M+ LaLigaTV',
        )
        channel = Channel.objects.create(channel_number=902, name='M+ LaLigaTV')

        result = run_single_channel_epg_match(channel.id)

        channel.refresh_from_db()
        self.assertTrue(result['matched'])
        self.assertEqual(channel.epg_data_id, self.epg.id)
        compare_identities.assert_not_called()

    def test_same_display_name_with_distinct_tvg_ids_stays_unassigned(self):
        EPGData.objects.create(
            epg_source=self.source,
            tvg_id='tve',
            name='La 1',
            alternative_names=[],
        )
        other_source = EPGSource.objects.create(name='Second guide', source_type='xmltv')
        EPGData.objects.create(
            epg_source=other_source,
            tvg_id='la1.es',
            name='La 1',
            alternative_names=[],
        )

        result = self._match([self._channel(1, 'LA1')])

        self.assertEqual(result['channels_to_update'], [])
        self.assertEqual(result['matched_channels'], [])

    def test_schedule_equivalence_resolves_ambiguous_approximate_name_by_source_priority(self):
        self.epg.tvg_id = 'signal.a'
        self.epg.name = 'La 1'
        self.epg.alternative_names = ['La Uno']
        self.epg.save(update_fields=['tvg_id', 'name', 'alternative_names'])
        preferred_source = EPGSource.objects.create(
            name='Preferred guide', source_type='xmltv', priority=20,
        )
        preferred = EPGData.objects.create(
            epg_source=preferred_source,
            tvg_id='signal.b',
            name='La Uno',
            alternative_names=['La 1'],
        )

        now = timezone.now()
        day = now.astimezone(dt_timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0,
        ) - timedelta(days=4)
        for epg in (self.epg, preferred):
            accumulators = {}
            for day_offset in range(4):
                for hour in (0, 12):
                    window_start = day + timedelta(days=day_offset, hours=hour)
                    for index in range(18):
                        start = window_start + timedelta(minutes=40 * index)
                        add_programme_to_signature(
                            accumulators, epg.id, start, start + timedelta(minutes=40),
                            f'Bulletin {window_start.isoformat()} {index}',
                        )
            persist_programme_signatures(
                epg.epg_source_id,
                finalize_programme_signatures(accumulators),
                observed_at=now,
            )

        result = self._match([self._channel(1, 'La 1!')])

        self.assertEqual(len(result['channels_to_update']), 1)
        self.assertEqual(result['channels_to_update'][0]['epg_data_id'], preferred.id)

    @patch('apps.channels.epg_matching.send_single_channel_epg_match_result')
    @patch('apps.channels.epg_matching.send_epg_matching_progress')
    def test_individual_match_resolves_dense_schedule_equivalence(
        self, _send_progress, _send_result,
    ):
        self.epg.tvg_id = 'signal.a'
        self.epg.name = 'La 1'
        self.epg.alternative_names = []
        self.epg.save(update_fields=['tvg_id', 'name', 'alternative_names'])
        preferred_source = EPGSource.objects.create(
            name='Individual preferred', source_type='xmltv', priority=10,
        )
        preferred = EPGData.objects.create(
            epg_source=preferred_source, tvg_id='signal.b', name='La 1',
        )
        now = timezone.now()
        day = now.astimezone(dt_timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0,
        ) - timedelta(days=4)
        for epg in (self.epg, preferred):
            accumulators = {}
            for day_offset in range(4):
                for hour in (0, 12):
                    window_start = day + timedelta(days=day_offset, hours=hour)
                    for index in range(18):
                        start = window_start + timedelta(minutes=40 * index)
                        add_programme_to_signature(
                            accumulators, epg.id, start, start + timedelta(minutes=40),
                            f'Individual bulletin {window_start.isoformat()} {index}',
                        )
            persist_programme_signatures(
                epg.epg_source_id,
                finalize_programme_signatures(accumulators),
                observed_at=now,
            )

        channel = Channel.objects.create(channel_number=999, name='La 1!')
        result = run_single_channel_epg_match(channel.id)

        self.assertTrue(result['matched'])
        channel.refresh_from_db()
        self.assertEqual(channel.epg_data_id, preferred.id)

    def test_ambiguous_normalized_alias_is_removed_from_fuzzy_fallback(self):
        self.epg.name = 'Sports Network'
        self.epg.save(update_fields=['name'])
        other_source = EPGSource.objects.create(name='Quality Variant', source_type='xmltv')
        EPGData.objects.create(
            epg_source=other_source,
            tvg_id='dazn.hd',
            name='Other Channel',
            alternative_names=['DAZN MOTO HD'],
        )

        result = self._match([self._channel(1, 'DAZN MOTO!')])
        self.assertEqual(result['channels_to_update'], [])

    def test_unambiguous_exact_name_still_matches_when_normalized_names_collide(self):
        self.epg.name = 'Sports Network'
        self.epg.save(update_fields=['name'])
        other_source = EPGSource.objects.create(name='Quality Variant', source_type='xmltv')
        exact_epg = EPGData.objects.create(
            epg_source=other_source,
            tvg_id='dazn.hd',
            name='Other Channel',
            alternative_names=['DAZN MOTO HD'],
        )

        result = self._match([self._channel(1, 'DAZN MOTO HD')])

        self.assertEqual(result['channels_to_update'][0]['epg_data_id'], exact_epg.id)

    @patch('apps.channels.epg_matching.try_epg_name_match')
    def test_ambiguous_normalized_name_cannot_reach_bulk_ml_validation(self, mock_ml_match):
        self.epg.name = 'Sports Network'
        self.epg.save(update_fields=['name'])
        other_source = EPGSource.objects.create(name='Quality Variant', source_type='xmltv')
        EPGData.objects.create(
            epg_source=other_source,
            tvg_id='dazn.hd',
            name='Other Channel',
            alternative_names=['DAZN MOTO HD'],
        )

        result = self._match([self._channel(1, 'DAZN MOTO!')], use_ml=True)

        self.assertEqual(result['channels_to_update'], [])
        mock_ml_match.assert_not_called()

    @patch('apps.channels.epg_matching.send_single_channel_epg_match_result')
    @patch('apps.channels.epg_matching.send_epg_matching_progress')
    @patch('apps.channels.epg_matching.try_epg_name_match')
    def test_ambiguous_normalized_name_is_blocked_in_individual_matching(
        self, mock_ml_match, _send_progress, _send_result,
    ):
        self.epg.name = 'Sports Network'
        self.epg.save(update_fields=['name'])
        other_source = EPGSource.objects.create(name='Quality Variant', source_type='xmltv')
        EPGData.objects.create(
            epg_source=other_source,
            tvg_id='dazn.hd',
            name='Other Channel',
            alternative_names=['DAZN MOTO HD'],
        )
        channel = Channel.objects.create(channel_number=1, name='DAZN MOTO!')

        result = run_single_channel_epg_match(channel.id)

        self.assertFalse(result['matched'])
        channel.refresh_from_db()
        self.assertIsNone(channel.epg_data_id)
        mock_ml_match.assert_not_called()

    def test_duplicate_identifier_alias_uses_higher_priority_source(self):
        preferred_source = EPGSource.objects.create(
            name='Preferred Copy', source_type='xmltv', priority=20,
        )
        preferred_copy = EPGData.objects.create(
            epg_source=preferred_source,
            tvg_id='MovistarPlus.dazmot',
            name='Preferred Display Name',
            alternative_names=['DAZN MOTO'],
        )

        result = self._match([self._channel(1, 'DAZN MOTO')])
        self.assertEqual(result['channels_to_update'][0]['epg_data_id'], preferred_copy.id)

    def test_tvg_id_priority_precedes_exact_name_alias(self):
        other_source = EPGSource.objects.create(
            name='Higher Priority', source_type='xmltv', priority=20,
        )
        preferred = EPGData.objects.create(
            epg_source=other_source,
            tvg_id='preferred.id',
            name='Preferred Name',
        )

        result = self._match([self._channel(1, 'DAZN MOTO', tvg_id='preferred.id')])
        self.assertEqual(result['channels_to_update'][0]['epg_data_id'], preferred.id)

    def test_gracenote_id_precedes_ambiguous_normalized_name_fallback(self):
        self.epg.name = 'Sports Network'
        self.epg.save(update_fields=['name'])
        other_source = EPGSource.objects.create(name='Quality Variant', source_type='xmltv')
        EPGData.objects.create(
            epg_source=other_source,
            tvg_id='dazn.hd',
            name='Other Channel',
            alternative_names=['DAZN MOTO HD'],
        )
        gracenote_source = EPGSource.objects.create(name='Guide ID', source_type='xmltv')
        gracenote_epg = EPGData.objects.create(
            epg_source=gracenote_source,
            tvg_id='guide.id',
            name='Guide Channel',
        )

        result = self._match([
            self._channel(1, 'DAZN MOTO!', gracenote_id='guide.id'),
        ])

        self.assertEqual(result['channels_to_update'][0]['epg_data_id'], gracenote_epg.id)
