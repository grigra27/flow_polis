from datetime import datetime

from django import template
from django.template.loader import render_to_string
from apps.accounts.context_processors import can_manage_digital_employees
from apps.billing.observer.activity import MSK, report

register = template.Library()


@register.simple_tag(takes_context=True)
def billy_activity(context):
    request = context.get("request")
    if not request or not can_manage_digital_employees(request.user):
        return ""
    return render_to_string("billing/observer/activity.html", report(datetime.now(MSK)))
