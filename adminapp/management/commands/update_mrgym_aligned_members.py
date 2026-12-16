from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
import re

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


def read_export(path):
    workbook = load_workbook(path, read_only=True, data_only=True)
    targets = {}
    phones = defaultdict(set)
    try:
        for row in workbook.active.iter_rows(min_col=1, max_col=30, values_only=True):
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
                raise CommandError(f"MBID {mbid} does not match the aligned export layout.")
            targets[mbid] = row
    finally:
        workbook.close()
    missing = TARGET_MBIDS - targets.keys()
    if missing:
        raise CommandError(f"Missing target MBIDs in Excel: {', '.join(sorted(missing, key=int))}")
    return targets, phones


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


def model_gender(member, raw):
    desired = GENDERS[str(raw).strip().lower()]
    current = str(member.gender or "").strip().lower()
    if GENDERS.get(current) == desired:
        return member.gender
    field = Member._meta.get_field("gender")
    for value, label in field.flatchoices:
        if desired in (GENDERS.get(str(value).lower()), GENDERS.get(str(label).lower())):
            return value
    # The legacy importer stores the export's gender values verbatim.
    return str(raw).strip()

class Command(BaseCommand):
    help = "Preview or update the 28 existing MR Gym members from the corrected export."

    def add_arguments(self, parser):
        parser.add_argument("excel_file", type=Path)
        parser.add_argument("--tenant-id", type=int, required=True)
        parser.add_argument("--branch-id", type=int, required=True)
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--join-date-column", choices=("C", "X"))
        parser.add_argument("--expiry-date-column", choices=("S", "Z"))
        parser.add_argument("--allow-earlier-expiry", action="store_true")

    def handle(self, *args, **options):
        path = options["excel_file"]
        if not path.is_file():
            raise CommandError(f"Excel file not found: {path}")
        rows, source_phones = read_export(path)
        try:
            with transaction.atomic():
                self.update_members(rows, source_phones, options)
        except IntegrityError as exc:
            raise CommandError("A database constraint prevented the update. All writes were rolled back.") from exc


    def update_members(self, rows, source_phones, options):
        tenant = options["tenant_id"]
        branch = options["branch_id"]
        apply = options["apply"]
        queryset = Member.objects.filter(tenant_id=tenant)
        # Include other branches and soft-deleted rows in collision checks.
        members = queryset.order_by("pk")
        if apply:
            members = members.select_for_update()
        by_mbid = defaultdict(list)
        phone_owners = defaultdict(set)
        for member in members:
            by_mbid[str(member.mbid or "").strip()].append(member)
            phone_owners[phone_key(member.phone)].add(member.pk)

        changes = []
        review_count = 0
        for mbid, row in sorted(rows.items(), key=lambda pair: int(pair[0])):
            matches = by_mbid[mbid]
            if len(matches) != 1 or matches[0].branch_id != branch or matches[0].is_deleted:
                self.stdout.write(f"REVIEW {mbid}: no unique active record in tenant {tenant}, branch {branch}.")
                review_count += 1
                continue
            member = matches[0]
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
                if len(source_phones[phone]) > 1 or phone_owners[phone] - {member.pk}:
                    warnings.append("phone shared in Excel or already assigned in this tenant")
                else:
                    updates["phone"] = phone

            for field, option in (("join_date", "join_date_column"), ("expiry_date", "expiry_date_column")):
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
                if value is None or value == "" or value == getattr(member, field_name):
                    continue
                field = Member._meta.get_field(field_name)
                try:
                    cleaned[field_name] = field.clean(value, member)
                except ValidationError as exc:
                    raise CommandError(f"MBID {mbid}: invalid {field_name}: {'; '.join(exc.messages)}") from exc
            if warnings:
                review_count += 1
                self.stdout.write(f"REVIEW {mbid}: {', '.join(warnings)}.")
            if cleaned:
                changes.append((member, cleaned))
                fields = ", ".join(
                    f"{name} ({getattr(member, name)} -> {value})"
                    if name in ("join_date", "expiry_date") else name
                    for name, value in cleaned.items()
                )
                self.stdout.write(f"{'UPDATE' if apply else 'WOULD UPDATE'} {mbid} {member.name}: {fields}")
            elif not warnings:
                self.stdout.write(f"UNCHANGED {mbid} {member.name}")

        if apply:
            for member, fields in changes:
                count = queryset.filter(
                    pk=member.pk, branch_id=branch, mbid=member.mbid, is_deleted=False
                ).update(**fields)
                if count != 1:
                    raise CommandError(f"MBID {member.mbid} changed during the update. All writes were rolled back.")
        self.stdout.write(
            f"{'Applied' if apply else 'Preview'}: {len(changes)} member(s) with changes, "
            f"{review_count} member(s) for review. No new records."
        )
