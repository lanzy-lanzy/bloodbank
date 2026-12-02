"""Inventory + compatibility services.

All inventory movements go through InventoryService.transition(), which:
  * validates the state machine,
  * applies guards (required tests verified before release),
  * writes the InventoryTransaction ledger row,
  * writes an AuditLog entry,
  * runs inside a DB transaction with row locking (select_for_update) to
    prevent two staff users from allocating the same bag.
"""
import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from inventory.models import (
    BloodBag,
    CompatibilityRule,
    InventoryTransaction,
    TestResult,
    TestType,
)

logger = logging.getLogger("bloodbank.inventory")

# Maps target statuses to ledger transaction types.
_TXN_FOR_STATUS = {
    "TESTING": InventoryTransaction.TxnType.TESTING,
    "AVAILABLE": InventoryTransaction.TxnType.RELEASE,
    "RESERVED": InventoryTransaction.TxnType.RESERVATION,
    "ISSUED": InventoryTransaction.TxnType.ISSUE,
    "RETURNED": InventoryTransaction.TxnType.RETURN,
    "DISCARDED": InventoryTransaction.TxnType.DISCARD,
    "EXPIRED": InventoryTransaction.TxnType.EXPIRATION,
    "REJECTED": InventoryTransaction.TxnType.ADJUSTMENT,
    "TRANSFUSED": InventoryTransaction.TxnType.ISSUE,
    "QUARANTINED": InventoryTransaction.TxnType.QUARANTINE,
}


class InventoryError(Exception):
    """Raised when a transition violates the state machine or a guard."""


# Statuses in which a bag is still treated as usable stock (and must therefore
# be watched for expiry). Mirrors the expiration rule's own scope.
USABLE_STATUSES = ["QUARANTINED", "TESTING", "AVAILABLE", "RESERVED", "RETURNED"]


def expiring_window_days():
    """The single configurable expiring-soon window, in days.

    Every count, banner and filter that says "expiring soon" reads this, so the
    dashboard, the bag list and the alert window can never disagree.
    """
    from settings_app.services import get_int_setting
    return get_int_setting("expiring_soon_days", 7)


# --- Inventory Statement (printable / PDF) --------------------------------------
STATEMENT_LIST_LIMIT = 5000
"""Cap on bag rows in one printed statement.

A statement is a snapshot for filing, not a data dump. If a filter matches more
rows than this the extras are dropped and the document SAYS so in its notes:
silently truncating a stock count would be the dangerous option.
"""

_STATEMENT_COLUMNS = [
    "Bag Code", "Blood Type", "Component", "Status", "Volume (mL)",
    "Collected", "Deferred Date", "Days Left", "Location", "Donor",
]


def _statement_bags(params):
    """The bag listing a statement prints, under the operator's own filters.

    Mirrors :class:`inventory.views.BagListView` so "what I see on screen" and
    "what the statement lists" are the same set of rows. The limit is applied
    here rather than in the template, and the true total is returned so the
    document can disclose any truncation.
    """
    qs = BloodBag.objects.select_related("blood_type", "component", "donor", "donation")
    if params.get("q"):
        term = params["q"].strip()
        qs = qs.filter(Q(bag_code__icontains=term) | Q(donor__donor_code__icontains=term)
                       | Q(donation__donation_code__icontains=term)
                       | Q(location__icontains=term) | Q(storage_position__icontains=term))
    if params.get("status"):
        qs = qs.filter(status__in=[s for s in params["status"].split(",") if s])
    if params.get("blood_type"):
        qs = qs.filter(blood_type_id=params["blood_type"])
    if params.get("component"):
        qs = qs.filter(component_id=params["component"])
    if params.get("collected_from"):
        qs = qs.filter(collected_at__date__gte=params["collected_from"])
    if params.get("collected_to"):
        qs = qs.filter(collected_at__date__lte=params["collected_to"])

    now = timezone.now()
    expiry = params.get("expiry")
    if expiry == "active":
        qs = qs.filter(expires_at__gt=now)
    elif expiry == "soon":
        qs = qs.filter(expires_at__gt=now, expires_at__lte=now + timedelta(days=expiring_window_days()))
    elif expiry == "expired":
        qs = qs.filter(expires_at__lte=now)

    order = {"oldest": "collected_at", "expiry": "expires_at",
             "blood_type": "blood_type__abo", "status": "status"}.get(
        params.get("sort", ""), "-collected_at")
    qs = qs.order_by(order, "pk")
    return list(qs[:STATEMENT_LIST_LIMIT]), qs.count()


