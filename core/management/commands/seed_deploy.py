"""Populate the reference data required by an empty deployment database."""

import os

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import transaction

from audit.services import log
from inventory.models import BloodType
from notifications.defaults import seed_sms_templates


class Command(BaseCommand):
    help = "Seed ABO/Rh blood types, SMS templates and configured initial users."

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
        self.stdout.write(f"Created {seed_sms_templates()} SMS notification template(s).")

        if os.environ.get("DEPLOY_ADMIN_PASSWORD") and os.environ.get("DEPLOY_STAFF_PASSWORD"):
            call_command("seed_deploy_users", stdout=self.stdout)
