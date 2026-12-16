import re
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from openpyxl import load_workbook

from adminapp.models import Member


def phone_key(value):
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return re.sub(r"\D", "", str(value or ""))[-10:]


def name_key(value):
    return "".join(
        char for char in str(value or "").casefold()
        if char.isalnum()
    )


def as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not value:
        return None
    return datetime.fromisoformat(str(value).strip()).date()


def gender_value(value):
    field = Member._meta.get_field("gender")
    aliases = {"m": {"m", "male"}, "f": {"f", "female"}}
    options = aliases.get(value.casefold(), {value.casefold()})

    for code, label in field.flatchoices:
        if str(code).casefold() in options or str(label).casefold() in options:
            return code

    return value


def read_export(filename):
    path = Path(filename)
    if not path.is_file():
        raise CommandError(f"Excel file not found: {path}")

    workbook = load_workbook(path, read_only=True, data_only=True)
    records = {}

    try:
        for number, row in enumerate(workbook.active.values, start=1):
            if all(value is None for value in row):
                continue

            member_id = str(row[0]).strip().lstrip("\ufeff\ufffd").strip()

            if (
                len(row) != 37
                or not re.fullmatch(r"[0-9]+", member_id)
                or not isinstance(row[3], str)
                or not row[3].strip()
                or member_id in records
            ):
                raise CommandError(
                    f"{path.name}, row {number}: expected a headerless GymCare "
                    "export with 37 columns, a unique numeric ID in A and a name in D."
                )

            records[member_id] = {
                "name": row[3].strip(),
                "location": str(row[4] or "").strip(),
                "phone": phone_key(row[7]),
                "email": str(row[9] or "").strip(),
                "gender": str(row[10] or "").strip(),
                "join_date": row[2],
                "expiry_date": row[18],
            }
    finally:
        workbook.close()

    if not records:
        raise CommandError(f"{path.name} has no member records.")

    return records


