import hashlib
import hmac
import json
from contextlib import ExitStack
from typing import cast, override
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.http import HttpResponse
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from slack_sdk.errors import SlackClientError

from twisted_site import ari
from twisted_site.models import Profile, Project, ProjectShip

_NOW = 1_700_000_000
_BODY = b'{"event":"review.approved"}'
_DELIVERY_ID = "delivery-123"
_TIMESTAMP = str(_NOW)
_VALID_SIGNATURE = "9128f59fc9af76348b946be25bae8643f76e54f2185e3184e29b0694b630bd23"


def _webhook_signature(body: bytes, timestamp: str, delivery_id: str) -> str:
    message = f"{timestamp}.{delivery_id}.".encode() + body
    return hmac.new(b"outbound-secret", message, hashlib.sha256).hexdigest()


class WebhookSignatureTests(SimpleTestCase):
    def test_accepts_a_known_valid_signature(self) -> None:
        with (
            patch("twisted_site.ari.ARI_WEBHOOK_SECRET", "webhook-secret"),
            patch("twisted_site.ari.time.time", return_value=_NOW),
        ):
            verified = ari.verify_webhook_signature(
                _BODY,
                _TIMESTAMP,
                _DELIVERY_ID,
                _VALID_SIGNATURE,
            )

        self.assertTrue(verified)

    def test_rejects_missing_headers(self) -> None:
        with patch("twisted_site.ari.time.time", return_value=_NOW):
            invalid_header_sets = (
                ("", _DELIVERY_ID, _VALID_SIGNATURE),
                (_TIMESTAMP, "", _VALID_SIGNATURE),
                (_TIMESTAMP, _DELIVERY_ID, ""),
            )
            for timestamp, delivery_id, signature in invalid_header_sets:
                with self.subTest(
                    timestamp=timestamp,
                    delivery_id=delivery_id,
                    signature=signature,
                ):
                    self.assertFalse(
                        ari.verify_webhook_signature(
                            _BODY,
                            timestamp,
                            delivery_id,
                            signature,
                        ),
                    )

    def test_rejects_malformed_and_out_of_window_timestamps(self) -> None:
        invalid_timestamps = (
            "not-a-timestamp",
            str(_NOW - ari.WEBHOOK_MAX_AGE_SECONDS - 1),
            str(_NOW + ari.WEBHOOK_MAX_AGE_SECONDS + 1),
        )
        with (
            patch("twisted_site.ari.ARI_WEBHOOK_SECRET", "webhook-secret"),
            patch("twisted_site.ari.time.time", return_value=_NOW),
        ):
            for timestamp in invalid_timestamps:
                with self.subTest(timestamp=timestamp):
                    self.assertFalse(
                        ari.verify_webhook_signature(
                            _BODY,
                            timestamp,
                            _DELIVERY_ID,
                            _VALID_SIGNATURE,
                        ),
                    )

    def test_accepts_timestamp_at_age_boundary(self) -> None:
        timestamp = str(_NOW - ari.WEBHOOK_MAX_AGE_SECONDS)
        signature = "10767111eece116701615f8c1fe3ef87427b3684424c8a23b4926e3900653f7d"
        with (
            patch("twisted_site.ari.ARI_WEBHOOK_SECRET", "webhook-secret"),
            patch("twisted_site.ari.time.time", return_value=_NOW),
        ):
            verified = ari.verify_webhook_signature(
                _BODY,
                timestamp,
                _DELIVERY_ID,
                signature,
            )

        self.assertTrue(verified)

    def test_rejects_tampered_delivery(self) -> None:
        with (
            patch("twisted_site.ari.ARI_WEBHOOK_SECRET", "webhook-secret"),
            patch("twisted_site.ari.time.time", return_value=_NOW),
        ):
            self.assertFalse(
                ari.verify_webhook_signature(
                    b'{"event":"review.rejected"}',
                    _TIMESTAMP,
                    _DELIVERY_ID,
                    _VALID_SIGNATURE,
                ),
            )
            self.assertFalse(
                ari.verify_webhook_signature(
                    _BODY,
                    _TIMESTAMP,
                    "different-delivery",
                    _VALID_SIGNATURE,
                ),
            )
            self.assertFalse(
                ari.verify_webhook_signature(
                    _BODY,
                    _TIMESTAMP,
                    _DELIVERY_ID,
                    "0" * 64,
                ),
            )

    def test_rejects_signature_forged_with_an_empty_secret(self) -> None:
        message = f"{_TIMESTAMP}.{_DELIVERY_ID}.".encode() + _BODY
        forged_signature = hmac.new(b"", message, hashlib.sha256).hexdigest()

        with (
            patch("twisted_site.ari.ARI_WEBHOOK_SECRET", ""),
            patch("twisted_site.ari.time.time", return_value=_NOW),
        ):
            self.assertFalse(
                ari.verify_webhook_signature(
                    _BODY,
                    _TIMESTAMP,
                    _DELIVERY_ID,
                    forged_signature,
                ),
            )

    def test_missing_secret_fails_closed_without_raising(self) -> None:
        for secret in ("", None):
            with (
                self.subTest(secret=secret),
                patch("twisted_site.ari.ARI_WEBHOOK_SECRET", secret),
                patch("twisted_site.ari.time.time", return_value=_NOW),
            ):
                self.assertFalse(
                    ari.verify_webhook_signature(
                        _BODY,
                        _TIMESTAMP,
                        _DELIVERY_ID,
                        _VALID_SIGNATURE,
                    ),
                )


