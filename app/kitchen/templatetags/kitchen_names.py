"""A resident's name in the kitchen pages, linked to their kitchen page where the viewer may open it.

Køkkengruppen, administrators and Inspektionen (views.VIEW_ROLES) get the resident's overview page
(forecast, shifts, statement); anyone else gets a link only on their own name, to Min konto.
"""

from django import template
from django.urls import reverse
from django.utils.html import format_html

from residents.models import Resident
from residents.permissions import request_has_role

register = template.Library()


@register.simple_tag(takes_context=True)
def resident_link(context: template.Context, resident: Resident, label: str = "") -> str:
    from kitchen.views import VIEW_ROLES  # the views own who may see what; imported late to avoid a cycle

    request = context.get("request")
    name = label or resident.full_name
    if request is None:
        return format_html("{}", name)
    if not hasattr(request, "_kitchen_can_view_residents"):
        request._kitchen_can_view_residents = request_has_role(request, *VIEW_ROLES)
    if request._kitchen_can_view_residents:
        return format_html('<a href="{}">{}</a>', reverse("kitchen:resident", args=[resident.pk]), name)
    if resident.pk == getattr(request.user, "pk", None):
        return format_html('<a href="{}">{}</a>', reverse("kitchen:account"), name)
    return format_html("{}", name)
