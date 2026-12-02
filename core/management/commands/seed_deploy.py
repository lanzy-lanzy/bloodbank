"""Populate the reference data required by an empty deployment database."""

import os

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import transaction

from audit.services import log
from inventory.models import BloodComponent, BloodType
from notifications.defaults import seed_sms_templates


DEPLOY_COMPONENTS = (
    ("wb", "Whole Blood", "DEPLOY_WHOLE_BLOOD_SHELF_LIFE_DAYS"),
    ("prbc", "Packed Red Blood Cells", "DEPLOY_PACKED_RED_CELLS_SHELF_LIFE_DAYS"),
)


class Command(BaseCommand):
    help = "Seed ABO/Rh blood types, SMS templates, and configured components and users."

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
        self._seed_configured_components()
        self.stdout.write(f"Created {seed_sms_templates()} SMS notification template(s).")

        if os.environ.get("DEPLOY_ADMIN_PASSWORD") and os.environ.get("DEPLOY_STAFF_PASSWORD"):
            call_command("seed_deploy_users", stdout=self.stdout)

    def _seed_configured_components(self):
        for code, name, setting in DEPLOY_COMPONENTS:
            configured_days = os.environ.get(setting, "").strip()
            if not configured_days:
                continue
            try:
                shelf_life = int(configured_days)
            except ValueError:
                shelf_life = 0
            if shelf_life <= 0 or shelf_life > 2_147_483_647:
                self.stderr.write(f"{setting} must be a positive integer in the database's range.")
                continue
            if BloodComponent.objects.filter(name=name).exclude(code=code).exists():
                self.stderr.write(f"{name} already exists with a different code. Check Blood Bank Configuration.")
                continue
            component, created = BloodComponent.objects.get_or_create(
                code=code, defaults={"name": name, "default_shelf_life_days": shelf_life},
            )
            if created:
                log(action="COMPONENT_CONFIGURED", module="settings", obj=component)
