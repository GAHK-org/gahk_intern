"""Group mailboxes (indstillingen@, regnskab@, …) that residents open in webmail without ever
knowing the password. Who may open one is decided in mailboxes.access and nowhere else.

The mailboxes stay at the mail provider (one.com). intern holds each one's password, encrypted
(mailboxes.secrets), and hands it to webmail inside a single-use sealed token (mailboxes.token).
"""

import datetime

from django.conf import settings
from django.db import models
from django.db.models import Q


class Mailbox(models.Model):
    address = models.EmailField(unique=True)  # always lowercase (save)
    # The sender name of the mailbox's identity in webmail, e.g. "Indstillingen – GAHK".
    name = models.CharField(max_length=100)
    # Members of these workgroups in the active month's list may open it. May be empty: some
    # addresses belong to no workgroup and are given to people one by one (MailboxAssignment).
    workgroups = models.ManyToManyField("core.Workgroup", blank=True, related_name="+")

    # Fernet tokens (mailboxes.secrets). Never shown after generation, never logged, redacted in the
    # audit trail and absent from the Django admin.
    password_encrypted = models.TextField(blank=True)
    # A new password the administrator has generated but not yet confirmed works at the provider.
    # The current one stays in use until it is (mailboxes.services).
    pending_password_encrypted = models.TextField(blank=True)
    pending_since = models.DateTimeField(null=True, blank=True)
    pending_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    # The last IMAP login intern tried with the current password ("Tjek forbindelse", "Bekræft").
    last_check_at = models.DateTimeField(null=True, blank=True)
    last_check_ok = models.BooleanField(null=True, blank=True)
    last_check_error = models.CharField(max_length=300, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["address"]
        verbose_name = "postkasse"
        verbose_name_plural = "postkasser"

    def __str__(self) -> str:
        return self.address

    def save(self, *args: object, **kwargs: object) -> None:
        self.address = self.address.strip().lower()
        super().save(*args, **kwargs)  # type: ignore[arg-type]

    @property
    def has_password(self) -> bool:
        return bool(self.password_encrypted)

    @property
    def has_pending_password(self) -> bool:
        return bool(self.pending_password_encrypted)


class MailboxAssignmentQuerySet(models.QuerySet["MailboxAssignment"]):
    # The same shape as access.Grant's (#500), so moving these onto grants later is a mapping.
    def active_on(self, day: datetime.date) -> "MailboxAssignmentQuerySet":
        return self.during(day, day)

    def active(self) -> "MailboxAssignmentQuerySet":
        from core.clock import current_date

        return self.active_on(current_date())

    def during(self, first: datetime.date, last: datetime.date) -> "MailboxAssignmentQuerySet":
        """The assignments that hold on at least one day from `first` through `last`."""
        return self.filter(Q(ends_on__isnull=True) | Q(ends_on__gte=first), starts_on__lte=last)


class MailboxAssignment(models.Model):
    """One person given one mailbox by an administrator, from a first day through an optional last."""

    mailbox = models.ForeignKey(Mailbox, on_delete=models.CASCADE, related_name="assignments")
    account = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    reason = models.CharField(max_length=200)
    starts_on = models.DateField()
    # The last day it holds; none: until it is ended.
    ends_on = models.DateField(null=True, blank=True)
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    objects = MailboxAssignmentQuerySet.as_manager()

    class Meta:
        ordering = ["starts_on", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=Q(ends_on__isnull=True) | Q(ends_on__gte=models.F("starts_on")),
                name="mailbox_assignment_ends_after_it_starts",
            )
        ]

    def __str__(self) -> str:
        return f"{self.mailbox_id}: {self.account_id} ({self.starts_on}–{self.ends_on or ''})"


class WebmailKey(models.Model):
    """The webmail public key intern last saw. One row. A different key alarms the administrators
    (mailboxes.webmail_key): webmail makes a new one only when its volume is lost or replaced."""

    public_key = models.CharField(max_length=64)  # base64url, 32 raw bytes
    fingerprint = models.CharField(max_length=64)
    first_seen_at = models.DateTimeField()
    last_seen_at = models.DateTimeField()

    class Meta:
        verbose_name = "webmail-nøgle"
        verbose_name_plural = "webmail-nøgle"

    def __str__(self) -> str:
        return self.fingerprint[:16]
