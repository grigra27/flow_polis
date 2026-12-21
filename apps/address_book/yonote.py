"""Read-only export and parser. No ORM, HTTP, external links or file extraction."""
import argparse
import hashlib
import json
import os
import re
import stat
import sys
import unicodedata
from collections import Counter
from pathlib import Path

LIMIT = 16 * 1024 * 1024
EMAIL = re.compile(
    r"(?<![\w.+-])[a-z0-9_+.'%-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}(?![a-z0-9-])",
    re.I | re.ASCII,
)
LINK = re.compile(r"\[([^\]]+)\]\(([^)]*)\)")
PHONE = re.compile(r"(?<!\d)(?:(?:\+?7|8)[ (.-]*)?\(?[3489](?:[ ().–—-]*\d){9}(?!\d)")
EXT = re.compile(
    r"^[\s.,;(/-]*(?:д[оo][бb](?:авочный)?|вн(?:утр)?|ext|#|доп|д\.)\s*[.:№-]*\s*(?:н(?:омер)?[. :]+)?(\(?\d(?:[() -]*\d){0,7})(?!\d)",
    re.I,
)
CHANGE = re.compile(
    r"\b(?:увол|декрет|замен(?!я)|отпуск|ушл|уш[её]л|переш|вместо|не работа|смен|больше не|отсутств|не сотрудни|прекра|перевед|больнич|не вед[её]т|только (?:в )?копи|до \d)",
    re.I,
)
INVOICE = re.compile(r"\b(?:сч[её]т|взнос)", re.I)
COLUMNS = {
    "город где сидит": "workplace",
    "города в подчинении": "territories",
    "функция": "roles",
    "должность": "position",
    "номер телефона": "phone",
    "эл почта": "email",
    "примечание": "note",
}


def require(ok):
    if not ok:
        raise ValueError("Нарушена структура выгрузки")


