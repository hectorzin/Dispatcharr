import os
import tempfile
import json
from unittest.mock import patch

from django.test import TestCase

from apps.epg.models import EPGSource, EPGData
from apps.epg.tasks import parse_channels_only


def _channels_xml(channels):
    """Build a minimal XMLTV file from (tvg_id, name, icon_url) tuples."""
    parts = ['<?xml version="1.0" encoding="UTF-8"?>\n', '<tv>\n']
    for tvg_id, name, icon_url in channels:
        parts.append(f'  <channel id="{tvg_id}">\n')
        if name is None:
            names = []
        elif isinstance(name, (list, tuple)):
            names = name
        else:
            names = [name]
        for display_name in names:
            parts.append(f'    <display-name>{display_name}</display-name>\n')
        if icon_url:
            parts.append(f'    <icon src="{icon_url}"/>\n')
        parts.append('  </channel>\n')
    parts.append('</tv>\n')
    handle = tempfile.NamedTemporaryFile(
        mode='w',
        suffix='.xml',
        delete=False,
        encoding='utf-8',
    )
    handle.write(''.join(parts))
    handle.close()
    return handle.name


def _equivalence_comment(ids):
    payload = json.dumps(ids, separators=(',', ':')).encode('utf-8').hex()
    return f'<!--dispatcharr-equivalent-ids-v1:{payload}-->'


