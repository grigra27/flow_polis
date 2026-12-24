"""Owner-only entry and callback. The regular observer GET cannot access Assistant."""
import hmac
import json
import os
import re
import secrets
import stat
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.http import HttpResponse, HttpResponseNotFound
from django.middleware.csrf import get_token
from django.urls import reverse
from django.utils.crypto import salted_hmac
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods, require_POST

from . import one_browser, one_client
from .one_case import ENV, checked, config, eligible, identity, owner
from .one_contract import CALLBACK, check_state, fingerprint, need, strict
from .one_resume import available, first_stage

LABELS = {
    "one": "Найден прямой ответ по заголовкам. Указан один PDF. Отправитель и содержание не проверены.",
    "none": "Во входящих нет прямого ответа на этот запрос. Доставка копии не подтверждена.",
    "many": "Несколько возможных ответов. Нужна ручная сверка. Заголовки писем не загружались.",
    "no_pdf": "Найден прямой ответ. В письме не найден PDF. Проверьте вложения вручную.",
    "many_pdf": "Найден прямой ответ с несколькими PDF. Нужна ручная сверка.",
    "review": "Результат не подтверждён. Не повторяйте поиск до сверки с администратором.",
    "denied": "Владелец отказал в доступе. Поиск не выполнялся.",
    "pending": "Проверка уже начата. Завершите её в исходной вкладке. При обрыве нужна сверка.",
    "changed": "Дело изменилось или проверка недоступна. До ручной проверки повторить поиск нельзя.",
}


