from django.utils import timezone


def get_current_workshop(request):
    """Workshop.current(), looked up at most once per request (views share it)."""
    if not hasattr(request, "_current_workshop"):
        from .models import Workshop

        request._current_workshop = Workshop.current()
    return request._current_workshop


def server_time(request):
    """Server clock in ms, so countdowns don't depend on the student's device clock.

    Also provides `current_workshop` (may be None) for the nav, footer and titles.
    Skipped for admin and static paths, which don't use it.
    """
    context = {"server_now_ms": int(timezone.now().timestamp() * 1000)}
    if not request.path.startswith(("/admin/", "/static/")):
        context["current_workshop"] = get_current_workshop(request)
    return context
