from datetime import date, timedelta
from typing import override

from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from twisted_site.models import (
    Journal,
    Pathway,
    PathwayTimeSpent,
    Profile,
    ProfileStaffPermissions,
    Project,
    ProjectShip,
)
from twisted_site.views.admin.dashboard import breakdown, daily_series


class DashboardSeriesTests(SimpleTestCase):
    def test_daily_series_fills_missing_days_with_zero(self) -> None:
        rows = daily_series({date(2026, 1, 1): 1.0, date(2026, 1, 4): 2.0})

        self.assertEqual(
            rows,
            [
                ["Date", "Hours"],
                ["2026-01-01", 1.0],
                ["2026-01-02", 0],
                ["2026-01-03", 0],
                ["2026-01-04", 2.0],
            ],
        )

    def test_daily_series_rounds_and_handles_empty(self) -> None:
        self.assertEqual(daily_series({}), [["Date", "Hours"]])
        self.assertEqual(daily_series({date(2026, 1, 1): 10 / 3})[1], ["2026-01-01", 3.33])

    def test_breakdown_sorts_largest_first(self) -> None:
        rows = breakdown("Country", {"A": 1.0, "B": 3.0, "C": 2.0})

        self.assertEqual([row[0] for row in rows[1:]], ["B", "C", "A"])


def _make_project(
    username: str,
    name: str,
    *,
    project_type: str = "software",
    minutes: int = 0,
    ship_status: str | None = None,
) -> Project:
    user = User.objects.filter(username=username).first()
    if user is None:
        user = User.objects.create_user(username=username)
        _ = Profile.objects.create(user=user, slack_username=username, slack_id=f"U{username.upper()}")
    project = Project.objects.create(
        user=user,
        project_name=name,
        project_description="x",
        project_type=project_type,
    )
    if minutes > 0:
        _ = Journal.objects.create(
            project=project,
            type="hackatime",
            content="x",
            minutes_worked=minutes,
            reduced_minutes=minutes,
        )
    if ship_status is not None:
        _ = ProjectShip.objects.create(project=project, status=ship_status)
    return project


class AdminListTestCase(TestCase):
    permissions: ProfileStaffPermissions  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        self.staff = User.objects.create_user(username="list-staff")
        self.permissions = ProfileStaffPermissions.objects.create(
            view_users=True,
            view_projects=True,
        )
        _ = Profile.objects.create(
            user=self.staff,
            slack_username="list-staff",
            is_staff=True,
            staff_permissions=self.permissions,
        )
        self.client = Client()
        self.client.force_login(self.staff)

    def names(self, url_name: str, **params: str) -> list[str]:
        response = self.client.get(reverse(url_name), params)
        self.assertEqual(response.status_code, 200)
        if url_name == "admin.projects":
            return [project.project_name for project in response.context["projects"]]
        return [user.username for user in response.context["users"]]

    def count_queries(self, url: str) -> int:
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return len(queries)


