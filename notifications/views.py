"""Notification views: inbox, badge, donor responses (token links), template admin."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render, reverse
from django.utils import timezone
from django.views import View
from django.views.generic import ListView

from audit import services as audit
from core.forms import StyledModelForm
from core.mixins import AdminRequiredMixin, RoleRequiredMixin, StaffRequiredMixin, is_htmx
from core.modals import modal_success, render_any
from notifications.models import KNOWN_VARIABLES, Notification, NotificationTemplate
from notifications.services import (
    NotificationError,
    NotificationService,
    donor_request_notifications,
    donor_request_pending_count,
    target_for,
    visible_notifications,
)


class InboxView(View):
    """In-app inbox for the signed-in user; donors also see donor-targeted messages."""

    template_name = "notifications/inbox.html"

    def get(self, request):
        qs = visible_notifications(request.user).select_related(
            "donor", "blood_request", "template").order_by("-created_at")
        unread = qs.filter(is_read=False).count()
        qs = qs[:100]
        return render(request, self.template_name, {"notifications": qs, "unread": unread})


class InboxDropdownView(View):
    """Fragment for the topbar notifications dropdown.

    Loaded on demand (htmx) so every page does not pay for the query, and
    deliberately limited to the newest few items — the full list lives on
    the inbox page.
    """

    template_name = "notifications/_dropdown.html"
    limit = 8

    def get(self, request):
        qs = visible_notifications(request.user).select_related(
            "donor", "blood_request", "template").order_by("-created_at")
        unread = qs.filter(is_read=False).count()
        rows = []
        for notification in qs[:self.limit]:
            url, label = target_for(request.user, notification)
            rows.append({
                "notification": notification,
                "target_url": url,
                "target_label": label,
            })
        return render(request, self.template_name, {
            "rows": rows,
            "unread": unread,
            "inbox_url": reverse("notifications:inbox"),
        })


class NotificationOpenView(View):
    """POST: open a notification — mark it read and go to the page it is about.

    POST (not GET) because it changes state, and the redirect target is
    resolved on the server so a crafted URL cannot make a user open a page
    they are not allowed to see.
    """

    def post(self, request, pk):
        notification = get_object_or_404(
            Notification.objects.select_related("donor", "blood_request", "template"), pk=pk)
        if not visible_notifications(request.user).filter(pk=notification.pk).exists():
            raise PermissionDenied("You cannot open that notification.")
        if not notification.is_read:
            notification.is_read = True
            notification.read_at = timezone.now()
            notification.save(update_fields=["is_read", "read_at"])
        url, _label = target_for(request.user, notification)
        return redirect(url or reverse("notifications:inbox"))


class InboxBadgeView(View):
    def get(self, request):
        count = visible_notifications(request.user).filter(is_read=False).count()
        return render(request, "notifications/_badge.html", {"count": count})


class InboxNavBadgeView(View):
    """Sidebar counter badge: unread in-app notifications for the signed-in user."""

    def get(self, request):
        count = visible_notifications(request.user).filter(is_read=False).count()
        return render(request, "components/nav_badge.html", {"count": count})


class DonorRequestNotificationsView(RoleRequiredMixin, View):
    """Dedicated view for blood-request alerts sent to the signed-in donor."""

    roles = ["DONOR"]
    template_name = "notifications/donor_requests.html"

    def get(self, request):
        base_qs = donor_request_notifications(request.user).select_related(
            "blood_request", "blood_request__organization", "template"
        ).prefetch_related("blood_request__items__blood_type", "blood_request__items__component")
        total_count = base_qs.count()
        pending_count = base_qs.filter(
            Q(donor_response__isnull=True) | Q(donor_response="")
        ).count()
        responded_count = total_count - pending_count

        state = request.GET.get("state", "")
        qs = base_qs
        if state == "pending":
            qs = qs.filter(Q(donor_response__isnull=True) | Q(donor_response=""))
        elif state == "responded":
            qs = qs.exclude(Q(donor_response__isnull=True) | Q(donor_response=""))

        return render(request, self.template_name, {
            "notifications": qs.order_by("-created_at")[:100],
            "state": state,
            "total_count": total_count,
            "pending_count": pending_count,
            "responded_count": responded_count,
        })


class DonorRequestBadgeView(RoleRequiredMixin, View):
    """Sidebar counter badge: blood-request alerts awaiting the donor's response."""

    roles = ["DONOR"]

    def get(self, request):
        return render(request, "components/nav_badge.html", {
            "count": donor_request_pending_count(request.user),
        })


class NotificationReadView(View):
    def post(self, request, pk):
        donor = getattr(request.user, "donor_profile", None)
        notification = get_object_or_404(Notification, pk=pk)
        owns = notification.user_id == request.user.pk or (donor and notification.donor_id == donor.pk) \
            or request.user.role in ("ADMIN", "STAFF")
        if not owns:
            raise PermissionDenied
        from django.utils import timezone
        if not notification.is_read:
            notification.is_read = True
            notification.read_at = timezone.now()
            notification.save(update_fields=["is_read", "read_at"])
        return redirect("notifications:inbox")


