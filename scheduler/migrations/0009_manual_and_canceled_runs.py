from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("scheduler", "0008_assign_admin_owner")]

    operations = [
        migrations.AddField(
            model_name="scheduledpostrun",
            name="is_manual",
            field=models.BooleanField(default=False, db_default=False),
        ),
        migrations.AlterField(
            model_name="scheduledpostrun",
            name="status",
            field=models.CharField(
                choices=[
                    ("pending", "Pending"),
                    ("running", "Running"),
                    ("partial_success", "Partial success"),
                    ("success", "Success"),
                    ("skipped", "Skipped"),
                    ("backoff", "Backoff"),
                    ("failed", "Failed"),
                    ("misconfigured", "Misconfigured"),
                    ("canceled", "Canceled"),
                ],
                default="pending",
                max_length=30,
            ),
        ),
    ]
