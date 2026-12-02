"""Donations: lifecycle machine, collection atomicity, guarded transitions."""
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.testing import make_bag, make_component, make_donor, make_donation, make_test_type, make_user
from donations.models import Donation
from donations.services import DonationError, DonationService


class DonationTransitionTests(TestCase):
    def setUp(self):
        self.staff = make_user("don-staff", role="STAFF")
        self.donor = make_donor()

    def test_illegal_transition_raises(self):
        d = make_donation(self.donor, status="REGISTERED")
        with self.assertRaises(DonationError):
            DonationService.transition(d, "COLLECTED", actor=self.staff)

    def test_happy_path_chain(self):
        d = make_donation(self.donor, status="REGISTERED")
        for status in ("SCREENING", "APPROVED"):
            d = DonationService.transition(d, status, actor=self.staff)
        self.assertEqual(d.status, "APPROVED")

    def test_terminal_status_has_no_moves(self):
        d = make_donation(self.donor, status="REJECTED")
        self.assertEqual(Donation.TRANSITIONS["REJECTED"], [])
        with self.assertRaises(DonationError):
            DonationService.transition(d, "SCREENING", actor=self.staff)


class CollectionTests(TestCase):
    def setUp(self):
        self.staff = make_user("don-staff2", role="STAFF")
        self.donor = make_donor()
        self.comp = make_component("wb", "Whole Blood", shelf_life=21)

    def test_collection_requires_approved(self):
        d = make_donation(self.donor, status="SCREENING")
        with self.assertRaises(DonationError):
            DonationService.record_collection(d, component=self.comp, volume_ml=450,
                                              actor=self.staff)

    def test_collection_creates_quarantined_bag(self):
        d = DonationService.create(donor=self.donor, actor=self.staff)
        DonationService.transition(d, "SCREENING", actor=self.staff)
        DonationService.transition(d, "APPROVED", actor=self.staff)
        donation, bag = DonationService.record_collection(
            d, component=self.comp, volume_ml=450, collected_at=timezone.now(),
            actor=self.staff)
        self.assertEqual(donation.status, "COLLECTED")
        self.assertEqual(bag.status, "QUARANTINED")  # never auto-available
        self.assertEqual(bag.donor, self.donor)
        self.assertEqual(donation.volume_ml, 450)

    def test_auto_reward_points_awarded_per_donated_bag_without_duplicates(self):
        from inventory.models import TestResult
        from inventory.services import InventoryService
        from rewards.models import RewardRule

        RewardRule.objects.create(code="DONATION_COMPLETED", event="DONATION_COMPLETED", points=25)
        test_type = make_test_type()
        donation = make_donation(self.donor, status="APPROVED")
        donation, bag = DonationService.record_collection(
            donation, component=self.comp, volume_ml=450, actor=self.staff,
        )
        # First donated bag auto-credits points immediately on collection.
        self.donor.refresh_from_db()
        self.assertEqual(self.donor.points_balance, 25)
        self.assertTrue(
            self.donor.point_transactions.filter(reference=f"bag:{bag.bag_code}").exists()
        )
        with self.assertRaisesMessage(DonationError, "Release a linked blood unit from inventory first."):
            DonationService.transition(donation, "RELEASED", actor=self.staff)

        # Second donated bag auto-credits another per-bag award.
        second_bag = InventoryService.register_external_bag(
            blood_type=self.donor.blood_type, component=self.comp, volume_ml=450,
            collected_at=timezone.now(), donor=self.donor, reason="Second unit", actor=self.staff,
        )
        self.donor.refresh_from_db()
        self.assertEqual(self.donor.points_balance, 50)

        # Releasing the bag transitions donation to RELEASED without duplicating points.
        InventoryService.transition(bag.pk, "TESTING", actor=self.staff)
        TestResult.objects.create(
            bag=bag, test_type=test_type, result="Non-reactive",
            result_status="NON_REACTIVE", verified_by=self.staff,
        )
        InventoryService.transition(bag.pk, "AVAILABLE", actor=self.staff)
        donation.refresh_from_db()
        self.assertEqual(donation.status, "RELEASED")
        self.donor.refresh_from_db()
        self.assertEqual(self.donor.points_balance, 50)
        self.assertEqual(
            self.donor.point_transactions.filter(reference=f"bag:{bag.bag_code}").count(), 1
        )
        self.assertEqual(
            self.donor.point_transactions.filter(reference=f"bag:{second_bag.bag_code}").count(), 1
        )

    def test_collection_closes_linked_appointment(self):
        from appointments.models import Appointment
        appt = Appointment.objects.create(donor=self.donor, date=timezone.localdate(),
                                          time=timezone.now().time(), status="CHECKED_IN")
        d = DonationService.create(donor=self.donor, actor=self.staff, appointment=appt)
        DonationService.transition(d, "SCREENING", actor=self.staff)
        DonationService.transition(d, "APPROVED", actor=self.staff)
        DonationService.record_collection(d, component=self.comp, volume_ml=450,
                                          collected_at=timezone.now(), actor=self.staff)
        appt.refresh_from_db()
        self.assertEqual(appt.status, "COMPLETED")


