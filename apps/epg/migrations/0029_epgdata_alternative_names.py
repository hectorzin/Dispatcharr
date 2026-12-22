from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('epg', '0028_programdata_epg_end_index'),
    ]

    operations = [
        migrations.AddField(
            model_name='epgdata',
            name='alternative_names',
            field=models.JSONField(blank=True, default=list),
        ),
    ]
