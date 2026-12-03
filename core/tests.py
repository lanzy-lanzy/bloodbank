"""Core: styled form classes, template components, and CSRF enforcement."""
from django import forms
from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse

from core.forms import StyledFormMixin
from core.testing import make_user
from core.validators import normalize_ph_mobile, validate_ph_mobile


class StyledFormTests(TestCase):
    def test_mixins_apply_tailwind_classes(self):
        class DemoForm(StyledFormMixin, forms.Form):
            name = forms.CharField()

        html = str(DemoForm()["name"])
        self.assertIn("border", html)  # styling classes applied server-side

    def test_bound_errors_available(self):
        class DemoForm(StyledFormMixin, forms.Form):
            name = forms.CharField(required=True)

        f = DemoForm(data={})
        f.full_clean()
        self.assertIn("name", f.errors)


class TemplateComponentTests(TestCase):
    def test_pagination_component_renders(self):
        # Regression guard: brace-bearing {% %} tags inside {# #} comments used to
        # compile as live nodes and made components/pagination.html include itself.
        # Render it through a real paginated page instead of an isolated Template.
        for i in range(25):
            make_user(f"core-pg-{i}", role="ADMIN")
        make_user("core-pg-admin", role="ADMIN")
        self.client.login(username="core-pg-admin", password="Test12345!")
        resp = self.client.get(reverse("accounts:user_list") + "?page=2")
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn("Pagination", content)
        self.assertIn("page=1", content)  # previous-page link preserves the query string

    def test_component_templates_have_no_tag_braces_in_comments(self):
        import pathlib
        import re
        bad = []
        root = pathlib.Path(__file__).resolve().parent.parent / "templates"
        for path in root.rglob("*.html"):
            text = path.read_text(encoding="utf-8")
            for m in re.finditer(r"\{#(.*?)#\}", text, flags=re.S):
                if "{" in m.group(1) or "%" in m.group(1):
                    bad.append((str(path), "braces/% in comment (compiles as live code)"))
                elif "\n" in m.group(1):
                    bad.append((str(path), "multi-line comment (Django renders it as visible text)"))
        self.assertEqual(bad, [], f"leaking template comments: {bad}")


class AppShellTests(TestCase):
    """The signed-in shell: sidebar navigation and the dashboard cards.

    The look lives in the stylesheet, so these assertions only pin the
    STRUCTURE the stylesheet depends on (class names and attributes). If one
    of them changes, the skin silently stops applying — that is what these
    tests are for.
    """

    def setUp(self):
        make_user("shell-admin", role="ADMIN")
        self.client.login(username="shell-admin", password="Test12345!")

    def test_sidebar_renders_the_structured_navigation(self):
        resp = self.client.get(reverse("core:dashboard"))
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn("bb-sidebar", content)
        self.assertIn("bb-nav-item", content)
        self.assertIn("bb-nav-icon", content)
        # exactly one item is the current page
        self.assertEqual(content.count("bb-nav-item is-active"), 1)

    def test_stat_cards_carry_their_accent(self):
        resp = self.client.get(reverse("core:dashboard"))
        content = resp.content.decode()
        self.assertIn("bb-stat", content)
        self.assertIn('data-accent="', content)
        self.assertIn("Male Donors", content)
        self.assertIn("Female Donors", content)
        self.assertIn("Donations by Municipality", content)
        self.assertIn("Donor &amp; Donation Analysis by Sex", content)

    def test_admin_dashboard_handles_notifications_without_template(self):
        from core.testing import make_donor
        from notifications.models import Notification

        donor = make_donor()
        Notification.objects.create(
            donor=donor, channel="in_app", template=None,
            subject="Scheduled Blood Donation", body="Test body",
            delivery_status="SENT",
        )
        Notification.objects.create(
            donor=donor, channel="in_app", template=None,
            subject="", body="Subjectless body",
            delivery_status="SENT",
        )
        resp = self.client.get(reverse("core:dashboard"))
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("Scheduled Blood Donation", body)
        self.assertIn("Subjectless body", body)

    def test_municipality_and_sex_chart_endpoints_return_real_counts(self):
        from core.testing import make_blood_type, make_donor
        from donations.models import Donation
        from django.utils import timezone

        bt = make_blood_type("O", "POS")
        m_donor = make_donor(first_name="Juan", last_name="Cruz",
                             municipality="Dumingag", blood_type=bt)
        f_donor = make_donor(first_name="Maria", last_name="Santos",
                             municipality="Dumingag", blood_type=bt)
        m_donor.sex = "MALE"
        m_donor.save(update_fields=["sex"])
        f_donor.sex = "FEMALE"
        f_donor.save(update_fields=["sex"])
        Donation.objects.create(donor=m_donor, blood_type=bt, donation_date=timezone.localdate(),
                                volume_ml=450, status="COLLECTED")
        Donation.objects.create(donor=f_donor, blood_type=bt, donation_date=timezone.localdate(),
                                volume_ml=450, status="RELEASED")

        muni = self.client.get(reverse("core:chart_data", kwargs={"chart": "donations_by_municipality"}))
        self.assertEqual(muni.status_code, 200)
        muni_json = muni.json()
        self.assertIn("Dumingag", muni_json["labels"])
        idx = muni_json["labels"].index("Dumingag")
        self.assertEqual(muni_json["data"][idx], 2)
        self.assertEqual(muni_json["male"][idx], 1)
        self.assertEqual(muni_json["female"][idx], 1)

        sex = self.client.get(reverse("core:chart_data", kwargs={"chart": "donors_by_sex"}))
        self.assertEqual(sex.status_code, 200)
        sex_json = sex.json()
        self.assertEqual(sex_json["sex_keys"][:2], ["MALE", "FEMALE"])
        self.assertEqual(sex_json["donors"][:2], [1, 1])
        self.assertEqual(sex_json["donations"][:2], [1, 1])

        # Dashboard stat cards link to respective Male / Female filtered donor lists
        dash = self.client.get(reverse("core:dashboard")).content.decode()
        self.assertIn("/donors/?sex=MALE", dash)
        self.assertIn("/donors/?sex=FEMALE", dash)

        male_list = self.client.get(reverse("donors:list"), {"sex": "MALE"}).content.decode()
        self.assertIn("JUAN CRUZ", male_list.upper())
        self.assertNotIn("MARIA SANTOS", male_list.upper())

        female_list = self.client.get(reverse("donors:list"), {"sex": "FEMALE"}).content.decode()
        self.assertIn("MARIA SANTOS", female_list.upper())
        self.assertNotIn("JUAN CRUZ", female_list.upper())
        self.assertEqual(sex.status_code, 200)
        sex_json = sex.json()
        self.assertEqual(sex_json["labels"][:2], ["Male", "Female"])
        self.assertEqual(sex_json["donors"][:2], [1, 1])
        self.assertEqual(sex_json["donations"][:2], [1, 1])

        trend = self.client.get(reverse("core:chart_data", kwargs={"chart": "municipality_donation_trend"}))
        self.assertEqual(trend.status_code, 200)
        trend_json = trend.json()
        self.assertEqual(trend_json["series"][0]["label"], "Dumingag")
        self.assertEqual(trend_json["series"][0]["total"], 2)

    def test_nav_item_marks_the_active_page(self):
        from core.templatetags.core_extras import nav_item

        class FakeRequest:
            path = "/donors/"

        html = nav_item("donors:list", "Donors", FakeRequest(), "M0 0")
        self.assertIn("bb-nav-item", html)
        self.assertIn("is-active", html)


