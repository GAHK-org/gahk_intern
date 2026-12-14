"""/admin/postkasser: the group mailboxes, who may open them, and their passwords. Administrators only,
like the rest of /admin/ (residents/urls_admin.py)."""

from django.contrib import messages
from django.db.models import Prefetch
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_POST

from audit import trail
from core.clock import current_date
from residents.models import Residency, active_period
from residents.permissions import current_resident, role_required

from . import access, services, webmail_key
from .forms import AssignmentForm, MailboxForm
from .models import MailboxAssignment


def _key_status() -> dict[str, object]:
    row = webmail_key.last_seen()
    return {
        "webmail_key": row,
        "webmail_fingerprint": webmail_key.format_fingerprint(row.fingerprint) if row else "",
        "webmail_key_url": webmail_key.key_url(),
    }


@role_required("administrator")
def mailboxes(request: HttpRequest) -> HttpResponse:
    today = current_date()
    rows = access.managed().prefetch_related(
        "workgroups",
        Prefetch(
            "assignments",
            queryset=MailboxAssignment.objects.active_on(today).select_related("account"),
            to_attr="active_assignments",
        ),
    )
    return render(request, "siteadmin/mailboxes.html", {"mailboxes": rows, **_key_status()})


@role_required("administrator")
def refresh_key(request: HttpRequest) -> HttpResponseRedirect:
    """Fetch webmail's key now, past the cache. GET-safe: it only reads webmail and records what it saw."""
    try:
        webmail_key.current(refresh=True)
        messages.success(request, "Webmails nøgle er hentet.")
    except webmail_key.KeyUnavailable as exc:
        messages.error(request, str(exc))
    return redirect("siteadmin:mailboxes")


@role_required("administrator")
def mailbox_create(request: HttpRequest) -> HttpResponse:
    form = MailboxForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            mailbox = services.create(
                form.cleaned_data["address"], form.cleaned_data["name"], form.cleaned_data["workgroups"]
            )
        except services.MailboxError as exc:
            form.add_error("address", str(exc))
        else:
            messages.success(request, f"{mailbox.address} er oprettet. Generér en adgangskode til den.")
            return redirect("siteadmin:mailbox", pk=mailbox.pk)
    return render(request, "siteadmin/mailbox_form.html", {"form": form})


@role_required("administrator")
def mailbox_detail(request: HttpRequest, pk: int) -> HttpResponse:
    mailbox = get_object_or_404(access.managed(), pk=pk)
    form = MailboxForm(request.POST or None, instance=mailbox)
    if request.method == "POST" and form.is_valid():
        with trail.event("mailboxes.mailbox.updated", subject=mailbox, only_if_changed=True):
            form.save()
        messages.success(request, "Gemt.")
        return redirect("siteadmin:mailbox", pk=mailbox.pk)
    today = current_date()
    year, month = active_period()
    members = (
        Residency.objects.filter(year=year, month=month, workgroup__in=mailbox.workgroups.all())
        .select_related("resident", "workgroup")
        .order_by("workgroup__name", "resident__first_name")
    )
    assignments = mailbox.assignments.select_related("account", "granted_by").order_by("-starts_on")
    return render(
        request,
        "siteadmin/mailbox_detail.html",
        {
            "mailbox": mailbox,
            "form": form,
            "members": members,
            "assignments": [(a, a.ends_on is None or a.ends_on >= today) for a in assignments],
            "assignment_form": AssignmentForm(),
            **_key_status(),
        },
    )


@require_POST
@role_required("administrator")
def assignment_add(request: HttpRequest, pk: int) -> HttpResponseRedirect:
    mailbox = get_object_or_404(access.managed(), pk=pk)
    form = AssignmentForm(request.POST)
    if not form.is_valid():
        messages.error(
            request,
            "Personen blev ikke tilføjet: "
            + "; ".join(str(e) for errs in form.errors.values() for e in errs),
        )
        return redirect("siteadmin:mailbox", pk=pk)
    ends_on = form.cleaned_data["ends_on"]
    if ends_on is not None and ends_on < current_date():
        messages.error(request, "Sidste dag kan ikke ligge før i dag.")
        return redirect("siteadmin:mailbox", pk=pk)
    services.assign(
        mailbox,
        form.cleaned_data["account"],
        reason=form.cleaned_data["reason"],
        ends_on=ends_on,
        by=current_resident(request),
    )
    messages.success(request, f"{form.cleaned_data['account'].full_name} kan nu åbne {mailbox.address}.")
    return redirect("siteadmin:mailbox", pk=pk)


@require_POST
@role_required("administrator")
def assignment_end(request: HttpRequest, pk: int, assignment_pk: int) -> HttpResponseRedirect:
    mailbox = get_object_or_404(access.managed(), pk=pk)
    row = get_object_or_404(MailboxAssignment, pk=assignment_pk, mailbox=mailbox)
    services.end_assignment(row)
    messages.success(request, "Adgangen er afsluttet.")
    return redirect("siteadmin:mailbox", pk=pk)


@require_POST
@never_cache
@role_required("administrator")
@sensitive_variables("password")
def password_generate(request: HttpRequest, pk: int) -> HttpResponse:
    """The new password, on this response and nowhere else. A pending one is only replaced when the
    administrator says so: a reloaded POST must not silently swap the password they are typing in at
    the provider."""
    mailbox = get_object_or_404(access.managed(), pk=pk)
    if mailbox.has_pending_password and request.POST.get("replace") != "1":
        messages.error(
            request, "Der er allerede en ventende adgangskode. Sæt flueben i “Erstat” for at lave en ny."
        )
        return redirect("siteadmin:mailbox", pk=pk)
    password = services.generate_pending(mailbox, current_resident(request))
    response = render(request, "siteadmin/mailbox_password.html", {"mailbox": mailbox, "password": password})
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response


@require_POST
@role_required("administrator")
def password_confirm(request: HttpRequest, pk: int) -> HttpResponseRedirect:
    mailbox = get_object_or_404(access.managed(), pk=pk)
    try:
        result = services.confirm_pending(mailbox)
    except services.MailboxError as exc:
        messages.error(request, str(exc))
        return redirect("siteadmin:mailbox", pk=pk)
    if result.ok:
        messages.success(request, "Den nye adgangskode virker og er nu i brug. Den gamle er slettet.")
    else:
        messages.error(
            request, f"Den nye adgangskode virker ikke hos mailudbyderen, så intet er ændret: {result.error}"
        )
    return redirect("siteadmin:mailbox", pk=pk)


@require_POST
@role_required("administrator")
def password_discard(request: HttpRequest, pk: int) -> HttpResponseRedirect:
    mailbox = get_object_or_404(access.managed(), pk=pk)
    services.discard_pending(mailbox)
    messages.success(request, "Den ventende adgangskode er kasseret.")
    return redirect("siteadmin:mailbox", pk=pk)


@require_POST
@role_required("administrator")
def connection_check(request: HttpRequest, pk: int) -> HttpResponseRedirect:
    mailbox = get_object_or_404(access.managed(), pk=pk)
    try:
        result = services.check_connection(mailbox)
    except services.MailboxError as exc:
        messages.error(request, f"{mailbox.address}: {exc}")
    else:
        if result.ok:
            messages.success(request, f"{mailbox.address}: login virker.")
        else:
            messages.error(request, f"{mailbox.address}: login virker ikke: {result.error}")
    if request.POST.get("next") == "list":
        return redirect("siteadmin:mailboxes")
    return redirect("siteadmin:mailbox", pk=pk)
