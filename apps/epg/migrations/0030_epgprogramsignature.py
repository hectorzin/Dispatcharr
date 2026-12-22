from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):

    dependencies = [
        ('epg', '0029_epgdata_alternative_names'),
    ]

    operations = [
        migrations.CreateModel(
            name='EPGProgramSignature',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('window_start', models.DateTimeField()),
                ('fingerprint', models.CharField(max_length=64)),
                ('program_count', models.PositiveIntegerField(default=0)),
                ('coverage_bitmap', models.CharField(default='0', max_length=180)),
                ('observed_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('epg', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='program_signatures', to='epg.epgdata')),
            ],
        ),
        migrations.AddConstraint(
            model_name='epgprogramsignature',
            constraint=models.UniqueConstraint(fields=('epg', 'window_start'), name='epg_program_signature_window_uniq'),
        ),
        migrations.AddIndex(
            model_name='epgprogramsignature',
            index=models.Index(fields=['window_start', 'epg'], name='epg_sig_window_epg_idx'),
        ),
    ]
