"""Receive only via stdin. No filenames, source values or exception details in output."""
import json
import re
import sys
from django.core.management.base import BaseCommand, CommandError
from django.views.decorators.debug import sensitive_variables
from apps.address_book.yonote import LIMIT, loads, parse, require
from apps.address_book.yonote_import import execute


class Command(BaseCommand):
    help = "Проверка выгрузки Yonote без записи. Для загрузки или отмены требуется хеш плана."
    requires_system_checks = []

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--expect")
        mode.add_argument("--rollback")
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--plan")

    @sensitive_variables()
    def handle(self, *args, **opts):
        try:
            digest = opts["expect"] or opts["rollback"]
            require(re.fullmatch("[a-f0-9]{64}", digest))
            require(
                not opts["apply"] or re.fullmatch("[a-f0-9]{64}", opts["plan"] or "")
            )
            rows = None
            if opts["expect"]:
                buf = sys.stdin.buffer.read(LIMIT + 1)
                require(0 < len(buf) <= LIMIT)
                snapshot, rows = parse(loads(buf))
                require(digest == snapshot)
            report = execute(digest, rows, apply=opts["apply"], expected=opts["plan"])
        except Exception:
            raise CommandError(
                "Операция остановлена. Проверьте источник, отпечаток, схему и актуальность плана."
            ) from None
        return json.dumps(report, sort_keys=True)
