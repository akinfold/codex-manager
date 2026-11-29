from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("registry", "0002_project_notes_access"),
    ]

    operations = [
        migrations.AlterField(
            model_name="job",
            name="kind",
            field=models.CharField(
                choices=[
                    ("prepare", "Prepare project"),
                    ("clean_assets", "Clean assets"),
                    ("notes", "Update knowledge access"),
                ],
                max_length=12,
            ),
        ),
    ]
