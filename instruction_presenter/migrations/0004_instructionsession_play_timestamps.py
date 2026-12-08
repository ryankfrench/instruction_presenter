from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('instruction_presenter', '0003_instructionsession_name'),
    ]

    operations = [
        migrations.AddField(
            model_name='instructionsession',
            name='play_timestamps',
            field=models.JSONField(default=list),
        ),
    ]
