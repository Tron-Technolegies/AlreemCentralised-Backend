from collections import Counter
from decimal import Decimal, InvalidOperation
from uuid import uuid4

import re
import pandas as pd

from openpyxl import load_workbook

from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.db import transaction, IntegrityError

from adminapp.models import Member, Plan


# =====================================================
# BASIC HELPERS
# =====================================================

def blank(value):
    return (
        value is None
        or pd.isna(value)
        or not str(value).strip()
    )


def ident(value):

    if blank(value):
        return None

    text = str(value).strip()

    if not re.fullmatch(r"\d+(?:\.0+)?", text):
        return None

    return str(int(Decimal(text)))


def excel(path, **kwargs):

    return pd.read_excel(
        path,
        dtype=object,
        **kwargs
    )


def normalize_phone(value):

    if blank(value):
        return None

    text = re.sub(
        r"\.0$",
        "",
        str(value).strip()
    )

    text = re.sub(
        r"[\s()+-]",
        "",
        text
    )

    if not text.isdigit():
        raise ValueError("Invalid phone number")

    return text


def contact_key(value):

    if blank(value):
        return ""

    return re.sub(
        r"\D",
        "",
        str(value)
    )[-10:]


# =====================================================
# NORMALIZE FIELD VALUES
# =====================================================

def value(field, raw):

    if blank(raw):
        return None

    # -------------------------------------------------
    # DATE
    # -------------------------------------------------

    if field in ("join_date", "expiry_date"):

        if isinstance(raw, (int, float)):
            raise ValueError("Invalid numeric date")

        result = pd.Timestamp(raw)

        if pd.isna(result):
            raise ValueError("Invalid date")

        return result.date()

    # -------------------------------------------------
    # AGE
    # -------------------------------------------------

    if field == "age":

        try:

            number = Decimal(str(raw))

            if not number.is_finite():
                return None

            age = int(number)

            if number != age or not 0 <= age <= 120:
                return None

            return age

        except (
            ValueError,
            InvalidOperation,
            OverflowError
        ):
            return None

    # -------------------------------------------------
    # EMAIL
    # -------------------------------------------------

    if field == "email":

        email = str(raw).strip()

        try:
            validate_email(email)
            return email

        except ValidationError:
            return None

    # -------------------------------------------------
    # PHONE
    # -------------------------------------------------

    if field == "phone":

        return normalize_phone(raw)

    # -------------------------------------------------
    # PAYMENT
    # -------------------------------------------------

    if field in ("paid_amount", "due_amount"):

        amount = Decimal(str(raw))

        if not amount.is_finite() or amount < 0:
            raise ValueError("Invalid payment amount")

        return amount

    # -------------------------------------------------
    # PLAN
    # -------------------------------------------------

    if field == "plan_id":
        return raw

    return str(raw).strip()


# =====================================================
# READ MEMBERS EXCEL
# =====================================================

def read_members(path, header, id_column):

    result = {}
    blocked = set()
    seen = set()

    workbook = load_workbook(
        path,
        read_only=True,
        data_only=True
    )

    try:

        rows = workbook.active.iter_rows(
            values_only=True
        )

        if header:

            headers = next(rows)

            expected = {
                0: "MBID",
                1: "MBMEMBERID",
                2: "MBJOINDT",
                3: "MBNAME",
                4: "MBADDR1",
                7: "MBPHONE1",
                9: "MBEMAIL",
                10: "MBGENDER",
                18: "MBDUEDT",
                21: "MBSERIAL",
                29: "MBAGE",
            }

            if any(
                str(headers[i]).strip().upper() != name
                for i, name in expected.items()
            ):

                raise CommandError(
                    "Unexpected MEMBERS column layout"
                )

        for row in rows:

            if not row or all(blank(x) for x in row):
                continue

            key = ident(row[id_column])

            if not key:
                continue

            if key in seen:
                blocked.add(key)

            seen.add(key)

            # Reject malformed or shifted rows

            if (
                len(row) < 35
                or any(
                    not blank(x)
                    for x in row[35:]
                )
                or ident(row[1]) != ident(row[21])
            ):

                blocked.add(key)
                continue

            result[key] = {
                "name": row[3],
                "location": row[4],
                "phone": row[7],
                "email": row[9],
                "gender": row[10],
                "age": row[29],
                "join_date": row[2],
                "expiry_date": row[18],
            }

    finally:

        workbook.close()

    return result, blocked, seen


