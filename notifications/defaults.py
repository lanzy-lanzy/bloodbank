"""Default templates used by the app's SMS notification workflows."""

from django.db import transaction

from audit.services import log
from notifications.models import NotificationTemplate


SMS_TEMPLATES = (
    ("emergency_alert", "Emergency Blood Request — {{ blood_type }}",
     "Dear {{ donor_name }}, an EMERGENCY request for {{ quantity }} unit(s) of "
     "{{ blood_type }} {{ component }} was issued by {{ organization }} "
     "(request {{ request_id }}, needed by {{ required_by }}). "
     "If you are available to donate, please respond: {{ response_url }} "
     "Your response indicates availability only — standard screening still applies."),
    ("appointment_reminder", "Donation appointment reminder",
     "Dear {{ donor_name }}, this is a reminder of your donation appointment on "
     "{{ appointment_date }} at {{ appointment_time }} ({{ location }})."),
    ("registration_submitted", "New {{ role }} registration — {{ full_name }}",
     "A new {{ role }} registration from {{ full_name }} is awaiting review. "
     "Open Registrations to approve or reject it."),
    ("registration_approved", "Registration approved",
     "Dear {{ full_name }}, your registration has been approved — you can now "
     "sign in to the blood bank system."),
    ("registration_rejected", "Registration not approved",
     "Dear {{ full_name }}, your registration was not approved. "
     "Reason: {{ rejection_reason }} You may contact the blood bank for details."),
    ("request_ready_for_pickup", "Blood Request {{ request_id }} Ready for Pickup",
     "Your blood request {{ request_id }} for {{ organization }} is READY FOR PICKUP "
     "at the blood bank counter ({{ bag_codes }})."),
    ("request_approved", "Blood Request {{ request_id }} Approved",
     "Your blood request {{ request_id }} for {{ organization }} has been approved."),
    ("request_rejected", "Blood Request {{ request_id }} Not Approved",
     "Your blood request {{ request_id }} for {{ organization }} was not approved. "
     "Reason: {{ rejection_reason }}"),
    ("request_fulfilled", "Blood Request {{ request_id }} Fulfilled",
     "Your blood request {{ request_id }} for {{ organization }} has been picked up and fulfilled."),
)


@transaction.atomic
def seed_sms_templates() -> int:
    created_count = 0
    for code, subject, body in SMS_TEMPLATES:
        template, created = NotificationTemplate.objects.get_or_create(
            code=code,
            defaults={
                "name": code.replace("_", " ").title(),
                "subject": subject,
                "body": body,
                "channels": "in_app,sms",
                "description": "Default SMS template. Edit under Notifications → Templates.",
            },
        )
        if created:
            log(action="NOTIFICATION_TEMPLATE_SAVED", module="notifications", obj=template)
            created_count += 1
    return created_count
