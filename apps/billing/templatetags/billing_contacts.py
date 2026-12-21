from django import template
from apps.billing.contact_book import lookup

register = template.Library()


@register.inclusion_tag("billing/contact_pick.html", takes_context=True)
def contact_pick(context, task, purpose, field=""):
    if not task:
        return {}
    try:
        pick = lookup(task, purpose, context["request"].user)
    except Exception:
        pick = {"reason": "Справочник временно недоступен. Проверьте адреса вручную."}
    return dict(
        policy=task.payment_schedule.policy,
        task=task,
        purpose=purpose,
        pick=pick,
        field=field,
    )
