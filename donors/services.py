"""DonorEligibilityService — configurable eligibility engine.

SAFETY: The *mechanism* lives here; the *values* (intervals, age limits,
weight minimums, deferral periods) are institutional configuration stored in
SystemSetting (category "eligibility"). Nothing clinical is hard-coded. When a
rule value is not configured, the engine returns REQUIRES_STAFF_REVIEW rather
than inventing a threshold. Final eligibility is always a staff decision —
the engine only summarises configured rules.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from core.text import uppercase, uppercase_fields
from donors.interview import (ALL_ITEMS, FEMALE_SECTION, SECTION_BY_KEY, SHEET_DATE_FIELDS,
                              SHEET_TEXT_FIELDS)

# Donor fields the interview sheet prints: stored in the same upper case the
# document shows, so the record and the paper can never disagree.
DONOR_TEXT_FIELDS = ("first_name", "middle_name", "last_name", "email",
                     "contact_number", "address", "municipality", "province")

# SystemSetting keys used by the engine (values set by the institution):
ELIGIBILITY_KEYS = {
    "min_donation_interval_days": ("int", "Minimum days between whole-blood donations"),
    "min_age_years": ("int", "Minimum donor age"),
    "max_age_years": ("int", "Maximum donor age"),
    "min_weight_kg": ("int", "Minimum donor weight (kg), checked at screening"),
    "max_donations_per_year": ("int", "Maximum donations per rolling 12 months"),
}


@dataclass
class EligibilityResult:
    status: str  # ELIGIBLE | NOT_ELIGIBLE | DEFERRED | NEXT_DONATION | REQUIRES_STAFF_REVIEW
    reasons: list = field(default_factory=list)
    next_eligible_date: object = None

    @property
    def is_eligible(self):
        return self.status == "ELIGIBLE"


SCREENING_MEASUREMENTS = (
    ("weight_kg", "Weight", "kg", "0.1"),
    ("temperature_c", "Temperature", "°C", "0.1"),
    ("hemoglobin_gdl", "Hemoglobin", "g/dL", "0.1"),
    ("bp_systolic", "Systolic pressure", "mmHg", "1"),
    ("bp_diastolic", "Diastolic pressure", "mmHg", "1"),
    ("pulse_bpm", "Pulse", "bpm", "1"),
)


class ScreeningMeasurementService:
    @staticmethod
    def minimum_weight():
        from settings_app.services import get_int_setting

        minimum = get_int_setting("min_weight_kg")
        return minimum if minimum and minimum > 0 else None

    @classmethod
    def errors(cls, measurements, *, clearing):
        errors = {}
        for name, _, unit, _ in SCREENING_MEASUREMENTS:
            value = measurements.get(name)
            if value is not None and value <= 0:
                errors[name] = f"Enter a measurement greater than zero in {unit}."

        systolic = measurements.get("bp_systolic")
        diastolic = measurements.get("bp_diastolic")
        if systolic is not None and diastolic is not None:
            if not errors.keys() & {"bp_systolic", "bp_diastolic"} and systolic <= diastolic:
                errors["bp_systolic"] = "Systolic pressure must be higher than diastolic pressure."
        elif systolic is not None:
            errors["bp_diastolic"] = "Enter the diastolic pressure to complete the reading."
        elif diastolic is not None:
            errors["bp_systolic"] = "Enter the systolic pressure to complete the reading."

        if clearing:
            minimum = cls.minimum_weight()
            weight = measurements.get("weight_kg")
            if minimum is None:
                errors["result"] = "Requires configuration: set the minimum donor weight before clearing."
            elif weight is None:
                errors["weight_kg"] = "Enter the donor's weight in kg before clearing."
            elif "weight_kg" not in errors and weight < minimum:
                errors["weight_kg"] = f"Clearing requires at least the configured minimum of {minimum} kg."
        return errors


class DonorEligibilityService:
    @staticmethod
    def _rule(key):
        from settings_app.services import get_setting
        return get_setting(key, None)

    @staticmethod
    def evaluate(donor, when=None) -> EligibilityResult:
        today = when or timezone.localdate()
        if isinstance(today, datetime):
            today = timezone.localdate(today) if timezone.is_aware(today) else today.date()
        reasons = []
        review_reasons = []

        # 1. Donor status (institutional decision recorded on the donor)
        if donor.status == Donor_Status.PERM_DEFERRED:
            return EligibilityResult("NOT_ELIGIBLE",
                                     [f"Permanently deferred. {donor.deferral_reason}".strip()])
        if donor.status == Donor_Status.BLACKLISTED:
            return EligibilityResult("NOT_ELIGIBLE",
                                     [f"Restricted/blacklisted. {donor.deferral_reason}".strip()])
        if donor.status == Donor_Status.INACTIVE:
            return EligibilityResult("NOT_ELIGIBLE", ["Donor record is inactive."])
        if donor.status == Donor_Status.TEMP_DEFERRED:
            until = donor.deferred_until
            if until and until > today:
                return EligibilityResult("DEFERRED",
                                         [f"Temporarily deferred until {until:%b %d, Y}. {donor.deferral_reason}".strip()],
                                         next_eligible_date=until)
            reasons.append("Previous temporary deferral period has passed — staff review advised.")

        # 2. Latest screening outcome
        latest_screening = donor.screenings.order_by("-performed_at").first()
        if latest_screening:
            if latest_screening.result == "REJECTED":
                return EligibilityResult("NOT_ELIGIBLE",
                                         [f"Rejected at screening on {latest_screening.performed_at:%b %d, Y}."])
            if latest_screening.result == "REQUIRES_REVIEW":
                review_reasons.append("The latest screening was saved with a pending decision.")
            if latest_screening.result == "DEFERRED" and latest_screening.deferral_days:
                until = (latest_screening.performed_at + timedelta(days=latest_screening.deferral_days)).date()
                if until > today:
                    return EligibilityResult("DEFERRED",
                                             [f"Deferred by screening until {until:%b %d, Y} ({latest_screening.deferral_days} days)."],
                                             next_eligible_date=until)

        # 3. Age window (configured)
        min_age = DonorEligibilityService._rule("min_age_years")
        max_age = DonorEligibilityService._rule("max_age_years")
        if min_age is not None and donor.age < int(min_age):
            return EligibilityResult("NOT_ELIGIBLE",
                                     [f"Donor is {donor.age}; configured minimum age is {min_age}."])
        if max_age is not None and donor.age > int(max_age):
            return EligibilityResult("NOT_ELIGIBLE",
                                     [f"Donor is {donor.age}; configured maximum age is {max_age}."])

        # 4. Donation interval (configured)
        interval = DonorEligibilityService._rule("min_donation_interval_days")
        last = donor.last_donation
        next_eligible = None
        if last:
            if interval is None:
                review_reasons.append(
                    "Requires configuration: the minimum donation interval is missing. Unable to verify the last donation "
                    f"({last.donation_date:%b %d, Y})."
                )
            else:
                next_eligible = last.donation_date + timedelta(days=int(interval))

        # 5. Rolling-year donation cap (configured, optional)
        cap = DonorEligibilityService._rule("max_donations_per_year")
        if cap is not None:
            since = today - timedelta(days=365)
            count = donor.donations.filter(
                status__in=["COLLECTED", "TESTING", "RELEASED"], donation_date__gte=since
            ).count()
            if count >= int(cap):
                return EligibilityResult(
                    "NOT_ELIGIBLE",
                    [f"Donor has {count} donation(s) in the past 12 months; configured maximum is {cap}."],
                )

        if review_reasons:
            return EligibilityResult("REQUIRES_STAFF_REVIEW", review_reasons + reasons, next_eligible_date=next_eligible)
        if next_eligible and next_eligible > today:
            return EligibilityResult(
                "NEXT_DONATION",
                [f"Last donation {last.donation_date:%b %d, Y}. Configured interval is {interval} days."],
                next_eligible_date=next_eligible,
            )
        return EligibilityResult("ELIGIBLE", reasons or ["All configured eligibility rules satisfied."],
                                 next_eligible_date=next_eligible)


# Local alias to avoid importing Donor at module import time (app-loading order).
class Donor_Status:
    ACTIVE = "ACTIVE"
    TEMP_DEFERRED = "TEMP_DEFERRED"
    PERM_DEFERRED = "PERM_DEFERRED"
    INACTIVE = "INACTIVE"
    BLACKLISTED = "BLACKLISTED"


class InterviewSheetService:
    """The printable donor interview sheet: generation, pre-fill and saving.

    The sheet is generated automatically as soon as a donor record exists, so
    the clinic never starts from a blank page: identity, address and contact
    details come from the donor record, and the questionnaire the applicant
    answered at registration pre-answers the same items here.

    A blank answer stays blank: the system does not infer "No" from silence,
    because a printed form must never claim an answer the donor did not give.
    Saving never changes donor status or eligibility - this records the
    interview, it does not decide anything (agents.md rule 1).
    """

    @staticmethod
    def ensure_for_donor(donor, *, registration=None, actor=None, request=None):
        """Return the donor's sheet, generating and pre-filling it once."""
        from audit import services as audit
        from donors.models import DonorInterviewSheet, InterviewAnswer

        interview = getattr(registration, "interview", None) if registration else None
        sheet, created = DonorInterviewSheet.objects.get_or_create(
            donor=donor,
            defaults={"registration": registration,
                      **InterviewSheetService._signup_personal_data(donor, interview)},
        )
        if not created:
            return sheet

        InterviewAnswer.objects.bulk_create(
            [InterviewAnswer(sheet=sheet, item_key=item.key) for item in ALL_ITEMS])
        prefill_note = ""
        if interview is not None:
            copied = InterviewSheetService._apply_signup_declaration(sheet, interview)
            if copied:
                prefill_note = (f" {copied} answer(s) pre-filled from the registration "
                                "self-declaration.")
        audit.log(request, user=actor, action="INTERVIEW_SHEET_CREATED", module="donors",
                  obj=sheet,
                  description=(f"Interview sheet generated for donor {donor.donor_code} "
                               f"({donor.full_name})." + prefill_note))
        return sheet

    @staticmethod
    def _signup_personal_data(donor, interview):
        from donors.interview import SIGNUP_PERSONAL_FIELDS

        values = {"address_street": uppercase(donor.registered_address)}
        if interview is not None and interview.personal_data:
            values["address_street"] = uppercase(donor.address)
            values.update({name: uppercase(interview.personal_data.get(name))
                           for name in SIGNUP_PERSONAL_FIELDS})
        return values

    @staticmethod
    def _registration_answers(interview, *, female):
        """Build the same answer and date rows for preview and approval."""
        from donors.models import InterviewAnswer

        answers = {}
        for item in ALL_ITEMS:
            if not female and SECTION_BY_KEY.get(item.key) == FEMALE_SECTION:
                continue
            value = getattr(interview, item.key.lower(), None)
            if value is None:
                continue
            if item.kind == "DATE":
                row = InterviewAnswer(item_key=item.key, remarks=value.strftime("%d %b %Y"))
            else:
                row = InterviewAnswer(item_key=item.key, answer="YES" if value else "NO")
            answers[item.key] = row
        return answers

    @staticmethod
    def _apply_signup_declaration(sheet, interview):
        """Copy the sign-up declaration onto the official items it answers."""
        from donors.models import InterviewAnswer

        rows = sheet.answer_map()
        # The female-donor block is not asked of anybody else: copying a
        # "No" there would record an answer the donor was never asked for.
        female = sheet.donor.sex == "FEMALE"
        values = InterviewSheetService._registration_answers(interview, female=female)
        changed = []
        for key, source in values.items():
            row = rows[key]
            row.answer = source.answer
            row.remarks = source.remarks
            changed.append(row)
        if changed:
            InterviewAnswer.objects.bulk_update(changed, ["answer", "remarks"])
        return len(changed)

    @staticmethod
    def preview_for_registration(registration):
        """The sheet approval *will* create, built in memory for staff review.

        Nothing is written and nothing is audited: this is the same pre-fill
        :meth:`ensure_for_donor` performs at approval, so staff can verify the
        data while the registration is still PENDING. The transient donor
        carries a PREVIEW- reference (no donor code exists yet) and the
        applicant's declared sex, so the female-donor block is shown only when
        approval will show it.

        Returns ``(sheet, answers)`` where ``answers`` is a plain
        ``{item key: InterviewAnswer}`` map: ``sheet.answers`` must not be
        queried because the transient sheet has no primary key.
        """
        return InterviewSheetService._preview_for(
            registration,
            interview=getattr(registration, "interview", None),
            reference=f"PREVIEW-{registration.pk:05d}",
        )

    @staticmethod
    def preview_for_application(data, answers):
        """The sheet a validated application will create, before it is submitted.

        ``data`` is the registration form's ``cleaned_data`` and ``answers`` the
        dict its ``interview_answers()`` produces, so the service stays unaware
        of the form. Nothing is written: the applicant reviews exactly what the
        clinic will receive without creating an account, a registration, a donor
        record or an interview sheet.
        """
        from accounts.models import RegistrationInterview, RegistrationRequest

        registration = RegistrationRequest(
            role=data["role"],
            first_name=data["first_name"],
            middle_name=data.get("middle_name") or "",
            last_name=data["last_name"],
            email=data.get("email", ""),
            phone=data["phone"],
            sex=data.get("sex") or RegistrationRequest.Sex.UNDISCLOSED,
            date_of_birth=data.get("date_of_birth"),
            address=data.get("address") or "",
            municipality=data.get("municipality") or "",
            province=data.get("province") or "",
            blood_type=data.get("blood_type"),
        )
        interview = RegistrationInterview(registration=registration, **(answers or {}))
        return InterviewSheetService._preview_for(
            registration, interview=interview, reference="PREVIEW")

    @staticmethod
    def _preview_for(registration, *, interview, reference):
        """Shared in-memory donor + sheet + pre-filled answers for a preview."""
        from donors.models import Donor, DonorInterviewSheet

        donor = Donor(
            donor_code=reference,
            first_name=registration.first_name,
            middle_name=registration.middle_name,
            last_name=registration.last_name,
            date_of_birth=registration.date_of_birth,
            sex=registration.sex or Donor.Sex.UNDISCLOSED,
            contact_number=registration.phone,
            email=registration.email,
            address=registration.address,
            municipality=registration.municipality,
            province=registration.province,
            blood_type=registration.blood_type,
        )
        # Registrations are normalised when submitted; a row that predates that
        # rule (or form data) is normalised here so the preview always shows
        # what will print.
        uppercase_fields(donor, DONOR_TEXT_FIELDS)
        sheet = DonorInterviewSheet(
            donor=donor,
            registration=registration,
            **InterviewSheetService._signup_personal_data(donor, interview),
        )
        # The female-donor block follows the donor's sex, exactly as it will
        # when approval generates the real sheet.
        female = donor.sex == Donor.Sex.FEMALE
        answers = (InterviewSheetService._registration_answers(interview, female=female)
                   if interview is not None else {})
        return sheet, answers

    @staticmethod
    def initial_data(sheet):
        """Initial values for the editable form, straight from the record."""
        data = {name: getattr(sheet, name) for name in SHEET_TEXT_FIELDS}
        data.update({name: getattr(sheet, name) for name in SHEET_DATE_FIELDS})
        data["cue_choice"] = sheet.cue_choice
        data["mark_complete"] = sheet.is_completed
        for key, answer in sheet.answer_map().items():
            data[f"answer_{key}"] = answer.answer
            data[f"remarks_{key}"] = answer.remarks
        return data

    @staticmethod
    def progress(sheet):
        """(answered YES/NO items, YES/NO items in total, remarks written)."""
        yesno = {item.key for item in ALL_ITEMS if item.kind == "YESNO"}
        rows = list(sheet.answers.all())
        answered = sum(1 for row in rows if row.item_key in yesno and row.answer)
        remarks = sum(1 for row in rows if row.remarks.strip())
        return answered, len(yesno), remarks

    @staticmethod
    def section_rows(sheet):
        """The recorded answers grouped by official section (read-only view)."""
        from donors.interview import SECTIONS

        answers = sheet.answer_map()
        groups = []
        for section in SECTIONS:
            rows = []
            for item in section.items:
                answer = answers.get(item.key)
                rows.append({
                    "item": item,
                    "answer": answer.answer if answer else "",
                    "answer_display": (answer.get_answer_display()
                                       if answer and answer.answer else ""),
                    "remarks": answer.remarks if answer else "",
                })
            groups.append({"section": section, "rows": rows})
        return groups

    @staticmethod
    def save(sheet, *, data, actor, request=None):
        """Persist one form submission, including the completion state."""
        from audit import services as audit
        from donors.models import DonorInterviewSheet, InterviewAnswer

        was_completed = sheet.is_completed
        completing = bool(data.get("mark_complete"))
        before = {"status": sheet.status, "cue_choice": sheet.cue_choice}
        with transaction.atomic():
            # Only keys actually submitted are applied: a partial save (an API
            # caller, a script) must not blank fields the form did not send -
            # the pre-filled address would otherwise disappear on every save.
            # Values are stored exactly as they print: one case for the working
            # form, the preview and the PDF.
            for name in SHEET_TEXT_FIELDS:
                if name in data:
                    setattr(sheet, name, uppercase(data.get(name)))
            for name in SHEET_DATE_FIELDS:
                if name in data:
                    setattr(sheet, name, data.get(name) or None)
            if "cue_choice" in data:
                sheet.cue_choice = data.get("cue_choice") or ""
            if completing and not was_completed:
                sheet.status = DonorInterviewSheet.Status.COMPLETED
                sheet.completed_at = timezone.now()
                sheet.completed_by = actor
            elif not completing and was_completed:
                sheet.status = DonorInterviewSheet.Status.DRAFT
                sheet.completed_at = None
                sheet.completed_by = None
            sheet.save()
            for item in ALL_ITEMS:
                InterviewAnswer.objects.update_or_create(
                    sheet=sheet, item_key=item.key,
                    defaults={"answer": data.get(f"answer_{item.key}") or "",
                              "remarks": (data.get(f"remarks_{item.key}") or "").strip()})

            if sheet.is_completed and not was_completed:
                action, verb = "INTERVIEW_SHEET_COMPLETED", "completed and signed"
            elif was_completed and not sheet.is_completed:
                action, verb = "INTERVIEW_SHEET_REOPENED", "reopened for amendment"
            elif was_completed:
                action, verb = "INTERVIEW_SHEET_AMENDED", "amended after signing"
            else:
                action, verb = "INTERVIEW_SHEET_UPDATED", "saved as a draft"
            answered, total, remarks = InterviewSheetService.progress(sheet)
            audit.log(request, user=actor, action=action, module="donors", obj=sheet,
                      before=before, after={"status": sheet.status, "cue_choice": sheet.cue_choice},
                      description=(f"Interview sheet for donor {sheet.donor.donor_code} {verb}; "
                                   f"{answered}/{total} YES/NO items answered, "
                                   f"{remarks} remark(s)."))
        return sheet
