from typing import cast, override

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse

from twisted_site.models import AuditLog, Profile, ProfileStaffPermissions, Project, ProjectShip


class TwistBackfillTests(TestCase):
    admin: User  # pyright: ignore[reportUninitializedInstanceVariable]
    maker: Profile  # pyright: ignore[reportUninitializedInstanceVariable]
    ship: ProjectShip  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        self.admin = User.objects.create_user(username="root")
        _ = Profile.objects.create(
            user=self.admin,
            is_staff=True,
            slack_username="root",
            staff_permissions=ProfileStaffPermissions.objects.create(superuser=True),
        )
        maker_user = User.objects.create_user(username="maker")
        self.maker = Profile.objects.create(user=maker_user)
        project = Project.objects.create(
            user=maker_user,
            project_name="Backfilled",
            project_description="x",
            project_type="software",
        )
        self.ship = ProjectShip.objects.create(project=project, status="approved")
        self.client = Client()
        self.client.force_login(self.admin)

    def url(self) -> str:
        return reverse("admin.twist_backfill")

    def pay(self, hours: str, ship: ProjectShip | None = None) -> None:
        target = self.ship if ship is None else ship
        _ = self.client.post(self.url(), {"ship": target.pk, "approved_hours": hours})

    def balance(self) -> int:
        self.maker.refresh_from_db()
        return cast("int", self.maker.twists)  # pyrefly: ignore[redundant-cast]

    def test_superuser_sees_unpaid_approved_ships_and_sidebar_link(self) -> None:
        pending = ProjectShip.objects.create(project=self.ship.project)

        response = self.client.get(self.url())

        self.assertEqual(response.status_code, 200)
        ships = list(response.context["ships"])
        self.assertEqual(ships, [self.ship])
        self.assertNotIn(pending, ships)
        self.assertIn("twist_backfill", [link.name for link in response.context["sidebar_links"]])

    def test_non_superuser_staff_is_denied_and_has_no_link(self) -> None:
        staff = User.objects.create_user(username="staff")
        _ = Profile.objects.create(
            user=staff,
            is_staff=True,
            staff_permissions=ProfileStaffPermissions.objects.create(
                view_review=True,
                manage_review=True,
            ),
        )
        self.client.force_login(staff)

        self.assertRedirects(self.client.get(self.url()), reverse("admin.dash"))
        response = self.client.post(self.url(), {"ship": self.ship.pk, "approved_hours": "2"})
        self.assertRedirects(response, reverse("admin.dash"), fetch_redirect_response=False)
        self.assertEqual(self.balance(), 0)

        dashboard = self.client.get(reverse("admin.dash"))
        self.assertNotIn(
            "twist_backfill",
            [link.name for link in dashboard.context["sidebar_links"]],
        )

    def test_paying_hours_credits_fifty_twists_per_hour_and_audits(self) -> None:
        self.pay("2.5")

        self.assertEqual(self.balance(), 125)
        self.ship.refresh_from_db()
        self.assertEqual(self.ship.twists_awarded, 125)
        log = self.maker.currency_logs.get()
        self.assertIn("manual backfill by @root", log.note)
        audit = AuditLog.objects.filter(post=True).latest("id")
        context = cast("dict[str, object]", audit.additional_context)
        self.assertEqual(context["ship"], self.ship.pk)
        self.assertEqual(context["delta"], 125)

    def test_repeating_or_correcting_only_applies_the_difference(self) -> None:
        self.pay("2")
        self.pay("2")
        self.assertEqual(self.balance(), 100)

        self.pay("1")
        self.assertEqual(self.balance(), 50)
        self.assertEqual(self.maker.currency_logs.count(), 2)

    def test_paid_ships_leave_the_unpaid_list(self) -> None:
        self.pay("1")

        unpaid = self.client.get(self.url())
        paid = self.client.get(f"{self.url()}?filter=paid")

        self.assertEqual(list(unpaid.context["ships"]), [])
        self.assertEqual(list(paid.context["ships"]), [self.ship])

    def test_rejects_invalid_hours_and_unapproved_ships(self) -> None:
        for hours in ("", "abc", "-1", "1001", "NaN", "Infinity"):
            with self.subTest(hours=hours):
                self.pay(hours)
                self.assertEqual(self.balance(), 0)

        pending = ProjectShip.objects.create(project=self.ship.project)
        self.pay("3", ship=pending)
        self.assertEqual(self.balance(), 0)
        pending.refresh_from_db()
        self.assertEqual(pending.twists_awarded, 0)
