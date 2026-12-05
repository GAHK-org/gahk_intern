from django.contrib import admin

from core.admin import ReadOnlyAdmin

from .models import Mailbox, MailboxAssignment, WebmailKey


@admin.register(Mailbox)
class MailboxAdmin(ReadOnlyAdmin):
    """To read. Mailboxes are managed on /admin/postkasser, where every change is audited and a
    password is shown once. The password fields are absent here (`exclude`), encrypted or not."""

    list_display = ("address", "name", "last_check_at", "last_check_ok")
    search_fields = ("address", "name")
    exclude = ("password_encrypted", "pending_password_encrypted")


@admin.register(MailboxAssignment)
class MailboxAssignmentAdmin(ReadOnlyAdmin):
    list_display = ("mailbox", "account", "starts_on", "ends_on", "reason")
    list_filter = ("mailbox",)


@admin.register(WebmailKey)
class WebmailKeyAdmin(ReadOnlyAdmin):
    list_display = ("fingerprint", "first_seen_at", "last_seen_at")
