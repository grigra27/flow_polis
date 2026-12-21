import io
import json
import sys
from types import SimpleNamespace
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from apps.insurers.models import Insurer, Branch
from .models import Contact, Channel, SourceRecord, Route
from .yonote import parse, read_folder, summary, phones
from .yonote_import import execute


@pytest.fixture
def source(tmp_path):
    def column(id, title, options=None):
        return dict(
            id=id,
            title=title,
            type="multi_select" if options else "text",
            options=[dict(id=str(i), label=v) for i, v in enumerate(options or [])],
        )

    props = [
        column("a", "Эл. почта"),
        column("b", "Номер телефона"),
        column("c", "Города в подчинении", ["Берег", "Луг", "all"]),
        column("d", "Город где сидит", ["Утёс"]),
        column("e", "Примечание"),
        column("f", "Функция", ["Куратор", "Акты"]),
        column("g", "Скрытое поле"),
    ]
    database = dict(
        id="org", title="Тест страхование", properties={p["id"]: p for p in props}
    )

    def row(i, name, **values):
        return dict(
            id=str(i), title=name, values=values, parentDocumentId="org", text=""
        )

    rows = [
        row(
            1,
            "Первый Тест",
            a=" One@example.test; ",
            b="8 (900) 000-00-01 доб. 12, +7 900 000 00 02",
            c=["0", "1", "1", "2"],
            d=["0"],
            e="закрытая заметка про счёт",
            f=["0", "1"],
        ),
        row(
            2,
            "Второй Тест",
            a="one@example.test",
            e="Не работает",
            g="закрыто",
            f=["unknown"],
        ),
        row(3, "Без связи"),
        row(4, "   "),
    ]
    folder = tmp_path / "databases"
    folder.mkdir()
    f = folder / "test.json"
    f.write_text(json.dumps(dict(database=database, rowsData=rows, viewsData=[])))
    (tmp_path / "Остальные.md").write_text(
        "### Другая\n**Третий Тест**, отдел,\n\n[three@example.test](mailto:other@example.test)\n\n## Нет договора\n### Ещё\nЧетвёртый Тест, four@example.test\n"
    )
    (tmp_path / "states").mkdir()
    (tmp_path / "states" / "s.bin").write_bytes(b"opaque")
    return tmp_path, f


def test_structure(source):
    folder, file = source
    files = read_folder(folder)
    assert not any("body" in f for f in files if f["path"].endswith(".bin"))
    _, rows = parse(files)
    report = summary(rows)
    assert report["files"] == 3 and report["empty"] == 1 and report["meaningful"] == 5
    assert report["bad_links"] == 1 and report["unique_emails"] == 3
    assert report["territories"] == 4 and report["distinct_row_territories"] == 3
    assert [
        ext for number, ext in phones("8 (900) 000-00-01 доб. 3456 8(900)0000002")[0]
    ] == ["3456", ""]
    md = [r for r in rows if r["data"]["kind"] == "markdown"]
    assert len(md) == 2 and "\n\n" in md[0]["raw"]["text"]
    assert not md[0]["data"]["section_note"] and md[1]["data"]["section_note"]
    bad = json.loads(file.read_text())
    bad["rowsData"][0]["parentDocumentId"] = "wrong"
    file.write_text(json.dumps(bad))
    with pytest.raises(ValueError):
        parse(read_folder(folder))


def run(folder, apply=False, plan=None):
    snapshot, rows = parse(read_folder(folder))
    return execute(snapshot, rows, apply=apply, expected=plan)


@pytest.mark.django_db
def test_lossless_preview_apply_repeat_and_revision(source):
    folder, file = source
    insurer = Insurer.objects.create(
        insurer_name="Тест", email_primary="one@example.test"
    )
    for name in ("Берег", "Луг"):
        Branch.objects.create(branch_name=name)
    initial = run(folder)
    assert not SourceRecord.objects.exists()
    with pytest.raises(ValueError):
        run(folder, True, "0" * 64)
    assert not Contact.objects.exists()
    report = run(folder, True, initial["plan"])
    assert report["written"] == 9 and sum(report["outcomes"].values()) == 5
    assert (
        SourceRecord.objects.filter(status="review", contact__isnull=False).count() == 5
    )
    assert SourceRecord.objects.filter(status="empty", contact=None).count() == 1
    assert not Route.objects.exists()
    assert not Channel.objects.exclude(status="review").exists()
    first = Contact.objects.get(name="Первый Тест")
    assert not first.private and first.insurer == insurer and not first.note
    assert first.roles == ["Куратор", "Акты"] and first.workplace == "Утёс"
    assert first.branches.count() == 2 and len(first.territories) == 4
    assert first.channels.get(extension="12").value == "8 (900) 000-00-01"
    assert first.sources.get().raw["values"]["e"] == "закрытая заметка про счёт"
    second = Contact.objects.get(name="Второй Тест")
    assert second.private and second.sources.get().raw["values"]["g"] == "закрыто"
    assert (
        second.pk != first.pk
        and Channel.objects.filter(value="one@example.test").count() == 2
    )
    assert not Channel.objects.filter(value="other@example.test").exists()
    assert Contact.objects.get(name="Третий Тест").private
    assert run(folder)["counts"]["new_sources"] == 0
    data = json.loads(file.read_text())
    data["rowsData"].reverse()
    file.write_text(json.dumps(data))
    assert run(folder)["counts"]["new_sources"] == 0
    first.version = 2
    first.position = "Ручная правка"
    first.save()
    data["rowsData"][-1]["values"]["a"] = "changed@example.test"
    file.write_text(json.dumps(data))
    changed = run(folder)
    assert (
        changed["outcomes"]["addition"] == 1 and changed["counts"]["new_contacts"] == 0
    )
    run(folder, True, changed["plan"])
    first.refresh_from_db()
    assert first.position == "Ручная правка" and first.sources.count() == 2
    assert not Channel.objects.filter(value="changed@example.test").exists()
    undo = execute(initial["snapshot"])
    execute(initial["snapshot"], apply=True, expected=undo["plan"])
    first.refresh_from_db()
    assert (
        first.status == "review" and first.sources.filter(status="review").count() == 2
    )
    second.refresh_from_db()
    assert second.status == "archived"
    # Original 9, one new source version plus its changed file manifest.
    assert SourceRecord.objects.count() == 11 and Contact.objects.count() == 5


