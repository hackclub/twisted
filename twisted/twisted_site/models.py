from datetime import timedelta
from typing import Any, Protocol, cast, override

from django.contrib.auth import get_user_model
from django.contrib.auth.base_user import AbstractBaseUser
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.db.models import OuterRef, QuerySet, Subquery, Sum, TextField
from django.utils import timezone
from requests import RequestException

from . import hackatime, hca

User = get_user_model()

#: Template context dictionaries mix value types by design (mirroring
#: `django.shortcuts.render`), so they are typed loosely.
TemplateContext = dict[str, Any]  # pyrefly: ignore[explicit-any]


class UploadedFile(models.Model):
    uploaded_by = models.ForeignKey(User, on_delete=models.PROTECT)
    link = models.CharField(max_length=500)
    cdn_response = models.JSONField()
    uploaded_thru = models.CharField(max_length=500)
    filesize = models.IntegerField()

    @override
    def __str__(self) -> str:
        cdn_response = cast("dict[str, str]", self.cdn_response)
        filename = cdn_response.get("name", "upload")
        return f"{filename} uploaded by {as_user(self.uploaded_by).profile.slack_username}"


#: How long a profile's HCA country lookup is trusted before it is fetched again.
COUNTRY_CACHE_TTL = timedelta(hours=3)


# Create your models here.
class Profile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    verification_status = models.CharField(max_length=64, blank=True, default="")
    ysws_eligible = models.BooleanField(default=False)
    slack_id = models.CharField(max_length=64, blank=True, default="")
    slack_username = models.CharField(max_length=64, blank=True, default="")
    slack_pfp_url = models.CharField(max_length=200, blank=True, default="")

    hackatime_access_token = models.CharField(max_length=2000, blank=True, default="")
    hackatime_state = models.CharField(max_length=100, blank=True, default="")

    hca_access_token = models.CharField(max_length=2000, blank=True, default="")

    is_allowed = models.BooleanField(default=False)
    is_staff = models.BooleanField(default=False)
    staff_permissions = models.OneToOneField(
        "twisted_site.ProfileStaffPermissions",
        on_delete=models.PROTECT,
        default=None,
        null=True,
    )

    twists = models.IntegerField(default=0)

    referred_by = models.ForeignKey(
        "twisted_site.Profile",
        on_delete=models.PROTECT,
        null=True,
        default=None,
        related_name="referrals",
    )
    my_referral_code = models.CharField(max_length=200, blank=True, default="")

    country = models.CharField(max_length=100, default="", blank=True)
    country_cached_until = models.DateTimeField(null=True, default=None)

    region = models.ForeignKey(
        "twisted_site.ShopRegion",
        on_delete=models.PROTECT,
        null=True,
        default=None,
    )

    leaderboard_banned = models.BooleanField(default=False)
    leaderboard_opted = models.BooleanField(default=True)

    @override
    def __str__(self) -> str:
        return as_user(self.user).username

    def get_country(self) -> str:
        if self.country_cached_until is not None and self.country_cached_until > timezone.now():
            return self.country  # ty: ignore[unsound-return-statement]
        return self.refresh_country()

    def refresh_country(self) -> str:
        """Fetch the country from Hack Club Identity and cache it for COUNTRY_CACHE_TTL."""
        try:
            user_data = hca.get_user_data(self.hca_access_token)
            country = (
                user_data.primary_address.country
                if user_data.primary_address is not None
                else "Unknown"
            )
        except (RequestException, KeyError, ValueError, TypeError):
            country = "Unknown"

        self.country = country
        self.country_cached_until = timezone.now() + COUNTRY_CACHE_TTL
        self.save(update_fields=("country", "country_cached_until"))

        return country

    def shipped_projects(self) -> list["Project"]:
        return [project for project in as_user(self.user).projects.all() if project.is_shipped()]

    def time_logged(self) -> int:
        time_logged = 0
        for project in as_user(self.user).projects.all():
            time_logged += project.time_logged()
        return time_logged

    def time_shipped(self) -> int:
        time_shipped = 0
        for project in self.shipped_projects():
            time_shipped += project.time_logged()
        return time_shipped

    @transaction.atomic
    def add_currency(self, amount: int, note: str) -> None:
        if amount < 0:
            err = "Amount is negative!"
            raise ValueError(err)
        CurrencyLog.objects.create(profile=self, old_balance=self.twists, difference=amount, note=note)
        self.twists += amount
        self.save()

    @transaction.atomic
    def remove_currency(self, amount: int, note: str, *, allow_negative: bool = False) -> None:
        """
        Deduct twists from the balance.

        `allow_negative` is for clawbacks (e.g. a reverted review payout): the maker may
        already have spent the twists, so the balance is allowed to go into debt rather
        than silently forgiving the difference.
        """
        if amount < 0:
            err = "Amount is negative!"
            raise ValueError(err)

        if not allow_negative and self.twists < amount:
            err = "Insufficient balance!"
            raise ValueError(err)

        CurrencyLog.objects.create(profile=self, old_balance=self.twists, difference=-amount, note=note)
        self.twists -= amount
        self.save()


