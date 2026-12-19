from operator import attrgetter

from django.db.models import Count, F, Max, Q, Sum
from django.db.models.functions import Coalesce
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse

from twisted_site.models import (
    PROJECT_SHIP_STATUSES,
    PROJECT_TYPE_CHOICES,
    Journal,
    Project,
    ProjectShip,
    as_user,
    latest_ship_status,
)

from .admin import AdminView
from .listing import choice, paginate

PROJECTS_PER_PAGE = 50

PROJECT_TYPE_FILTERS = {"all": "All types", **PROJECT_TYPE_CHOICES}
PROJECT_STATUS_FILTERS = {
    "all": "Any status",
    "never": "Never shipped",
    **PROJECT_SHIP_STATUSES,
}
PROJECT_JOURNAL_FILTERS = {
    "all": "Any journals",
    "with": "Has journals",
    "without": "No journals",
}
#: Sort key -> (label, ordering). Ties fall back to the newest project first.
PROJECT_SORTS = {
    "newest": ("Newest", (F("created_at").desc(),)),
    "oldest": ("Oldest", (F("created_at").asc(),)),
    "activity": ("Latest journal", (F("last_journal_at").desc(nulls_last=True),)),
    "hours": ("Most hours", (F("minutes").desc(),)),
    "journals": ("Most journals", (F("journal_count").desc(),)),
    "name": ("Name (A-Z)", (F("project_name").asc(),)),
    "owner": ("Owner (A-Z)", (F("user__profile__slack_username").asc(),)),
}


class ProjectsView(AdminView):
    page = "projects"

    def get(self, request: HttpRequest) -> HttpResponse:
        if self.perms.view_projects:
            self.allowed = True
        else:
            return HttpResponse("err")

        context = self.get_context_data()
        type_filter = choice(request, "type", PROJECT_TYPE_FILTERS, "all")
        status_filter = choice(request, "status", PROJECT_STATUS_FILTERS, "all")
        journal_filter = choice(request, "journals", PROJECT_JOURNAL_FILTERS, "all")
        sort = choice(request, "sort", PROJECT_SORTS, "newest")
        search = request.GET.get("search", "").strip()

        projects = Project.objects.select_related("user__profile").annotate(
            minutes=Coalesce(Sum("journals__reduced_minutes"), 0),
            journal_count=Count("journals"),
            last_journal_at=Max("journals__created_at"),
            ship_status=latest_ship_status(),
        )
        if search != "":
            projects = projects.filter(
                Q(project_name__icontains=search)
                | Q(user__profile__slack_username__icontains=search)
                | Q(user__profile__slack_id__icontains=search),
            )
        if type_filter != "all":
            projects = projects.filter(project_type=type_filter)
        if status_filter == "never":
            projects = projects.filter(ship_status__isnull=True)
        elif status_filter != "all":
            projects = projects.filter(ship_status=status_filter)
        if journal_filter == "with":
            projects = projects.filter(journal_count__gt=0)
        elif journal_filter == "without":
            projects = projects.filter(journal_count=0)
        projects = projects.order_by(*PROJECT_SORTS[sort][1], "-created_at", "-pk")

        page, query = paginate(request, projects, PROJECTS_PER_PAGE)
        for project in page:
            project.ship_status_display = PROJECT_SHIP_STATUSES.get(  # pyright: ignore[reportAttributeAccessIssue]
                project.ship_status,  # pyright: ignore[reportAttributeAccessIssue]
                "Never shipped",
            )
            project.project_type_display = PROJECT_TYPE_CHOICES.get(  # pyright: ignore[reportAttributeAccessIssue]
                project.project_type,
                project.project_type,
            )

        context["projects"] = page
        context["query"] = query
        context["search"] = search
        context["project_count"] = Project.objects.count()
        context["filters"] = [
            ("type", type_filter, PROJECT_TYPE_FILTERS),
            ("status", status_filter, PROJECT_STATUS_FILTERS),
            ("journals", journal_filter, PROJECT_JOURNAL_FILTERS),
            ("sort", sort, {key: label for key, (label, _) in PROJECT_SORTS.items()}),
        ]
        return TemplateResponse(request, "admin/projects.html", context)


class ProjectDetailView(AdminView):
    def get(self, request: HttpRequest, project_id: int) -> HttpResponse:
        if self.perms.view_projects:
            self.allowed = True
        else:
            return HttpResponse("err")

        context = self.get_context_data(page="projects", subpage="detail")
        project = get_object_or_404(Project, id=project_id)

        if not isinstance(self.audit_log.additional_context, dict):
            self.audit_log.additional_context = {}

        self.audit_log.additional_context["project"] = project.project_name
        self.audit_log.additional_context["project_owner"] = as_user(project.user).profile.slack_username

        context["project"] = project
        context["can_manage_journals"] = self.perms.manage_journals

        journals = list(Journal.objects.filter(project=project))
        ships = list(ProjectShip.objects.filter(project=project))
        context["journal_count"] = len(journals)
        context["minutes_logged"] = sum(journal.reduced_minutes for journal in journals)
        context["latest_ship"] = max(ships, key=attrgetter("created_at"), default=None)

        activity = [
            *({"kind": "journal", "item": journal} for journal in journals),
            *({"kind": "ship", "item": ship} for ship in ships),
        ]
        activity.sort(key=lambda entry: entry["item"].created_at, reverse=True)  # pyrefly: ignore[implicit-any-lambda]
        context["activity"] = activity

        return TemplateResponse(request, "admin/project.html", context)