class AriConfigurationTests(SimpleTestCase):
    @override_settings(DEBUG_REVIEW=False)
    def test_is_configured_requires_endpoint_and_both_secrets(self) -> None:
        cases: tuple[tuple[dict[str, str | None], bool], ...] = (
            (
                {
                    "ARI_INGEST_ENDPOINT": "https://example.invalid/ari/",
                    "ARI_SIGNING_SECRET": "signing-secret",
                    "ARI_WEBHOOK_SECRET": "webhook-secret",
                },
                True,
            ),
            (
                {
                    "ARI_INGEST_ENDPOINT": "https://example.invalid/ari/",
                    "ARI_SIGNING_SECRET": "signing-secret",
                    "ARI_WEBHOOK_SECRET": "",
                },
                False,
            ),
            (
                {
                    "ARI_INGEST_ENDPOINT": "https://example.invalid/ari/",
                    "ARI_SIGNING_SECRET": "signing-secret",
                    "ARI_WEBHOOK_SECRET": None,
                },
                False,
            ),
            (
                {
                    "ARI_INGEST_ENDPOINT": "https://example.invalid/ari/",
                    "ARI_SIGNING_SECRET": "",
                    "ARI_WEBHOOK_SECRET": "webhook-secret",
                },
                False,
            ),
            (
                {
                    "ARI_INGEST_ENDPOINT": "",
                    "ARI_SIGNING_SECRET": "signing-secret",
                    "ARI_WEBHOOK_SECRET": "webhook-secret",
                },
                False,
            ),
        )
        for constants, expected in cases:
            with self.subTest(constants=constants), ExitStack() as stack:
                for name, value in constants.items():
                    _ = stack.enter_context(patch.object(ari, name, value))
                self.assertEqual(ari.is_configured(), expected)

    @override_settings(DEBUG_REVIEW=True)
    def test_debug_review_is_configured_without_any_secrets(self) -> None:
        with patch.multiple(
            "twisted_site.ari",
            ARI_INGEST_ENDPOINT="",
            ARI_SIGNING_SECRET="",
            ARI_WEBHOOK_SECRET="",
        ):
            self.assertTrue(ari.is_configured())


class AriSigningTests(SimpleTestCase):
    def test_signs_string_and_bytes_identically(self) -> None:
        with patch("twisted_site.ari.ARI_SIGNING_SECRET", "outbound-secret"):
            signature = ari.get_hex_signature(_BODY)
            string_signature = ari.get_hex_signature(_BODY.decode())

        self.assertEqual(
            signature,
            "1fb64affceaf4584e40493f64f460edfbde1b1fa9133898b647cc0c62465dd09",
        )
        self.assertEqual(string_signature, signature)


