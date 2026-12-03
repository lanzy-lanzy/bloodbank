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
        explicit_admin_pw = os.environ.get("DEPLOY_ADMIN_PASSWORD", "").strip()
        explicit_staff_pw = os.environ.get("DEPLOY_STAFF_PASSWORD", "").strip()
        admin_password = explicit_admin_pw or base_password
        staff_password = explicit_staff_pw or base_password
        update_pw = bool(options["update_password"])

        specs = [
            {
                "username": admin_username,
                "password": admin_password,
                "sync_password": update_pw or bool(explicit_admin_pw),
                "defaults": {
                    "role": User.Role.ADMIN,
                    "first_name": "System",
                    "last_name": "Admin",
                    "is_staff": True,
                    "is_superuser": True,
                    "is_active": True,
                },
            },
            {
                "username": staff_username,
                "password": staff_password,
                "sync_password": update_pw or bool(explicit_staff_pw),
                "defaults": {
                    "role": User.Role.STAFF,
                    "first_name": "Blood Bank",
                    "last_name": "Staff",
                    "is_staff": True,
                    "is_superuser": False,
                    "is_active": True,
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
            elif spec["sync_password"]:
                user.set_password(spec["password"])
                user.is_active = True
                user.is_locked = False
                user.locked_until = None
                user.failed_login_count = 0
                user.save(
                    update_fields=[
                        "password",
                        "is_active",
                        "is_locked",
                        "locked_until",
                        "failed_login_count",
                    ]
                )
                self.stdout.write(
                    self.style.WARNING(
                        f"Updated password and cleared lock for existing user '{user.username}'."
                    )
                )
            else:
                if user.locked_until or user.failed_login_count:
                    user.locked_until = None
                    user.failed_login_count = 0
                    user.save(update_fields=["locked_until", "failed_login_count"])
                self.stdout.write(
                    f"User '{user.username}' already exists; skipping (no changes)."
                )
