"""Who may open which mailbox. The ONLY place that decides it: views, the menu and the tests ask here.

A person may open a mailbox when
  * a workgroup the mailbox is linked to is their workgroup on the active month's list
    (residents.active_period, so access follows the list when the month changes), or
  * an administrator has assigned them the mailbox and the assignment holds today.
Excluded addresses (MAIL_EXCLUDED_ADDRESSES) are never openable, whatever the rows say.

When the access stack (#498–#503) lands, these two functions become "the list's embedsgrupper +
access.Grant" and nothing outside this module changes.
"""

from django.conf import settings
from django.db.models import Q, QuerySet

from core.clock import current_date
from residents.models import Residency, active_period

from .models import Mailbox, MailboxAssignment


def is_excluded(address: str) -> bool:
    return address.strip().lower() in settings.MAIL_EXCLUDED_ADDRESSES


def managed() -> QuerySet[Mailbox]:
    """Every mailbox this feature may touch: all rows but the excluded addresses."""
    return Mailbox.objects.exclude(address__in=settings.MAIL_EXCLUDED_ADDRESSES)


def openable(account: object) -> QuerySet[Mailbox]:
    """The mailboxes `account` may open today, by address."""
    pk = getattr(account, "pk", None)
    if pk is None or not getattr(account, "is_authenticated", False):
        return Mailbox.objects.none()
    year, month = active_period()
    workgroup = Residency.objects.filter(
        resident_id=pk, year=year, month=month, workgroup__isnull=False
    ).values("workgroup_id")
    assigned = MailboxAssignment.objects.active_on(current_date()).filter(account_id=pk).values("mailbox_id")
    return managed().filter(Q(workgroups__in=workgroup) | Q(pk__in=assigned)).distinct().order_by("address")


def may_open(account: object, mailbox: Mailbox) -> bool:
    return openable(account).filter(pk=mailbox.pk).exists()
