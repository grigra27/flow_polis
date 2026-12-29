from urllib.parse import urlencode

from django import template
from django.urls import reverse
from ..directory import directory

register = template.Library()


@register.inclusion_tag("address_book/linked.html", takes_context=True)
def book_links(context, kind, pk):
    request = context["request"]
    rows = directory(**{kind: pk})
    path = reverse("address_book:index")
    back = request.GET.get("book", "")
    # The manager's home branch need not be the branch of the deal.
    rules = (
        {"purpose": "forward", "manager": pk}
        if kind == "manager"
        else {f"filter_{kind}": pk}
    )
    return {
        "contacts": [r for r in rows if r["record"]][:6],
        "total": len(rows),
        "link": path + f"?{kind}={pk}",
        "rules_link": path + "?" + urlencode({"tab": "route", **rules}),
        "back": back if back.startswith(path + "?") or back == path else "",
    }