# =====================================================
# READ MEMBERSHIP EXCEL
# =====================================================

def memberships(old_path, new_path):

    old = excel(old_path)

    old.columns = [
        str(column).strip().upper()
        for column in old.columns
    ]

    required = {
        "VID",
        "MSMEMBER",
        "MSSCHEME",
        "MSSTARTDT",
        "MSTOTALFEE",
        "MSRECEIVEDAMT",
    }

    if (
        not required.issubset(old.columns)
        or not old.columns.is_unique
    ):

        raise CommandError(
            "Invalid old MEMBERSHIPS headers"
        )

    new = excel(
        new_path,
        header=None
    )

    if new.shape[1] != len(old.columns):

        raise CommandError(
            "Membership column counts differ"
        )

    new.columns = old.columns

    def latest(df):

        result = {}
        blocked = set()

        for _, row in df.iterrows():

            if all(blank(v) for v in row):
                continue

            key = ident(row["MSMEMBER"])

            if not key:

                raise CommandError(
                    "Invalid membership member ID"
                )

            try:

                raw_start = row["MSSTARTDT"]

                if isinstance(raw_start, (int, float)):
                    raise ValueError("Invalid start date")

                start = pd.Timestamp(raw_start)

                vid = ident(row["VID"])

                if pd.isna(start) or not vid:
                    raise ValueError("Invalid membership")

                order = (
                    start,
                    int(vid)
                )

            except Exception:

                blocked.add(key)
                continue

            if (
                key in result
                and order == result[key][0]
            ):

                blocked.add(key)

            if (
                key not in result
                or order > result[key][0]
            ):

                result[key] = (
                    order,
                    row
                )

        return {
            key: item[1]
            for key, item in result.items()
        }, blocked

    old_records, old_blocked = latest(old)

    new_records, new_blocked = latest(new)

    return (
        old_records,
        new_records,
        old_blocked | new_blocked
    )


# =====================================================
# MANAGEMENT COMMAND
# =====================================================

