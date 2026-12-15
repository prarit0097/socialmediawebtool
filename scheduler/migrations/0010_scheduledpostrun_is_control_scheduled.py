from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("scheduler", "0009_manual_and_canceled_runs")]

    operations = [
        migrations.AddField(
            model_name="scheduledpostrun",
            name="is_control_scheduled",
            field=models.BooleanField(default=False, db_default=False),
        ),
    ]
