from dataclasses import dataclass
from datetime import date, timedelta

from django.db import transaction
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate
from django.http import HttpRequest, HttpResponse
from django.shortcuts import resolve_url
from django.template.response import TemplateResponse
from django.utils import timezone

from twisted_site.models import (
    PROJECT_SHIP_STATUSES,
    PROJECT_TYPE_CHOICES,
    Journal,
    Profile,
    Project,
    ProjectShip,
    ShopOrder,
    User,
    latest_ship_status,
    status_is_shipped,
)
from twisted_site.tasks import refresh_profile_countries

from .admin import AdminView

#: Decimal places for the hour values sent to the charts and shown on the page.
HOURS_PRECISION = 2


@dataclass
class AttentionItem:
    label: str
    count: int
    href: str


@dataclass
class StatTile:
    label: str
    value: int | float
    hint: str = ""


def daily_series(totals: dict[date, float], label: str = "Hours") -> list[list[object]]:
    """
    Chart rows for a per-day series, with a 0 for every day between the first and last.

    Without the gaps filled, a quiet week would be drawn as a straight line between its
    neighbours and the x-axis would not be to scale.
    """
    rows: list[list[object]] = [["Date", label]]
    if len(totals) == 0:
        return rows
    day = min(totals)
    last = max(totals)
    while day <= last:
        rows.append([day.isoformat(), round(totals.get(day, 0), HOURS_PRECISION)])
        day += timedelta(days=1)
    return rows


def breakdown(header: str, totals: dict[str, float]) -> list[list[object]]:
    """Chart rows for a pie or bar chart, largest first, with values rounded."""
    rows = sorted(totals.items(), key=lambda item: item[1], reverse=True)
    return [[header, "Value"], *([label, round(value, HOURS_PRECISION)] for label, value in rows)]

#: Most stale countries one dashboard load queues for a refresh, so a single visit cannot
#: set off a flood of HCA requests.
COUNTRY_REFRESH_BATCH = 50
#: How long a queued refresh may take before another dashboard load is allowed to retry it.
COUNTRY_REFRESH_CLAIM = timedelta(minutes=10)


def queue_stale_country_refreshes() -> list[int]:
    """
    Queue a background HCA lookup for journal authors whose cached country has expired.

    The dashboard never calls HCA itself: it charts the cached `Profile.country` and
    lets this refresh catch it up. Queued profiles are "claimed" by pushing their cache
    expiry forward a little, so reloading the dashboard does not queue them again.
    """
    now = timezone.now()
    stale_ids = list(
        Profile.objects.filter(user__projects__journals__isnull=False)
        .filter(Q(country_cached_until__isnull=True) | Q(country_cached_until__lte=now))
        .values_list("id", flat=True)
        .distinct()[:COUNTRY_REFRESH_BATCH],
    )
    if len(stale_ids) == 0:
        return []

    _ = Profile.objects.filter(id__in=stale_ids).update(
        country_cached_until=now + COUNTRY_REFRESH_CLAIM,
    )
    transaction.on_commit(lambda: refresh_profile_countries.enqueue(stale_ids))
    return stale_ids


