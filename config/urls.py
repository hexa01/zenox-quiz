from django.conf import settings
from django.contrib import admin
from django.core.exceptions import SuspiciousFileOperation
from django.http import Http404
from django.urls import include, path, re_path
from django.views.static import serve

admin.site.site_header = "Zenox Academy · Quiz admin"
admin.site.site_title = "Zenox Quiz admin"
admin.site.index_title = "Manage quizzes"


def media(request, path):
    """Uploaded pictures (event covers, partner logos), in every mode.

    They are a handful of small files, so the app serves them itself; nginx can
    take /media/ over later. A path that tries to leave the folder is a 404.
    """
    try:
        return serve(request, path, document_root=settings.MEDIA_ROOT)
    except (SuspiciousFileOperation, ValueError):
        raise Http404("No such file.")


urlpatterns = [
    path("admin/", admin.site.urls),
    re_path(r"^media/(?P<path>.*)$", media, name="media"),
    path("api/agent/", include("agent_content.urls")),
    path("", include("quiz.urls")),
]