def _statement_rows(bags):
    """Flatten bags to printable cells. Dates are local, not UTC, on paper."""
    rows = []
    for bag in bags:
        rows.append([
            bag.bag_code,
            bag.blood_type.code if bag.blood_type else "-",
            bag.component.code.upper(),
            bag.get_status_display(),
            bag.volume_ml,
            timezone.localtime(bag.collected_at).strftime("%Y-%m-%d"),
            timezone.localtime(bag.expires_at).strftime("%Y-%m-%d") if bag.expires_at else "Requires configuration",
            bag.days_until_expiry if bag.expires_at else "-",
            " / ".join(p for p in (bag.location, bag.storage_position) if p) or "-",
            bag.donor.donor_code if bag.donor else "external",
        ])
    return rows


def build_inventory_statement(request):
    """Assemble the printable Inventory Statement for ``request``.

    Presentation only, and it is built on exactly the queries the dashboard
    uses, so a printed statement can never contradict the screen it was
    generated from. No clinical or operational threshold is decided here: the
    expiry window is read from the configured setting rather than hard-coded, and
    "available" keeps the dashboard's meaning (AVAILABLE *and* in date).
    """
    from core.documents import build_document
    from reports.views import _actor_label

    now = timezone.now()
    days = expiring_window_days()
    bags_qs = BloodBag.objects.select_related("blood_type", "component")
    available = bags_qs.filter(status="AVAILABLE", expires_at__gt=now)
    quarantined = bags_qs.filter(status__in=["QUARANTINED", "TESTING"])
    reserved = bags_qs.filter(status="RESERVED")
    expired = bags_qs.filter(status="EXPIRED")
    discarded = bags_qs.filter(status="DISCARDED")
    expiring = InventoryService.expiring_soon()
    past_expiry_usable = InventoryService.usable_past_expiry()

    bags, matched_total = _statement_bags(request.GET)
    bag_rows = _statement_rows(bags)

    notes = [
        "\"Available\" counts units that are AVAILABLE and still within date; "
        "\"Deferred\" is a subset of it, not a separate pool.",
        f"Deferred-soon window: {days} day(s), read from the configured "
        "expiring_soon_days setting rather than a fixed date.",
        "Stock figures are a point-in-time extract. Bag statuses change only "
        "through audited transitions recorded in the movement ledger.",
    ]
    if matched_total > len(bag_rows):
        notes.append(
            f"LISTING TRUNCATED: {matched_total:,} bag(s) matched the filters but this "
            f"statement lists the first {len(bag_rows):,}. Narrow the filters to produce "
            "a complete statement."
        )
    if past_expiry_usable.exists():
        notes.append(
            f"{past_expiry_usable.count()} bag(s) are past their deferred date but "
            "still sit in a usable status. They are excluded from every usable-stock "
            "figure above until the deferred rule moves them to DEFERRED."
        )

    generated = timezone.localtime()
    user_label = _actor_label(request.user)

    return build_document(
        title="Inventory Statement",
        doc_type="INVENTORY STATEMENT",
        subtitle="Blood stock position, deferred outlook and bag-level listing",
        reference=f"INV-{generated:%Y%m%d-%H%M}",
        columns=_STATEMENT_COLUMNS,
        rows=bag_rows,
        meta=[
            ("Generated on", generated.strftime("%d %b %Y, %H:%M")),
            ("Prepared by", user_label),
            ("Bags listed", f"{len(bag_rows):,}"),
            ("Deferred window", f"{days} day(s)"),
        ],
        summary=[
            ("Total bags", f"{bags_qs.count():,}"),
            ("Available", f"{available.count():,}"),
            ("Quarantine / testing", f"{quarantined.count():,}"),
            ("Reserved", f"{reserved.count():,}"),
            ("Deferred soon", f"{len(expiring):,}"),
            ("Deferred", f"{expired.count():,}"),
            ("Discarded", f"{discarded.count():,}"),
        ],
        landscape=True,
        notes=notes,
        prepared_by=user_label,
        prepared_role=f"{str(request.user.role).replace('_', ' ').title()} - Blood Bank",
        empty_text="No blood bags matched the current filters.",
        pdf_filename=f"inventory_statement_{generated:%Y%m%d_%H%M}.pdf",
    )


