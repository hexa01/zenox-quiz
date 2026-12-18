from django import template

from ..models import display_tenths

register = template.Library()


@register.filter
def duration(ms):
    """1234567 -> '20m 34.6s'"""
    try:
        # Rounded first, so 59.96s reads "1m 00.0s", not "60.0s". The leaderboards
        # rank on this same number: equal on screen means equal rank.
        tenths = display_tenths(ms)
    except (TypeError, ValueError):
        return ""
    minutes, rest = divmod(tenths, 600)
    if minutes:
        return f"{minutes}m {rest / 10:04.1f}s"
    return f"{rest / 10:.1f}s"


@register.filter
def display_name(user):
    return user.first_name or user.username.split("@")[0]
