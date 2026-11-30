from unittest.mock import patch

from django.test import TestCase

from apps.channels.epg_matching import (
    build_epg_matching_catalog,
    match_channels_to_epg,
    normalize_name,
    run_single_channel_epg_match,
)
from apps.channels.models import Channel
from apps.epg.models import EPGData, EPGSource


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

    def _match(self, channels, use_ml=False):
        catalog, tvg_index = build_epg_matching_catalog()
        return match_channels_to_epg(
            channels,
            catalog,
            use_ml=use_ml,
            send_progress=False,
            epg_tvg_id_index=tvg_index,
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

    def test_name_matching_ignores_case_and_outer_whitespace(self):
        result = self._match([self._channel(1, '  dazn moto  ')])
        self.assertEqual(result['channels_to_update'][0]['epg_data_id'], self.epg.id)

    def test_ambiguous_exact_alias_is_not_matched_or_fuzzily_selected(self):
        other_source = EPGSource.objects.create(name='Other', source_type='xmltv')
        EPGData.objects.create(
            epg_source=other_source,
            tvg_id='other.dazn',
            name='DAZN One',
            alternative_names=['DAZN MOTO'],
        )

        result = self._match([self._channel(1, 'DAZN MOTO')])
        self.assertEqual(result['channels_to_update'], [])
        self.assertEqual(result['matched_channels'], [])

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
