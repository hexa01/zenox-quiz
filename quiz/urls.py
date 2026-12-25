from django.contrib.auth.views import LogoutView
from django.urls import path

from . import reset_views, views

urlpatterns = [
    path("", views.home, name="home"),
    path("signup/", views.signup, name="signup"),
    path("login/", views.EmailLoginView.as_view(), name="login"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("password-reset/", reset_views.password_reset, name="password_reset"),
    path("leaderboard/", views.overall_leaderboard, name="overall_leaderboard"),
    path("events/", views.events, name="events"),
    path("events/<slug:slug>/", views.event_detail, name="event_detail"),
    path("workshops/", views.workshops, name="workshops"),
    path("w/<slug:slug>/", views.workshop_detail, name="workshop_detail"),
    path("w/<slug:slug>/leaderboard/", views.workshop_leaderboard, name="workshop_leaderboard"),
    # One address: the QR code opens it (GET, with ?c=<code>), the button posts to it.
    path("check-in/<slug:slug>/", views.checkin, name="checkin_scan"),
    path("check-in/<slug:slug>/", views.checkin, name="checkin"),
    path("quiz/<int:pk>/", views.quiz_detail, name="quiz_detail"),
    path("quiz/<int:pk>/enter/", views.quiz_enter, name="quiz_enter"),
    path("quiz/<int:pk>/start/", views.quiz_start, name="quiz_start"),
    path("quiz/<int:pk>/take/", views.quiz_take, name="quiz_take"),
    path("quiz/<int:pk>/save/", views.quiz_save, name="quiz_save"),
    path("quiz/<int:pk>/submit/", views.quiz_submit, name="quiz_submit"),
    path("quiz/<int:pk>/review/", views.quiz_review, name="quiz_review"),
    path("quiz/<int:pk>/leaderboard/", views.quiz_leaderboard, name="quiz_leaderboard"),
    path("manage/quiz/<int:pk>/import/", views.import_questions, name="import_questions"),
]
