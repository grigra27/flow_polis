"""PostgreSQL enforces append-only receipt history even outside the ORM."""
from django.db import migrations


def protect(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(
            """
            CREATE FUNCTION flow_mail_reject_event_change() RETURNS trigger
            LANGUAGE plpgsql AS $body$
            BEGIN
                RAISE EXCEPTION 'immutable_event';
            END;
            $body$;
            CREATE TRIGGER flow_mail_event_append_only
            BEFORE UPDATE OR DELETE ON flow_mail_event
            FOR EACH ROW EXECUTE FUNCTION flow_mail_reject_event_change();
            """
        )


def unprotect(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(
            """
            DROP TRIGGER IF EXISTS flow_mail_event_append_only ON flow_mail_event;
            DROP FUNCTION IF EXISTS flow_mail_reject_event_change();
            """
        )


class Migration(migrations.Migration):
    dependencies = [("flow_mail", "0001_initial")]
    operations = [migrations.RunPython(protect, unprotect)]
