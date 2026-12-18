"""Dedicated OneReply pages. No OAuth value in an HTTP target or Location."""
import base64
import hashlib
from html import escape
from urllib.parse import urlencode

# Constant script bytes. Never interpolate a parameter into executable text.
_SEND = """location.replace(document.body.dataset.target + '#' + document.body.dataset.payload);"""
_RECEIVE = """(() => {
  const raw = location.hash.slice(1);
  history.replaceState(null, '', location.pathname);
  if (!raw || raw.length > 2048) return;
  const f = document.forms[0];
  const keys = new Set(f.dataset.fields.split(' '));
  for (const [name, value] of new URLSearchParams(raw)) {
    if (!keys.delete(name) || !value) return;
    const input = document.createElement('input');
    input.type = 'hidden';
    input.name = name;
    input.value = value;
    f.appendChild(input);
  }
  const callback = f.dataset.fields.includes('error');
  if (callback ? keys.size === 1 && (keys.has('code') || keys.has('error')) : !keys.size) {
    f.action = location.pathname;
    f.submit();
  }
})();"""


def _page(script, attributes="", form=""):
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    return (
        '<!doctype html><html lang="ru"><meta charset="utf-8">'
        "<title>Переход</title><body"
        + attributes
        + ">"
        + form
        + "<p>Если переход не состоялся, вернитесь в карточку. Не повторяйте проверку.</p>"
        + "<script>"
        + script
        + "</script></body></html>",
        {
            "Content-Security-Policy": (
                "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
                "form-action 'self'; script-src 'sha256-" + digest + "'"
            ),
            "Cache-Control": "no-store, private",
            "Referrer-Policy": "strict-origin",
            "X-Content-Type-Options": "nosniff",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )


def depart(target, fields):
    # Target comes only from the validated rule or its exact registered callback.
    return _page(
        _SEND,
        f' data-target="{escape(target)}" data-payload="{escape(urlencode(fields))}"',
    )


def arrive(*, csrf=None):
    if csrf is None:
        keys = "client_id response_type scope state redirect_uri resource code_challenge code_challenge_method"
        hidden = ""
    else:
        keys = "state iss code error"
        hidden = (
            f'<input type="hidden" name="csrfmiddlewaretoken" value="{escape(csrf)}">'
        )
    return _page(
        _RECEIVE,
        form=f'<form method="post" autocomplete="off" data-fields="{keys}">{hidden}</form>',
    )
