from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("registry", "0006_browser_sign_in")]

    operations = [
        migrations.CreateModel(
            name="FirstRunCode",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("digest", models.CharField(max_length=64)),
                ("expires_at", models.DateTimeField()),
                ("used", models.BooleanField(default=False)),
            ],
        ),
    ]