class Command(BaseCommand):

    help = (
        "Safely synchronize GymCare members "
        "and import new members"
    )

    def add_arguments(self, parser):

        for arg in (
            "old_members",
            "new_members",
            "old_memberships",
            "new_memberships",
            "schemes",
        ):

            parser.add_argument(arg)

        parser.add_argument(
            "--tenant-id",
            type=int,
            required=True
        )

        parser.add_argument(
            "--member-id-column",
            type=int,
            choices=[0, 1],
            default=0
        )

        parser.add_argument(
            "--apply",
            action="store_true"
        )

        parser.add_argument(
            "--dry-run",
            action="store_true"
        )

        parser.add_argument(
            "--create-new",
            action="store_true"
        )

        parser.add_argument(
            "--new-only",
            action="store_true",
            help="Import new members without updating existing members"
        )

        parser.add_argument(
            "--branch-id",
            type=int,
            default=None
        )

    # =================================================
    # EXECUTE
    # =================================================

    @transaction.atomic
    def handle(self, *args, **options):

        if options["apply"] and options["dry_run"]:

            raise CommandError(
                "Choose --apply or --dry-run"
            )

        tenant_id = options["tenant_id"]

        apply = options["apply"]

        new_only = options["new_only"]

        create_new = (
            options["create_new"]
            or new_only
        )

        counts = Counter()

        # ---------------------------------------------
        # READ MEMBERS
        # ---------------------------------------------

        old_members, old_blocked, old_seen = read_members(
            options["old_members"],
            True,
            options["member_id_column"]
        )

        new_members, new_blocked, _ = read_members(
            options["new_members"],
            False,
            options["member_id_column"]
        )

        # ---------------------------------------------
        # READ MEMBERSHIPS
        # ---------------------------------------------

        (
            old_memberships,
            new_memberships,
            membership_blocked
        ) = memberships(
            options["old_memberships"],
            options["new_memberships"]
        )

        # ---------------------------------------------
        # EXISTING MEMBERS
        # ---------------------------------------------

        queryset = Member.objects.filter(
            tenant_id=tenant_id
        )

        if apply:

            queryset = queryset.select_for_update()

        existing = list(queryset)

        lookup = {}
        duplicates = set()

        for member in existing:

            key = ident(member.mbid)

            if not key:
                continue

            if key in lookup:

                duplicates.add(key)

            lookup[key] = member

        # ---------------------------------------------
        # SAFETY CHECK
        # ---------------------------------------------

        if (
            not old_members
            or len(
                set(old_members) & set(lookup)
            ) < 0.8 * len(old_members)
        ):

            raise CommandError(
                "MBID overlap below 80%. "
                "Verify tenant and database."
            )

        if (
            not old_memberships
            or len(
                set(old_memberships) & old_seen
            ) < 0.8 * min(
                len(old_memberships),
                len(old_seen)
            )
        ):

            raise CommandError(
                "Membership IDs do not match member IDs"
            )

        # ---------------------------------------------
        # READ SCHEME MAPPING
        # ---------------------------------------------

        schemes = excel(
            options["schemes"],
            header=None
        )

        scheme_names = {}

        ambiguous_schemes = set()

        for _, row in schemes.iterrows():

            raw_id = str(
                row.iloc[0]
            ).strip()

            name = str(
                row.iloc[1]
            ).strip().casefold()

            # Fix confirmed corrupted GymCare scheme ID

            if (
                raw_id == "\ufffd\ufffd9"
                and name == "1 month only"
            ):

                raw_id = "9"

            key = ident(raw_id)

            if not key or blank(row.iloc[1]):
                continue

            if (
                key in scheme_names
                and scheme_names[key] != name
            ):

                ambiguous_schemes.add(key)

            scheme_names[key] = name

        # ---------------------------------------------
        # EXISTING DJANGO PLANS
        # ---------------------------------------------

        plans = {}

        ambiguous_plans = set()

        for plan in Plan.objects.filter(
            tenant_id=tenant_id
        ):

            name = plan.name.strip().casefold()

            if name in plans:

                ambiguous_plans.add(name)

            plans[name] = plan.pk

        # ---------------------------------------------
        # MEMBERSHIP ENRICHMENT
        # ---------------------------------------------

        def enrich(data, membership):

            data = dict(data)

            if membership is None:
                return data

            scheme_id = ident(
                membership["MSSCHEME"]
            )

            scheme_name = scheme_names.get(
                scheme_id
            )

            if (
                scheme_id not in ambiguous_schemes
                and scheme_name not in ambiguous_plans
                and scheme_name in plans
            ):

                data["plan_id"] = plans[scheme_name]

            try:

                total = value(
                    "due_amount",
                    membership["MSTOTALFEE"]
                )

                paid = value(
                    "paid_amount",
                    membership["MSRECEIVEDAMT"]
                )

                if (
                    total is not None
                    and paid is not None
                    and paid <= total
                ):

                    data["paid_amount"] = paid

                    data["due_amount"] = total - paid

            except (
                ValueError,
                InvalidOperation
            ):

                pass

            return data

        # ---------------------------------------------
        # BRANCH
        # ---------------------------------------------

        branch = None

        if create_new:

            branch_field = Member._meta.get_field(
                "branch"
            )

            if options["branch_id"] is not None:

                branch_model = (
                    branch_field.remote_field.model
                )

                branch = branch_model.objects.filter(
                    pk=options["branch_id"],
                    tenant_id=tenant_id
                ).first()

                if branch is None:

                    raise CommandError(
                        "Invalid tenant branch"
                    )

                if not getattr(branch, "is_active", True):

                    raise CommandError(
                        "Selected branch is inactive"
                    )

            elif not branch_field.null:

                raise CommandError(
                    "A branch is required. Use --branch-id."
                )

        # ---------------------------------------------
        # REPORT
        # ---------------------------------------------

        def report(key, message):

            counts[message] += 1

            self.stdout.write(
                f"MBID {key}: {message}"
            )

        # ---------------------------------------------
        # UNSAFE ROWS
        # ---------------------------------------------

        blocked = (
            old_blocked
            | new_blocked
            | duplicates
        )

        for key in sorted(blocked):

            report(
                key,
                "unsafe row skipped"
            )

        # ---------------------------------------------
        # EXISTING CONTACTS
        # ---------------------------------------------

        phones = {
            contact_key(member.phone)
            for member in existing
            if contact_key(member.phone)
        }

        emails = {
            str(member.email).strip().casefold()
            for member in existing
            if not blank(member.email)
        }

        # =================================================
        # PROCESS EACH MEMBER
        # =================================================

        for key, new_data in new_members.items():

            if key in blocked:
                continue

            member = lookup.get(key)

            old_data = old_members.get(key)

            # -----------------------------------------
            # NEW ONLY MODE
            # -----------------------------------------

            if new_only and member is not None:

                counts["existing members preserved"] += 1

                continue

            # -----------------------------------------
            # IDENTITY CONFLICT
            # -----------------------------------------

            if old_data is not None and all(

                not blank(old_data.get(field))
                and not blank(new_data.get(field))
                and str(old_data[field]).strip()
                != str(new_data[field]).strip()

                for field in ("name", "phone")

            ):

                report(
                    key,
                    "identity conflict skipped"
                )

                continue

            # -----------------------------------------
            # MEMBERSHIP DETAILS
            # -----------------------------------------

            if key in membership_blocked:

                report(
                    key,
                    "membership conflict skipped"
                )

                continue

            new_data = enrich(
                new_data,
                new_memberships.get(key)
            )

            if old_data is not None:

                old_data = enrich(
                    old_data,
                    old_memberships.get(key)
                )

            # =================================================
            # CREATE NEW MEMBERS
            # =================================================

            if member is None:

                # Never recreate an old member
                # missing from the current database.

                if key in old_seen:

                    report(
                        key,
                        "old member missing; skipped"
                    )

                    continue

                if not create_new:

                    report(
                        key,
                        "new member candidate"
                    )

                    continue

                try:

                    fields = {
                        field: value(field, raw)
                        for field, raw in new_data.items()
                        if not blank(raw)
                    }

                    required = (
                        "name",
                        "phone",
                        "join_date",
                        "expiry_date",
                        "plan_id",
                        "paid_amount",
                        "due_amount",
                    )

                    missing = [
                        field
                        for field in required
                        if (
                            field not in fields
                            or fields[field] is None
                            or fields[field] == ""
                        )
                    ]

                    if missing:

                        raise ValueError(
                            "Missing fields: "
                            + ", ".join(missing)
                        )

                    if (
                        fields["expiry_date"]
                        < fields["join_date"]
                    ):

                        raise ValueError(
                            "Expiry date before joining date"
                        )

                    # ---------------------------------
                    # DUPLICATE CONTACT
                    # ---------------------------------

                    phone = contact_key(
                        fields["phone"]
                    )

                    email = fields.get("email")

                    email_key = (
                        email.strip().casefold()
                        if email
                        else None
                    )

                    if not phone:

                        raise ValueError(
                            "Missing phone number"
                        )

                    if (
                        phone in phones
                        or (
                            email_key
                            and email_key in emails
                        )
                    ):

                        report(
                            key,
                            "duplicate contact skipped"
                        )

                        continue

                    # ---------------------------------
                    # NORMALIZE GENDER
                    # ---------------------------------

                    gender = str(
                        fields.get("gender") or ""
                    ).strip().upper()

                    gender_field = (
                        Member._meta.get_field("gender")
                    )

                    gender_choices = [
                        choice
                        for choice, label
                        in gender_field.flatchoices
                        if choice not in (None, "")
                    ]

                    aliases = {
                        "M": {"M", "MALE"},
                        "MALE": {"M", "MALE"},
                        "F": {"F", "FEMALE"},
                        "FEMALE": {"F", "FEMALE"},
                    }

                    accepted = aliases.get(
                        gender,
                        {gender}
                    )

                    for choice in gender_choices:

                        if (
                            str(choice).upper()
                            in accepted
                        ):

                            fields["gender"] = choice

                            break

                    # ---------------------------------
                    # CREATE MEMBER OBJECT
                    # ---------------------------------

                    obj = Member(
                        id=str(uuid4()),
                        tenant_id=tenant_id,
                        branch=branch,
                        mbid=key,
                        **fields
                    )

                    obj.full_clean()

                    # ---------------------------------
                    # WRITE INDIVIDUAL RECORD
                    # ---------------------------------

                    if apply:

                        # A failed insert does not
                        # roll back successful members.

                        with transaction.atomic():

                            Member.objects.bulk_create(
                                [obj]
                            )

                    phones.add(phone)

                    if email_key:

                        emails.add(email_key)

                    existing.append(obj)

                    lookup[key] = obj

                    report(
                        key,
                        (
                            "new member created"
                            if apply
                            else "new member would create"
                        )
                    )

                except (
                    ValidationError,
                    ValueError,
                    InvalidOperation,
                    IntegrityError,
                    OverflowError
                ) as error:

                    report(
                        key,
                        "new member skipped"
                    )

                    self.stdout.write(
                        f"MBID {key} | ERROR: {error}"
                    )

                continue

            # =================================================
            # UPDATE EXISTING MEMBERS
            # =================================================

            if old_data is None:

                report(
                    key,
                    "no old baseline; skipped"
                )

                continue

            allowed_fields = (
                "expiry_date",
                "plan_id",
                "paid_amount",
                "due_amount",
            )

            changes = {}

            conflict = False

            for field in allowed_fields:

                if (
                    field not in old_data
                    or field not in new_data
                    or blank(old_data[field])
                    or blank(new_data[field])
                ):

                    continue

                try:

                    old_value = value(
                        field,
                        old_data[field]
                    )

                    new_value = value(
                        field,
                        new_data[field]
                    )

                    current_value = value(
                        field,
                        getattr(member, field)
                    )

                    # Do not update unchanged values

                    if (
                        old_value == new_value
                        or current_value == new_value
                    ):

                        continue

                    # Preserve independent DB changes

                    if current_value != old_value:

                        report(
                            key,
                            f"conflict {field}"
                        )

                        conflict = True

                        break

                    if field != "plan_id":

                        model_field = (
                            Member._meta.get_field(field)
                        )

                        new_value = model_field.clean(
                            new_value,
                            member
                        )

                    changes[field] = new_value

                except Exception as error:

                    self.stdout.write(
                        f"MBID {key} | {field} | ERROR: {error}"
                    )

                    conflict = True

                    break

            if conflict:

                counts["conflicting members skipped"] += 1

                continue

            if not changes:

                counts["unchanged members"] += 1

                continue

            # ---------------------------------------------
            # SHOW EXACT CHANGES
            # ---------------------------------------------

            for field, new_value in changes.items():

                self.stdout.write(
                    f"MBID {key} | {field} | "
                    f"OLD: {getattr(member, field)} | "
                    f"NEW: {new_value}"
                )

            # ---------------------------------------------
            # UPDATE CHANGED FIELDS ONLY
            # ---------------------------------------------

            if apply:

                Member.objects.filter(
                    pk=member.pk,
                    tenant_id=tenant_id
                ).update(
                    **changes
                )

            for field, new_value in changes.items():

                setattr(
                    member,
                    field,
                    new_value
                )

            report(
                key,
                "existing member updated"
                if apply
                else "existing member would update"
            )

        # =================================================
        # FINAL SUMMARY
        # =================================================

        self.stdout.write(
            "\n" + "=" * 55
        )

        self.stdout.write(
            "GYMCARE SYNCHRONIZATION SUMMARY"
        )

        self.stdout.write(
            "=" * 55
        )

        for label, total in counts.items():

            self.stdout.write(
                f"{label}: {total}"
            )

        self.stdout.write(
            "=" * 55
        )

        if apply:

            self.stdout.write(
                self.style.SUCCESS(
                    "APPLIED SUCCESSFULLY"
                )
            )

        else:

            self.stdout.write(
                self.style.WARNING(
                    "PREVIEW ONLY — NO DATABASE WRITES"
                )
            )