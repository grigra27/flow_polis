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
    return {
        "contacts": [r for r in rows if r["record"]][:6],
        "total": len(rows),
        "link": path + f"?{kind}={pk}",
        "back": back if back.startswith(path + "?") or back == path else "",
    }