class DashboardView(AdminView):
    allowed = True
    page = "dashboard"

    def get(self, request: HttpRequest) -> HttpResponse:
        context = self.get_context_data()
        context["quick_links"] = [
            link for link in context["sidebar_links"] if link.name != "dashboard"
        ]
        context["attention"] = self.attention_items()
        context["overview"] = self.overview_tiles()
        context.update(self.hours_charts())
        context.update(self.review_charts())

        _ = queue_stale_country_refreshes()

        return TemplateResponse(request, "admin/dashboard.html", context=context)

    def attention_items(self) -> list[AttentionItem]:
        """Queues the viewer can act on, limited to what their permissions let them open."""
        items: list[AttentionItem] = []
        if self.perms.manage_fulfillments:
            items.append(
                AttentionItem(
                    label="Orders to fulfill",
                    count=ShopOrder.objects.filter(status="pending").count(),
                    href=f"{resolve_url('admin.fulfillment')}?status=pending",
                ),
            )
        if self.perms.view_review:
            items.append(
                AttentionItem(
                    label="Ships awaiting review",
                    count=ProjectShip.objects.filter(status="pending").count(),
                    href=resolve_url("admin.review"),
                ),
            )
        if self.perms.superuser:
            items.append(
                AttentionItem(
                    label="Approved ships with no twists paid",
                    count=ProjectShip.objects.filter(status="approved", twists_awarded=0).count(),
                    href=resolve_url("admin.twist_backfill"),
                ),
            )
        return items

    def overview_tiles(self) -> list[StatTile]:
        twists_awarded = ProjectShip.objects.aggregate(total=Sum("twists_awarded"))["total"] or 0
        golden_spent = (
            ShopOrder.objects.exclude(status="rejected").aggregate(total=Sum("price_paid"))["total"]
            or 0
        )
        return [
            StatTile("Users", User.objects.count()),
            StatTile(
                "Active makers",
                User.objects.filter(projects__journals__isnull=False).distinct().count(),
                "users with at least one journal",
            ),
            StatTile("Projects", Project.objects.count()),
            StatTile("Ships", ProjectShip.objects.count()),
            StatTile("Twists awarded", twists_awarded, "for approved ship time"),
            StatTile("Golden twists spent", golden_spent, "on orders that were not rejected"),
        ]

    def hours_charts(self) -> dict[str, object]:
        hours_logged = 0.0
        logged_by_day: dict[date, float] = {}
        logged_project_type: dict[str, float] = {"Software": 0, "Hardware": 0}
        logged_region_hours: dict[str, float] = {}

        hours_shipped = 0.0
        shipped_by_day: dict[date, float] = {}
        shipped_project_type: dict[str, float] = {"Software": 0, "Hardware": 0}

        hours_approved = 0.0

        # One grouped query instead of several queries (and an HCA call) per journal.
        rows = (
            Journal.objects.annotate(
                day=TruncDate("created_at"),
                ship_status=latest_ship_status("project"),
            )
            .values("day", "project__project_type", "project__user__profile__country", "ship_status")
            .annotate(minutes=Sum("reduced_minutes"))
            .order_by("day")
        )
        for row in rows:
            hours = (row["minutes"] or 0) / 60
            day = row["day"]
            hours_logged += hours
            logged_by_day[day] = logged_by_day.get(day, 0) + hours

            project_type = row["project__project_type"]
            project_type_label = PROJECT_TYPE_CHOICES.get(project_type, project_type)
            logged_project_type[project_type_label] = (
                logged_project_type.get(project_type_label, 0) + hours
            )

            country = row["project__user__profile__country"] or "Unknown"
            logged_region_hours[country] = logged_region_hours.get(country, 0) + hours

            if row["ship_status"] == "approved":
                hours_approved += hours
            if status_is_shipped(row["ship_status"]):
                hours_shipped += hours
                shipped_by_day[day] = shipped_by_day.get(day, 0) + hours
                shipped_project_type[project_type_label] = (
                    shipped_project_type.get(project_type_label, 0) + hours
                )

        # Rendered with json_script in the template (escapes </script> etc.).
        return {
            "hours_logged": round(hours_logged, HOURS_PRECISION),
            "hours_logged_chart": daily_series(logged_by_day),
            "logged_project_type": breakdown("Type", logged_project_type),
            "logged_region_hours": breakdown("Country", logged_region_hours),
            "hours_shipped": round(hours_shipped, HOURS_PRECISION),
            "hours_approved": round(hours_approved, HOURS_PRECISION),
            "hours_shipped_chart": daily_series(shipped_by_day),
            "shipped_project_type": breakdown("Type", shipped_project_type),
        }

    def review_charts(self) -> dict[str, object]:
        status_counts = dict(
            ProjectShip.objects.values_list("status").annotate(count=Count("id")).order_by(),
        )
        submitted_by_day = dict(
            ProjectShip.objects.annotate(day=TruncDate("created_at"))
            .values_list("day")
            .annotate(count=Count("id"))
            .order_by(),
        )
        approved = status_counts.get("approved", 0)
        rejected = status_counts.get("rejected", 0)
        decided = approved + rejected
        return {
            "ship_count": sum(status_counts.values()),
            "ships_decided": decided,
            "approval_rate": round(100 * approved / decided) if decided > 0 else None,
            "ship_status_chart": breakdown(
                "Status",
                {
                    label: status_counts.get(status, 0)
                    for status, label in PROJECT_SHIP_STATUSES.items()
                },
            ),
            "ships_submitted_chart": daily_series(submitted_by_day, "Ships"),
        }
