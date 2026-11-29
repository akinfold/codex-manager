from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("registry", "0004_resource_integrations")]

    operations = [
        migrations.AddField(
            model_name="project",
            name="agent_vm_creation",
            field=models.BooleanField(default=False),
        ),
    ]
