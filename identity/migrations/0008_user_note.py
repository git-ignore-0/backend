from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("identity", "0007_active_accounts_and_session_version")]

    operations = [
        migrations.AddField(
            model_name="user",
            name="note",
            field=models.CharField(max_length=1000, blank=True, default=""),
        ),
    ]