class CurrencyLog(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    profile = models.ForeignKey(Profile, on_delete=models.PROTECT, related_name="currency_logs")

    old_balance = models.IntegerField()
    difference = models.IntegerField()

    note = models.CharField(max_length=999)

    def __str__(self) -> str:
        """Get string for the object."""
        return f"@{self.profile.username}: {self.old_balance} + {self.difference}"


class ProfileStaffPermissions(models.Model):
    superuser = models.BooleanField(default=False)

    view_users = models.BooleanField(default=False)

    view_projects = models.BooleanField(default=False)
    manage_journals = models.BooleanField(default=False)

    view_pathways = models.BooleanField(default=False)
    manage_pathways = models.BooleanField(default=False)

    manage_fulfillments = models.BooleanField(default=False)

    manage_shop = models.BooleanField(default=False)

    view_review = models.BooleanField(default=False)
    manage_review = models.BooleanField(default=False)

    manage_announcements = models.BooleanField(default=False)

    view_auditlogs = models.BooleanField(default=False)

    @override
    def __str__(self) -> str:
        return f"Staff permissions (superuser={self.superuser})"


PROJECT_TYPE_CHOICES = {"software": "Software", "hardware": "Hardware"}

#: Field limits for Project, shared by the model, the client settings form and the ARI
#: webhook validator so the three can never drift apart.
PROJECT_NAME_MAX_LENGTH = 50
PROJECT_DESCRIPTION_MAX_LENGTH = 2000
PROJECT_URL_MAX_LENGTH = 200
PROJECT_SCREENSHOT_URL_MAX_LENGTH = 500

#: Twists earned per hour of journaled project time. Flat for now; a future
#: complexity multiplier (40-60/hour) can replace this constant with a per-project rate.
TWISTS_PER_HOUR = 50


class Project(models.Model):
    id: int  # pyright: ignore[reportUninitializedInstanceVariable]
    user = models.ForeignKey(User, on_delete=models.PROTECT, related_name="projects")

    project_name = models.CharField(max_length=PROJECT_NAME_MAX_LENGTH)
    project_description = models.TextField(max_length=PROJECT_DESCRIPTION_MAX_LENGTH)

    project_type = models.CharField(choices=PROJECT_TYPE_CHOICES, max_length=100)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    hackatime_project_names = models.JSONField(default=list, blank=True)
    repo_url = models.CharField(max_length=PROJECT_URL_MAX_LENGTH, blank=True, default="")
    playable_url = models.CharField(max_length=PROJECT_URL_MAX_LENGTH, blank=True, default="")
    screenshot_url = models.CharField(
        max_length=PROJECT_SCREENSHOT_URL_MAX_LENGTH,
        blank=True,
        default="",
    )

    @override
    def __str__(self) -> str:
        return cast("str", self.project_name)  # pyrefly: ignore[redundant-cast]

    def get_hackatime_projects(self) -> list[hackatime.HackatimeProject]:
        names = cast("list[str]", self.hackatime_project_names)
        if len(names) == 0:
            return []
        projects = hackatime.projects(as_user(self.user).profile.hackatime_access_token)
        return [project for project in projects if project.name in names]

    def time_logged(self, *, include_all_minutes: bool = False) -> int:
        minutes = 0
        for journal in self.journals.all():  # ty:ignore[unresolved-attribute] # pyright: ignore[reportAttributeAccessIssue] # pyrefly: ignore[missing-attribute]
            if include_all_minutes:
                # django-orm-lens-disable-next-line DOL007
                minutes += cast("int", journal.minutes_worked)
            else:
                minutes += cast("int", journal.reduced_minutes)
        return minutes

    def hackatime_logged(self, *, include_all_minutes: bool = False) -> int:
        minutes = 0
        for journal in self.journals.all():  # ty:ignore[unresolved-attribute] # pyright: ignore[reportAttributeAccessIssue] # pyrefly: ignore[missing-attribute]
            if journal.type != "hackatime":
                continue
            if include_all_minutes:
                # django-orm-lens-disable-next-line DOL007
                minutes += cast("int", journal.minutes_worked)
            else:
                minutes += cast("int", journal.reduced_minutes)
        return minutes

    def time_spent(self) -> int:
        total_seconds = sum(project.total_seconds for project in self.get_hackatime_projects())
        return total_seconds // 60

    def hackatime_time_unjournaled(self) -> int:
        return self.time_spent() - self.hackatime_logged(include_all_minutes=True)

    def latest_ship(self) -> "ProjectShip | None":
        ship = self.ships.order_by("-created_at").first()  # ty:ignore[unresolved-attribute] # pyright: ignore[reportAttributeAccessIssue] # pyrefly: ignore[missing-attribute]
        return cast("ProjectShip | None", ship)

    def is_shipped(self) -> bool:
        latest_ship = self.latest_ship()
        if latest_ship is None:
            return False
        return status_is_shipped(cast("str", latest_ship.status))

    def demo_url_required(self) -> bool:
        """Software ships need a demo URL; hardware projects may not have anything to link."""
        return cast("bool", self.project_type != "hardware")  # pyrefly: ignore[redundant-cast]

    def missing_demo_url(self) -> bool:
        return self.demo_url_required() and self.playable_url == ""

    def is_approved(self) -> bool:
        latest_ship = self.latest_ship()
        if latest_ship is None:
            return False
        return cast("bool", latest_ship.status == "approved")  # pyrefly: ignore[redundant-cast]


JOURNAL_TYPES = {
    "hackatime": "Hackatime",
    "lookout": "Lookout",
    "untracked": "Untracked",
}


class Journal(models.Model):
    id: int  # pyright: ignore[reportUninitializedInstanceVariable]
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="journals")
    type = models.CharField(max_length=100, choices=JOURNAL_TYPES)

    content = TextField()

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    minutes_worked = models.IntegerField(validators=[MinValueValidator(0)])
    reduced_minutes = models.IntegerField(validators=[MinValueValidator(0)])

    @override
    def __str__(self) -> str:
        return f"{self.reduced_minutes} mins on {self.project}"