class Command(BaseCommand):
    help = "Preview or apply member differences between two headerless MR Gym exports."

    def add_arguments(self, parser):
        parser.add_argument("old_excel")
        parser.add_argument("new_excel")
        parser.add_argument("--tenant-id", type=int, required=True)
        parser.add_argument(
            "--branch-id",
            type=int,
            help="Branch to assign to new members",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write the previewed changes",
        )

    def handle(self, *args, **options):
        old = read_export(options["old_excel"])
        new = read_export(options["new_excel"])

        if old.keys().isdisjoint(new):
            raise CommandError(
                "The exports have no member IDs in common. Check the input files."
            )

        try:
            with transaction.atomic():
                created, updated, written_fields = self.sync(old, new, options)
        except IntegrityError as exc:
            raise CommandError(
                "A database constraint failed. The run was rolled back."
            ) from exc

        mode = "Applied" if options["apply"] else "Preview"
        self.stdout.write(
            f"{mode}: {created} new members, {updated} updated members, "
            f"{written_fields} existing fields changed."
        )

    def sync(self, old, new, options):
        apply = options["apply"]
        tenant_model = Member._meta.get_field("tenant").remote_field.model
        tenants = tenant_model._base_manager

        if apply:
            tenants = tenants.select_for_update()

        try:
            tenant = tenants.get(pk=options["tenant_id"])
        except tenant_model.DoesNotExist as exc:
            raise CommandError(
                f"Unknown tenant ID {options['tenant_id']}."
            ) from exc

        members = Member._base_manager.filter(tenant_id=tenant.pk)
        if apply:
            members = members.select_for_update()

        by_id = defaultdict(list)
        by_phone = defaultdict(list)

        for member in members:
            if member.mbid is not None:
                by_id[str(member.mbid).strip()].append(member)

            phone = phone_key(member.phone)
            if phone:
                by_phone[phone].append(member)

        export_phones = defaultdict(set)
        for data in (old, new):
            for member_id, row in data.items():
                if row["phone"]:
                    export_phones[row["phone"]].add(member_id)

        created = updated = written_fields = 0
        branch = None

        for member_id in sorted(old.keys() - new.keys(), key=int):
            self.stdout.write(f"REVIEW {member_id}: appears only in old export.")

        for member_id, row in new.items():
            previous = old.get(member_id)

            if previous is not None and all(
                previous[field] == row[field]
                for field in ("name", "expiry_date")
            ):
                continue

            matches = by_id[member_id]
            if len(matches) > 1:
                self.stdout.write(
                    f"REVIEW {member_id}: multiple database members have this MBID."
                )
                continue

            member = matches[0] if matches else None
            if member is not None and getattr(member, "is_deleted", False):
                self.stdout.write(
                    f"REVIEW {member_id}: database member is soft-deleted."
                )
                continue

            if previous is not None:
                if member is None:
                    self.stdout.write(
                        f"REVIEW {member_id}: existing export ID is missing in database."
                    )
                    continue

                fields = self.update_member(
                    member_id, member, previous, row, apply
                )
                updated += bool(fields)
                written_fields += len(fields)
                continue

            if member is not None:
                same_identity = (
                    name_key(member.name) == name_key(row["name"])
                    and phone_key(member.phone) == row["phone"]
                )
                message = (
                    "already exists"
                    if same_identity
                    else "database MBID has different identity"
                )
                self.stdout.write(f"SKIP {member_id}: {message}.")
                continue

            phone = row["phone"]
            if (
                len(phone) != 10
                or by_phone[phone]
                or export_phones[phone] - {member_id}
            ):
                self.stdout.write(
                    f"REVIEW {member_id}: primary phone is invalid or shared."
                )
                continue

            if branch is None:
                branch = self.get_branch(tenant, options["branch_id"])

            if self.create_member(member_id, row, tenant, branch, apply):
                created += 1

        return created, updated, written_fields

    def get_branch(self, tenant, branch_id):
        branch_model = Member._meta.get_field("branch").remote_field.model
        branches = branch_model._default_manager.filter(
            tenant_id=tenant.pk,
            is_active=True,
        )

        if branch_id is not None:
            branches = branches.filter(pk=branch_id)

        candidates = list(branches.order_by("pk")[:2])
        if len(candidates) != 1:
            raise CommandError(
                "Choose a valid active branch for new members using --branch-id."
            )

        return candidates[0]

    def create_member(self, member_id, row, tenant, branch, apply):
        values = {
            "id": str(uuid4()),
            "tenant_id": tenant.pk,
            "branch_id": branch.pk,
            "mbid": member_id,
            "name": row["name"],
            "phone": row["phone"],
        }

        if row["location"]:
            values["location"] = row["location"]
        if row["email"]:
            values["email"] = row["email"]
        if row["gender"]:
            values["gender"] = gender_value(row["gender"])

        try:
            values["join_date"] = as_date(row["join_date"])
            values["expiry_date"] = as_date(row["expiry_date"])
            member = Member(**values)
            member.full_clean()
        except (TypeError, ValueError, ValidationError) as exc:
            self.stdout.write(
                f"REVIEW {member_id}: new record failed validation ({exc})."
            )
            return False

        if apply:
            member.save(force_insert=True)

        self.stdout.write(
            f"CREATE {member_id}: {member.name} (branch {branch.pk})"
        )
        return True

    def update_member(self, member_id, member, old, new, apply):
        export_names = {name_key(old["name"]), name_key(new["name"])}

        if name_key(member.name) not in export_names:
            self.stdout.write(
                f"REVIEW {member_id}: live name differs from both exports."
            )
            return []

        fields = []
        live_name = str(member.name or "").strip()

        if old["name"] != new["name"] and live_name != new["name"]:
            if live_name == old["name"]:
                member.name = new["name"]
                fields.append("name")
            else:
                self.stdout.write(
                    f"REVIEW {member_id}: live name differs from old export."
                )

        if old["expiry_date"] != new["expiry_date"]:
            try:
                before = as_date(old["expiry_date"])
                after = as_date(new["expiry_date"])
                live = as_date(member.expiry_date)
            except (TypeError, ValueError):
                self.stdout.write(
                    f"REVIEW {member_id}: an expiry date could not be read."
                )
            else:
                if not before or not after or after < before:
                    self.stdout.write(
                        f"REVIEW {member_id}: expiry needs manual verification "
                        f"({before} to {after})."
                    )
                elif before != after and live == before:
                    member.expiry_date = after
                    fields.append("expiry_date")
                elif live != after:
                    self.stdout.write(
                        f"REVIEW {member_id}: live expiry differs from old export "
                        f"({live})."
                    )

        if fields:
            if apply:
                member.save(update_fields=fields)

            values = ", ".join(
                f"{field}={getattr(member, field)}" for field in fields
            )
            self.stdout.write(f"UPDATE {member_id}: {values}")

        return fields