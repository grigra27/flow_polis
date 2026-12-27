from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("billing", "0007_billy_question_event")]

    operations = [
        migrations.AddField(
            model_name="billyquestionevent",
            name="decision_data",
            field=models.JSONField("Решение по вопросу", blank=True, null=True),
        )
    ]
