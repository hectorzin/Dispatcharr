"""Tests for applying EPG auto-match results to channels."""
from unittest.mock import patch
from django.db.models.query import QuerySet

from django.test import TestCase

from apps.channels.epg_matching import apply_matched_epg_to_channels
from apps.channels.models import Channel, ChannelOverride
from apps.epg.models import EPGData, EPGSource


class ApplyMatchedEpgToChannelsTests(TestCase):
    def setUp(self):
        self.source = EPGSource.objects.create(
            name="XML EPG",
            source_type="xmltv",
            url="http://example.com/epg.xml",
        )
        self.epg_one = EPGData.objects.create(
            tvg_id="ch.one",
            name="Channel One",
            epg_source=self.source,
        )
        self.epg_two = EPGData.objects.create(
            tvg_id="ch.two",
            name="Channel Two",
            epg_source=self.source,
        )
        self.channel = Channel.objects.create(
            channel_number=1,
            name="Channel One",
            tvg_id="ch.one",
            epg_data=self.epg_one,
        )

    @patch("apps.epg.tasks.parse_programs_for_tvg_id.delay")
    def test_skips_unchanged_assignment(self, mock_delay):
        changed = apply_matched_epg_to_channels(
            [{"id": self.channel.id, "epg_data_id": self.epg_one.id}]
        )

        self.assertEqual(changed, [])
        mock_delay.assert_not_called()
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.epg_data_id, self.epg_one.id)

    @patch("apps.epg.tasks.parse_programs_for_tvg_id.delay")
    def test_updates_changed_assignment_and_dispatches_parse(self, mock_delay):
        changed = apply_matched_epg_to_channels(
            [{"id": self.channel.id, "epg_data_id": self.epg_two.id}]
        )

        self.assertEqual(
            changed,
            [{"channel_id": self.channel.id, "epg_data_id": self.epg_two.id}],
        )
        mock_delay.assert_called_once_with(self.epg_two.id)
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.epg_data_id, self.epg_two.id)

    @patch("apps.epg.tasks.parse_programs_for_tvg_id.delay")
    def test_auto_match_does_not_overwrite_existing_assignment(self, mock_delay):
        changed = apply_matched_epg_to_channels(
            [{"id": self.channel.id, "epg_data_id": self.epg_two.id}],
            only_if_unassigned=True,
        )

        self.assertEqual(changed, [])
        mock_delay.assert_not_called()
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.epg_data_id, self.epg_one.id)

    @patch("apps.epg.tasks.parse_programs_for_tvg_id.delay")
    def test_auto_match_preserves_epg_override_on_auto_synced_channel(self, mock_delay):
        self.channel.epg_data = None
        self.channel.auto_created = True
        self.channel.save(update_fields=["epg_data", "auto_created"])
        override = ChannelOverride.objects.create(
            channel=self.channel,
            epg_data=self.epg_one,
        )
        mock_delay.reset_mock()

        changed = apply_matched_epg_to_channels(
            [{"id": self.channel.id, "epg_data_id": self.epg_two.id}],
            only_if_unassigned=True,
        )

        self.assertEqual(changed, [])
        mock_delay.assert_not_called()
        self.channel.refresh_from_db()
        override.refresh_from_db()
        self.assertIsNone(self.channel.epg_data_id)
        self.assertEqual(override.epg_data_id, self.epg_one.id)

    @patch("apps.epg.tasks.refresh_epg_data.delay")
    @patch("apps.epg.tasks.parse_programs_for_tvg_id.delay")
    def test_auto_match_assigns_only_pending_channels(
        self, mock_parse_delay, mock_source_refresh,
    ):
        self.channel.epg_data = None
        self.channel.save(update_fields=["epg_data"])

        changed = apply_matched_epg_to_channels(
            [{"id": self.channel.id, "epg_data_id": self.epg_two.id}],
            only_if_unassigned=True,
        )

        self.assertEqual(
            changed,
            [{"channel_id": self.channel.id, "epg_data_id": self.epg_two.id}],
        )
        mock_parse_delay.assert_called_once_with(self.epg_two.id)
        mock_source_refresh.assert_not_called()
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.epg_data_id, self.epg_two.id)

    @patch("apps.epg.tasks.parse_programs_for_tvg_id.delay")
    def test_concurrent_manual_assignment_wins_auto_match_write(self, mock_delay):
        self.channel.epg_data = None
        self.channel.save(update_fields=["epg_data"])
        original_bulk_update = QuerySet.bulk_update

        def assign_manually_before_auto_write(queryset, objects, fields, batch_size=None):
            if queryset.model is Channel:
                Channel.objects.filter(pk=self.channel.id).update(epg_data_id=self.epg_one.id)
            return original_bulk_update(
                queryset, objects, fields, batch_size=batch_size,
            )

        with patch.object(
            QuerySet,
            "bulk_update",
            autospec=True,
            side_effect=assign_manually_before_auto_write,
        ):
            changed = apply_matched_epg_to_channels(
                [{"id": self.channel.id, "epg_data_id": self.epg_two.id}],
                only_if_unassigned=True,
            )

        self.assertEqual(changed, [])
        mock_delay.assert_not_called()
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.epg_data_id, self.epg_one.id)
