from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("topology", "0017_migrate_to_django_jsonfield"),
    ]

    operations = [
        migrations.AddField(
            model_name="topology",
            name="parsing_error",
            field=models.TextField(blank=True, verbose_name="parsing error"),
        ),
    ]
