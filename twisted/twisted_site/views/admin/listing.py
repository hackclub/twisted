"""Shared helpers for admin list pages with search, filters, sorting and pagination."""

from collections.abc import Container

from django.core.paginator import Page, Paginator
from django.db.models import QuerySet
from django.http import HttpRequest


def choice(request: HttpRequest, key: str, choices: Container[str], default: str) -> str:
    """Read `key` from the query string, falling back to `default` if it is not a known choice."""
    value = request.GET.get(key, default)
    return value if value in choices else default


def paginate[ModelT](  # pyrefly: ignore[explicit-any]
    request: HttpRequest,
    queryset: QuerySet[ModelT],  # pyright: ignore[reportInvalidTypeArguments]
    per_page: int,
    param: str = "page",
) -> tuple[Page, str]:  # pyright: ignore[reportMissingTypeArgument]
    """
    Return the requested page and the current query string without `param`.

    The query string lets pagination links keep the active search, filters and sort, and
    lets several paginated lists share one page.
    """
    page = Paginator(queryset, per_page).get_page(request.GET.get(param))
    params = request.GET.copy()
    _ = params.pop(param, None)
    return page, params.urlencode()
