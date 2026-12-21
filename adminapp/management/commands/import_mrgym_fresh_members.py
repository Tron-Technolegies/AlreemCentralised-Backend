
from collections import Counter
from datetime import date, datetime
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from django.utils import timezone
from openpyxl import load_workbook

from adminapp.models import Member, Tenant
from adminapp.membership_service import (
    calculate_member_status,
    get_membership_grace_days,
)


EXPECTED_COUNT = 1500

REQUIRED_HEADERS = (
    "MBID",
    "MBMEMBERID",
    "MBNAME",
    "MBPHONE1",
    "MBEMAIL",
    "MBGENDER",
    "MBAGE",
    "MBJOINDT",
    "MBDUEDT",
    "MBADDR1",
    "MBSERIAL",
    "MBONHOLD",
)


def as_text(value):

    if value is None:
        return ""

    if isinstance(value, float) and value.is_integer():
        value = int(value)

    return str(value).strip()


def parse_date(value, label, row_number):

    try:

        if isinstance(value, datetime):
            result = value.date()

        elif isinstance(value, date):
            result = value

        else:
            result = datetime.fromisoformat(
                as_text(value)
            ).date()

        if result.year <= 1900:
            raise ValueError("Placeholder date")

        return result

    except (TypeError, ValueError) as exc:

        raise CommandError(
            f"Row {row_number}: invalid {label}: {value!r}"
        ) from exc


def read_members(path):

    workbook = load_workbook(
        path,
        read_only=True,
        data_only=True
    )

    members = []
    software_ids = set()
    biometric_ids = set()
    warnings = Counter()
    phones = Counter()

    try:

        if "MRGYMUPDATEDMEMBERS" not in workbook.sheetnames:

            raise CommandError(
                "Expected sheet MRGYMUPDATEDMEMBERS was not found."
            )

        rows = workbook[
            "MRGYMUPDATEDMEMBERS"
        ].iter_rows(values_only=True)

        headers = [
            as_text(value)
            for value in next(rows)
        ]

        missing = set(REQUIRED_HEADERS) - set(headers)

        if missing:

            raise CommandError(
                f"Missing Excel headers: {sorted(missing)}"
            )

        for number, values in enumerate(rows, start=2):

            if not any(
                value is not None
                for value in values
            ):
                continue

            row = dict(zip(headers, values))

            # -----------------------------------------
            # ORIGINAL SOFTWARE ID AND BIOMETRIC ID
            # -----------------------------------------

            software_id = as_text(row["MBID"])
            mbid = as_text(row["MBMEMBERID"])
            name = as_text(row["MBNAME"])

            if (
                not software_id.isdecimal()
                or not mbid.isdecimal()
                or not name
            ):

                raise CommandError(
                    f"Row {number}: invalid ID or name."
                )

            if (
                software_id in software_ids
                or mbid in biometric_ids
            ):

                raise CommandError(
                    f"Row {number}: duplicate software or biometric ID."
                )

            if as_text(row["MBSERIAL"]) != mbid:

                raise CommandError(
                    f"Row {number}: MBMEMBERID and MBSERIAL differ."
                )

            software_ids.add(software_id)
            biometric_ids.add(mbid)

            # -----------------------------------------
            # JOINING DATE AND EXPIRY DATE
            # -----------------------------------------

            join = parse_date(
                row["MBJOINDT"],
                "joining date",
                number
            )

            expiry = parse_date(
                row["MBDUEDT"],
                "expiry date",
                number
            )

            if expiry < join:

                raise CommandError(
                    f"Row {number}: expiry precedes joining date."
                )

            # -----------------------------------------
            # PHONE NUMBER
            # -----------------------------------------

            phone = as_text(row["MBPHONE1"])

            if len(phone) > 20 or not phone:

                raise CommandError(
                    f"Row {number}: phone cannot be stored in Member.phone."
                )

            if phone == "0":

                warnings[
                    "Placeholder primary phone (0)"
                ] += 1

            elif not re.fullmatch(r"[6-9]\d{9}", phone):

                warnings[
                    "Non-standard primary phone"
                ] += 1

            if phone != "0":

                phones[phone] += 1

            # -----------------------------------------
            # AGE
            # -----------------------------------------

            age_text = as_text(row["MBAGE"])

            try:

                age = int(age_text)

                if not 1 <= age <= 120:
                    raise ValueError

            except (TypeError, ValueError):

                age = None

                warnings[
                    "Invalid/unknown age left NULL"
                ] += 1

            # -----------------------------------------
            # EMAIL
            # -----------------------------------------

            email = as_text(row["MBEMAIL"]) or None

            if email:

                try:

                    Member._meta.get_field(
                        "email"
                    ).clean(email, None)

                except ValidationError:

                    email = None

                    warnings[
                        "Invalid email left NULL"
                    ] += 1

            # -----------------------------------------
            # OTHER MEMBER DETAILS
            # -----------------------------------------

            gender = as_text(row["MBGENDER"]) or None
            location = as_text(row["MBADDR1"]) or None

            if as_text(row["MBONHOLD"]) == "1":

                warnings[
                    "Legacy hold flag requires verification"
                ] += 1

            # -----------------------------------------
            # PREPARE MEMBER DATA
            # -----------------------------------------

            member_data = {
                "id": software_id,
                "mbid": mbid,
                "name": name,
                "phone": phone,
                "email": email,
                "gender": gender,
                "age": age,
                "location": location,
                "join_date": join.isoformat(),
                "expiry_date": expiry,
            }

            # Validate model fields.

            for field_name, value in member_data.items():

                try:

                    Member._meta.get_field(
                        field_name
                    ).clean(value, None)

                except ValidationError as exc:

                    raise CommandError(
                        f"Row {number}, MBID {mbid}: "
                        f"invalid {field_name}: "
                        f"{'; '.join(exc.messages)}"
                    ) from exc

            members.append(member_data)

    finally:

        workbook.close()

    # ---------------------------------------------
    # VERIFY TOTAL MEMBER COUNT
    # ---------------------------------------------

    if len(members) != EXPECTED_COUNT:

        raise CommandError(
            f"Expected {EXPECTED_COUNT} members, "
            f"found {len(members)}."
        )

    warnings[
        "Records sharing nonzero primary phones"
    ] = sum(
        count
        for count in phones.values()
        if count > 1
    )

    return members, warnings