PROJECT_SHIP_STATUSES = {
    "pending": "Awaiting review",
    "requested_changes": "Changes Requested",
    "rejected": "Rejected",
    "approved": "Approved",
}


class ProjectShip(models.Model):
    id: int  # pyright: ignore[reportUninitializedInstanceVariable]
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="ships")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    status = models.CharField(default="pending", choices=PROJECT_SHIP_STATUSES, max_length=200)

    note_to_maker = models.TextField(blank=True, default="")
    audit_note = models.TextField(blank=True, default="")
    technical_features = models.CharField(blank=True, default="", max_length=255)
    deflation_reason = models.CharField(blank=True, default="", max_length=255)

    final_status = models.CharField(
        default="pending",
        choices=PROJECT_SHIP_STATUSES,
        max_length=200,
    )
    final_note_to_maker = models.TextField(blank=True, default="")
    final_audit_note = models.TextField(blank=True, default="")

    #: Twists currently credited to the maker for this ship's approved time.
    twists_awarded = models.IntegerField(default=0)

    @override
    def __str__(self) -> str:
        return f"Ship created at {self.created_at} ({self.get_status_display()})"  # ty:ignore[unresolved-attribute] # pyright: ignore[reportAttributeAccessIssue]

    @transaction.atomic
    def settle_twists(self, approved_seconds: int, *, source: str = "") -> int:
        """
        Bring this ship's twist payout in line with `approved_seconds` of approved time.

        Credits (or claws back) only the difference from what was already awarded, so
        repeated deliveries never double-pay. Pass 0 to undo a payout. `source` is
        appended to the currency log note.
        Returns the change applied to the maker's balance.
        """
        ship = ProjectShip.objects.select_for_update().get(pk=self.pk)
        profile = Profile.objects.select_for_update().get(user=self.project.user)

        target = approved_seconds * TWISTS_PER_HOUR // 3600
        awarded = cast("int", ship.twists_awarded)
        delta = target - awarded
        project_name = self.project.project_name
        suffix = f" [{source}]" if source != "" else ""
        if delta > 0:
            profile.add_currency(
                delta,
                f"Approved time on {project_name} (ship #{self.pk}, {approved_seconds // 60} min){suffix}",
            )
        elif delta < 0:
            profile.remove_currency(
                -delta,
                f"Adjusted payout for {project_name} (ship #{self.pk}){suffix}",
                allow_negative=True,
            )

        if delta != 0:
            ship.twists_awarded = target
            ship.save(update_fields=("twists_awarded", "updated_at"))
        self.twists_awarded = target
        return delta