class CsrfTests(TestCase):
    def test_login_post_without_csrf_token_is_rejected(self):
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.get("/accounts/login/").status_code, 200)  # page reachable
        resp = client.post("/accounts/login/", {"username": "x", "password": "y"})
        self.assertEqual(resp.status_code, 403)


class PublicPathsTests(TestCase):
    """Regression: LOGIN_URL is a URL *name*; the middleware must compare paths."""

    def test_login_page_visible_to_anonymous(self):
        resp = self.client.get("/accounts/login/")
        self.assertEqual(resp.status_code, 200)

    def test_password_reset_pages_visible_to_anonymous(self):
        self.assertEqual(self.client.get("/accounts/password-reset/").status_code, 200)


class MobileValidatorTests(TestCase):
    def test_normalizes_valid_ph_mobiles(self):
        for raw in ("09171234567", "0917-123-4567", "+639171234567", "63 917 123 4567"):
            self.assertEqual(normalize_ph_mobile(raw), "09171234567", raw)

    def test_rejects_non_mobile_values(self):
        for bad in ("", None, "12345", "(02) 8123 4567", "89171234567", "0917123"):
            self.assertIsNone(normalize_ph_mobile(bad), repr(bad))

    def test_validator_raises_on_invalid(self):
        with self.assertRaises(ValidationError):
            validate_ph_mobile("not-a-number")
        validate_ph_mobile("09171234567")  # does not raise


