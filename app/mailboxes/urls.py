"""/mail/: the group mailboxes a resident may open in webmail (mailboxes.views)."""

from django.urls import path

from . import views

app_name = "mailboxes"

urlpatterns = [
    path("", views.index, name="index"),
    path("<int:pk>/aabn", views.open_mailbox, name="open"),
]