class AriStatusTests(SimpleTestCase):
    def test_maps_review_phases_and_decisions_to_display_status(self) -> None:
        cases: tuple[tuple[dict[str, str] | None, tuple[str, str]], ...] = (
            (None, ("pending", "pending")),
            ({}, ("pending", "pending")),
            ({"phase": "processing"}, ("pending", "pending")),
            (
                {"phase": "second_pass", "decision": "changes"},
                ("requested_changes", "pending"),
            ),
            (
                {"phase": "reviewed", "decision": "approved"},
                ("approved", "approved"),
            ),
            (
                {"phase": "reviewed", "decision": "rejected"},
                ("rejected", "rejected"),
            ),
            ({"phase": "withdrawn"}, ("rejected", "rejected")),
            (
                {"phase": "reviewed", "decision": "unknown"},
                ("pending", "pending"),
            ),
        )
        for status, expected in cases:
            with self.subTest(status=status):
                self.assertEqual(ari.ship_passes_from_status(status), expected)


class AriWebhookTests(TestCase):
    user: User  # pyright: ignore[reportUninitializedInstanceVariable]
    profile: Profile  # pyright: ignore[reportUninitializedInstanceVariable]
    project: Project  # pyright: ignore[reportUninitializedInstanceVariable]
    ship: ProjectShip  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        self.client = Client()
        self.user = User.objects.create_user(username="maker")
        self.profile = Profile.objects.create(user=self.user, slack_id="U-MAKER")
        self.project = Project.objects.create(
            user=self.user,
            project_name="Test Project",
            project_description="Description",
            project_type="software",
        )
        self.ship = ProjectShip.objects.create(project=self.project)

    def post_raw_webhook(self, body: bytes, *, delivery_id: str | None = None) -> HttpResponse:
        timestamp = str(_NOW)
        if delivery_id is None:
            delivery_id = f"delivery-{uuid4().hex}"
        expected_signature = _webhook_signature(body, timestamp, delivery_id)
        with (
            patch("twisted_site.ari.ARI_SIGNING_SECRET", "outbound-secret"),
            patch("twisted_site.ari.ARI_WEBHOOK_SECRET", "outbound-secret"),
            patch("twisted_site.ari.time.time", return_value=_NOW),
        ):
            return cast(
                "HttpResponse",
                cast(
                    "object",
                    self.client.post(
                        reverse("ari"),
                        data=body,
                        content_type="application/json",
                        headers={
                            "X-Ari-Timestamp": timestamp,
                            "X-Ari-Delivery-Id": delivery_id,
                            "X-Ari-Signature": expected_signature,
                        },
                    ),
                ),
            )

    def post_webhook(self, payload: dict[str, object]) -> HttpResponse:
        return self.post_raw_webhook(json.dumps(payload).encode())

    def test_rejects_invalid_signature_without_changing_ship(self) -> None:
        with (
            patch("twisted_site.ari.ARI_WEBHOOK_SECRET", "outbound-secret"),
            patch("twisted_site.ari.time.time", return_value=_NOW),
        ):
            response = self.client.post(
                reverse("ari"),
                data=json.dumps(
                    {
                        "external_id": f"twisted-{self.project.pk}",
                        "event": "review.approved",
                    },
                ),
                content_type="application/json",
                headers={
                    "X-Ari-Timestamp": str(_NOW),
                    "X-Ari-Delivery-Id": "delivery-invalid",
                    "X-Ari-Signature": "0" * 64,
                },
            )

        self.assertEqual(response.status_code, 401)
        self.ship.refresh_from_db()
        self.assertEqual(self.ship.status, "pending")

    def test_rejects_webhook_when_secret_is_not_configured(self) -> None:
        body = json.dumps(
            {
                "external_id": f"twisted-{self.project.pk}",
                "event": "review.approved",
            },
        ).encode()

        with (
            self.assertLogs("twisted_site.views.ari", level="ERROR") as logs,
            patch("twisted_site.ari.ARI_WEBHOOK_SECRET", ""),
            patch("twisted_site.ari.time.time", return_value=_NOW),
        ):
            response = self.client.post(
                reverse("ari"),
                data=body,
                content_type="application/json",
                headers={
                    "X-Ari-Timestamp": str(_NOW),
                    "X-Ari-Delivery-Id": "delivery-no-secret",
                    "X-Ari-Signature": "0" * 64,
                },
            )

        self.assertEqual(response.status_code, 503)
        self.assertTrue(any("ARI_WEBHOOK_SECRET" in message for message in logs.output))
        self.ship.refresh_from_db()
        self.assertEqual(self.ship.status, "pending")

    def test_approved_event_updates_ship_and_notifies_maker(self) -> None:
        payload: dict[str, object] = {
            "external_id": f"twisted-{self.project.pk}",
            "event": "review.approved",
            "review": {
                "note_to_maker": "Nice work",
                "audit_note": "Verified",
                "justification": {
                    "technical_features": "Canvas",
                    "deflation_reason": "None",
                },
            },
        }
        with patch("twisted_site.views.ari.send_blocks") as send_blocks:
            response = self.post_webhook(payload)

        self.assertEqual(response.status_code, 200)
        self.ship.refresh_from_db()
        self.assertEqual(self.ship.status, "approved")
        self.assertEqual(self.ship.note_to_maker, "Nice work")
        self.assertEqual(self.ship.audit_note, "Verified")
        self.assertEqual(self.ship.technical_features, "Canvas")
        self.assertEqual(self.ship.deflation_reason, "None")
        send_blocks.assert_called_once()

    def test_review_changes_ignores_mismatched_decision(self) -> None:
        with patch("twisted_site.views.ari.send_blocks") as send_blocks:
            response = self.post_webhook(
                {
                    "external_id": f"twisted-{self.project.pk}",
                    "event": "review.changes",
                    "decision": "approved",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.ship.refresh_from_db()
        self.assertEqual(self.ship.status, "pending")
        send_blocks.assert_not_called()

    def test_ship_updated_event_updates_project_fields(self) -> None:
        with patch("twisted_site.views.ari.send_blocks") as send_blocks:
            response = self.post_webhook(
                {
                    "external_id": f"twisted-{self.project.pk}",
                    "event": "ship.updated",
                    "ship": {
                        "title": "Reviewed title",
                        "description": "Reviewed description",
                        "track": "hardware",
                        "thumbnail_url": "https://example.com/new.png",
                        "repo_url": "https://github.com/example/repo",
                        "demo_url": "https://example.com/new-demo",
                        "hackatime_projects": ["New Project"],
                    },
                    "changes": [],
                },
            )

        self.assertEqual(response.status_code, 200)
        self.project.refresh_from_db()
        self.assertEqual(self.project.project_name, "Reviewed title")
        self.assertEqual(self.project.project_type, "hardware")
        self.assertEqual(self.project.hackatime_project_names, ["New Project"])
        send_blocks.assert_called_once()

    def test_ship_updated_event_drops_non_http_urls(self) -> None:
        self.project.repo_url = "https://github.com/example/original"
        self.project.playable_url = "https://example.com/original"
        self.project.screenshot_url = "https://example.com/original.png"
        self.project.save(update_fields=("repo_url", "playable_url", "screenshot_url"))

        with patch("twisted_site.views.ari.send_blocks"):
            response = self.post_webhook(
                {
                    "external_id": f"twisted-{self.project.pk}",
                    "event": "ship.updated",
                    "ship": {
                        "title": "Reviewed title",
                        "description": "Reviewed description",
                        "track": "software",
                        "thumbnail_url": "javascript:alert(1)",
                        "repo_url": "data:text/html,<script>alert(1)</script>",
                        "demo_url": "ftp://example.com/new-demo",
                        "hackatime_projects": [],
                    },
                    "changes": [],
                },
            )

        self.assertEqual(response.status_code, 200)
        self.project.refresh_from_db()
        self.assertEqual(self.project.screenshot_url, "")
        self.assertEqual(self.project.repo_url, "")
        self.assertEqual(self.project.playable_url, "")

    def test_review_changes_event_requests_changes(self) -> None:
        with patch("twisted_site.views.ari.send_blocks") as send_blocks:
            response = self.post_webhook(
                {
                    "external_id": f"twisted-{self.project.pk}",
                    "event": "review.changes",
                    "decision": "changes",
                    "review": {"note_to_maker": "Please revise"},
                },
            )

        self.assertEqual(response.status_code, 200)
        self.ship.refresh_from_db()
        self.assertEqual(self.ship.status, "requested_changes")
        self.assertEqual(self.ship.note_to_maker, "Please revise")
        send_blocks.assert_called_once()

    def test_review_rejected_event_records_rejection(self) -> None:
        with patch("twisted_site.views.ari.send_blocks"):
            response = self.post_webhook(
                {
                    "external_id": f"twisted-{self.project.pk}",
                    "event": "review.rejected",
                    "review": {
                        "note_to_maker": "Not eligible",
                        "audit_note": "Requirements not met",
                        "justification": {},
                    },
                },
            )

        self.assertEqual(response.status_code, 200)
        self.ship.refresh_from_db()
        self.assertEqual(self.ship.status, "rejected")
        self.assertEqual(self.ship.note_to_maker, "Not eligible")

    def test_requeued_event_resets_pending_status(self) -> None:
        self.ship.status = "approved"
        self.ship.final_status = "approved"
        self.ship.save()

        with patch("twisted_site.views.ari.send_blocks"):
            response = self.post_webhook(
                {
                    "external_id": f"twisted-{self.project.pk}",
                    "event": "review.requeued",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.ship.refresh_from_db()
        self.assertEqual(self.ship.status, "pending")
        self.assertEqual(self.ship.final_status, "pending")

    def test_reverted_event_requests_changes(self) -> None:
        self.ship.status = "approved"
        self.ship.save(update_fields=("status",))

        with patch("twisted_site.views.ari.send_blocks"):
            response = self.post_webhook(
                {
                    "external_id": f"twisted-{self.project.pk}",
                    "event": "review.reverted",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.ship.refresh_from_db()
        self.assertEqual(self.ship.status, "requested_changes")
        self.assertEqual(self.ship.final_status, "pending")

    def test_event_without_ship_returns_bad_request(self) -> None:
        _ = self.ship.delete()

        response = self.post_webhook(
            {
                "external_id": f"twisted-{self.project.pk}",
                "event": "review.changes",
                "decision": "changes",
                "review": {"note_to_maker": "Cannot process"},
            },
        )

        self.assertEqual(response.status_code, 400)

    def test_malformed_signed_json_returns_bad_request(self) -> None:
        response = self.post_raw_webhook(b"not-json")

        self.assertEqual(response.status_code, 400)

    def test_invalid_external_id_returns_bad_request(self) -> None:
        response = self.post_webhook(
            {
                "external_id": "twisted-not-an-id",
                "event": "review.approved",
            },
        )

        self.assertEqual(response.status_code, 400)

    def test_unknown_event_is_ignored(self) -> None:
        with patch("twisted_site.views.ari.send_blocks") as send_blocks:
            response = self.post_webhook(
                {
                    "external_id": f"twisted-{self.project.pk}",
                    "event": "review.unknown",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.ship.refresh_from_db()
        self.assertEqual(self.ship.status, "pending")
        send_blocks.assert_not_called()

    def test_new_decision_resets_a_stale_final_confirmation(self) -> None:
        self.ship.status = "rejected"
        self.ship.final_status = "approved"
        self.ship.final_note_to_maker = "Old confirmation"
        self.ship.save()
        with patch("twisted_site.views.ari.send_blocks"):
            response = self.post_webhook(
                {
                    "external_id": f"twisted-{self.project.pk}",
                    "event": "review.approved",
                    "review": {"note_to_maker": "Nice work", "justification": {}},
                },
            )

        self.assertEqual(response.status_code, 200)
        self.ship.refresh_from_db()
        self.assertEqual(self.ship.status, "approved")
        self.assertEqual(self.ship.final_status, "pending")

    def test_repeated_decision_preserves_final_confirmation(self) -> None:
        self.ship.status = "approved"
        self.ship.final_status = "approved"
        self.ship.final_note_to_maker = "Confirmed"
        self.ship.save()
        with patch("twisted_site.views.ari.send_blocks"):
            response = self.post_webhook(
                {
                    "external_id": f"twisted-{self.project.pk}",
                    "event": "review.approved",
                    "review": {"note_to_maker": "Still good", "justification": {}},
                },
            )

        self.assertEqual(response.status_code, 200)
        self.ship.refresh_from_db()
        self.assertEqual(self.ship.final_status, "approved")
        self.assertEqual(self.ship.note_to_maker, "Still good")

    def test_reverted_event_resets_final_confirmation(self) -> None:
        self.ship.status = "approved"
        self.ship.final_status = "approved"
        self.ship.save()
        with patch("twisted_site.views.ari.send_blocks"):
            response = self.post_webhook(
                {
                    "external_id": f"twisted-{self.project.pk}",
                    "event": "review.reverted",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.ship.refresh_from_db()
        self.assertEqual(self.ship.status, "requested_changes")
        self.assertEqual(self.ship.final_status, "pending")

    def test_malformed_payloads_return_bad_request(self) -> None:
        external_id = f"twisted-{self.project.pk}"
        base_ship: dict[str, object] = {
            "title": "Reviewed title",
            "description": "Description",
            "track": "software",
            "thumbnail_url": "https://example.com/new.png",
            "repo_url": "https://github.com/example/repo",
            "demo_url": "https://example.com/demo",
            "hackatime_projects": [],
        }
        payloads: tuple[dict[str, object], ...] = (
            {"external_id": external_id, "event": "ship.updated"},
            {
                "external_id": external_id,
                "event": "ship.updated",
                "ship": {**base_ship, "track": "unknown-track"},
            },
            {
                "external_id": external_id,
                "event": "ship.updated",
                "ship": {**base_ship, "title": 5},
            },
            {
                "external_id": external_id,
                "event": "ship.updated",
                "ship": {**base_ship, "hackatime_projects": "not-a-list"},
            },
            {"external_id": external_id, "event": "review.approved"},
            {
                "external_id": external_id,
                "event": "review.approved",
                "review": {"justification": "not-an-object"},
            },
        )

        for payload in payloads:
            with self.subTest(payload=payload):
                response = self.post_webhook(payload)
                self.assertEqual(response.status_code, 400)

        self.project.refresh_from_db()
        self.assertEqual(self.project.project_name, "Test Project")

    def test_ship_updated_trims_fields_to_model_limits(self) -> None:
        long_url = f"https://example.com/{'a' * 600}"
        with patch("twisted_site.views.ari.send_blocks"):
            response = self.post_webhook(
                {
                    "external_id": f"twisted-{self.project.pk}",
                    "event": "ship.updated",
                    "ship": {
                        "title": "T" * 80,
                        "description": "Description",
                        "track": "software",
                        "thumbnail_url": long_url,
                        "repo_url": "https://github.com/example/repo",
                        "demo_url": "https://example.com/demo",
                        "hackatime_projects": [],
                    },
                    "changes": [],
                },
            )

        self.assertEqual(response.status_code, 200)
        self.project.refresh_from_db()
        self.assertEqual(self.project.project_name, "T" * 50)
        self.assertEqual(self.project.screenshot_url, "")
        self.assertEqual(self.project.repo_url, "https://github.com/example/repo")

    def test_duplicate_delivery_is_processed_once(self) -> None:
        body = json.dumps(
            {
                "external_id": f"twisted-{self.project.pk}",
                "event": "review.approved",
                "review": {"note_to_maker": "Nice work", "justification": {}},
            },
        ).encode()

        with patch("twisted_site.views.ari.send_blocks") as send_blocks:
            first_response = self.post_raw_webhook(body, delivery_id="delivery-duplicate")
            second_response = self.post_raw_webhook(body, delivery_id="delivery-duplicate")

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        self.assertIn("already processed", second_response.content.decode())
        self.ship.refresh_from_db()
        self.assertEqual(self.ship.status, "approved")
        send_blocks.assert_called_once()

    def test_slack_failure_does_not_fail_the_delivery(self) -> None:
        with (
            self.assertLogs("twisted_site.views.ari", level="ERROR"),
            patch(
                "twisted_site.views.ari.send_blocks",
                side_effect=SlackClientError("Slack is down"),
            ),
        ):
            response = self.post_webhook(
                {
                    "external_id": f"twisted-{self.project.pk}",
                    "event": "review.approved",
                    "review": {"note_to_maker": "Nice work", "justification": {}},
                },
            )

        self.assertEqual(response.status_code, 200)
        self.ship.refresh_from_db()
        self.assertEqual(self.ship.status, "approved")


class AriTwistPayoutTests(AriWebhookTests):
    """Twist deposits for time approved through ARI's (second-pass confirmed) decisions."""

    def send_event(self, event: str, review: dict[str, object] | None = None) -> HttpResponse:
        payload: dict[str, object] = {"external_id": f"twisted-{self.project.pk}", "event": event}
        if review is not None:
            payload["review"] = review
        with patch("twisted_site.views.ari.send_blocks"):
            return self.post_webhook(payload)

    def approve(self, review: dict[str, object]) -> HttpResponse:
        return self.send_event("review.approved", {"note_to_maker": "", **review})

    def balance(self) -> int:
        self.profile.refresh_from_db()
        return cast("int", self.profile.twists)  # pyrefly: ignore[redundant-cast]

    def test_approval_deposits_fifty_twists_per_approved_hour(self) -> None:
        response = self.approve({"approved_seconds": 3 * 3600, "approved_minutes": 180})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.balance(), 150)
        self.ship.refresh_from_db()
        self.assertEqual(self.ship.twists_awarded, 150)
        log = self.profile.currency_logs.get()
        self.assertEqual((log.old_balance, log.difference), (0, 150))

    def test_partial_hours_are_prorated_and_rounded_down(self) -> None:
        _ = self.approve({"approved_seconds": 90 * 60 + 59})

        self.assertEqual(self.balance(), 75)

    def test_falls_back_to_approved_minutes(self) -> None:
        _ = self.approve({"approved_minutes": 120})

        self.assertEqual(self.balance(), 100)

    def test_resent_approval_does_not_pay_twice(self) -> None:
        _ = self.approve({"approved_seconds": 7200})
        _ = self.approve({"approved_seconds": 7200})

        self.assertEqual(self.balance(), 100)
        self.assertEqual(self.profile.currency_logs.count(), 1)

    def test_reapproval_with_more_time_pays_only_the_difference(self) -> None:
        _ = self.approve({"approved_seconds": 3600})
        _ = self.approve({"approved_seconds": 3 * 3600})

        self.assertEqual(self.balance(), 150)

    def test_approval_without_time_leaves_balance_unchanged(self) -> None:
        with self.assertLogs("twisted_site.views.ari", level="WARNING"):
            _ = self.approve({})

        self.assertEqual(self.balance(), 0)

    def test_rejection_pays_nothing_even_with_settled_time(self) -> None:
        _ = self.send_event("review.rejected", {"approved_seconds": 7200})

        self.assertEqual(self.balance(), 0)

    def test_revert_and_requeue_claw_back_the_payout(self) -> None:
        for event in ("review.reverted", "review.requeued"):
            with self.subTest(event=event):
                _ = self.approve({"approved_seconds": 7200})
                self.assertEqual(self.balance(), 100)

                _ = self.send_event(event)

                self.assertEqual(self.balance(), 0)
                self.ship.refresh_from_db()
                self.assertEqual(self.ship.twists_awarded, 0)

    def test_changes_requested_after_approval_claws_back(self) -> None:
        _ = self.approve({"approved_seconds": 7200})

        # handle_review_changes only acts when the payload's decision is "changes".
        with patch("twisted_site.views.ari.send_blocks"):
            _ = self.post_webhook(
                {
                    "external_id": f"twisted-{self.project.pk}",
                    "event": "review.changes",
                    "decision": "changes",
                    "review": {"note_to_maker": "Fix it", "approved_seconds": 7200},
                },
            )

        self.assertEqual(self.balance(), 0)

    def test_clawback_can_leave_a_debt_when_twists_were_spent(self) -> None:
        _ = self.approve({"approved_seconds": 7200})
        self.profile.refresh_from_db()
        self.profile.remove_currency(80, "Spent")

        _ = self.send_event("review.reverted")

        self.assertEqual(self.balance(), -80)

    def test_invalid_approved_time_is_rejected_without_paying(self) -> None:
        for value in (-1, "7200", 1.5, True):
            with self.subTest(value=value):
                response = self.approve({"approved_seconds": value})

                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.balance(), 0)
                self.ship.refresh_from_db()
                self.assertEqual(self.ship.status, "pending")