def latest_ship_status(project_ref: str = "pk") -> Subquery:
    """
    Subquery for the status of a project's latest ship (NULL when it was never shipped).

    `project_ref` names the project in the outer query, e.g. "pk" on a Project
    queryset or "project" on a Journal queryset.
    """
    return Subquery(
        ProjectShip.objects.filter(project=OuterRef(project_ref))
        .order_by("-created_at")
        .values("status")[:1],
    )


def status_is_shipped(latest_status: str | None) -> bool:
    """Mirror `Project.is_shipped` for a status loaded by `latest_ship_status`."""
    return latest_status is not None and latest_status != "requested_changes"


class Pathway(models.Model):
    id: int  # pyright: ignore[reportUninitializedInstanceVariable]
    name = models.CharField(max_length=200)
    min_mins = models.IntegerField(default=300)
    start = models.DateTimeField()
    end = models.DateTimeField()

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @override
    def __str__(self) -> str:
        return cast("str", self.name)  # pyrefly: ignore[redundant-cast]

    def get_unspent_mins(self, user: AbstractBaseUser) -> float:
        total_spent = as_user(user).profile.time_logged()
        spent_on_pathways = (
            PathwayTimeSpent.objects.filter(user=user).aggregate(total=Sum("minutes"))["total"] or 0
        )
        return total_spent - spent_on_pathways

    def ended(self) -> bool:
        return timezone.now() > self.end

    def didnt_start(self) -> bool:
        return self.start > timezone.now()  # ty: ignore[unsound-return-statement]

    def in_progress(self) -> bool:
        return not self.ended() and not self.didnt_start()

    def mins_spent(self, user: AbstractBaseUser) -> int:
        time_spent = PathwayTimeSpent.objects.filter(pathway=self, user=user).first()
        return time_spent.minutes if time_spent is not None else 0  # ty: ignore[unsound-return-statement]

    def mins_spent_per_participant(self) -> dict[int, int]:
        """
        Calculates the minutes spent on this specific pathway for all participants.

        Returns:
            dict: {user_id: mins_spent}

        """
        return dict(
            PathwayTimeSpent.objects.filter(pathway=self).values_list("user_id", "minutes"),
        )

    def qualified_participants(self) -> list[AbstractBaseUser]:
        per_part = self.mins_spent_per_participant()
        qualified: list[AbstractBaseUser] = []
        for userid, mins in per_part.items():
            if mins >= self.min_mins:
                qualified.append(User.objects.get(id=userid))
        return qualified

    @transaction.atomic
    def add_currency(self, profile: Profile, amount: int, note: str) -> None:
        pathway_ts = PathwayTimeSpent.objects.get(user=profile.user, pathway=self)
        if amount < 0:
            err = "Amount is negative!"
            raise ValueError(err)

        PathwayCurrencyLog.objects.create(pathway_ts=pathway_ts, old_balance=pathway_ts.golden_twists, difference=amount, note=note)
        pathway_ts.golden_twists += amount
        pathway_ts.save()

    @transaction.atomic
    def remove_currency(self, profile: Profile, amount: int, note: str) -> None:
        pathway_ts = PathwayTimeSpent.objects.get(user=profile.user, pathway=self)
        if amount < 0:
            err = "Amount is negative!"
            raise ValueError(err)

        if pathway_ts.golden_twists < amount:
            err = "Insufficient balance!"
            raise ValueError(err)

        PathwayCurrencyLog.objects.create(pathway_ts=pathway_ts, old_balance=pathway_ts.golden_twists, difference=-amount, note=note)
        pathway_ts.golden_twists -= amount
        pathway_ts.save()



class PathwayTimeSpent(models.Model):
    pathway_id: int  # pyright: ignore[reportUninitializedInstanceVariable]
    pathway = models.ForeignKey("twisted_site.Pathway", on_delete=models.CASCADE)
    user = models.ForeignKey(to=User, on_delete=models.CASCADE)

    unlocked = models.BooleanField(default=False)
    minutes = models.IntegerField(default=0)
    golden_twists = models.IntegerField(default=0)

    class Meta:  # meta :loll:
        """Meta class for the PathwayTimeSpent model."""

        unique_together = ("pathway", "user")

    @override
    def __str__(self) -> str:
        return f"{self.user} - {self.pathway}"


