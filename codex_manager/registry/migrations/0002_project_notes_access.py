from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('registry', '0001_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='project',
            name='notes_applied_revision',
            field=models.CharField(blank=True, default='', max_length=32),
        ),
        migrations.AddField(
            model_name='project',
            name='notes_effective',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name='project',
            name='notes_full_vault',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='project',
            name='notes_references',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='project',
            name='notes_revision',
            field=models.CharField(blank=True, default='', max_length=32),
        ),
        migrations.AddField(
            model_name='project',
            name='notes_status',
            field=models.CharField(choices=[('inactive', 'No access'), ('pending', 'Updating access'), ('active', 'Access active'), ('suspended', 'Access paused'), ('failed', 'Access could not be confirmed')], default='inactive', max_length=9),
        ),
        migrations.AlterField(
            model_name='job',
            name='kind',
            field=models.CharField(choices=[('prepare', 'Prepare project'), ('clean_assets', 'Clean assets'), ('notes', 'Update notes access')], max_length=12),
        ),
    ]