class DonationViewGuardTests(TestCase):
    def setUp(self):
        from django.test import Client
        self.client = Client()
        self.staff = make_user("don-staff3", role="STAFF")
        self.client.login(username="don-staff3", password="Test12345!")
        self.donor = make_donor()

    def test_deferral_without_reason_is_refused(self):
        d = make_donation(self.donor, status="REGISTERED")
        resp = self.client.post(reverse("donations:transition", kwargs={"pk": d.pk}),
                                {"status": "DEFERRED", "reason": ""}, follow=True)
        d.refresh_from_db()
        self.assertEqual(d.status, "REGISTERED")
        self.assertContains(resp, "reason is required", status_code=200)

    def test_deferral_with_reason_succeeds(self):
        d = make_donation(self.donor, status="REGISTERED")
        self.client.post(reverse("donations:transition", kwargs={"pk": d.pk}),
                         {"status": "DEFERRED", "reason": "low hb"})
        d.refresh_from_db()
        self.assertEqual(d.status, "DEFERRED")

    def test_collection_form_populates_blood_component_choices(self):
        from donations.forms import CollectionForm
        wb = make_component("wb", "Whole Blood", shelf_life=35)
        prbc = make_component("prbc", "Packed Red Blood Cells", shelf_life=42)
        make_component("plt", "Platelets", shelf_life=5)

        form = CollectionForm()
        codes = set(form.fields["component"].queryset.values_list("code", flat=True))
        self.assertEqual(codes, {wb.code, prbc.code})
        self.assertTrue(bool(form.fields["collected_at"].initial))

    def test_collection_options_are_seeded_without_shelf_life_and_release_waits(self):
        from inventory.models import BloodComponent, TestResult
        from inventory.services import InventoryError, InventoryService

        with patch.dict("os.environ", {"DEPLOY_WHOLE_BLOOD_SHELF_LIFE_DAYS": "",
                                       "DEPLOY_PACKED_RED_CELLS_SHELF_LIFE_DAYS": "",
                                       "DEPLOY_ADMIN_PASSWORD": "",
                                       "DEPLOY_STAFF_PASSWORD": ""}):
            call_command("seed_deploy")
            call_command("seed_deploy")

        d = make_donation(self.donor, status="APPROVED")
        detail = reverse("donations:detail", args=[d.pk])
        collect = reverse("donations:collect", args=[d.pk])
        response = self.client.get(detail)
        self.assertContains(response, "Whole Blood")
        self.assertContains(response, "Packed Red Blood Cells")
        component = BloodComponent.objects.get(code="wb")
        self.assertEqual(component.default_shelf_life_days, 0)

        collected_at = timezone.localtime().replace(second=0, microsecond=0)
        self.client.post(collect, {"component": component.pk, "volume_ml": 450,
                                  "collected_at": collected_at.strftime("%Y-%m-%dT%H:%M")})
        bag = d.blood_bags.get()
        self.assertIsNone(bag.expires_at)
        self.assertEqual(bag.status, "QUARANTINED")
        d.refresh_from_db()
        self.assertEqual(d.status, "COLLECTED")

        bag = InventoryService.transition(bag.pk, "TESTING", actor=self.staff)
        with self.assertRaisesMessage(InventoryError, "Requires configuration"):
            InventoryService.transition(bag.pk, "AVAILABLE", actor=self.staff)
        self.assertFalse(InventoryService.release_checklist(bag)["ready_to_release"])

        component.default_shelf_life_days = 28  # Test fixture only.
        component.save(update_fields=["default_shelf_life_days"])
        test_type = make_test_type()
        TestResult.objects.create(bag=bag, test_type=test_type, result_status="NON_REACTIVE",
                                  verified_by=self.staff)
        bag = InventoryService.transition(bag.pk, "AVAILABLE", actor=self.staff)
        bag.refresh_from_db()
        self.assertEqual((bag.expires_at - bag.collected_at).days, 28)