class PathwayCurrencyLog(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)

    pathway_ts = models.ForeignKey(PathwayTimeSpent, related_name="currency_logs", on_delete=models.PROTECT)

    old_balance = models.IntegerField()
    difference = models.IntegerField()

    note = models.CharField(max_length=999)

    def __str__(self) -> str:
        """Get string for the object."""
        return f"@{self.pathway_ts.user.profile.username}: {self.old_balance} + {self.difference}"



class ShopRegion(models.Model):
    id: int  # pyright: ignore[reportUninitializedInstanceVariable]

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    name = models.CharField(max_length=200)

    @override
    def __str__(self) -> str:
        return self.name  # ty: ignore[unsound-return-statement]


class ShopItemRegionalPricing(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    region = models.ForeignKey(
        "twisted_site.ShopRegion",
        related_name="prices",
        on_delete=models.PROTECT,
    )
    item = models.ForeignKey(
        "twisted_site.ShopItem",
        related_name="prices",
        on_delete=models.PROTECT,
    )

    price = models.IntegerField()

    @override
    def __str__(self) -> str:
        return f"{self.item} in {self.region}: {self.price}"


class ShopItem(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    pathway = models.ForeignKey(
        "twisted_site.Pathway",
        on_delete=models.PROTECT,
        related_name="shop",
    )

    item_name = models.CharField(max_length=500)
    item_description = models.TextField()

    stock = models.IntegerField(default=999)

    image_url = models.CharField(max_length=500, blank=True, default="")

    @override
    def __str__(self) -> str:
        return self.item_name  # ty: ignore[unsound-return-statement]


SHOP_ORDER_STATUSES = {
    "pending": "Pending fulfillment",
    "fulfilled": "Fulfilled",
    "rejected": "Rejected",
}


class ShopOrder(models.Model):
    id: int  # pyright: ignore[reportUninitializedInstanceVariable]
    user = models.ForeignKey(User, on_delete=models.PROTECT, related_name="shop_orders")
    item = models.ForeignKey(
        "twisted_site.ShopItem",
        on_delete=models.PROTECT,
        related_name="orders",
    )
    pathway = models.ForeignKey(
        "twisted_site.Pathway",
        on_delete=models.PROTECT,
        related_name="orders",
    )

    region_name = models.CharField(max_length=200, blank=True, default="")
    price_paid = models.IntegerField(default=0, validators=[MinValueValidator(0)])

    status = models.CharField(default="pending", choices=SHOP_ORDER_STATUSES, max_length=20)
    staff_note = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @override
    def __str__(self) -> str:
        return f"Order #{self.id} ({self.get_status_display()})"  # ty:ignore[unresolved-attribute] # pyright: ignore[reportAttributeAccessIssue]


class AuditLog(models.Model):
    timestamp = models.DateTimeField(auto_now_add=True)
    user = models.ForeignKey(User, on_delete=models.PROTECT, related_name="audit_logs")
    path = models.CharField(max_length=400)
    post = models.BooleanField()
    pii = models.BooleanField(default=False)

    additional_context = models.JSONField(null=True, default=None)

    @override
    def __str__(self) -> str:
        return f"Audit log for {as_user(self.user).profile.slack_username}. PII: {self.pii}"


class AriWebhookDelivery(models.Model):
    """A processed ARI webhook delivery, used to ignore retried deliveries."""

    delivery_id = models.CharField(max_length=200, unique=True)
    received_at = models.DateTimeField(auto_now_add=True)

    @override
    def __str__(self) -> str:
        return f"ARI delivery {self.delivery_id} at {self.received_at}"


class _ProjectsManager(Protocol):
    def all(self) -> QuerySet[Project]: ...


class UserWithProfile(Protocol):
    """
    The built-in user model plus the relations this project adds to it.

    Reverse relations (and concrete fields like `username` on `get_user_model()`)
    cannot be resolved by pyrefly/ty/pyright without the django-stubs mypy plugin,
    so access goes through this protocol instead of per-tool ignore comments.
    """

    profile: Profile
    projects: _ProjectsManager
    username: str
    email: str


def as_user(user: object) -> UserWithProfile:
    return cast("UserWithProfile", user)
