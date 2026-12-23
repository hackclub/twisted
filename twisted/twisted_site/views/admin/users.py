import json
import os
from dataclasses import dataclass

from django.contrib import messages
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.sessions.models import Session
from django.db import models as django_models
from django.db.models import Count, Exists, F, OuterRef, Q, Sum
from django.db.models.functions import Coalesce, Lower
from django.forms.models import model_to_dict
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse

from twisted_site.models import (
    PROJECT_SHIP_STATUSES,
    CurrencyLog,
    PathwayCurrencyLog,
    PathwayTimeSpent,
    Profile,
    ProfileStaffPermissions,
    Project,
    User,
    as_user,
    latest_ship_status,
    status_is_shipped,
)

from .admin import AdminView
from .listing import choice, paginate

USERS_PER_PAGE = 75
#: Ledger rows per page on the user detail page.
CURRENCY_LOGS_PER_PAGE = 25

USER_ROLE_FILTERS = {
    "all": "Any role",
    "staff": "Staff",
    "allowed": "Allowed",
    "not_allowed": "Not allowed",
}
USER_ELIGIBILITY_FILTERS = {
    "all": "Any eligibility",
    "eligible": "YSWS eligible",
    "ineligible": "Not YSWS eligible",
}
USER_ACTIVITY_FILTERS = {
    "all": "Any activity",
    "no_projects": "No projects",
    "has_projects": "Has projects",
    "has_journals": "Has journals",
    "has_shipped": "Has shipped",
}
#: Sort key -> (label, ordering). Ties fall back to the username.
USER_SORTS = {
    "username": ("Username (A-Z)", (Lower("profile__slack_username").asc(),)),
    "newest": ("Newest", (F("date_joined").desc(),)),
    "oldest": ("Oldest", (F("date_joined").asc(),)),
    "hours": ("Most hours", (F("minutes_logged").desc(),)),
    "projects": ("Most projects", (F("project_count").desc(),)),
    "twists": ("Most twists", (F("profile__twists").desc(),)),
    "last_login": ("Last login", (F("last_login").desc(nulls_last=True),)),
}

#: Permission fields a superuser may change through the admin UI. Derived from
#: the model so it stays in sync; anything else (e.g. `id`) is rejected.
STAFF_PERMISSION_FIELDS = frozenset(
    field.name
    for field in ProfileStaffPermissions._meta.get_fields()  # noqa: SLF001
    if isinstance(field, django_models.BooleanField)
)


@dataclass
class UserProjectStats:
    projects: int = 0
    shipped: int = 0
    minutes_logged: int = 0
    minutes_shipped: int = 0


def with_project_stats[UserT: AbstractBaseUser](users: list[UserT]) -> list[UserT]:
    """
    Set `user.project_stats` on each user with one query for all of them.

    This replaces `Profile.time_logged()` and friends in lists, which run several
    queries per project.
    """
    stats = {user.pk: UserProjectStats() for user in users}
    rows = (
        Project.objects.filter(user__in=stats.keys())
        .annotate(
            minutes=Sum("journals__reduced_minutes"),
            ship_status=latest_ship_status(),
        )
        .values_list("user_id", "minutes", "ship_status")
    )
    for user_id, minutes, ship_status in rows:
        user_stats = stats[user_id]
        user_stats.projects += 1
        user_stats.minutes_logged += minutes or 0
        if status_is_shipped(ship_status):
            user_stats.shipped += 1
            user_stats.minutes_shipped += minutes or 0
    for user in users:
        user.project_stats = stats[user.pk]  # pyright: ignore[reportAttributeAccessIssue]
    return users


