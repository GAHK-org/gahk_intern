"""Public-site admin (F-002), mounted at /admin/ (legacy URL). Django's own admin is at /django-admin/."""

from django.urls import path

from access.api import Feature, in_feature
from audit import views as audit_views
from core import views_admin as mail_admin
from notifications import views_admin as notifications_admin
from photo_album import views_admin as photo_album_admin

from . import views_admin

app_name = "siteadmin"

urlpatterns = [
    path("", views_admin.home, name="home"),
    path("worker-jobs", views_admin.worker_jobs, name="worker_jobs"),
    # Before the job page, whose <task_id> would take "live" too.
    path("worker-jobs/live", views_admin.worker_jobs_live, name="worker_jobs_live"),
    path("worker-jobs/<str:task_id>", views_admin.worker_job_detail, name="worker_job_detail"),
    path("mails", mail_admin.mails, name="mails"),
    path("mails/live", mail_admin.mails_live, name="mails_live"),
    path("mails/<int:pk>", mail_admin.mail_detail, name="mail_detail"),
    path("mails/<int:pk>/send-again", mail_admin.mail_send_again, name="mail_send_again"),
    path("fotoalbum", photo_album_admin.photo_album_dashboard, name="photo_album"),
    path("fotoalbum/datering", photo_album_admin.photo_album_dates, name="photo_album_dates"),
    path("fotoalbum/liste/<slug:kind>", photo_album_admin.photo_album_list, name="photo_album_list"),
    path("fotoalbum/liste/<slug:kind>/retry", photo_album_admin.photo_album_retry, name="photo_album_retry"),
    path("fotoalbum/maal-lager", photo_album_admin.photo_album_measure, name="photo_album_measure"),
    path("roles", views_admin.roles, name="roles"),
    path("notifikationer", notifications_admin.notifications, name="notifications"),
    path(
        "notifikationer/enhed/<int:pk>/annuller",
        notifications_admin.cancel_device,
        name="notification_device_cancel",
    ),
    path("adminadgang", views_admin.admin_access_view, name="admin_access"),
    path("audit", audit_views.audit_trail, name="audit"),
    # An administrator looking at the site as the kitchen must still be able to end it: the views
    # check the real administrator role themselves.
    path("preview", in_feature(Feature.ACCOUNT, views_admin.preview), name="preview"),
    path("preview/set", in_feature(Feature.ACCOUNT, views_admin.preview_set), name="preview_set"),
    # DEBUG-only, for whoever is trying the site locally.
    path("dev-clock/set", in_feature(Feature.ACCOUNT, views_admin.dev_clock_set), name="dev_clock_set"),
]
