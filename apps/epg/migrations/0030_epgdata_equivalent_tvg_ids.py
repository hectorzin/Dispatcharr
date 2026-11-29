from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("epg", "0029_epgdata_alternative_names"),
    ]

    operations = [
        migrations.AddField(
            model_name="epgdata",
            name="equivalent_tvg_ids",
            field=models.JSONField(
                blank=True,
                default=list,
                help_text="XMLTV channel IDs explicitly declared equivalent by the source.",
            ),
        ),
    ]