class Command(BaseCommand):

    help = (
        "Preview or create MR Gym members "
        "without changing existing records."
    )

    def add_arguments(self, parser):

        parser.add_argument(
            "excel_file",
            type=Path
        )

        parser.add_argument(
            "--tenant-id",
            type=int,
            required=True
        )

        parser.add_argument(
            "--apply",
            action="store_true"
        )

        parser.add_argument(
            "--confirm-inferred-id",
            action="store_true",
            help=(
                "Confirm that source software ID 16 "
                "for biometric ID 116 is correct."
            )
        )

    def handle(self, *args, **options):

        path = options["excel_file"]
        tenant_id = options["tenant_id"]
        apply = options["apply"]

        # ---------------------------------------------
        # VALIDATE EXCEL FILE
        # ---------------------------------------------

        if not path.is_file():

            raise CommandError(
                f"Excel file not found: {path}"
            )

        rows, warnings = read_members(path)

        inferred = any(
            row["id"] == "16"
            and row["mbid"] == "116"
            for row in rows
        )

        self.stdout.write(
            "APPLY MODE" if apply else "PREVIEW MODE"
        )

        self.stdout.write(
            f"Excel member rows: {len(rows)}"
        )

        for label, count in warnings.items():

            self.stdout.write(
                f"REVIEW: {label}: {count}"
            )

        if inferred:

            self.stdout.write(
                "REVIEW: Confirm software ID 16 / biometric ID 116."
            )

        # ---------------------------------------------
        # MEMBERSHIP STATUS POLICY
        # ---------------------------------------------

        today = timezone.localdate(
            timezone=ZoneInfo("Asia/Kolkata")
        )

        grace = get_membership_grace_days()

        try:

            with transaction.atomic():

                # -------------------------------------
                # VALIDATE TENANT
                # -------------------------------------

                tenant_query = Tenant.objects.all()

                if apply:

                    tenant_query = (
                        tenant_query.select_for_update()
                    )

                if not tenant_query.filter(
                    pk=tenant_id
                ).exists():

                    raise CommandError(
                        f"Tenant {tenant_id} does not exist."
                    )

                if (
                    apply
                    and inferred
                    and not options["confirm_inferred_id"]
                ):

                    raise CommandError(
                        "Verify software ID 16 with the old system "
                        "first, then use --confirm-inferred-id "
                        "with --apply."
                    )

                # -------------------------------------
                # EXISTING MEMBER LOOKUP
                # -------------------------------------

                source_ids = {
                    row["id"]
                    for row in rows
                }

                # Primary key is globally unique.

                existing_pk = {
                    str(member.pk): member

                    for member in Member.objects.filter(
                        pk__in=source_ids
                    )
                }

                tenant_members = list(
                    Member.objects.filter(
                        tenant_id=tenant_id
                    )
                )

                # Biometric ID is unique per tenant.

                existing_mbid = {
                    str(member.mbid): member

                    for member in tenant_members

                    if member.mbid
                }

                unrelated = [
                    member
                    for member in tenant_members

                    if str(member.pk) not in source_ids
                ]

                if unrelated:

                    raise CommandError(
                        f"Tenant already has {len(unrelated)} "
                        "records outside this export. Use a "
                        "separately reviewed merge procedure, "
                        "not fresh import."
                    )

                # -------------------------------------
                # PREPARE NEW MEMBERS
                # -------------------------------------

                new_members = []
                already = 0
                statuses = Counter()

                for row in rows:

                    by_id = existing_pk.get(
                        row["id"]
                    )

                    by_mbid = existing_mbid.get(
                        row["mbid"]
                    )

                    # ---------------------------------
                    # EXISTING RECORD CHECK
                    # ---------------------------------

                    if (
                        by_id is not None
                        or by_mbid is not None
                    ):

                        if (
                            by_id is not None
                            and by_mbid is not None
                            and by_id.pk == by_mbid.pk
                            and by_id.tenant_id == tenant_id
                            and not by_id.is_deleted
                            and str(by_id.mbid) == row["mbid"]
                        ):

                            already += 1
                            continue

                        raise CommandError(
                            f"ID conflict: software ID {row['id']}, "
                            f"biometric ID {row['mbid']}. "
                            "No import performed."
                        )

                    # ---------------------------------
                    # BUILD NEW MEMBER
                    # ---------------------------------

                    member = Member(
                        tenant_id=tenant_id,
                        **row
                    )

                    member.status = calculate_member_status(
                        member,
                        today,
                        grace_days=grace
                    )

                    statuses[member.status] += 1

                    new_members.append(member)

                # -------------------------------------
                # DISPLAY PREVIEW SUMMARY
                # -------------------------------------

                self.stdout.write(
                    f"Already imported (unchanged): {already}"
                )

                self.stdout.write(
                    f"New members: {len(new_members)}"
                )

                self.stdout.write(
                    f"Calculated new-member statuses: "
                    f"{dict(statuses)}"
                )

                # -------------------------------------
                # CREATE MEMBERS
                # -------------------------------------

                if apply:

                    # Bypass model-save hooks and signals.
                    # No biometric device commands.
                    # Plans, branches and payments remain
                    # at their model defaults.

                    Member.objects.bulk_create(
                        new_members,
                        batch_size=200
                    )

                    self.stdout.write(
                        self.style.SUCCESS(
                            f"Imported {len(new_members)} new members."
                        )
                    )

                else:

                    self.stdout.write(
                        self.style.SUCCESS(
                            "Preview completed. No database writes."
                        )
                    )

        except IntegrityError as exc:

            raise CommandError(
                "Database constraint prevented import. "
                "All new rows rolled back."
            ) from exc
