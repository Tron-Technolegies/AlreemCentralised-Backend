import re
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from openpyxl import load_workbook

from adminapp.models import Member


TARGET_MBIDS = frozenset({
    "485", "491", "641", "657", "752", "825", "950", "1020", "1153", "1235",
    "1320", "1404", "1406", "1416", "1555", "1561", "1569", "1570", "1574",
    "1575", "1581", "1582", "1640", "1649", "1664", "1697", "1718", "1785",
})

DATE_COLUMNS = {"C": 2, "S": 18, "X": 23, "Z": 25}
GENDERS = {"m": "male", "male": "male", "f": "female", "female": "female"}


def phone_key(value):
    if isinstance(value, float) and value.is_integer():
        value = int(value)

    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]

    return digits


def name_key(value):
    return "".join(
        character
        for character in str(value or "").casefold()
        if character.isalnum()
    )


def export_date(value):
    if value is None or not str(value).strip():
        return None

    if isinstance(value, datetime):
        value = value.date()
    elif not isinstance(value, date):
        try:
            value = date.fromisoformat(str(value).strip().split(" ")[0])
        except ValueError as exc:
            raise CommandError(f"Invalid date in Excel: {value!r}") from exc

    return value if value.year > 1900 else None


def read_export(path):
    workbook = load_workbook(path, read_only=True, data_only=True)
    targets = {}
    phones = defaultdict(set)

    try:
        for row in workbook.active.iter_rows(
            min_col=1, max_col=30, values_only=True
        ):
            mbid = str(row[1] or "").strip()
            if not mbid.isdecimal():
                continue

            phone = phone_key(row[7])
            if phone:
                phones[phone].add(mbid)

            if mbid not in TARGET_MBIDS:
                continue

            if mbid in targets:
                raise CommandError(f"Duplicate MBID {mbid} in Excel.")

            if (
                not isinstance(row[3], str)
                or not row[3].strip()
                or len(phone) != 10
                or str(row[10]).strip().lower() not in GENDERS
                or not str(row[14]).startswith("0x")
                or str(row[21]).strip() != mbid
                or not export_date(row[18])
            ):
                raise CommandError(
                    f"MBID {mbid} does not match the aligned export layout."
                )

            targets[mbid] = row
    finally:
        workbook.close()

    missing = TARGET_MBIDS - targets.keys()
    if missing:
        missing_ids = ", ".join(sorted(missing, key=int))
        raise CommandError(f"Missing target MBIDs in Excel: {missing_ids}")

    return targets, phones


def model_gender(member, raw):
    desired = GENDERS[str(raw).strip().lower()]
    current = str(member.gender or "").strip().lower()

    if GENDERS.get(current) == desired:
        return member.gender

    field = Member._meta.get_field("gender")
    for value, label in field.flatchoices:
        if desired in (
            GENDERS.get(str(value).lower()),
            GENDERS.get(str(label).lower()),
        ):
            return value

    # The legacy importer stores the export's gender values verbatim.
    return str(raw).strip()