class InventoryService:
    @staticmethod
    def _configured_expiry(component, collected_at):
        if component.default_shelf_life_days > 0:
            try:
                return collected_at + timedelta(days=component.default_shelf_life_days)
            except OverflowError:
                pass
        return None

    @staticmethod
    def create_bag_from_donation(donation, *, component, volume_ml, collected_at,
                                 location="", storage_position="", actor=None, request=None):
        """Register a collected bag. Starts QUARANTINED — never auto-available."""
        from audit import services as audit

        expires_at = InventoryService._configured_expiry(component, collected_at)
        with transaction.atomic():
            bag = BloodBag.objects.create(
                donation=donation,
                donor=donation.donor,
                blood_type=donation.blood_type or donation.donor.blood_type,
                component=component,
                collected_at=collected_at,
                expires_at=expires_at,
                volume_ml=volume_ml,
                location=location,
                storage_position=storage_position,
                status=BloodBag.Status.QUARANTINED,
            )
            InventoryTransaction.objects.create(
                bag=bag,
                transaction_type=InventoryTransaction.TxnType.COLLECTION,
                previous_status="",
                new_status=bag.status,
                actor=actor,
                reason="Blood collection registered",
                reference=donation.donation_code,
            )
            audit.log(request, user=actor, action="BLOOD_BAG_CREATED", module="inventory", obj=bag,
                      description=f"Bag {bag.bag_code} collected ({bag.blood_type}, {bag.component}, {volume_ml} mL)")
            from rewards.services import RewardService
            RewardService.award_for_bag(bag, actor=actor, request=request)
        return bag

    @staticmethod
    def register_external_bag(*, blood_type, component, volume_ml, collected_at, donor=None,
                              location="", storage_position="", reason="", actor=None, request=None):
        """Register a bag from an external source (no donation record). Audited."""
        from audit import services as audit

        expires_at = InventoryService._configured_expiry(component, collected_at)
        if expires_at is None:
            raise InventoryError("Requires configuration: configure the component shelf life before registering an external bag.")
        with transaction.atomic():
            bag = BloodBag.objects.create(
                donation=None, donor=donor, blood_type=blood_type, component=component,
                collected_at=collected_at,
                expires_at=expires_at,
                volume_ml=volume_ml, location=location, storage_position=storage_position,
                status=BloodBag.Status.QUARANTINED,
            )
            InventoryTransaction.objects.create(
                bag=bag, transaction_type=InventoryTransaction.TxnType.COLLECTION,
                previous_status="", new_status=bag.status, actor=actor,
                reason=reason or "Externally sourced bag registered",
            )
            audit.log(request, user=actor, action="BLOOD_BAG_CREATED", module="inventory", obj=bag,
                      description=f"External bag {bag.bag_code} registered: {reason}")
            if donor is not None:
                from rewards.services import RewardService
                RewardService.award_for_bag(bag, actor=actor, request=request)
        return bag

    @staticmethod
    def _default_non_reactive_value(bag, test_type):
        """Return a readable non-reactive result label when staff record via batch quick-entry."""
        if test_type.category in (TestType.CATEGORY_CHOICES[0][0], TestType.CATEGORY_CHOICES[1][0]):
            return bag.blood_type.code if bag.blood_type_id else "Non-reactive"
        return "Non-reactive"

    @staticmethod
    def release_checklist(bag):
        """Build the structured screening & release readiness state for ``bag``.

        Reads active TestTypes and latest TestResults without inventing any
        clinical pass rule: only verified NON_REACTIVE results satisfy release.
        """
        active_types = list(TestType.objects.filter(is_active=True))
        latest_by_type = {}
        for tr in bag.test_results.select_related("test_type", "performed_by", "verified_by").order_by("-performed_at", "-id"):
            latest_by_type.setdefault(tr.test_type_id, tr)

        items = []
        required_total = 0
        passed_count = 0
        verified_count = 0
        missing = []
        unverified = []
        unacceptable = []

        for tt in active_types:
            latest = latest_by_type.get(tt.pk)
            if latest is None or latest.result_status == TestResult.ResultStatus.PENDING:
                state = "missing"
            elif latest.result_status != TestResult.ResultStatus.NON_REACTIVE:
                state = "unacceptable"
            elif latest.verified_by_id is None:
                state = "unverified"
            else:
                state = "verified"

            if tt.is_required:
                required_total += 1
                if state == "verified":
                    passed_count += 1
                    verified_count += 1
                elif state == "unverified":
                    passed_count += 1
                    unverified.append(tt.name)
                elif state == "unacceptable":
                    unacceptable.append(f"{tt.name} ({latest.get_result_status_display()})")
                else:
                    missing.append(tt.name)

            items.append({
                "test_type": tt,
                "latest": latest,
                "state": state,
                "default_result": InventoryService._default_non_reactive_value(bag, tt),
            })

        unverified_results = [
            item["latest"] for item in items
            if item["latest"] is not None
            and item["latest"].result_status == TestResult.ResultStatus.NON_REACTIVE
            and item["latest"].verified_by_id is None
        ]

        expiry = bag.expires_at or InventoryService._configured_expiry(bag.component, bag.collected_at)
        past_release_expiry = expiry is not None and expiry <= timezone.now()
        ready_to_release = (
            bag.can_transition_to("AVAILABLE")
            and expiry is not None
            and not past_release_expiry
            and required_total > 0
            and verified_count == required_total
            and not unacceptable
        )

        # 3-step visual lifecycle summary for the bag detail header
        if bag.status == BloodBag.Status.QUARANTINED:
            step_states = ("current", "upcoming", "upcoming")
        elif bag.status == BloodBag.Status.TESTING:
            step_states = ("done", "current", "upcoming")
        elif bag.status in (BloodBag.Status.AVAILABLE, BloodBag.Status.RESERVED, BloodBag.Status.ISSUED, BloodBag.Status.TRANSFUSED):
            step_states = ("done", "done", "done" if bag.status != BloodBag.Status.AVAILABLE else "current")
        else:
            step_states = ("done", "done" if verified_count == required_total and required_total > 0 else "upcoming", "upcoming")

        workflow_steps = [
            {"label": "Quarantined", "state": step_states[0], "sub": "Collected unit"},
            {
                "label": "Safety Screening",
                "state": step_states[1],
                "sub": (
                    f"{verified_count}/{required_total} verified"
                    if required_total else "No required tests configured"
                ),
            },
            {
                "label": "Released (Available)",
                "state": step_states[2],
                "sub": "Ready for requests" if bag.status == BloodBag.Status.AVAILABLE else bag.get_status_display(),
            },
        ]

        return {
            "items": items,
            "latest_results": {item["test_type"]: item["latest"] for item in items},
            "required_total": required_total,
            "passed_count": passed_count,
            "verified_count": verified_count,
            "missing": missing,
            "unverified": unverified,
            "unverified_results": unverified_results,
            "unacceptable": unacceptable,
            "ready_to_release": ready_to_release,
            "release_expiry": expiry,
            "past_release_expiry": past_release_expiry,
            "workflow_steps": workflow_steps,
        }

    @staticmethod
    def record_test_result(bag, *, test_type, result_status, result="", notes="",
                           performed_at=None, actor=None, request=None, verify=False):
        """Record a laboratory test result for ``bag`` (moving QUARANTINED -> TESTING)."""
        from audit import services as audit

        if bag.status not in (BloodBag.Status.QUARANTINED, BloodBag.Status.TESTING):
            raise InventoryError(
                f"Tests can only be recorded while quarantined/testing (bag is {bag.status})."
            )

        with transaction.atomic():
            locked_bag = BloodBag.objects.select_for_update().get(pk=bag.pk)
            clean_result = (result or "").strip()
            if result_status == TestResult.ResultStatus.NON_REACTIVE and not clean_result:
                clean_result = InventoryService._default_non_reactive_value(locked_bag, test_type)

            tr = TestResult.objects.create(
                bag=locked_bag,
                test_type=test_type,
                result=clean_result,
                result_status=result_status,
                performed_by=actor,
                performed_at=performed_at or timezone.now(),
                notes=(notes or "").strip(),
            )
            if locked_bag.status == BloodBag.Status.QUARANTINED:
                InventoryService.transition(
                    locked_bag.pk, "TESTING", actor=actor, request=request,
                    reason="Safety screening started",
                )
            locked_bag.refresh_from_db()
            locked_bag.screening_status = BloodBag.ScreeningStatus.IN_PROGRESS
            locked_bag.save(update_fields=["screening_status"])

            audit.log(
                request, user=actor, action="TEST_RESULT_RECORDED", module="inventory", obj=tr,
                description=f"{locked_bag.bag_code}: {test_type.name} → {tr.result_status}",
            )
            if verify and tr.result_status == TestResult.ResultStatus.NON_REACTIVE:
                InventoryService.verify_test_result(locked_bag, tr, actor=actor, request=request)
            return tr

    @staticmethod
    def verify_test_result(bag, result, *, actor=None, request=None):
        """Mark a single TestResult verified by staff (with audit entry)."""
        from audit import services as audit

        if result.bag_id != bag.pk:
            raise InventoryError("Test result does not belong to this blood bag.")
        if result.verified_by_id is not None:
            return False
        result.verified_by = actor
        result.verified_at = timezone.now()
        result.save(update_fields=["verified_by", "verified_at"])
        audit.log(
            request, user=actor, action="TEST_RESULT_VERIFIED", module="inventory", obj=result,
            description=f"{bag.bag_code}: {result.test_type.name} verified by {getattr(actor, 'username', 'staff')}",
        )
        return True

    @staticmethod
    def verify_all_passed_tests(bag, *, actor=None, request=None):
        """Verify every latest NON_REACTIVE test result on ``bag`` that awaits verification."""
        checklist = InventoryService.release_checklist(bag)
        count = 0
        with transaction.atomic():
            for tr in checklist["unverified_results"]:
                if InventoryService.verify_test_result(bag, tr, actor=actor, request=request):
                    count += 1
        return count

    @staticmethod
    def _guard_release(bag):
        """Release to AVAILABLE requires: every ACTIVE+REQUIRED test type has a
        latest result that is NON_REACTIVE (acceptable) AND verified by staff.
        The application never declares blood medically safe on its own — this
        check only enforces that the institution's configured, human-verified
        test workflow was completed."""
        required = TestType.objects.filter(is_required=True, is_active=True)
        if not required.exists():
            raise InventoryError(
                "No required test types are configured. An authorized administrator must "
                "configure required safety tests before any bag can be released."
            )
        missing, unverified, unacceptable = [], [], []
        for tt in required:
            latest = TestResult.objects.filter(bag=bag, test_type=tt).order_by("-performed_at", "-id").first()
            if latest is None or latest.result_status == TestResult.ResultStatus.PENDING:
                missing.append(tt.name)
            elif latest.result_status != TestResult.ResultStatus.NON_REACTIVE:
                unacceptable.append(f"{tt.name} ({latest.get_result_status_display()})")
            elif latest.verified_by is None:
                unverified.append(tt.name)
        problems = []
        if missing:
            problems.append("missing/pending required tests: " + ", ".join(missing))
        if unverified:
            problems.append("unverified results: " + ", ".join(unverified))
        if unacceptable:
            problems.append("non-acceptable results: " + ", ".join(unacceptable))
        if problems:
            raise InventoryError("Cannot release bag: " + "; ".join(problems))

    @staticmethod
    def transition(bag_id, new_status, *, actor=None, request=None, reason="",
                   reference="", override=False):
        """Move a bag to new_status with locking, guards, ledger and audit."""
        from audit import services as audit

        with transaction.atomic():
            bag = BloodBag.objects.select_for_update().get(pk=bag_id)
            previous = bag.status

            if previous == new_status:
                raise InventoryError(f"Bag is already {previous}.")
            if not bag.can_transition_to(new_status):
                raise InventoryError(
                    f"Illegal transition {previous} → {new_status}. "
                    f"Allowed: {', '.join(bag.TRANSITIONS.get(previous, [])) or 'none (terminal state)'}."
                )
            is_release = new_status == "AVAILABLE" and previous in ("TESTING", "QUARANTINED", "RETURNED")
            expiry = bag.expires_at
            if is_release and expiry is None:
                expiry = InventoryService._configured_expiry(bag.component, bag.collected_at)
            if new_status in ("AVAILABLE", "RESERVED", "ISSUED"):
                if expiry is None:
                    raise InventoryError("Requires configuration: configure the component shelf life before release.")
                if expiry <= timezone.now():
                    raise InventoryError("Bag is past its deferred date and cannot re-enter usable stock.")
            if is_release:
                InventoryService._guard_release(bag)

            bag.status = new_status
            if is_release:
                bag.released_by = actor
                bag.released_at = timezone.now()
                bag.screening_status = BloodBag.ScreeningStatus.COMPLETE
            update_fields = ["status", "released_by", "released_at", "screening_status"]
            if is_release and bag.expires_at is None:
                bag.expires_at = expiry
                update_fields.append("expires_at")
                audit.log(request, user=actor, action="BLOOD_BAG_EXPIRY_CONFIGURED", module="inventory", obj=bag,
                          before={"expires_at": None}, after={"expires_at": expiry.isoformat()})

            txn_type = _TXN_FOR_STATUS.get(new_status, InventoryTransaction.TxnType.ADJUSTMENT)
            if override:
                txn_type = InventoryTransaction.TxnType.ADJUSTMENT

            InventoryTransaction.objects.create(
                bag=bag, transaction_type=txn_type, previous_status=previous,
                new_status=new_status, actor=actor, reason=reason, reference=reference,
            )
            bag.save(update_fields=update_fields)

            action_map = {
                "AVAILABLE": "BLOOD_BAG_RELEASED", "RESERVED": "BLOOD_BAG_RESERVED",
                "ISSUED": "BLOOD_BAG_ISSUED", "DISCARDED": "BLOOD_BAG_DISCARDED",
                "TESTING": "BLOOD_BAG_TESTING", "REJECTED": "BLOOD_BAG_REJECTED",
                "EXPIRED": "BLOOD_BAG_EXPIRED", "RETURNED": "BLOOD_BAG_RETURNED",
                "TRANSFUSED": "BLOOD_BAG_TRANSFUSED", "QUARANTINED": "BLOOD_BAG_QUARANTINED",
            }
            audit.log(
                request, user=actor, action=action_map.get(new_status, "BLOOD_BAG_STATUS_CHANGED"),
                module="inventory", obj=bag,
                before={"status": previous}, after={"status": new_status},
                description=(f"Bag {bag.bag_code}: {previous} → {new_status}"
                             + (f" (OVERRIDE: {reason})" if override else (f" — {reason}" if reason else ""))),
            )
            if is_release and bag.donation_id:
                from donations.services import DonationService

                DonationService.release_from_inventory(
                    bag.donation_id, actor=actor, request=request, reason=f"Released unit {bag.bag_code}",
                )
            logger.info("BAG %s %s -> %s by %s", bag.bag_code, previous, new_status, actor)
            return bag

    @staticmethod
    def expire_bags(actor=None, request=None):
        """Move past-expiry usable bags to EXPIRED. Idempotent (safe to re-run)."""
        now = timezone.now()
        expired = []
        bag_ids = BloodBag.objects.filter(
            status__in=["AVAILABLE", "RESERVED", "QUARANTINED", "TESTING", "RETURNED"],
            expires_at__lte=now,
        ).values_list("id", flat=True)
        for bag_id in bag_ids:
            try:
                bag = InventoryService.transition(
                    bag_id, "EXPIRED", actor=actor, request=request,
                    reason="Passed deferred date (automated deferred rule)",
                )
                expired.append(bag)
            except InventoryError as exc:
                logger.warning("expire_bags skip bag %s: %s", bag_id, exc)
        return expired

    @staticmethod
    def expiring_soon(days=None):
        if days is None:
            days = expiring_window_days()
        now = timezone.now()
        return BloodBag.objects.filter(
            status__in=["AVAILABLE", "RESERVED"], expires_at__gt=now,
            expires_at__lte=now + timedelta(days=days),
        ).select_related("blood_type", "component", "donor").order_by("expires_at")

    @staticmethod
    def usable_past_expiry():
        """Bags whose date has passed but whose status still reads as usable.

        The expiration rule is a scheduled command, so between runs these bags
        would otherwise be counted as stock. Every usable-status screen excludes
        them by date; this queryset exists to surface them for the rule.
        """
        return BloodBag.objects.filter(
            status__in=USABLE_STATUSES, expires_at__lte=timezone.now(),
        ).select_related("blood_type", "component").order_by("expires_at")

    @staticmethod
    def attention_count():
        """Stock-side work awaiting staff: expiring-soon stock, bags needing the
        expiration rule, and request items that cannot be filled from stock.

        Read-only dashboard/badge aggregate over demo-scale data; it walks open
        demand lines rather than trying to be a reporting engine.
        """
        from requests.services import BloodRequestService

        now = timezone.now()
        days = expiring_window_days()
        expiring = BloodBag.objects.filter(
            status="AVAILABLE", expires_at__gt=now,
            expires_at__lte=now + timedelta(days=days)).count()
        overdue = InventoryService.usable_past_expiry().count()
        return expiring + overdue + BloodRequestService.shortage_item_count()


