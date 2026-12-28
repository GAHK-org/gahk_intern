from django.urls import path

from . import views

app_name = "kitchen"

urlpatterns = [
    path("", views.market, name="market"),
    path("raekker", views.sheet_rows, name="sheet_rows"),
    path("historik", views.history, name="history"),
    path("konto", views.account, name="account"),
    path("rules", views.rules, name="rules"),
    path("vagt/<int:pk>", views.shift_detail, name="shift"),
    path("vagt/<int:pk>/tilmeld", views.enroll, name="enroll"),
    path("vagt/<int:pk>/aflys", views.disable, name="disable"),
    path("vagt/<int:pk>/genaabn", views.enable, name="enable"),
    path("vagt/<int:pk>/points", views.set_points, name="set_points"),
    path("vagt/<int:pk>/add", views.admin_add, name="admin_add"),
    path("tildeling/<int:pk>/afmeld", views.unenroll, name="unenroll"),
    path("tildeling/<int:pk>/saelg", views.sell, name="sell"),
    path("tildeling/<int:pk>/annuller-salg", views.cancel_sale, name="cancel_sale"),
    path("tildeling/<int:pk>/koeb", views.buy, name="buy"),
    path("tildeling/<int:pk>/udeblevet", views.mark_absent, name="mark_absent"),
    path("tildeling/<int:pk>/withdraw-absence", views.withdraw_absence, name="withdraw_absence"),
    path("tildeling/<int:pk>/remove", views.admin_remove, name="admin_remove"),
    path("admin", views.admin_overview, name="admin"),
    path("oversigt", views.dashboard, name="dashboard"),
    path("oversigt/fraflyttede", views.moved_out, name="moved_out"),
    path("oversigt/beboer/<int:pk>", views.resident_overview, name="resident"),
]