class Command(BaseCommand):
    help = "Preview or update the 28 existing MR Gym members from the corrected export."

    def add_arguments(self, parser):
        parser.add_argument("excel_file", type=Path)
        parser.add_argument("--tenant-id", type=int, required=True)

        scope = parser.add_mutually_exclusive_group(required=True)
        scope.add_argument(
            "--branch-id",
            type=int,
            help="Match by Excel MBID in this branch.",
        )
        scope.add_argument(
            "--legacy-unassigned",
            action="store_true",
            help="Match unassigned records by Excel column A and column D.",
        )

        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--join-date-column", choices=("C", "X"))
        parser.add_argument("--expiry-date-column", choices=("S", "Z"))
        parser.add_argument("--allow-earlier-expiry", action="store_true")

    def handle(self, *args, **options):
        path = options["excel_file"]
        if not path.is_file():
            raise CommandError(f"Excel file not found: {path}")

        rows, source_phones = read_export(path)

        if options["legacy_unassigned"]:
            software_ids = [str(row[0] or "").strip() for row in rows.values()]
            if (
                not all(value.isdecimal() for value in software_ids)
                or len(set(software_ids)) != len(rows)
            ):
                raise CommandError(
                    "Excel column A must have a unique numeric software ID "
                    "for each target row."
                )

        try:
            with transaction.atomic():
                self.update_members(rows, source_phones, options)
        except IntegrityError as exc:
            raise CommandError(
                "A database constraint prevented the update. "
                "All writes were rolled back."
            ) from exc

    def update_members(self, rows, source_phones, options):
        tenant = options["tenant_id"]
        branch = options["branch_id"]
        legacy = options["legacy_unassigned"]
        apply = options["apply"]

        queryset = Member.objects.filter(tenant_id=tenant)
        # Include other branches and soft-deleted rows in collision checks.
        members = queryset.order_by("pk")
        if apply:
            members = members.select_for_update()

        by_mbid = defaultdict(list)
        by_software_id = {}
        phone_owners = defaultdict(set)

        for member in members:
            by_mbid[str(member.mbid or "").strip()].append(member)
            by_software_id[str(member.pk)] = member
            phone_owners[phone_key(member.phone)].add(member.pk)

        changes = []
        review_count = 0
        matched_count = 0

        for mbid, row in sorted(rows.items(), key=lambda pair: int(pair[0])):
            if legacy:
                software_id = str(row[0]).strip()
                member = by_software_id.get(software_id)

                if (
                    member is None
                    or member.branch_id is not None
                    or member.is_deleted
                    or name_key(member.name) != name_key(row[3])
                ):
                    self.stdout.write(
                        f"REVIEW {mbid}: software ID {software_id} and Excel name "
                        f"did not match an unassigned, non-deleted member "
                        f"in tenant {tenant}."
                    )
                    review_count += 1
                    continue

                reference = f"Excel MBID {mbid} / software ID {software_id}"
            else:
                matches = by_mbid[mbid]

                if (
                    len(matches) != 1
                    or matches[0].branch_id != branch
                    or matches[0].is_deleted
                ):
                    self.stdout.write(
                        f"REVIEW {mbid}: no unique non-deleted record "
                        f"in tenant {tenant}, branch {branch}."
                    )
                    review_count += 1
                    continue

                member = matches[0]
                reference = f"Excel MBID {mbid}"

            matched_count += 1
            updates = {
                "name": row[3].strip(),
                "gender": model_gender(member, row[10]),
                "age": row[29],
                "location": str(row[4] or "").strip(),
            }

            if row[9]:
                updates["email"] = str(row[9]).strip()

            phone = phone_key(row[7])
            warnings = []

            if phone != phone_key(member.phone):
                if (
                    len(source_phones[phone]) > 1
                    or phone_owners[phone] - {member.pk}
                ):
                    warnings.append(
                        "phone shared in Excel or already assigned in this tenant"
                    )
                else:
                    updates["phone"] = phone

            for field, option in (
                ("join_date", "join_date_column"),
                ("expiry_date", "expiry_date_column"),
            ):
                column = options[option]
                if column is None:
                    continue

                value = export_date(row[DATE_COLUMNS[column]])
                if value is None:
                    warnings.append(f"{field} blank or placeholder in Excel")
                    continue

                if (
                    field == "expiry_date"
                    and member.expiry_date
                    and value < member.expiry_date
                    and not options["allow_earlier_expiry"]
                ):
                    warnings.append("Excel expiry is earlier than the current expiry")
                    continue

                updates[field] = value

            cleaned = {}
            for field_name, value in updates.items():
                if (
                    value is None
                    or value == ""
                    or value == getattr(member, field_name)
                ):
                    continue

                field = Member._meta.get_field(field_name)
                try:
                    cleaned[field_name] = field.clean(value, member)
                except ValidationError as exc:
                    details = "; ".join(exc.messages)
                    raise CommandError(
                        f"MBID {mbid}: invalid {field_name}: {details}"
                    ) from exc

            if warnings:
                review_count += 1
                self.stdout.write(f"REVIEW {reference}: {', '.join(warnings)}.")

            if cleaned:
                changes.append((member, cleaned))
                fields = ", ".join(
                    f"{name} ({getattr(member, name)} -> {value})"
                    if name in ("join_date", "expiry_date")
                    else name
                    for name, value in cleaned.items()
                )
                action = "UPDATE" if apply else "WOULD UPDATE"
                self.stdout.write(f"{action} {reference} {member.name}: {fields}")
            elif not warnings:
                self.stdout.write(f"UNCHANGED {reference} {member.name}")

        if apply:
            for member, fields in changes:
                count = queryset.filter(
                    pk=member.pk,
                    branch_id=branch,
                    mbid=member.mbid,
                    is_deleted=False,
                ).update(**fields)

                if count != 1:
                    raise CommandError(
                        f"MBID {member.mbid} changed during the update. "
                        "All writes were rolled back."
                    )

        result = "Applied" if apply else "Preview"
        self.stdout.write(
            f"{result}: {matched_count} matched, "
            f"{len(changes)} member(s) with changes, "
            f"{review_count} member(s) for review. No new records."
        )