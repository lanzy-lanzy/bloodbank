"""Idempotently seed initial ADMIN and STAFF accounts during deployment.

Safe to run on every deploy: existing users are never deleted or overwritten
unless ``--update-password`` is explicitly requested. Passwords can be supplied
via environment variables (``DEPLOY_SEED_PASSWORD``, ``DEPLOY_ADMIN_PASSWORD``,
``DEPLOY_STAFF_PASSWORD``) or ``--password``.
"""

import os

from django.core.management.base import BaseCommand
from django.db import transaction


class Command(BaseCommand):
    help = "Idempotently seed initial admin and staff accounts on deploy."

    def add_arguments(self, parser):
        parser.add_argument(
            "--password",
            default=None,
            help="Initial password for newly created admin/staff accounts "
                 "(overrides DEPLOY_SEED_PASSWORD; default: admin123).",
        )
        parser.add_argument(
            "--update-password",
            action="store_true",
            help="Also reset password on existing admin/staff accounts.",
        )

    @transaction.atomic
    def handle(self, *args, **options):
        from accounts.models import User

        base_password = (
            options["password"]
            or os.environ.get("DEPLOY_SEED_PASSWORD")
            or "admin123"
        )
        admin_username = os.environ.get("DEPLOY_ADMIN_USERNAME", "admin").strip() or "admin"
        staff_username = os.environ.get("DEPLOY_STAFF_USERNAME", "staff").strip() or "staff"
        admin_password = os.environ.get("DEPLOY_ADMIN_PASSWORD") or base_password
        staff_password = os.environ.get("DEPLOY_STAFF_PASSWORD") or base_password
        update_pw = bool(options["update_password"])

        specs = [
            {
                "username": admin_username,
                "password": admin_password,
                "defaults": {
                    "role": User.Role.ADMIN,
                    "first_name": "System",
                    "last_name": "Admin",
                    "is_staff": True,
                    "is_superuser": True,
                    "is_active": True,
                    "phone": "09170000011",
                },
            },
            {
                "username": staff_username,
                "password": staff_password,
                "defaults": {
                    "role": User.Role.STAFF,
                    "first_name": "Blood Bank",
                    "last_name": "Staff",
                    "is_staff": True,
                    "is_superuser": False,
                    "is_active": True,
                    "phone": "09170000012",
                },
            },
        ]

        for spec in specs:
            user, created = User.objects.get_or_create(
                username=spec["username"],
                defaults=spec["defaults"],
            )
            if created:
                user.set_password(spec["password"])
                user.save()
                self.stdout.write(
                    self.style.SUCCESS(f"Created {user.role} user '{user.username}'.")
                )
            elif update_pw:
                user.set_password(spec["password"])
                user.save(update_fields=["password"])
                self.stdout.write(
                    self.style.WARNING(f"Updated password for existing user '{user.username}'.")
                )
            else:
                self.stdout.write(
                    f"User '{user.username}' already exists; skipping (no changes)."
                )
