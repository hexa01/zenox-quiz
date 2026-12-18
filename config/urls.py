from django.contrib import admin
from django.urls import include, path

admin.site.site_header = "Zenox Academy · Quiz admin"
admin.site.site_title = "Zenox Quiz admin"
admin.site.index_title = "Manage quizzes"

urlpatterns = [
    path("admin/", admin.site.urls),
    path("", include("quiz.urls")),
]