class Book:
    """One shared private directory for all Flow workers. Never delete or reset on errors."""

    def __init__(self, cfg):
        self.base = Path(cfg["ledger"])
        st = self.base.lstat()
        need(self.base.resolve(strict=True) == self.base and stat.S_ISDIR(st.st_mode))
        need(st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) == 0o700)
        self.identity = (st.st_dev, st.st_ino)
        self.parent = cfg["rule"]["parent"]
        self.prefix = "invoice_" if "invoice" in cfg else ""

    def path(self, stage):
        st = self.base.lstat()
        need(
            self.identity == (st.st_dev, st.st_ino) and self.base.resolve() == self.base
        )
        need(stage in ("start", "resume", "callback", "probe", "result"))
        return self.base / (self.parent + "." + self.prefix + stage)

    def save(self, stage, data):
        fd = os.open(
            self.path(stage),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(fd, "wb") as f:
            f.write(json.dumps(data, separators=(",", ":")).encode())
            f.flush()
            os.fsync(f.fileno())
        fd = os.open(self.base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def read(self, stage):
        try:
            fd = os.open(self.path(stage), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(fd)
            need(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size <= 1024)
            need(st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) == 0o600)
            raw = f.read(1025)
            data = strict(raw)
            need(
                type(data) is dict
                and data
                and raw == json.dumps(data, separators=(",", ":")).encode()
            )
            return data

    def unused(self):
        return all(
            self.read(k) is None
            for k in ("start", "resume", "callback", "probe", "result")
        )


def proof(key, purpose, values):
    return salted_hmac(
        "billy.one." + purpose, fingerprint([key, *values]), algorithm="sha256"
    ).hexdigest()


def panel(request, row, period):
    if not os.environ.get(ENV):
        return None
    try:
        from .one_invoice import retained

        try:
            saved = retained(request, row, period)
            if saved:
                return saved
        except Exception:
            pass
        cfg = config()
        owner(request.user, cfg)
        if cfg["payment"] != row.payment.pk:
            return None
        key = identity(request, cfg)
    except Exception:
        return None
    try:
        eligible(row, period, cfg)
        book = Book(cfg)
        checked(request, cfg)
        if available(cfg, book):
            return {
                "ticket": proof(key, "form", [cfg]),
                "resume": "resume" in cfg,
                "invoice": "invoice" in cfg,
            }
        begin = book.read(first_stage(cfg, book))
        need(begin["binding"] == fingerprint(cfg))
        result = book.read("result")
        if result:
            need(result["binding"] == fingerprint(cfg))
            if "invoice" in cfg:
                from .one_invoice import presentation

                return presentation(result)
            return {
                "message": LABELS[result["status"]],
                "when": datetime.fromtimestamp(
                    result["at"], ZoneInfo("Europe/Moscow")
                ).strftime("%d.%m.%Y %H:%M"),
            }
        pending = not book.read("callback") and 0 <= time.time() - begin["at"] < 300
        return {"message": LABELS["pending" if pending else "review"]}
    except Exception:
        return {"message": LABELS["changed"]}


def response(location=None):
    r = (
        HttpResponseNotFound()
        if location is None
        else HttpResponse(status=303, headers={"Location": location})
    )
    r["Cache-Control"] = "no-store, private"
    r["Referrer-Policy"] = "no-referrer"
    r["X-Robots-Tag"] = "noindex, nofollow"
    return r


def back(cfg):
    path = reverse("digital_employees:payment", kwargs={"payment_id": cfg["payment"]})
    return response(path + "?" + urlencode({"period": cfg["period"]}))


@require_POST
@sensitive_post_parameters()
@csrf_protect
@sensitive_variables()
def start(request, payment_id):
    try:
        cfg = config()
        key = identity(request, cfg)
        rule = cfg["rule"]
        need(
            payment_id == cfg["payment"]
            and request.headers.get("Origin") == rule["flow"]
        )
        need(not request.META.get("QUERY_STRING") and not request.FILES)
        need(set(request.POST) == {"ticket", "csrfmiddlewaretoken"})
        need(all(len(v) == 1 for _, v in request.POST.lists()))
        need(hmac.compare_digest(request.POST["ticket"], proof(key, "form", [cfg])))
        book = Book(cfg)
        if not available(cfg, book):
            return back(cfg)
        checked(request, cfg)
        nonce = secrets.token_urlsafe(32)
        state = fingerprint([rule, nonce]) + "." + nonce
        verifier = proof(key, "pkce", [state, cfg])
        body, headers = one_client.authorization(rule, state, verifier)
        book.save(
            first_stage(cfg, book),
            {
                "binding": fingerprint(cfg),
                "state": proof(key, "state", [state]),
                "at": time.time(),
            },
        )
        return HttpResponse(body, headers=headers)
    except Exception:
        if "book" in locals():
            return back(cfg)
        return response()


@require_http_methods(["GET", "POST"])
@sensitive_post_parameters()
@csrf_protect
@sensitive_variables()
def callback(request):
    try:
        cfg = config()
        key = identity(request, cfg)
        rule = cfg["rule"]
        need(
            request.path == CALLBACK
            and reverse("digital_employees:one-callback") == CALLBACK
        )
        need(not request.META.get("QUERY_STRING"))
        if request.method == "GET":
            # Bare navigation only. No grants, ledger mutation or server exchange here.
            need(request.headers.get("Referer") == rule["assistant"] + "/")
            body, headers = one_browser.arrive(csrf=get_token(request))
            return HttpResponse(body, headers=headers)
        need(request.headers.get("Origin") == rule["flow"])
        need(request.content_type == "application/x-www-form-urlencoded")
        q = request.POST
        need(
            set(q)
            in (
                {"state", "code", "iss", "csrfmiddlewaretoken"},
                {"state", "error", "iss", "csrfmiddlewaretoken"},
            )
        )
        need(all(len(v) == 1 for _, v in q.lists()) and q["iss"] == rule["assistant"])
        state = q["state"]
        check_state(rule, state)
        book = Book(cfg)
        begin = book.read(first_stage(cfg, book))
        need(
            begin["binding"] == fingerprint(cfg)
            and hmac.compare_digest(begin["state"], proof(key, "state", [state]))
        )
        need(0 <= time.time() - begin["at"] < 300)
        need(all(book.read(k) is None for k in ("callback", "probe", "result")))
        if "invoice" in cfg:
            from .one_invoice import prior

            need(set(book.base.iterdir()) == prior(cfg, book) | {book.path("start")})
        if "resume" in cfg:
            need(set(book.base.iterdir()) == {book.path("start"), book.path("resume")})
        book.save("callback", {"at": time.time()})
    except Exception:
        return response()

    try:
        if "error" in q:
            need(q["error"] == "access_denied")
            result = "denied"
        else:
            need(re.fullmatch("[A-Za-z0-9_-]{43}", q["code"]))
            parent = checked(request, cfg)
            token = one_client.exchange(
                rule, q["code"], proof(key, "pkce", [state, cfg])
            )
            need(
                0 <= time.time() - begin["at"] < 300 and checked(request, cfg) == parent
            )
            book.save("probe", {"at": time.time()})
            if "invoice" in cfg:
                result = one_client.invoice(rule, token, parent)
            else:
                result = one_client.probe(rule, token, parent)
            del token
            need(checked(request, cfg) == parent)
        if "invoice" in cfg:
            from .one_invoice import finish

            finish(request, cfg, book, {"status": "denied"} if "error" in q else result)
            return back(cfg)
        book.save(
            "result", {"binding": fingerprint(cfg), "status": result, "at": time.time()}
        )
    except Exception:
        # The persisted callback reservation blocks re-entry even if no receipt came back.
        pass
    return back(cfg)
