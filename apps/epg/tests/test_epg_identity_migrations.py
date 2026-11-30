from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class EPGIdentityMigrationTests(TransactionTestCase):
    """Verify the new evidence table upgrades a live 0029-shaped database."""

    migrate_from = [('epg', '0029_epgdata_alternative_names')]
    migrate_to = [('epg', '0030_epgprogramsignature')]

    def test_upgrade_from_0029_preserves_alternative_names(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_from)
        old_apps = executor.loader.project_state(self.migrate_from).apps
        Source = old_apps.get_model('epg', 'EPGSource')
        EPG = old_apps.get_model('epg', 'EPGData')
        source = Source.objects.create(name='Migration fixture', source_type='xmltv')
        epg = EPG.objects.create(
            epg_source=source,
            tvg_id='migration.channel',
            name='Migration Channel',
            alternative_names=['Alternate Display Name'],
        )

        try:
            MigrationExecutor(connection).migrate(self.migrate_to)

            from apps.epg.models import EPGData, EPGProgramSignature

            self.assertEqual(
                EPGData.objects.get(pk=epg.pk).alternative_names,
                ['Alternate Display Name'],
            )
            self.assertFalse(EPGProgramSignature.objects.filter(epg_id=epg.pk).exists())
            with connection.cursor() as cursor:
                self.assertIn(
                    EPGProgramSignature._meta.db_table,
                    connection.introspection.table_names(cursor),
                )
        finally:
            latest_executor = MigrationExecutor(connection)
            latest_executor.migrate(latest_executor.loader.graph.leaf_nodes())