@pytest.mark.django_db
def test_safety_and_rollback(source, monkeypatch):
    folder, file = source
    preview = run(folder)
    run(folder, True, preview["plan"])
    batch = preview["snapshot"]
    c = Contact.objects.get(name="Первый Тест")
    p = c.channels.get(kind="email")
    undo = execute(batch)
    p.value = "manual@example.test"
    p.save()
    with pytest.raises(ValueError):
        execute(batch, apply=True, expected=undo["plan"])
    undo = execute(batch)
    execute(batch, apply=True, expected=undo["plan"])
    assert not c.sources.filter(status="archived").exists()
    assert c.channels.get(kind="email").value == "manual@example.test"
    assert execute(batch)["archive_contacts"] == 0


@pytest.mark.django_db
def test_command_and_failure(source, monkeypatch):
    folder, file = source
    data = read_folder(folder)
    snapshot, rows = parse(data)

    def invoke(*opts):
        monkeypatch.setattr(
            sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(data).encode()))
        )
        out = io.StringIO()
        call_command("import_yonote", *opts, stdout=out)
        assert "example.test" not in out.getvalue() and "заметка" not in out.getvalue()
        return json.loads(out.getvalue())

    with pytest.raises(CommandError):
        invoke("--expect", "a" * 64)
    preview = invoke("--expect", snapshot)
    actual = SourceRecord.objects.create

    def fail(**kw):
        if SourceRecord.objects.count() > 1:
            raise ValueError("example.test")
        return actual(**kw)

    monkeypatch.setattr(SourceRecord.objects, "create", fail)
    with pytest.raises(CommandError) as blocked:
        invoke("--expect", snapshot, "--apply", "--plan", preview["plan"])
    assert "example.test" not in str(blocked.value)
    assert not SourceRecord.objects.exists() and not Contact.objects.exists()
    monkeypatch.setattr(SourceRecord.objects, "create", actual)
    assert (
        invoke("--expect", snapshot, "--apply", "--plan", preview["plan"])["written"]
        == 9
    )
    assert invoke("--expect", snapshot)["counts"]["new_sources"] == 0


@pytest.mark.django_db
def test_prior_contact_supplement_and_private_integrity(source):
    folder, file = source
    company = Insurer.objects.create(insurer_name="Тест")
    other = Contact.objects.create(
        name="Первый Тест", insurer=company, status="active", version=5
    )
    Channel.objects.create(
        contact=other, kind="email", value="one@example.test", status="active"
    )
    Channel.objects.create(
        contact=other,
        kind="phone",
        value="+79000000001",
        extension="12",
        status="active",
    )
    doc = json.loads(file.read_text())
    doc["rowsData"][1]["values"]["a"] = "other@example.test"
    file.write_text(json.dumps(doc))
    p = run(folder)
    assert p["outcomes"]["addition"] == 1
    run(folder, True, p["plan"])
    assert other.channels.count() == 2 and other.sources.count() == 1
    assert run(folder)["counts"]["verified_raw"] == 9
    old = other.sources.get()
    old.raw["title"] = "ошибка"
    old.save()
    with pytest.raises(ValueError):
        run(folder)


@pytest.mark.parametrize("wrap", ["", "_", "__", "**", "***", "~~", "`"])
@pytest.mark.parametrize("address", ["name@example.test", "__name_a_@example.test"])
def test_markdown_mail_boundaries(wrap, address):
    from .yonote import markdown

    link = f"{wrap}[{address}](mailto:{address}){wrap}"
    text = f"Тест, отдел, {link}\n"
    (row,) = markdown("### Компания\n" + text, "fixture.md")
    assert row["data"]["emails"] == [address]
    assert row["data"]["extra_emails"] == []
    assert row["raw"]["text"] == text
    assert row["data"]["links"] == [[address, "mailto:" + address]]


def test_visible_mail_never_uses_hidden_target():
    from .yonote import markdown

    text = "Тест, __[shown@example.test](mailto:hidden@example.test)__\n"
    plain = "Второй, __real@example.test\n"
    row, second = markdown("### Компания\n" + text + plain, "fixture.md")
    assert row["data"]["emails"] == ["shown@example.test"]
    assert "Расхождение или ошибка mailto" in row["flags"]
    assert second["data"]["emails"] == ["__real@example.test"]