class NotificationRespondView(View):
    """Donor response to an emergency alert.

    Works for signed-in donors (own notifications only) and via tokenized links
    (public path — token is the capability). A response is NEVER treated as a
    medical eligibility confirmation; the message says so explicitly.
    """

    template_name = "notifications/respond.html"

    def _resolve(self, request, pk=None, token=None):
        if token:
            return get_object_or_404(Notification, response_token=token)
        notification = get_object_or_404(Notification, pk=pk)
        donor = getattr(request.user, "donor_profile", None)
        if notification.donor_id and donor and notification.donor_id == donor.pk:
            return notification
        if request.user.role in ("ADMIN", "STAFF"):
            return notification
        raise PermissionDenied("This notification belongs to another donor.")

    def get(self, request, pk=None, token=None):
        notification = self._resolve(request, pk, token)
        standalone = token is not None and not request.user.is_authenticated
        return render(request, self.template_name, {
            "notification": notification,
            "choices": Notification.DonorResponse.choices,
            "standalone": standalone,
            "base_template": "base_auth.html" if standalone else "base.html",
        })

    def post(self, request, pk=None, token=None):
        notification = self._resolve(request, pk, token)
        value = request.POST.get("response", "")
        valid = [c[0] for c in Notification.DonorResponse.choices]
        if value not in valid:
            messages.error(request, "Choose one of the response options.")
            return redirect(request.path)
        if notification.donor_response:
            messages.info(request, "You already responded to this alert. Staff will follow up if needed.")
        else:
            NotificationService.record_response(notification, value)
            messages.success(request, "Response recorded. Note: you will still undergo standard screening "
                                      "before donating — this response is not a medical clearance.")
        if token:
            standalone = not request.user.is_authenticated
            return render(request, "notifications/respond_done.html", {
                "notification": notification,
                "standalone": standalone,
                "base_template": "base_auth.html" if standalone else "base.html",
            })
        return redirect("notifications:inbox")


class NotificationRetryView(StaffRequiredMixin, View):
    def post(self, request, pk):
        notification = get_object_or_404(Notification, pk=pk)
        try:
            NotificationService.retry_failed(notification)
            if notification.delivery_status == Notification.DeliveryStatus.SENT:
                messages.success(request, "Notification resent.")
            else:
                messages.error(request, f"Resend failed: {notification.error}")
        except NotificationError as exc:
            messages.error(request, str(exc))
        return modal_success(request, fallback_redirect=request.META.get("HTTP_REFERER", "/notifications/"))


class DeliveryListView(StaffRequiredMixin, ListView):
    template_name = "notifications/delivery_list.html"
    context_object_name = "notifications"
    paginate_by = 30

    def get_queryset(self):
        qs = Notification.objects.select_related("donor", "user", "template", "blood_request")
        status = self.request.GET.get("status", "")
        channel = self.request.GET.get("channel", "")
        if status:
            qs = qs.filter(delivery_status=status)
        if channel:
            qs = qs.filter(channel=channel)
        self.status, self.channel = status, channel
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update({
            "status_filter": self.status, "channel_filter": self.channel,
            "statuses": Notification.DeliveryStatus.choices,
            "channels": [(Notification.Channel.SMS, Notification.Channel.SMS.label)],
        })
        return ctx


# --- Template administration -----------------------------------------------------
class TemplateForm(StyledModelForm):
    class Meta:
        model = NotificationTemplate
        fields = ["name", "code", "subject", "body", "channels", "description", "is_active"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from notifications.models import KNOWN_VARIABLES
        self.fields["body"].help_text = ("Variables: " + ", ".join(f"{{{{ {v} }}}}" for v in KNOWN_VARIABLES))


class TemplateListView(AdminRequiredMixin, ListView):
    template_name = "notifications/template_list.html"
    context_object_name = "templates"

    def get_queryset(self):
        return NotificationTemplate.objects.all()


class TemplateFormView(AdminRequiredMixin, View):
    template_name = "notifications/template_form.html"

    def get(self, request, pk=None):
        template = get_object_or_404(NotificationTemplate, pk=pk) if pk else None
        return render_any(request, self.template_name, {
            "form": TemplateForm(instance=template), "ntemplate": template,
            "known_variables": KNOWN_VARIABLES,
            "recent_notifications": (Notification.objects.filter(template=template)
                                     .order_by("-created_at")[:8] if template else []),
            "modal_maxw": "max-w-4xl",
        }, modal_title=("Edit template: " + template.code) if template else "New Notification Template")

    def post(self, request, pk=None):
        template = get_object_or_404(NotificationTemplate, pk=pk) if pk else None
        form = TemplateForm(request.POST, instance=template)
        if form.is_valid():
            obj = form.save()
            audit.log(request, action="NOTIFICATION_TEMPLATE_SAVED", module="notifications", obj=obj,
                      description=f"Notification template '{obj.code}' saved")
            messages.success(request, "Template saved.")
            return modal_success(request, fallback_redirect=reverse("notifications:template_list"))
        return render_any(request, self.template_name, {
            "form": form, "ntemplate": template, "known_variables": KNOWN_VARIABLES,
            "recent_notifications": (Notification.objects.filter(template=template)
                                     .order_by("-created_at")[:8] if template else []),
            "modal_maxw": "max-w-4xl",
        }, modal_title="Notification Template")
