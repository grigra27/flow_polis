"""DE-05B authorize/exchange/probe, restricted to two HTTPS POST endpoints."""
import base64
import hashlib
import http.client
import json
import re
import ssl
from urllib.parse import urlencode

from .one_browser import depart
from .one_contract import CALLBACK, SCOPES, active, hostname, need, strict


def authorization(rule, state, verifier):
    active(rule)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .decode()
        .rstrip("=")
    )
    return depart(
        rule["assistant"] + "/authorize",
        dict(
            client_id=rule["client"],
            response_type="code",
            scope=SCOPES,
            state=state,
            redirect_uri=rule["flow"] + CALLBACK,
            resource=rule["assistant"] + "/mcp",
            code_challenge=challenge,
            code_challenge_method="S256",
        ),
    )


def _post(rule, path, body, token=None, *, invoice=False):
    from .one_case import config

    cfg = config()
    need(cfg["rule"] == rule)
    if token:
        need(invoice == ("invoice" in cfg))
    active(rule)
    need((path == "/token" and token is None) or (path == "/mcp" and token))
    host = hostname(rule["assistant"])
    headers = {
        "Connection": "close",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    if token:
        headers.update(
            {
                "Content-Type": "application/json",
                "Authorization": "Bearer " + token,
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-11-25",
            }
        )
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    conn = http.client.HTTPSConnection(
        host, port=443, context=context, timeout=32 if invoice else (20 if token else 4)
    )
    try:
        conn.connect()
        conn.auto_open = False
        conn.request("POST", path, body, headers)
        with conn.getresponse() as r:
            need(
                r.status == 200
                and r.getheader("Content-Type", "").split(";")[0] == "application/json"
            )
            need(r.getheader("Content-Encoding") is None)
            limit = 96 * 1024 if invoice else 8192
            data = r.read(limit + 1)
            need(
                0 < len(data) <= limit
                and r.getheader("Content-Length") in (None, str(len(data)))
            )
            return strict(data)
    finally:
        conn.close()


def exchange(rule, code, verifier):
    data = urlencode(
        dict(
            client_id=rule["client"],
            code=code,
            grant_type="authorization_code",
            redirect_uri=rule["flow"] + CALLBACK,
            resource=rule["assistant"] + "/mcp",
            code_verifier=verifier,
        )
    ).encode()
    grant = _post(rule, "/token", data)
    need(
        grant["token_type"].lower() == "bearer"
        and re.fullmatch("[A-Za-z0-9_-]{43}", grant["access_token"])
    )
    need(type(grant["expires_in"]) is int and 0 < grant["expires_in"] <= 600)
    need(
        "refresh_token" not in grant
        and sorted(grant["scope"].split()) == sorted(SCOPES.split())
    )
    need(
        grant.get("resource", rule["assistant"] + "/mcp") == rule["assistant"] + "/mcp"
    )
    need(grant.get("client_id", rule["client"]) == rule["client"])
    return grant["access_token"]


def probe(rule, token, parent):
    params = {"name": "billing_reply_probe", "arguments": {"message_id": parent}}
    result = _post(
        rule,
        "/mcp",
        json.dumps(
            dict(jsonrpc="2.0", id=1, method="tools/call", params=params)
        ).encode(),
        token,
    )
    need(
        result["jsonrpc"] == "2.0"
        and type(result["id"]) is int
        and result["id"] == 1
        and "error" not in result
    )
    row = result["result"]
    (content,) = row["content"]
    signs = row["structuredContent"]
    need(
        row.get("isError", False) is False
        and content["type"] == "text"
        and strict(content["text"]) == signs
    )
    return outcome(signs)


def outcome(signs):
    if signs.get("complete") is not True:
        return "review"
    if set(signs) == {"status", "complete", "seen"} and signs["seen"] == "not_checked":
        return {"none_in_checked_scope": "none", "ambiguous": "many"}.get(
            signs["status"], "review"
        )
    if (
        set(signs) != {"status", "basis", "pdf_count", "complete", "seen"}
        or signs["seen"] != "unchanged"
        or signs["status"] != "unique"
        or signs["basis"] not in ("in_reply_to", "both")
        or type(signs["pdf_count"]) is not int
        or signs["pdf_count"] < 0
    ):
        return "review"
    return {0: "no_pdf", 1: "one"}.get(signs["pdf_count"], "many_pdf")


def invoice(rule, token, parent):
    params = {"name": "billing_invoice_once", "arguments": {"message_id": parent}}
    body = json.dumps(
        dict(jsonrpc="2.0", id=1, method="tools/call", params=params)
    ).encode()
    reply = _post(rule, "/mcp", body, token, invoice=True)
    need(
        reply.get("jsonrpc") == "2.0"
        and type(reply.get("id")) is int
        and reply["id"] == 1
        and "error" not in reply
    )
    row = reply["result"]
    (item,) = row["content"]
    need(
        row.get("isError", False) is False
        and item["type"] == "text"
        and item["text"] == "invoice-v1"
    )
    need(type(row["structuredContent"]) is dict)
    return row["structuredContent"]
