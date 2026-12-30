"""Only a provisioned service client may call these routes. ZS checks object rights."""
import json
import secrets
import time
from functools import wraps

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import RequestDataTooBig, SuspiciousOperation
from django.db import IntegrityError
from django.http import HttpResponse, JsonResponse
from django.http.multipartparser import MultiPartParserError
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt

from . import files, routing, service
from .common import Problem, exact, require
from .models import Draft, Operation

SCOPES = ("resolve", "upload", "prepare", "confirm", "read", "cancel")


def scope_token(scope):
    """A configured scope must have a unique key, never a reused secret."""
    scoped = settings.FLOW_MAIL_SCOPE_TOKENS
    token = scoped.get(scope) or settings.FLOW_MAIL_API_TOKEN
    assigned = [settings.FLOW_MAIL_API_TOKEN, *scoped.values()]
    if (
        not token
        or assigned.count(token) != 1
        or token in (settings.FLOW_SERVICE_TOKEN, settings.FLOW_MAIL_CHECK_TOKEN)
    ):
        return None
    return token


def authorize(request, scope):
    require(settings.FLOW_MAIL_API_ENABLED, "unavailable", 503)
    require(request.is_secure(), "https_required", 403)
    token = scope_token(scope)
    require(
        token
        and secrets.compare_digest(
            request.headers.get("Authorization", "").encode(),
            f"Bearer {token}".encode(),
        ),
        "unauthorized",
        401,
    )
    slot = f"flow_mail:{scope}:{int(time.time()//60)}"
    cache.add(slot, 0, timeout=65)
    require(
        cache.incr(slot) <= settings.FLOW_MAIL_REQUESTS_PER_MINUTE, "rate_limited", 429
    )


def parse_fields(pairs):
    require(len(dict(pairs)) == len(pairs), "duplicate_fields")
    return dict(pairs)


def endpoint(scope, *, method="POST", success=200):
    def decorate(view):
        @csrf_exempt
        @never_cache
        @wraps(view)
        def call(request, **kwargs):
            try:
                authorize(request, scope)
                require(request.method == method, "method_not_allowed", 405)
                if method == "GET" or scope == "upload":
                    body = None
                else:
                    require(
                        request.content_type == "application/json", "invalid_format"
                    )
                    require(
                        int(request.META.get("CONTENT_LENGTH") or 0) <= 2 * 1024 * 1024,
                        "request_limit",
                        413,
                    )
                    body = json.loads(
                        request.body.decode("utf-8"), object_pairs_hook=parse_fields
                    )
                result = view(request, body, **kwargs)
                if isinstance(result, HttpResponse):
                    return result
                if isinstance(result, tuple):
                    return JsonResponse(result[0], status=result[1])
                return JsonResponse(result, status=success)
            except Problem as exc:
                result = {"code": exc.code}
                if exc.operation_id:
                    result["operation_id"] = exc.operation_id
                return JsonResponse(result, status=exc.status)
            except IntegrityError:
                return JsonResponse({"code": "conflict"}, status=409)
            except RequestDataTooBig:
                return JsonResponse({"code": "request_limit"}, status=413)
            except (
                ValueError,
                MultiPartParserError,
                SuspiciousOperation,
                RecursionError,
            ):
                return JsonResponse({"code": "invalid_request"}, status=422)
            except Exception:
                # Never pass raw exceptions, payloads or attachments to shared
                # error handlers, Sentry or external notification channels.
                return JsonResponse({"code": "unavailable"}, status=503)

        return call

    return decorate


@endpoint("resolve")
def resolve(request, data):
    exact(data, "insurer_ref branch_ref purpose mapping_version")
    return routing.resolve(data, include_names=True)


@endpoint("upload", success=201)
def upload(request, data):
    require(request.content_type == "multipart/form-data", "invalid_format")
    require(
        int(request.META.get("CONTENT_LENGTH") or 0) <= files.FILE_LIMIT + 65536,
        "file_limit",
        413,
    )
    exact(request.POST, "actor_id group_id")
    exact(request.FILES, "file")
    require(
        all(len(request.POST.getlist(k)) == 1 for k in request.POST)
        and len(request.FILES.getlist("file")) == 1,
        "invalid_upload",
    )
    return files.upload(
        request.POST["group_id"], int(request.POST["actor_id"]), request.FILES["file"]
    )


@endpoint("prepare", success=201)
def prepare(request, data):
    return service.prepare(data)


@endpoint("read", method="GET")
def read_draft(request, data, group):
    draft = Draft.objects.filter(pk=group).first()
    require(draft, "not_found", 404)
    return service.preview(draft)


@endpoint("confirm", success=202)
def confirm(request, data, group):
    return service.confirm(group, data)


@endpoint("cancel")
def cancel_draft(request, data, group):
    exact(data, "actor_id")
    return service.cancel_group(group, data["actor_id"])


@endpoint("read", method="GET")
def read_operation(request, data, operation):
    op = Operation.objects.filter(operation_id=operation).first()
    require(op, "not_found", 404)
    return service.status(op)


@endpoint("cancel")
def cancel_operation(request, data, operation):
    exact(data, "actor_id")
    return service.cancel_operation(operation, data["actor_id"])


@endpoint("read", method="GET")
def download(request, data, upload_id):
    exact(request.GET, "operation_id")
    require(len(request.GET.getlist("operation_id")) == 1)
    item, data = files.download(upload_id, request.GET["operation_id"])
    return HttpResponse(
        data,
        content_type=item.media_type,
        headers={
            "Content-Disposition": "attachment",
            "X-Content-Type-Options": "nosniff",
        },
    )
