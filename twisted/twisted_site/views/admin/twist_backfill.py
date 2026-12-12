from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import cast

from django.contrib import messages
from django.db.models import Sum
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render

from twisted_site.models import TWISTS_PER_HOUR, ProjectShip, as_user

from .admin import AdminView

BACKFILL_FILTERS = ("unpaid", "paid", "all")

#: Ari caps program-vouched time at 1000h per person; anything above is a typo.
MAX_BACKFILL_HOURS = Decimal(1000)


def _parse_hours(raw: str) -> Decimal | None:
    try:
        hours = Decimal(raw.strip())
    except InvalidOperation:
        return None
    if not hours.is_finite() or hours < 0 or hours > MAX_BACKFILL_HOURS:
        return None
    return hours


class TwistBackfillView(AdminView):
    """Superuser-only tool to pay twists for ships approved before automatic payouts existed."""

    page = "twist_backfill"

    def get(self, request: HttpRequest) -> HttpResponse:
        if self.perms.superuser:
            self.allowed = True
        else:
            return HttpResponse("err")

        status_filter = request.GET.get("filter", "unpaid")
        if status_filter not in BACKFILL_FILTERS:
            status_filter = "unpaid"

        ships = (
            ProjectShip.objects.filter(status="approved")
            .select_related("project__user__profile")
            .annotate(journaled_minutes=Sum("project__journals__reduced_minutes"))
            .order_by("created_at")
        )
        if status_filter == "unpaid":
            ships = ships.filter(twists_awarded=0)
        elif status_filter == "paid":
            ships = ships.exclude(twists_awarded=0)

        context = self.get_context_data()
        context["ships"] = ships
        context["status_filter"] = status_filter
        context["unpaid_count"] = ProjectShip.objects.filter(
            status="approved",
            twists_awarded=0,
        ).count()
        context["twists_per_hour"] = TWISTS_PER_HOUR
        return render(request, "admin/twist_backfill.html", context=context)

    def post(self, request: HttpRequest) -> HttpResponse:
        if self.perms.superuser:
            self.allowed = True
        else:
            return HttpResponse("err")

        redirect_to = f"{request.path}?filter={request.GET.get('filter', 'unpaid')}"

        try:
            ship = ProjectShip.objects.select_related("project").get(
                pk=int(request.POST.get("ship", "")),
            )
        except (ValueError, ProjectShip.DoesNotExist):
            messages.error(request, "Select a valid ship.")
            return redirect(redirect_to)

        if ship.status != "approved":
            messages.error(request, f"Ship #{ship.pk} is not approved, so it can't be paid.")
            return redirect(redirect_to)

        hours = _parse_hours(request.POST.get("approved_hours", ""))
        if hours is None:
            messages.error(
                request,
                f"Approved hours must be a number between 0 and {MAX_BACKFILL_HOURS}.",
            )
            return redirect(redirect_to)

        approved_seconds = int((hours * 3600).to_integral_value(rounding=ROUND_HALF_UP))
        admin_name = as_user(request.user).profile.slack_username or as_user(request.user).username
        previous = cast("int", ship.twists_awarded)
        delta = ship.settle_twists(approved_seconds, source=f"manual backfill by @{admin_name}")

        if not isinstance(self.audit_log.additional_context, dict):
            self.audit_log.additional_context = {}
        self.audit_log.additional_context.update(
            {
                "action": "twist_backfill",
                "ship": ship.pk,
                "approved_seconds": approved_seconds,
                "previous_twists_awarded": previous,
                "twists_awarded": ship.twists_awarded,
                "delta": delta,
            },
        )

        if delta == 0:
            messages.info(
                request,
                f"Ship #{ship.pk} already has {ship.twists_awarded} twists for that time; nothing changed.",
            )
        else:
            messages.success(
                request,
                f"Ship #{ship.pk} ({ship.project.project_name}) now pays "
                f"{ship.twists_awarded} twists ({delta:+d}).",
            )
        return redirect(redirect_to)
