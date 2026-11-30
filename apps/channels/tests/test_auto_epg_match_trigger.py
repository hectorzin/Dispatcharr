from unittest.mock import Mock, call, patch

from django.test import TestCase

from apps.channels.models import Channel, ChannelOverride
from apps.epg.models import EPGData, EPGSource
from apps.channels.tasks import (
    _finish_epg_match_coordination,
    request_epg_match_after_xmltv_refresh,
)


class AutoEpgMatchTriggerTests(TestCase):
    def _pending_channel(self):
        return Channel.objects.create(channel_number=1, name="Pending guide")

    @patch("apps.channels.tasks.acquire_task_lock")
    @patch("apps.channels.tasks.RedisClient.get_client")
    def test_successful_refresh_with_no_pending_channels_does_not_queue(
        self, get_client, acquire_lock,
    ):
        channel = self._pending_channel()
        source = EPGSource.objects.create(name="Manual override", source_type="xmltv")
        epg = EPGData.objects.create(
            epg_source=source, tvg_id="manual.override", name="Manual Override",
        )
        ChannelOverride.objects.create(channel=channel, epg_data=epg)

        self.assertFalse(request_epg_match_after_xmltv_refresh())

        get_client.assert_not_called()
        acquire_lock.assert_not_called()

    @patch("apps.channels.tasks.match_epg_channels.apply_async")
    @patch("apps.channels.tasks.acquire_task_lock", return_value=True)
    @patch("apps.channels.tasks.RedisClient.get_client")
    def test_first_refresh_reserves_global_match_and_queues_existing_task(
        self, get_client, acquire_lock, apply_async,
    ):
        self._pending_channel()
        get_client.return_value = Mock()

        self.assertTrue(request_epg_match_after_xmltv_refresh())

        acquire_lock.assert_called_once_with("match_epg_channels", "all")
        apply_async.assert_called_once_with(
            kwargs={"_match_lock_reserved": True, "_automatic": True},
        )
        get_client.return_value.set.assert_called_once_with(
            "epg_channel_match_state", "queued", ex=1800,
        )

    @patch("apps.channels.tasks.release_task_lock")
    @patch("apps.channels.tasks.match_epg_channels.apply_async", side_effect=RuntimeError("broker unavailable"))
    @patch("apps.channels.tasks.acquire_task_lock", return_value=True)
    @patch("apps.channels.tasks.RedisClient.get_client")
    def test_queue_failure_is_reported_without_raising_into_import(
        self, get_client, _acquire_lock, _apply_async, release_lock,
    ):
        self._pending_channel()
        get_client.return_value = Mock()

        self.assertFalse(request_epg_match_after_xmltv_refresh())

        release_lock.assert_called_once_with("match_epg_channels", "all")

    @patch("apps.channels.tasks.match_epg_channels.apply_async")
    @patch("apps.channels.tasks.acquire_task_lock", side_effect=[True, False])
    @patch("apps.channels.tasks.RedisClient.get_client")
    def test_concurrent_refreshes_coalesce_and_request_one_follow_up(
        self, get_client, acquire_lock, apply_async,
    ):
        self._pending_channel()
        redis = Mock()
        redis.get.return_value = "running"
        get_client.return_value = redis

        request_epg_match_after_xmltv_refresh()
        request_epg_match_after_xmltv_refresh()

        self.assertEqual(apply_async.call_count, 1)
        self.assertEqual(
            redis.set.call_args_list,
            [
                call("epg_channel_match_state", "queued", ex=1800),
                call("epg_channel_match_pending", "automatic", ex=14400),
            ],
        )
        self.assertEqual(acquire_lock.call_count, 2)

    @patch("apps.channels.tasks.match_epg_channels.apply_async")
    @patch("apps.channels.tasks.acquire_task_lock", side_effect=[True, False])
    @patch("apps.channels.tasks.RedisClient.get_client")
    def test_refreshes_while_match_is_queued_do_not_add_an_unneeded_pass(
        self, get_client, acquire_lock, apply_async,
    ):
        self._pending_channel()
        redis = Mock()
        redis.get.return_value = "queued"
        get_client.return_value = redis

        request_epg_match_after_xmltv_refresh()
        request_epg_match_after_xmltv_refresh()

        self.assertEqual(apply_async.call_count, 1)
        self.assertEqual(
            redis.set.call_args_list,
            [call("epg_channel_match_state", "queued", ex=1800)],
        )

    @patch("apps.channels.tasks.match_epg_channels.apply_async")
    @patch("apps.channels.tasks.RedisClient.get_client")
    def test_running_match_schedules_one_follow_up_for_coalesced_refreshes(
        self, get_client, apply_async,
    ):
        redis = Mock()
        redis.eval.return_value = 1
        get_client.return_value = redis

        _finish_epg_match_coordination()

        apply_async.assert_called_once_with(
            kwargs={"_match_lock_reserved": True, "_automatic": True}
        )
        redis.eval.assert_called_once()

    @patch("apps.channels.tasks.match_epg_channels.apply_async")
    @patch("apps.channels.tasks.RedisClient.get_client")
    def test_manual_follow_up_keeps_the_manual_threshold_profile(self, get_client, apply_async):
        redis = Mock()
        redis.eval.return_value = "manual"
        get_client.return_value = redis

        _finish_epg_match_coordination()

        apply_async.assert_called_once_with(kwargs={
            "_match_lock_reserved": True, "_automatic": False,
        })