# Create your views here.
class UsersView(AdminView):
    def get(self, request: HttpRequest) -> HttpResponse:
        if self.perms.view_users:
            self.allowed = True
        else:
            return HttpResponse("err")

        context = self.get_context_data(page="users")
        role_filter = choice(request, "role", USER_ROLE_FILTERS, "all")
        eligibility_filter = choice(request, "eligibility", USER_ELIGIBILITY_FILTERS, "all")
        activity_filter = choice(request, "activity", USER_ACTIVITY_FILTERS, "all")
        sort = choice(request, "sort", USER_SORTS, "username")
        search = request.GET.get("search", "").strip()

        users = User.objects.select_related("profile")
        if search != "":
            users = users.filter(
                Q(profile__slack_username__icontains=search)
                | Q(profile__slack_id__icontains=search)
                | Q(first_name__icontains=search)
                | Q(last_name__icontains=search),
            )
        if role_filter == "staff":
            users = users.filter(profile__is_staff=True)
        elif role_filter == "allowed":
            users = users.filter(profile__is_allowed=True)
        elif role_filter == "not_allowed":
            users = users.filter(profile__is_allowed=False)
        if eligibility_filter != "all":
            users = users.filter(profile__ysws_eligible=eligibility_filter == "eligible")
        if activity_filter == "no_projects":
            users = users.filter(projects__isnull=True)
        elif activity_filter == "has_projects":
            users = users.filter(Exists(Project.objects.filter(user=OuterRef("pk"))))
        elif activity_filter == "has_journals":
            users = users.filter(
                Exists(Project.objects.filter(user=OuterRef("pk"), journals__isnull=False)),
            )
        elif activity_filter == "has_shipped":
            shipped_projects = (
                Project.objects.filter(user=OuterRef("pk"))
                .annotate(ship_status=latest_ship_status())
                .filter(ship_status__isnull=False)
                .exclude(ship_status="requested_changes")
            )
            users = users.filter(Exists(shipped_projects))
        # Only the sort needs these; the cards use `with_project_stats` for their numbers.
        if sort == "hours":
            users = users.annotate(
                minutes_logged=Coalesce(Sum("projects__journals__reduced_minutes"), 0),
            )
        elif sort == "projects":
            users = users.annotate(project_count=Count("projects"))
        users = users.order_by(*USER_SORTS[sort][1], Lower("profile__slack_username"), "pk")

        page, query = paginate(request, users, USERS_PER_PAGE)
        context["users"] = page
        context["query"] = query
        context["search"] = search
        context["user_count"] = User.objects.count()
        context["filters"] = [
            ("role", role_filter, USER_ROLE_FILTERS),
            ("eligibility", eligibility_filter, USER_ELIGIBILITY_FILTERS),
            ("activity", activity_filter, USER_ACTIVITY_FILTERS),
            ("sort", sort, {key: label for key, (label, _) in USER_SORTS.items()}),
        ]
        _ = with_project_stats(list(page))
        return TemplateResponse(request, "admin/users.html", context)

    def post(self, request: HttpRequest) -> HttpResponse:
        if request.POST.get("action") == "logoutall":
            if self.perms.superuser:
                self.allowed = True
            else:
                return HttpResponse("err")

            session_count = Session.objects.count()
            _ = Session.objects.all().delete()
            if not isinstance(self.audit_log.additional_context, dict):
                self.audit_log.additional_context = {}

            self.audit_log.additional_context["action"] = "logoutall"
            self.audit_log.additional_context["sessions_deleted"] = session_count

        return redirect(self.request.path)


