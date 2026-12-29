from django.db import migrations, models
import django.db.models.deletion


def pin_insurer(apps, schema_editor):
    alias = schema_editor.connection.alias
    insurer = apps.get_model("insurers", "Insurer")
    setting = apps.get_model("address_book", "RequestSplit")
    for pk, name in insurer.objects.using(alias).values_list("pk", "insurer_name"):
        if name.strip().casefold() == "ингосстрах":
            setting.objects.using(alias).create(insurer_id=pk)


class Migration(migrations.Migration):
    dependencies = [("address_book", "0001_initial")]

    operations = [
        migrations.AddField(
            model_name="contact",
            name="directions",
            field=models.JSONField(blank=True, db_default=[], default=list),
        ),
        migrations.CreateModel(
            name="RequestSplit",
            fields=[
                (
                    "insurer",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="request_split",
                        serialize=False,
                        to="insurers.insurer",
                    ),
                ),
            ],
        ),
        migrations.RunPython(pin_insurer, migrations.RunPython.noop),
    ]