class CompatibilityService:
    """Configurable compatibility engine.

    Never uses hard-coded compatibility assumptions: a donor type is only
    considered compatible when an ACTIVE CompatibilityRule row (approved by an
    administrator) explicitly allows it for the patient type (+ component).
    Every decision is traceable via the returned rule references.
    """

    @staticmethod
    def compatible_donor_types(patient_type, component=None):
        rules = CompatibilityRule.objects.filter(
            patient_type=patient_type, is_allowed=True, is_active=True
        ).filter(
            Q(component__isnull=True) | Q(component=component)
        )
        return {r.donor_type_id for r in rules}, rules

    @staticmethod
    def is_compatible(patient_type, donor_type, component=None):
        allowed_ids, rules = CompatibilityService.compatible_donor_types(patient_type, component)
        return donor_type.pk in allowed_ids

    @staticmethod
    def find_compatible_inventory(blood_type, component, quantity, *, approved_only=False):
        """Return (bags, shortage) — AVAILABLE, unexpired bags compatible with the
        requested type/component, ordered by earliest expiry (FIFO), limited to
        what is needed. `shortage` = quantity - len(bags)."""
        allowed_ids, rules = CompatibilityService.compatible_donor_types(blood_type, component)
        if approved_only:
            allowed_ids = set(rules.filter(approved_at__isnull=False).values_list("donor_type_id", flat=True))
        if not allowed_ids:
            # No configured rules → nothing may be considered compatible.
            return list(), quantity
        bags = list(
            BloodBag.objects.filter(
                status=BloodBag.Status.AVAILABLE,
                component=component,
                blood_type_id__in=allowed_ids,
                expires_at__gt=timezone.now(),
            ).order_by("expires_at")[:quantity]
        )
        return bags, max(0, quantity - len(bags))

    @staticmethod
    def find_compatible_donors(blood_type, component=None, limit=50):
        """Eligible donors whose own blood type is compatible for the patient —
        used only to build a candidate notification pool. Being listed is NOT a
        medical eligibility determination; donors still require screening."""
        from donors.models import Donor

        allowed_ids, _ = CompatibilityService.compatible_donor_types(blood_type, component)
        if not allowed_ids:
            return Donor.objects.none()
        return (
            Donor.objects.filter(status="ACTIVE", blood_type_id__in=allowed_ids)
            .order_by("-updated_at")[:limit]
        )