class AdminProjectsListTests(AdminListTestCase):
    def test_requires_view_projects_permission(self) -> None:
        self.permissions.view_projects = False
        self.permissions.save(update_fields=("view_projects",))

        response = self.client.get(reverse("admin.projects"))

        self.assertRedirects(response, reverse("admin.dash"))

    def test_sidebar_links_to_projects_with_permission(self) -> None:
        response = self.client.get(reverse("admin.dash"))

        self.assertIn("projects", [link.name for link in response.context["sidebar_links"]])

    def test_search_matches_name_owner_and_slack_id(self) -> None:
        _ = _make_project("alice", "Robot arm")
        _ = _make_project("bob", "Weather app")

        self.assertEqual(self.names("admin.projects", search="robot"), ["Robot arm"])
        self.assertEqual(self.names("admin.projects", search="bob"), ["Weather app"])
        self.assertEqual(self.names("admin.projects", search="UALICE"), ["Robot arm"])

    def test_filters_by_type_status_and_journals(self) -> None:
        _ = _make_project("a", "Hardware approved", project_type="hardware", minutes=30, ship_status="approved")
        _ = _make_project("b", "Software pending", minutes=30, ship_status="pending")
        _ = _make_project("c", "Never shipped")

        self.assertEqual(self.names("admin.projects", type="hardware"), ["Hardware approved"])
        self.assertEqual(self.names("admin.projects", status="pending"), ["Software pending"])
        self.assertEqual(self.names("admin.projects", status="never"), ["Never shipped"])
        self.assertEqual(self.names("admin.projects", journals="without"), ["Never shipped"])
        self.assertEqual(
            sorted(self.names("admin.projects", journals="with")),
            ["Hardware approved", "Software pending"],
        )

    def test_status_filter_uses_latest_ship(self) -> None:
        project = _make_project("a", "Reshipped", ship_status="requested_changes")
        _ = ProjectShip.objects.create(project=project, status="approved")

        self.assertEqual(self.names("admin.projects", status="approved"), ["Reshipped"])
        self.assertEqual(self.names("admin.projects", status="requested_changes"), [])

    def test_sorts(self) -> None:
        _ = _make_project("zed", "Beta", minutes=10)
        _ = _make_project("amy", "Alpha", minutes=90)
        _ = _make_project("kim", "Gamma", minutes=30)

        self.assertEqual(self.names("admin.projects"), ["Gamma", "Alpha", "Beta"])
        self.assertEqual(self.names("admin.projects", sort="oldest"), ["Beta", "Alpha", "Gamma"])
        self.assertEqual(self.names("admin.projects", sort="hours"), ["Alpha", "Gamma", "Beta"])
        self.assertEqual(self.names("admin.projects", sort="name"), ["Alpha", "Beta", "Gamma"])
        self.assertEqual(self.names("admin.projects", sort="owner"), ["Alpha", "Gamma", "Beta"])

    def test_unknown_filter_values_fall_back_to_defaults(self) -> None:
        _ = _make_project("a", "Only")

        response = self.client.get(
            reverse("admin.projects"),
            {"type": "spaceship", "status": "x", "sort": "-pk"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual([p.project_name for p in response.context["projects"]], ["Only"])

    def test_pagination_keeps_filters(self) -> None:
        for index in range(51):
            _ = _make_project("bulk", f"Bulk {index:02}")

        response = self.client.get(reverse("admin.projects"), {"search": "bulk", "sort": "name"})

        self.assertEqual(len(response.context["projects"]), 50)
        self.assertContains(response, "?search=bulk&amp;sort=name&page=2")
        page_two = self.client.get(
            reverse("admin.projects"),
            {"search": "bulk", "sort": "name", "page": "2"},
        )
        self.assertEqual([p.project_name for p in page_two.context["projects"]], ["Bulk 50"])

    def test_query_count_does_not_grow_with_projects(self) -> None:
        for index in range(2):
            _ = _make_project(f"few-{index}", f"Few {index}", minutes=30, ship_status="pending")
        few = self.count_queries(reverse("admin.projects"))
        for index in range(10):
            _ = _make_project(f"many-{index}", f"Many {index}", minutes=30, ship_status="pending")

        self.assertEqual(self.count_queries(reverse("admin.projects")), few)


class AdminUsersListTests(AdminListTestCase):
    def test_role_and_eligibility_filters(self) -> None:
        allowed = User.objects.create_user(username="allowed")
        _ = Profile.objects.create(user=allowed, slack_username="allowed", is_allowed=True, ysws_eligible=True)
        blocked = User.objects.create_user(username="blocked")
        _ = Profile.objects.create(user=blocked, slack_username="blocked")

        self.assertEqual(self.names("admin.users", role="staff"), ["list-staff"])
        self.assertEqual(self.names("admin.users", role="allowed"), ["allowed"])
        self.assertEqual(self.names("admin.users", role="not_allowed"), ["blocked", "list-staff"])
        self.assertEqual(self.names("admin.users", eligibility="eligible"), ["allowed"])

    def test_activity_filters(self) -> None:
        _ = _make_project("builder", "Draft")
        _ = _make_project("journaler", "Logged", minutes=30)
        _ = _make_project("shipper", "Shipped", minutes=30, ship_status="pending")
        _ = _make_project("bounced", "Bounced", minutes=30, ship_status="requested_changes")

        self.assertEqual(self.names("admin.users", activity="no_projects"), ["list-staff"])
        self.assertEqual(
            self.names("admin.users", activity="has_projects"),
            ["bounced", "builder", "journaler", "shipper"],
        )
        self.assertEqual(
            self.names("admin.users", activity="has_journals"),
            ["bounced", "journaler", "shipper"],
        )
        self.assertEqual(self.names("admin.users", activity="has_shipped"), ["shipper"])

    def test_sorts(self) -> None:
        _ = _make_project("light", "One", minutes=10)
        _ = _make_project("heavy", "Two", minutes=300)
        _ = _make_project("heavy", "Three")
        light = User.objects.get(username="light")
        light.date_joined = timezone.now() - timedelta(days=5)
        light.save(update_fields=("date_joined",))
        Profile.objects.filter(user=light).update(twists=500)

        self.assertEqual(self.names("admin.users"), ["heavy", "light", "list-staff"])
        self.assertEqual(self.names("admin.users", sort="hours")[:2], ["heavy", "light"])
        self.assertEqual(self.names("admin.users", sort="projects")[0], "heavy")
        self.assertEqual(self.names("admin.users", sort="twists")[0], "light")
        self.assertEqual(self.names("admin.users", sort="oldest")[0], "light")

    def test_search_still_filters_and_combines_with_filters(self) -> None:
        _ = _make_project("search-me", "Thing", minutes=30)
        other = User.objects.create_user(username="search-other")
        _ = Profile.objects.create(user=other, slack_username="search-other")

        self.assertEqual(self.names("admin.users", search="search"), ["search-me", "search-other"])
        self.assertEqual(
            self.names("admin.users", search="search", activity="has_journals"),
            ["search-me"],
        )

    def test_query_count_is_constant_for_every_sort(self) -> None:
        for index in range(2):
            _ = _make_project(f"few-{index}", f"Few {index}", minutes=30, ship_status="pending")
        sorts = ("username", "hours", "projects", "twists", "last_login")
        few = {sort: self.count_queries(f"{reverse('admin.users')}?sort={sort}") for sort in sorts}
        for index in range(10):
            _ = _make_project(f"many-{index}", f"Many {index}", minutes=30, ship_status="pending")

        for sort in sorts:
            self.assertEqual(self.count_queries(f"{reverse('admin.users')}?sort={sort}"), few[sort])


class AdminUserTwistsTests(AdminListTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.maker = User.objects.create_user(username="maker")
        self.profile = Profile.objects.create(user=self.maker, slack_username="maker")
        self.url = reverse("admin.users.detail", kwargs={"user_id": self.maker.pk})

    def test_shows_balance_and_twist_history_newest_first(self) -> None:
        self.profile.add_currency(100, "Approved time on Robot")
        self.profile.remove_currency(130, "Adjusted payout for Robot", allow_negative=True)

        response = self.client.get(self.url)

        self.assertContains(response, "-30 twists")
        notes = [log.note for log in response.context["twist_history"]]
        self.assertEqual(notes, ["Adjusted payout for Robot", "Approved time on Robot"])
        self.assertContains(response, "in debt after a clawback")

    def test_shows_golden_twist_balances_and_history(self) -> None:
        now = timezone.now()
        pathway = Pathway.objects.create(name="Hardware Week", start=now, end=now + timedelta(days=7))
        _ = PathwayTimeSpent.objects.create(pathway=pathway, user=self.maker, unlocked=True)
        pathway.add_currency(self.profile, 40, "Deposited twists")

        response = self.client.get(self.url)

        balances = list(response.context["pathway_balances"])
        self.assertEqual([(b.pathway.name, b.golden_twists) for b in balances], [("Hardware Week", 40)])
        self.assertEqual([log.note for log in response.context["golden_history"]], ["Deposited twists"])
        self.assertContains(response, "Golden twists: Hardware Week")

    def test_history_pages_independently(self) -> None:
        for index in range(26):
            self.profile.add_currency(1, f"Grant {index:02}")

        response = self.client.get(self.url, {"twists_page": "2"})

        self.assertEqual([log.note for log in response.context["twist_history"]], ["Grant 00"])
        self.assertContains(response, "?twists_page=1#twists")

    def test_query_count_does_not_grow_with_history(self) -> None:
        self.profile.add_currency(1, "first")
        with CaptureQueriesContext(connection) as few:
            _ = self.client.get(self.url)
        for _index in range(10):
            self.profile.add_currency(1, "more")
        with CaptureQueriesContext(connection) as many:
            _ = self.client.get(self.url)

        self.assertEqual(len(many), len(few))