class SeedDeployUsersTests(TestCase):
    def test_creates_admin_and_staff_with_default_password_idempotently(self):
        from unittest.mock import patch

        from django.core.management import call_command
        from accounts.models import User

        clean_env = {
            "DEPLOY_ADMIN_USERNAME": "",
            "DEPLOY_STAFF_USERNAME": "",
            "DEPLOY_SEED_PASSWORD": "",
            "DEPLOY_ADMIN_PASSWORD": "",
            "DEPLOY_STAFF_PASSWORD": "",
        }
        with patch.dict("os.environ", clean_env):
            call_command("seed_deploy_users")
            admin = User.objects.get(username="admin")
            staff = User.objects.get(username="staff")
            self.assertEqual(admin.role, User.Role.ADMIN)
            self.assertTrue(admin.is_superuser)
            self.assertTrue(admin.check_password("admin123"))
            self.assertEqual(staff.role, User.Role.STAFF)
            self.assertTrue(staff.is_staff)
            self.assertFalse(staff.is_superuser)
            self.assertTrue(staff.check_password("admin123"))

            # Re-running without explicit env passwords does not overwrite a rotated password.
            admin.set_password("RotatedPass99!")
            admin.save(update_fields=["password"])
            call_command("seed_deploy_users")
            admin.refresh_from_db()
            self.assertTrue(admin.check_password("RotatedPass99!"))

            # Explicit --update-password updates existing passwords.
            call_command("seed_deploy_users", "--password", "NewPass456!", "--update-password")
            admin.refresh_from_db()
            staff.refresh_from_db()
            self.assertTrue(admin.check_password("NewPass456!"))
            self.assertTrue(staff.check_password("NewPass456!"))

    def test_explicit_env_passwords_sync_and_unlock_existing_users(self):
        from unittest.mock import patch

        from django.core.management import call_command
        from django.utils import timezone
        from accounts.models import User

        admin = User.objects.create_user(
            username="admin",
            password="OldPassword1!",
            role=User.Role.ADMIN,
            is_staff=True,
            is_superuser=True,
            is_locked=True,
            locked_until=timezone.now() + timezone.timedelta(minutes=15),
            failed_login_count=5,
        )
        with patch.dict(
            "os.environ",
            {
                "DEPLOY_ADMIN_USERNAME": "admin",
                "DEPLOY_STAFF_USERNAME": "staff",
                "DEPLOY_ADMIN_PASSWORD": "SyncedAdmin2026!",
                "DEPLOY_STAFF_PASSWORD": "SyncedStaff2026!",
            },
        ):
            call_command("seed_deploy_users")

        admin.refresh_from_db()
        self.assertTrue(admin.check_password("SyncedAdmin2026!"))
        self.assertFalse(admin.is_locked)
        self.assertIsNone(admin.locked_until)
        self.assertEqual(admin.failed_login_count, 0)
        staff = User.objects.get(username="staff")
        self.assertTrue(staff.check_password("SyncedStaff2026!"))

    def test_failed_logins_do_not_trigger_automatic_lockout(self):
        from django.urls import reverse
        from accounts.models import User

        user = User.objects.create_user(
            username="nolock_admin",
            password="CorrectPassword1!",
            role=User.Role.ADMIN,
            is_staff=True,
            is_superuser=True,
        )
        login_url = reverse("accounts:login")
        for _ in range(7):
            resp = self.client.post(login_url, {"username": "nolock_admin", "password": "wrong"})
            self.assertEqual(resp.status_code, 200)

        user.refresh_from_db()
        self.assertFalse(user.is_locked)
        self.assertIsNone(user.locked_until)
        self.assertFalse(user.is_locked_now)

        ok_resp = self.client.post(
            login_url, {"username": "nolock_admin", "password": "CorrectPassword1!"}
        )
        self.assertEqual(ok_resp.status_code, 302)


class SeedDeployTests(TestCase):
    def test_seeds_registration_choices_and_preserves_existing_blood_types(self):
        from unittest.mock import patch

        from django.core.management import call_command
        from django.urls import reverse

        from accounts.models import User
        from audit.models import AuditLog
        from inventory.models import BloodType

        with patch.dict("os.environ", {"DEPLOY_ADMIN_PASSWORD": "", "DEPLOY_STAFF_PASSWORD": ""}):
            call_command("seed_deploy")
            response = self.client.get(reverse("public_registration:register"))
            self.assertEqual(response.status_code, 200)
            choices = response.context["form"].fields["blood_type"].queryset
            self.assertEqual({blood_type.code for blood_type in choices},
                             {"A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"})

            blood_type = BloodType.objects.get(abo="O", rh="NEG")
            blood_type.is_active = False
            blood_type.save(update_fields=["is_active"])
            call_command("seed_deploy")

        blood_type.refresh_from_db()
        self.assertFalse(blood_type.is_active)
        self.assertEqual(BloodType.objects.count(), 8)
        self.assertEqual(AuditLog.objects.filter(action="BLOOD_TYPE_CONFIGURED").count(), 8)
        self.assertFalse(User.objects.exists())

    def test_seeds_blood_components_and_collection_dropdowns(self):
        from unittest.mock import patch

        from django.core.management import call_command

        from donations.forms import CollectionForm
        from inventory.models import BloodComponent, TestType

        with patch.dict("os.environ", {"DEPLOY_ADMIN_PASSWORD": "", "DEPLOY_STAFF_PASSWORD": ""}):
            call_command("seed_deploy")
            call_command("seed_deploy")  # idempotent

        self.assertEqual(BloodComponent.objects.count(), 5)
        self.assertEqual(TestType.objects.count(), 3)
        self.assertFalse(TestType.objects.filter(is_required=True).exists())
        self.assertEqual(TestType.objects.filter(is_active=True).count(), 3)
        form = CollectionForm()
        component_codes = set(form.fields["component"].queryset.values_list("code", flat=True))
        self.assertEqual(component_codes, {"wb", "prbc"})
        storage_values = {v for v, _ in form.fields["storage_position"].choices}
        self.assertIn("", storage_values)
        self.assertIn("Shelf 1", storage_values)
        self.assertIn("Quarantine Tray 1", storage_values)
