"""Exercise both schema versions, including an old application after rollback."""
import pytest

from tests.test_migration_bootstrap import run_migrations


@pytest.mark.migration
@pytest.mark.integration
def test_upgrade_keeps_old_contacts_and_old_writers(tmp_path, settings):
    run_migrations(
        tmp_path,
        settings,
        """
        apps = migrate_to([("address_book", "0001_initial")])
        Insurer = apps.get_model("insurers", "Insurer")
        OldContact = apps.get_model("address_book", "Contact")
        match = Insurer.objects.create(insurer_name=" ИнГосСтрах ")
        other = Insurer.objects.create(insurer_name="Другой Ингосстрах")
        old = OldContact.objects.create(insurer_id=match.pk, name="Сотрудник")
        apps = migrate_to([("address_book", "0002_request_directions")])
        Contact = apps.get_model("address_book", "Contact")
        RequestSplit = apps.get_model("address_book", "RequestSplit")
        assert RequestSplit.objects.get().insurer_id == match.pk
        assert Contact.objects.get(pk=old.pk).directions == []
        assert Contact.objects.get(pk=old.pk).name == "Сотрудник"
        assert not apps.get_model("address_book", "Route").objects.exists()
        late = OldContact.objects.create(insurer_id=other.pk, name="Резерв")
        assert Contact.objects.get(pk=late.pk).directions == []
        quiet_command("makemigrations", "address_book", check=True, dry_run=True)
        """,
    )