class UserDetailView(AdminView):
    def get(self, request: HttpRequest, user_id: int) -> HttpResponse:
        if self.perms.view_users:
            self.allowed = True
        else:
            return HttpResponse("err")

        context = self.get_context_data(page="users", subpage="detail")
        user = get_object_or_404(User, id=user_id)

        if not isinstance(self.audit_log.additional_context, dict):
            self.audit_log.additional_context = {}

        self.audit_log.additional_context["user_pfp__img"] = as_user(user).profile.slack_pfp_url
        self.audit_log.additional_context["user"] = as_user(user).profile.slack_username

        context["user"] = user
        projects = list(
            Project.objects.filter(user=user)
            .annotate(
                minutes=Coalesce(Sum("journals__reduced_minutes"), 0),
                ship_status=latest_ship_status(),
            )
            .order_by("-created_at"),
        )
        for project in projects:
            project.ship_status_display = PROJECT_SHIP_STATUSES.get(  # pyright: ignore[reportAttributeAccessIssue]
                project.ship_status,  # pyright: ignore[reportAttributeAccessIssue]
                project.ship_status,  # pyright: ignore[reportAttributeAccessIssue]
            )
        context["projects"] = projects
        context["referrals"] = (
            Profile.objects.filter(referred_by=as_user(user).profile)
            .select_related("user")
            .annotate(minutes=Coalesce(Sum("user__projects__journals__reduced_minutes"), 0))
            .order_by("slack_username")
        )
        staff_permissions = as_user(user).profile.staff_permissions
        context["staff_perms"] = (
            model_to_dict(staff_permissions) if staff_permissions is not None else None
        )

        profile = as_user(user).profile
        context["twist_history"], context["twist_history_query"] = paginate(
            request,
            CurrencyLog.objects.filter(profile=profile).order_by("-created_at", "-pk"),
            CURRENCY_LOGS_PER_PAGE,
            param="twists_page",
        )
        context["pathway_balances"] = (
            PathwayTimeSpent.objects.filter(user=user)
            .select_related("pathway")
            .order_by("-pathway__start")
        )
        context["golden_history"], context["golden_history_query"] = paginate(
            request,
            PathwayCurrencyLog.objects.filter(pathway_ts__user=user)
            .select_related("pathway_ts__pathway")
            .order_by("-created_at", "-pk"),
            CURRENCY_LOGS_PER_PAGE,
            param="golden_page",
        )

        context["login_maybe"] = os.environ.get("LOGIN_ENABLED") == "maybe"
        return TemplateResponse(request, "admin/user.html", context)

    def post(self, request: HttpRequest, user_id: int) -> HttpResponse | None:
        if self.perms.superuser:
            self.allowed = True
        else:
            return HttpResponse("err")

        user = get_object_or_404(User, id=user_id)

        if not isinstance(self.audit_log.additional_context, dict):
            self.audit_log.additional_context = {}

        self.audit_log.additional_context["user_pfp__img"] = as_user(user).profile.slack_pfp_url
        self.audit_log.additional_context["user"] = as_user(user).profile.slack_username

        if request.POST.get("action") == "toggle_is_allowed":
            prof = as_user(user).profile
            prof.is_allowed = not prof.is_allowed
            self.audit_log.additional_context["is_allowed"] = f"Set to {prof.is_allowed}"
            prof.save()
            resp = redirect(self.request.path)
            resp["HX-Trigger"] = json.dumps(
                {
                    "toast": {
                        "message": f"Set is_allowed to {prof.is_allowed}",
                        "variant": "success",
                    },
                },
            )
            return resp
        if request.POST.get("action") == "change_permissions":
            request_perms = as_user(request.user).profile.staff_permissions
            if request_perms is None or not request_perms.superuser:
                messages.error(request, "You are not allowed to change the permissions!")
                return redirect(self.request.path)
            key = request.POST.get("key", "")
            if key not in STAFF_PERMISSION_FIELDS:
                messages.error(request, f"Unknown permission '{key}'.")
                return redirect(f"{self.request.path}#adminperms")
            value = request.POST.get("value") == "True"
            target_profile = as_user(user).profile
            perms = target_profile.staff_permissions
            if perms is None:
                perms = ProfileStaffPermissions.objects.create()
                target_profile.staff_permissions = perms
                target_profile.save()
            setattr(perms, key, value)
            perms.save()
            self.audit_log.pii = True
            self.audit_log.additional_context["permission_changed"] = f"'{key}' set to '{value}'"
            messages.success(request, f"Set permission '{key}' to '{value}' successfully.")
            return redirect(f"{self.request.path}#adminperms")

        if request.POST.get("action") == "make_admin":
            profile = as_user(user).profile
            profile.is_staff = True
            if profile.staff_permissions is None:
                profile.staff_permissions = ProfileStaffPermissions.objects.create()
            self.audit_log.pii = True
            self.audit_log.additional_context["permission_changed"] = "Made user an admin"
            messages.success(request, f"Made @{as_user(user).profile.slack_username} an admin.")
            profile.save()

        if request.POST.get("action") == "remove_admin":
                    profile = as_user(user).profile
                    profile.is_staff = False
                    self.audit_log.pii = True
                    self.audit_log.additional_context["permission_changed"] = "Removed user from admin"
                    messages.success(
                        request,
                        f"Removed @{as_user(user).profile.slack_username} from admin.",
                    )
                    profile.save()

        if request.POST.get("action") == "change_leaderboard_ban":
            value = request.POST.get("leaderboard-ban-check") == "on"
            profile = as_user(user).profile
            profile.leaderboard_banned = value;
            self.audit_log.pii = True
            self.audit_log.additional_context["permission_changed"] = f"Change leaderboard ban to: {value}"
            messages.success(
                request,
                f"Change leaderboard ban to: {value}",
            )
            profile.save()

        return redirect(self.request.path)
