"""Populate the reference data required by an empty deployment database."""

import os

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import transaction

from audit.services import log
from inventory.models import BloodComponent, BloodType, TestType
from notifications.defaults import seed_sms_templates
from settings_app.models import SystemSetting

DEFAULT_COMPONENTS = [
    ("Whole Blood", "wb", 35),
    ("Packed Red Blood Cells", "prbc", 42),
    ("Platelets", "plt", 5),
    ("Fresh Frozen Plasma", "ffp", 365),
    ("Cryoprecipitate", "cryo", 365),
]
# Seeded with is_required=False so release stays fail-safe until an admin
# explicitly marks institutional required tests in Settings -> Blood Bank.
DEFAULT_TEST_TYPES = [
    ("ABO Grouping", "GROUPING"),
    ("Rh Typing", "RH"),
    ("Infectious Disease Screening", "INFECTIOUS"),
]
# Placeholder eligibility thresholds; admins can review/edit in Settings -> Eligibility.
DEFAULT_ELIGIBILITY_SETTINGS = [
    ("min_weight_kg", "50", "Minimum donor weight (kg), checked at screening"),
    ("min_age_years", "18", "Minimum donor age (years)"),
    ("max_age_years", "65", "Maximum donor age (years)"),
    ("min_donation_interval_days", "56", "Minimum days between whole-blood donations"),
    ("max_donations_per_year", "4", "Maximum donations per rolling 12 months"),
]
PLACEHOLDER_NOTE = "Default placeholder — requires institutional validation/approval."


class Command(BaseCommand):
    help = "Seed ABO/Rh blood types, blood components, SMS templates and configured initial users."

    @transaction.atomic
    def handle(self, *args, **options):
        created_count = 0
        for abo, _ in BloodType.ABO_CHOICES:
            for rh, _ in BloodType.RH_CHOICES:
                blood_type, created = BloodType.objects.get_or_create(abo=abo, rh=rh)
                if created:
                    log(action="BLOOD_TYPE_CONFIGURED", module="settings", obj=blood_type)
                    created_count += 1
        self.stdout.write(f"Created {created_count} blood type(s).")

        created_components = 0
        for name, code, days in DEFAULT_COMPONENTS:
            component, created = BloodComponent.objects.get_or_create(
                code=code,
                defaults={
                    "name": name,
                    "default_shelf_life_days": days,
                    "description": f"{PLACEHOLDER_NOTE} Shelf life is a placeholder.",
                },
            )
            if created:
                log(action="COMPONENT_CONFIGURED", module="settings", obj=component)
                created_components += 1
        self.stdout.write(f"Created {created_components} blood component(s).")

        created_tests = 0
        for name, category in DEFAULT_TEST_TYPES:
            test_type, created = TestType.objects.get_or_create(
                name=name,
                defaults={"category": category, "is_required": False, "is_active": True},
            )
            if created:
                log(action="TEST_TYPE_CONFIGURED", module="settings", obj=test_type)
                created_tests += 1
        self.stdout.write(f"Created {created_tests} screening test type(s).")

        created_settings = 0
        for key, value, desc in DEFAULT_ELIGIBILITY_SETTINGS:
            setting, created = SystemSetting.objects.get_or_create(
                key=key,
                defaults={
                    "value": value,
                    "category": "eligibility",
                    "value_type": "int",
                    "description": f"{desc} ({PLACEHOLDER_NOTE})",
                },
            )
            if created:
                log(action="SYSTEM_SETTING_CHANGED", module="settings", obj=setting,
                    description=f"Seeded default setting '{key}'={value!r}")
                created_settings += 1
        self.stdout.write(f"Created {created_settings} eligibility setting(s).")

        self.stdout.write(f"Created {seed_sms_templates()} SMS notification template(s).")

        if os.environ.get("DEPLOY_ADMIN_PASSWORD") and os.environ.get("DEPLOY_STAFF_PASSWORD"):
            call_command("seed_deploy_users", stdout=self.stdout)
