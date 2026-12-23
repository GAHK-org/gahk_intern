"""The intranet + auth, at the root of intern.gahk.dk (config.urls). F-013/F-014."""

from django.contrib.auth import views as auth_views
from django.urls import include, path, reverse_lazy

from . import auth, views
from .forms import EmailAuthenticationForm, ResidentPasswordResetForm

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("regnskab/", include("regnskab.urls")),
    path("alumneliste/", views.directory, name="directory"),
    path("alumneliste/rows", views.directory_rows, name="directory_rows"),
    path("alumneliste/eksport", views.directory_export, name="directory_export"),
    path("alumneliste/naeste-maaned", views.next_month_list, name="next_month_list"),
    path("beboer/<int:pk>/rediger", views.edit_resident, name="edit_resident"),
    path("beboer/<int:pk>/profil", views.profile, name="resident_profile"),
    path("beboere/naevn", views.mention_lookup, name="mention_lookup"),
    path("beboer/min-profil/rediger", views.edit_profile, name="edit_profile"),
    path("stamtree/", views.stamtree, name="stamtree"),
    path("notifikationer/", include("notifications.urls")),
    path("den-hurtige/", include("den_hurtige.urls")),
    path("opslagstavle/", include("opslagstavle.urls")),
    path("begivenheder/", include("events.urls")),
    path("facilities/", include("facilities.urls")),
    path("reparationer/", include("reparationer.urls")),
    path("fotoalbum/", include("photo_album.urls")),
    path("gahkflix/", include("gahkflix.urls")),
    path("ak/", include("ak.urls")),
    path("koekkenvagter/", include("kitchen.urls")),
    path("oelkaelder/", include("oelkaelder.urls")),
    path("statistik/", include("stats.urls")),
    path("search/", include("search.urls")),
    path("vaerelsestjek/", include("rooms.urls_vaerelsestjek")),
    path("soegvaerelse/", include("rooms.urls_soegvaerelse")),
    path(
        "login",
        auth.LoginView.as_view(
            template_name="registration/login.html",
            authentication_form=EmailAuthenticationForm,
        ),
        name="login",
    ),
    path("logout", auth_views.LogoutView.as_view(), name="logout"),
    path(
        "password-change",
        auth.PasswordChangeView.as_view(
            template_name="registration/password_change.html",
            success_url=reverse_lazy("password_change_done"),
        ),
        name="password_change",
    ),
    path(
        "password-change/done",
        auth_views.PasswordChangeDoneView.as_view(
            template_name="registration/password_change_done.html",
        ),
        name="password_change_done",
    ),
    # Password reset (F-014) — links expire after 2h (PASSWORD_RESET_TIMEOUT)
    path(
        "password-reset",
        auth.PasswordResetView.as_view(
            form_class=ResidentPasswordResetForm,  # also reaches residents who never set a password
            template_name="registration/password_reset_form.html",
            email_template_name="registration/password_reset_email.html",
            subject_template_name="registration/password_reset_subject.txt",
            success_url=reverse_lazy("password_reset_done"),
        ),
        name="password_reset",
    ),
    path(
        "password-reset/done",
        auth_views.PasswordResetDoneView.as_view(template_name="registration/password_reset_done.html"),
        name="password_reset_done",
    ),
    path(
        "password-reset/<uidb64>/<token>/",
        auth.PasswordResetConfirmView.as_view(
            template_name="registration/password_reset_confirm.html",
            success_url=reverse_lazy("password_reset_complete"),
        ),
        name="password_reset_confirm",
    ),
    path(
        "password-reset/complete",
        auth_views.PasswordResetCompleteView.as_view(
            template_name="registration/password_reset_complete.html"
        ),
        name="password_reset_complete",
    ),
]