class ParseChannelsOnlyPaginationTests(TestCase):
    def tearDown(self):
        if getattr(self, 'xml_path', None) and os.path.exists(self.xml_path):
            os.unlink(self.xml_path)

    def _configure_source_file(self, source, channels):
        self.xml_path = _channels_xml(channels)
        source.file_path = self.xml_path
        source.save(update_fields=['file_path'])

    def _configure_xml(self, source, payload):
        handle = tempfile.NamedTemporaryFile(
            mode='w', suffix='.xml', delete=False, encoding='utf-8',
        )
        handle.write(payload)
        handle.close()
        self.xml_path = handle.name
        source.file_path = self.xml_path
        source.save(update_fields=['file_path'])

    @patch('apps.epg.tasks.log_system_event')
    @patch('apps.epg.tasks.send_epg_update')
    def test_imports_equivalents_and_clears_stale_metadata(
        self, _send_update, _log_event,
    ):
        source = EPGSource.objects.create(name='Equivalences', source_type='xmltv')
        prefix = '<tv>'
        equivalence_comment = _equivalence_comment(['la1.es', 'tve'])
        self._configure_xml(source, prefix + (
            '<channel id="tve"><display-name>LA 1</display-name>'
            f'{equivalence_comment}</channel>'
            '<channel id="la1.es"><display-name>LA 1</display-name>'
            f'{equivalence_comment}</channel>'
            '</tv>'
        ))

        self.assertTrue(parse_channels_only(source))
        tve = EPGData.objects.get(epg_source=source, tvg_id='tve')
        clone = EPGData.objects.get(epg_source=source, tvg_id='la1.es')
        self.assertEqual(tve.equivalent_tvg_ids, ['la1.es'])
        self.assertEqual(clone.equivalent_tvg_ids, ['tve'])

        self._configure_xml(source, '<tv><channel id="tve"><display-name>LA 1</display-name></channel></tv>')
        self.assertTrue(parse_channels_only(source))
        tve.refresh_from_db()
        self.assertEqual(tve.equivalent_tvg_ids, [])

    @patch('apps.epg.tasks.log_system_event')
    @patch('apps.epg.tasks.send_epg_update')
    def test_rejects_missing_malformed_and_contradictory_equivalence_groups(
        self, _send_update, _log_event,
    ):
        invalid_feeds = {
            'missing reference': (
                '<channel id="a"><display-name>Same</display-name>'
                f'{_equivalence_comment(["a", "missing"])}</channel>'
            ),
            'contradictory members': (
                '<channel id="a"><display-name>Same</display-name>'
                f'{_equivalence_comment(["a", "b"])}</channel>'
                '<channel id="b"><display-name>Same</display-name>'
                f'{_equivalence_comment(["b", "c"])}</channel>'
                '<channel id="c"><display-name>Same</display-name>'
                f'{_equivalence_comment(["b", "c"])}</channel>'
            ),
            'malformed payload': (
                '<channel id="a"><display-name>Same</display-name>'
                '<!--dispatcharr-equivalent-ids-v1:not-hex--></channel>'
            ),
            'duplicate member': (
                '<channel id="a"><display-name>Same</display-name>'
                f'{_equivalence_comment(["a", "b", "b"])}</channel>'
            ),
        }
        for label, channels_xml in invalid_feeds.items():
            with self.subTest(label=label):
                source = EPGSource.objects.create(name=f'Invalid {label}', source_type='xmltv')
                self._configure_xml(source, f'<tv>{channels_xml}</tv>')

                self.assertFalse(parse_channels_only(source))
                self.assertFalse(EPGData.objects.filter(epg_source=source).exists())

    @patch('apps.epg.tasks.log_system_event')
    @patch('apps.epg.tasks.send_epg_update')
    def test_imports_and_refreshes_ordered_unique_display_names(self, _send_update, _log_event):
        source = EPGSource.objects.create(name='Aliases', source_type='xmltv')
        self._configure_source_file(source, [
            ('dazmot', ['   ', ' DAZN MotoGP ', 'DAZN MOTO GP HD', 'dazn moto gp hd', '', 'DAZN MOTO'], None),
        ])

        self.assertTrue(parse_channels_only(source))
        epg = EPGData.objects.get(epg_source=source, tvg_id='dazmot')
        self.assertEqual(epg.name, 'DAZN MotoGP')
        self.assertEqual(epg.alternative_names, ['DAZN MOTO GP HD', 'DAZN MOTO'])

        self._configure_source_file(source, [
            ('dazmot', ['DAZN MotoGP', 'DAZN MOTO'], None),
        ])
        self.assertTrue(parse_channels_only(source))
        epg.refresh_from_db()
        self.assertEqual(epg.alternative_names, ['DAZN MOTO'])
        self.assertEqual(EPGData.objects.filter(epg_source=source, tvg_id='dazmot').count(), 1)

    @patch('apps.epg.tasks.log_system_event')
    @patch('apps.epg.tasks.send_epg_update')
    def test_single_or_missing_display_name_keeps_compatible_primary(self, _send_update, _log_event):
        source = EPGSource.objects.create(name='Single Name', source_type='xmltv')
        self._configure_source_file(source, [
            ('single', 'Single Channel', None),
            ('unnamed', None, None),
        ])

        self.assertTrue(parse_channels_only(source))
        single = EPGData.objects.get(epg_source=source, tvg_id='single')
        unnamed = EPGData.objects.get(epg_source=source, tvg_id='unnamed')
        self.assertEqual(single.name, 'Single Channel')
        self.assertEqual(single.alternative_names, [])
        self.assertEqual(unnamed.name, 'unnamed')
        self.assertEqual(unnamed.alternative_names, [])

    @patch('apps.epg.tasks.log_system_event')
    @patch('apps.epg.tasks.send_epg_update')
    def test_overlapping_tvg_id_does_not_skip_later_source_rows(
        self, _send_update, _log_event
    ):
        """A shared TVG ID in another source must not leave this source's icons stale.

        Source A has rows (a, shared, target). Source B inserts a higher-id
        'shared' row afterward. Refresh of A must still update A's 'target' icon.
        """
        source_a = EPGSource.objects.create(name='Source A', source_type='xmltv')
        source_b = EPGSource.objects.create(name='Source B', source_type='xmltv')

        EPGData.objects.create(
            epg_source=source_a, tvg_id='a', name='A', icon_url='http://old/a.png',
        )
        EPGData.objects.create(
            epg_source=source_a, tvg_id='shared', name='Shared',
            icon_url='http://old/shared.png',
        )
        target = EPGData.objects.create(
            epg_source=source_a, tvg_id='target', name='Target',
            icon_url='http://old/target.png',
        )
        EPGData.objects.create(
            epg_source=source_b, tvg_id='shared', name='Shared B',
            icon_url='http://other/shared.png',
        )

        self.assertGreater(
            EPGData.objects.get(epg_source=source_b, tvg_id='shared').id,
            target.id,
        )

        self._configure_source_file(source_a, [
            ('a', 'A', 'http://new/a.png'),
            ('shared', 'Shared', 'http://new/shared.png'),
            ('target', 'Target', 'http://new/target.png'),
        ])

        self.assertTrue(parse_channels_only(source_a))

        target.refresh_from_db()
        self.assertEqual(target.icon_url, 'http://new/target.png')
        self.assertEqual(
            EPGData.objects.get(epg_source=source_a, tvg_id='a').icon_url,
            'http://new/a.png',
        )
        self.assertEqual(
            EPGData.objects.get(epg_source=source_a, tvg_id='shared').icon_url,
            'http://new/shared.png',
        )
        # Source B's overlapping row must remain untouched.
        self.assertEqual(
            EPGData.objects.get(epg_source=source_b, tvg_id='shared').icon_url,
            'http://other/shared.png',
        )

    @patch('apps.epg.tasks.log_system_event')
    @patch('apps.epg.tasks.send_epg_update')
    def test_refresh_updates_all_existing_icons(self, _send_update, _log_event):
        """Control: refresh updates every existing channel's icon for the source."""
        source = EPGSource.objects.create(name='Solo Source', source_type='xmltv')
        for tvg_id in ('a', 'b', 'c'):
            EPGData.objects.create(
                epg_source=source,
                tvg_id=tvg_id,
                name=tvg_id.upper(),
                icon_url=f'http://old/{tvg_id}.png',
            )

        self._configure_source_file(source, [
            ('a', 'A', 'http://new/a.png'),
            ('b', 'B', 'http://new/b.png'),
            ('c', 'C', 'http://new/c.png'),
        ])

        self.assertTrue(parse_channels_only(source))

        for tvg_id in ('a', 'b', 'c'):
            self.assertEqual(
                EPGData.objects.get(epg_source=source, tvg_id=tvg_id).icon_url,
                f'http://new/{tvg_id}.png',
            )
