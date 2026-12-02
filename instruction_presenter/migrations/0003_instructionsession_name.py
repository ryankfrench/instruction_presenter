from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('instruction_presenter', '0002_esiauthtoken_loginattempt'),
    ]

    operations = [
        migrations.AddField(
            model_name='instructionsession',
            name='name',
            field=models.CharField(blank=True, default='', max_length=200),
        ),
    ]
