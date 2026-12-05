"""/mail/: the mailboxes the logged-in person may open, and the hand-off to webmail."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_POST

from residents.permissions import current_resident

from . import access, services, webmail_key

# What webmail sends people back with (webmail/plugins/gahk_token): ?webmail=<code>.
WEBMAIL_MESSAGES = {
    "fejl": (
        "error",
        "Webmail kunne ikke åbne login-billetten. Den var måske udløbet eller brugt. Prøv igen.",
    ),
    "login": ("error", "Mailudbyderen afviste login. Bed en administrator om at tjekke postkassen."),
    "server": (
        "error",
        "intern og webmail er sat op med forskellige mailservere. Sig det til en administrator.",
    ),
    "udloebet": ("info", "Din webmail-session er udløbet. Åbn postkassen igen herfra."),
    "ud": ("info", "Du er logget ud af webmail."),
}


@login_required
def index(request: HttpRequest) -> HttpResponse:
    code = request.GET.get("webmail", "")
    if code in WEBMAIL_MESSAGES:
        level, text = WEBMAIL_MESSAGES[code]
        if code == "fejl":
            # The token may have been sealed to a key webmail no longer has: fetch it again next time.
            webmail_key.forget()
        messages.add_message(request, messages.ERROR if level == "error" else messages.INFO, text)
        return redirect("mailboxes:index")
    return render(
        request,
        "mailboxes/index.html",
        {"mailboxes": access.openable_with_reasons(current_resident(request))},
    )


@require_POST
@login_required
@sensitive_variables("handoff")
def open_mailbox(request: HttpRequest, pk: int) -> HttpResponse:
    mailbox = get_object_or_404(access.managed(), pk=pk)
    if not access.may_open(current_resident(request), mailbox):
        raise PermissionDenied
    try:
        handoff = services.open_webmail(mailbox, current_resident(request))
    except services.MailboxError as exc:
        messages.error(request, str(exc))
        return redirect("mailboxes:index")
    response = render(request, "mailboxes/handoff.html", {"handoff": handoff, "mailbox": mailbox})
    # The token is in the page: never cached, never in a Referer.
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response