def canonical(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def loads(value):
    return json.loads(value, object_pairs_hook=unique)


def norm(value):
    return " ".join(unicodedata.normalize("NFC", value).casefold().split())


def emails(text):
    return list(dict.fromkeys(x.lower() for x in EMAIL.findall(text)))


def phones(text):
    # Only full numbers. No concatenation of separate tokens or extensions.
    text = re.sub(r"\s+", " ", text)
    # Prefix followed by a wrapped line, e.g. an area code on the next line.
    matches = list(PHONE.finditer(text))
    found = []
    rest = []
    end = 0
    for index, match in enumerate(matches):
        rest.append(text[end : match.start()])
        end = match.end()
        stop = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        ext = EXT.match(text[end:stop])
        extension = ""
        if ext:
            extension = re.sub(r"\D", "", ext[1])
            end += ext.end()
        found.append([match[0].strip(), extension])
    rest.append(text[end:])
    return found, bool(re.search(r"\d", "".join(rest)))


def read_folder(root):
    files = []
    for p in sorted(root.rglob("*")):
        require(not p.is_symlink())
        if p.is_dir() or p.name == ".DS_Store":
            continue
        require(p.is_file() and p.stat().st_size <= LIMIT)
        name = unicodedata.normalize("NFC", p.relative_to(root).as_posix())
        body = p.read_bytes()
        info = {
            "path": name,
            "size": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
        }
        if not name.endswith(".bin"):
            info["body"] = body.decode("utf-8")
        files.append(info)
    return files


def inventory(files):
    names = set()
    result = []
    for f in files:
        name = f["path"]
        require(
            name not in names
            and re.fullmatch(
                r"(?:databases/[^/]+\.json|states/[^/]+\.bin|(?:Остальные|Порядок заполнения)\.md)",
                name,
            )
        )
        names.add(name)
        meta = {k: f[k] for k in ("path", "size", "sha256")}
        require(
            type(meta["size"]) is int
            and 0 <= meta["size"] <= LIMIT
            and re.fullmatch("[0-9a-f]{64}", meta["sha256"])
        )
        if name.endswith(".bin"):
            require(f == meta)
        else:
            raw = f["body"].encode()
            require(
                set(f) == set(meta) | {"body"}
                and len(raw) == meta["size"]
                and hashlib.sha256(raw).hexdigest() == meta["sha256"]
            )
        result.append(meta)
    require(len(names) > 0)
    return sorted(result, key=lambda x: x["path"])


def entry(kind, identity, raw, data, flags, status="review", version=None):
    stable = f"yonote:{kind}:" + digest(identity)
    key = stable + ":" + digest(version if version is not None else raw)
    return dict(
        key=key,
        raw=raw,
        data=dict(data, kind=kind, identity=stable),
        flags=list(dict.fromkeys(flags)),
        status=status,
    )


def finish(data, flags, text, phone):
    if re.search(
        r"\b(?:личн|домашн|не давать|не звонить|не писать|не разглаш|приватн|конфиденц)",
        text,
        re.I,
    ):
        flags.append("Проверить личные данные")
    data["phones"], left = phones(phone)
    if (
        not data["phones"]
        and re.fullmatch(r"[ ()0-9.\-]+", phone)
        and re.search(r"\d", phone)
    ):
        data["phones"] = [[phone.strip(), ""]]
        data["partial_phone"] = True
    if left or (phone.strip() and not data["phones"]):
        flags.append("Разобрать телефон или добавочный")
    if not data["name"]:
        flags.append("Уточнить имя или отдел")
    if not data["emails"] and not data["phones"]:
        flags.append("Нет разобранного способа связи")
    if re.search(r"\b(?:заменя|замещ)", text, re.I):
        flags.append("Уточнить замещение")
    if CHANGE.search(text):
        flags.append("Проверить актуальность или замену")
    if INVOICE.search(text):
        flags.append("Проверить работу со счетами или взносами")
    extras = sorted(set(emails(text)) - set(data["emails"]))
    if extras:
        flags.append("Дополнительный адрес в закрытых данных")
    data["extra_emails"] = extras


def database(source, filename):
    db = source["database"]
    require(
        isinstance(source["viewsData"], list)
        and db["id"]
        and isinstance(source["rowsData"], list)
    )
    props = db["properties"]
    options = {}
    for k, p in props.items():
        require(k == p["id"])
        options[k] = unique([(o["id"], o["label"]) for o in p.get("options") or []])
    for row in source["rowsData"]:
        require(row["id"] and row["parentDocumentId"] == db["id"])
        flags = []
        fields = {}
        decoded = {}
        for key, val in row["values"].items():
            if not val:
                continue
            prop = props.get(key, {})
            col = prop.get("title", "")
            field = COLUMNS.get(norm(col.replace(".", "").replace(",", "")))
            values = val if isinstance(val, list) else [val]
            labels = []
            for item in values:
                if prop.get("type") in ("multi_select", "select"):
                    if not isinstance(item, str) or item not in options[key]:
                        flags.append("Неизвестный вариант поля")
                        continue
                    item = options[key][item]
                if isinstance(item, str) and item.strip():
                    labels.append(item)
                elif not isinstance(item, str):
                    flags.append("Проверить тип значения")
            decoded[key] = dict(title=col, labels=labels)
            if not field:
                flags.append("Проверить дополнительную колонку")
            else:
                fields.setdefault(field, []).extend(labels)

        def string(k):
            return "\n".join(fields.get(k, [])).strip()

        data = dict(
            file=filename,
            database_id=db["id"],
            row_id=row["id"],
            organization=db["title"].strip(),
            name=row["title"].strip(),
            workplace=string("workplace"),
            position=string("position"),
            roles=fields.get("roles", []),
            territories=fields.get("territories", []),
            emails=emails(string("email")),
            decoded=decoded,
        )
        meaningful = bool(
            data["name"]
            or row["text"].strip()
            or any(
                (
                    v.strip()
                    if isinstance(v, str)
                    else v is not None and v != [] and v != {}
                )
                for v in row["values"].values()
            )
        )
        if meaningful:
            if string("email") and not data["emails"]:
                flags.append("Проверить почту")
            scope = set(map(norm, data["territories"]))
            if "all" in scope:
                flags.append(
                    "Все и отдельные территории"
                    if len(scope) > 1
                    else "Все территории без уточнения"
                )
            if "нижний новогород" in scope:
                flags.append("Возможная опечатка в названии территории")
            text = "\n".join(
                [
                    row["title"],
                    row["text"],
                    *(label for p in decoded.values() for label in p["labels"]),
                ]
            )
            finish(data, flags, text, string("phone"))
        else:
            data.update(phones=[], extra_emails=[])
        # Row order and presentation settings are not a new revision of a contact.
        version = [
            {k: v for k, v in row.items() if k != "tableOrder"},
            db["title"],
            decoded,
        ]
        yield entry(
            "json",
            [db["id"], row["id"]],
            row,
            data,
            flags,
            "review" if meaningful else "empty",
            version,
        )


def markdown(body, filename):
    org = notice = ""
    pending = []
    for line in body.splitlines(keepends=True) + ["## "]:
        heading = re.match(r"^\s*(#{1,3})[ \t]+(.*)", line)
        if heading:
            require(not "".join(pending).strip())
            pending = []
            if len(heading[1]) == 3:
                org = heading[2].strip(" *_\r\n\t")
            else:
                notice = heading[2].strip()
                org = ""
            continue
        if not org:
            require(not emails(line))
            continue
        if not line.strip() and not pending:
            continue
        pending.append(line)
        raw = "".join(pending)
        # Keep the label separate from surrounding Markdown, including "__".
        # Underscores inside the label are part of the address.
        visible = LINK.sub(r" \1 ", raw)
        addrs = emails(visible)
        if not addrs:
            continue
        pending = []
        flags = ["Проверить запись Markdown"]
        if notice:
            flags.append("Уточнить договор по пометке раздела")
        links = LINK.findall(raw)
        for label, target in links:
            if (
                not target.lower().startswith("mailto:")
                or target[7:].strip().lower() != label.strip().lower()
                or not EMAIL.fullmatch(label.strip())
            ):
                flags.append("Расхождение или ошибка mailto")
        clean = re.sub(r"^\s*:[^:\n]+:\s*", "", visible)
        name = clean.split(",", 1)[0].strip(" *_\r\n\t")
        if "@" in name or any(c.isdigit() for c in name):
            name = ""
        parts = clean.split(",")
        role = parts[1].strip(" *_\r\n\t") if len(parts) >= 3 else ""
        if not re.fullmatch(r"[А-Яа-яЁёa-zA-Z .-]{2,90}", role):
            role = ""
        data = dict(
            file=filename,
            name=name,
            organization=org,
            workplace="",
            position=role,
            roles=[],
            territories=[],
            emails=addrs,
            links=list(map(list, links)),
            section_note=notice,
        )
        finish(data, flags, visible, EMAIL.sub("", clean))
        yield entry("markdown", [norm(org), norm(name)], {"text": raw}, data, flags)


def parse(files):
    meta = inventory(files)
    rows = []
    keys = set()
    occurrences = Counter()
    for f in files:
        name = f["path"]
        source = {"metadata": {k: f[k] for k in ("path", "size", "sha256")}}
        text = f.get("body", "").removeprefix("\ufeff")
        version = None
        if name.endswith(".json"):
            obj = loads(text)
            source.update({k: v for k, v in obj.items() if k != "rowsData"})
            batch = list(database(obj, name))
            rows.extend(batch)
            version = [
                {k: v for k, v in source.items() if k != "metadata"},
                sorted(r["key"] for r in batch),
            ]
        elif name.endswith(".md"):
            source["text"] = text
            if name == "Остальные.md":
                rows.extend(markdown(text, name))
        rows.append(entry("file", name, source, {"file": name}, [], "skipped", version))
    identities = set()
    for r in rows:
        d = r["data"]
        if d["kind"] == "json":
            require(d["identity"] not in identities)
            identities.add(d["identity"])
        if d["kind"] == "markdown":
            occurrences[r["key"]] += 1
            if occurrences[r["key"]] > 1:
                r["key"] += ":" + str(occurrences[r["key"]])
                r["flags"].append("Повтор исходной записи")
        require(r["key"] not in keys)
        keys.add(r["key"])
    return digest(meta), rows


def summary(rows):
    records = [r for r in rows if r["status"] == "review"]
    data = [r["data"] for r in records]
    json_rows = [d for d in data if d["kind"] == "json"]
    visible = {s for d in data for s in d["emails"]}
    return dict(
        files=sum(r["status"] == "skipped" for r in rows),
        empty=sum(r["status"] == "empty" for r in rows),
        meaningful=len(records),
        json_nonempty=len(json_rows),
        markdown=len(data) - len(json_rows),
        json_unique_emails=len({s for d in json_rows for s in d["emails"]}),
        unique_emails=len(visible),
        emails=sum(len(d["emails"]) for d in data),
        phones=sum(len(d["phones"]) for d in data),
        phone_rows=sum(bool(d["phones"]) for d in json_rows),
        extensions=sum(bool(ext) for d in data for _, ext in d["phones"]),
        territories=sum(len(d["territories"]) for d in data),
        distinct_row_territories=sum(
            len(set(map(norm, d["territories"]))) for d in data
        ),
        roles=sum(len(d["roles"]) for d in data),
        bad_links=sum("Расхождение или ошибка mailto" in r["flags"] for r in records),
        extra_emails=len({s for d in data for s in d["extra_emails"]} - visible),
        partial_phones=sum(bool(d.get("partial_phone")) for d in data),
        phone_checks=sum(
            "Разобрать телефон или добавочный" in r["flags"] for r in records
        ),
        status_checks=sum(
            "Проверить актуальность или замену" in r["flags"] for r in records
        ),
        invoice_hints=sum(
            "Проверить работу со счетами или взносами" in r["flags"] for r in records
        ),
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--pack", action="store_true")
    args = parser.parse_args()
    try:
        files = read_folder(args.root)
        snapshot, rows = parse(files)
        if args.pack:
            require(stat.S_ISFIFO(os.fstat(1).st_mode))
            buf = canonical(files)
            require(len(buf) <= LIMIT)
            sys.stdout.buffer.write(buf)
        else:
            print(json.dumps(dict(snapshot=snapshot, **summary(rows))))
    except Exception:
        sys.exit("Выгрузка остановлена. Проверьте структуру, доступ и канал передачи.")


if __name__ == "__main__":
    main()
