from pathlib import Path
import re

import pandas as pd

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from adminapp.models import Member, Plan


def normalize_id(value):
    if pd.isna(value):
        return None

    value = str(value).strip()

    if not value:
        return None

    try:
        number = float(value)
        if number.is_integer():
            return str(int(number))
    except (ValueError, OverflowError):
        pass

    # Recover IDs containing encoding replacement characters,
    # only when the remaining portion is unambiguous.
    return value


def normalize_name(value):
    if pd.isna(value):
        return ""

    return re.sub(
        r"\s+",
        " ",
        str(value).strip()
    ).casefold()


class Command(BaseCommand):

    help = "Map existing members to existing plans using GymCare schemes"

    def add_arguments(self, parser):

        parser.add_argument(
            "memberships_file",
            type=str
        )

        parser.add_argument(
            "schemes_file",
            type=str
        )

        parser.add_argument(
            "--tenant-id",
            type=int,
            required=True
        )

        parser.add_argument(
            "--dry-run",
            action="store_true"
        )

    def handle(self, *args, **options):

        memberships_file = Path(
            options["memberships_file"]
        )

        schemes_file = Path(
            options["schemes_file"]
        )

        tenant_id = options["tenant_id"]
        dry_run = options["dry_run"]

        if not memberships_file.exists():
            raise CommandError(
                f"Memberships file not found: {memberships_file}"
            )

        if not schemes_file.exists():
            raise CommandError(
                f"Schemes file not found: {schemes_file}"
            )

        # -----------------------------------------
        # READ MEMBERSHIPS EXCEL
        # -----------------------------------------

        memberships = pd.read_excel(
            memberships_file,
            engine="xlrd" if memberships_file.suffix.lower() == ".xls"
            else "openpyxl",
            dtype=object
        )

        memberships.columns = [
            str(col).strip().upper()
            for col in memberships.columns
        ]

        required_columns = [
            "MSMEMBER",
            "MSSCHEME"
        ]

        for column in required_columns:
            if column not in memberships.columns:
                raise CommandError(
                    f"MEMBERSHIPS missing {column}. "
                    f"Found: {list(memberships.columns)}"
                )

        # -----------------------------------------
        # READ SCHEMES EXCEL WITHOUT HEADERS
        # -----------------------------------------

        schemes = pd.read_excel(
            schemes_file,
            header=None,
            engine="xlrd" if schemes_file.suffix.lower() == ".xls"
            else "openpyxl",
            dtype=object
        )

        if schemes.shape[1] < 2:
            raise CommandError(
                "SCHEMES Excel must contain at least 2 columns"
            )

        schemes = schemes.iloc[:, :2].copy()

        schemes.columns = [
            "SCID",
            "SCNAME"
        ]

        # -----------------------------------------
        # BUILD SCHEME LOOKUP
        # -----------------------------------------

        scheme_lookup = {}
        ambiguous_schemes = set()

        for _, row in schemes.iterrows():

            scheme_id = normalize_id(row["SCID"])
            scheme_name = normalize_name(row["SCNAME"])

            if not scheme_id or not scheme_name:
                continue

            # Skip corrupted IDs instead of guessing
            if not scheme_id.isdigit():
                self.stdout.write(
                    self.style.WARNING(
                        f"Skipping invalid scheme ID: {scheme_id}"
                    )
                )
                continue

            if (
                scheme_id in scheme_lookup
                and scheme_lookup[scheme_id] != scheme_name
            ):
                ambiguous_schemes.add(scheme_id)
                continue

            scheme_lookup[scheme_id] = scheme_name

        for scheme_id in ambiguous_schemes:
            scheme_lookup.pop(scheme_id, None)

        # -----------------------------------------
        # FETCH EXISTING PLANS
        # -----------------------------------------

        plans = Plan.objects.filter(
            tenant_id=tenant_id
        )

        plan_lookup = {}
        ambiguous_plans = set()

        for plan in plans:

            plan_name = normalize_name(plan.name)

            if not plan_name:
                continue

            if plan_name in plan_lookup:
                ambiguous_plans.add(plan_name)
            else:
                plan_lookup[plan_name] = plan

        for plan_name in ambiguous_plans:
            plan_lookup.pop(plan_name, None)

        # -----------------------------------------
        # FETCH EXISTING MEMBERS
        # -----------------------------------------

        members = Member.objects.filter(
            tenant_id=tenant_id
        )

        member_lookup = {}
        ambiguous_members = set()

        for member in members:

            mbid = normalize_id(member.mbid)

            if not mbid:
                continue

            if mbid in member_lookup:
                ambiguous_members.add(mbid)
            else:
                member_lookup[mbid] = member

        for mbid in ambiguous_members:
            member_lookup.pop(mbid, None)

        # -----------------------------------------
        # SELECT LATEST MEMBERSHIP PER MEMBER
        # -----------------------------------------

        memberships["_mbid"] = memberships[
            "MSMEMBER"
        ].apply(normalize_id)

        memberships["_scheme_id"] = memberships[
            "MSSCHEME"
        ].apply(normalize_id)

        if "VID" in memberships.columns:
            memberships["_vid"] = pd.to_numeric(
                memberships["VID"],
                errors="coerce"
            )
        else:
            memberships["_vid"] = range(
                len(memberships)
            )

        if "MSSTARTDT" in memberships.columns:

            memberships["_start"] = pd.to_datetime(
                memberships["MSSTARTDT"],
                errors="coerce"
            )

            memberships = memberships.sort_values(
                ["_start", "_vid"],
                na_position="first",
                kind="stable"
            )

        else:
            memberships = memberships.sort_values(
                "_vid",
                na_position="first",
                kind="stable"
            )

        memberships = memberships.dropna(
            subset=["_mbid"]
        )

        memberships = memberships.drop_duplicates(
            subset=["_mbid"],
            keep="last"
        )

        # -----------------------------------------
        # UPDATE MEMBER PLAN ONLY
        # -----------------------------------------

        updated = 0
        unchanged = 0
        member_not_found = 0
        scheme_not_found = 0
        plan_not_found = 0
        skipped = 0

        self.stdout.write(
            self.style.WARNING(
                f"Mapping member plans for tenant {tenant_id}"
            )
        )

        if dry_run:
            self.stdout.write(
                self.style.WARNING(
                    "DRY RUN - Database will not change"
                )
            )

        with transaction.atomic():

            for _, row in memberships.iterrows():

                mbid = row["_mbid"]
                scheme_id = row["_scheme_id"]

                if not mbid or not scheme_id:
                    skipped += 1
                    continue

                if mbid in ambiguous_members:
                    skipped += 1
                    continue

                member = member_lookup.get(mbid)

                if member is None:
                    member_not_found += 1
                    continue

                scheme_name = scheme_lookup.get(
                    scheme_id
                )

                if scheme_name is None:
                    scheme_not_found += 1
                    continue

                plan = plan_lookup.get(
                    scheme_name
                )

                if plan is None:
                    plan_not_found += 1

                    self.stdout.write(
                        self.style.WARNING(
                            f"Plan not found: {scheme_name} "
                            f"| MBID: {mbid}"
                        )
                    )
                    continue

                if member.plan_id == plan.pk:
                    unchanged += 1
                    continue

                self.stdout.write(
                    f"MBID: {mbid} | "
                    f"Member: {member.name} | "
                    f"Scheme: {scheme_name} | "
                    f"Plan ID: {plan.pk}"
                )

                if not dry_run:

                    Member.objects.filter(
                        pk=member.pk,
                        tenant_id=tenant_id
                    ).update(
                        plan_id=plan.pk
                    )

                updated += 1

        # -----------------------------------------
        # FINAL REPORT
        # -----------------------------------------

        self.stdout.write("")

        self.stdout.write(
            self.style.SUCCESS(
                "Member plan mapping completed!"
            )
        )

        self.stdout.write(
            f"{'Would update' if dry_run else 'Updated'}: {updated}"
        )

        self.stdout.write(
            f"Already mapped: {unchanged}"
        )

        self.stdout.write(
            f"Members not found: {member_not_found}"
        )

        self.stdout.write(
            f"Schemes not found: {scheme_not_found}"
        )

        self.stdout.write(
            f"Plans not found: {plan_not_found}"
        )

        self.stdout.write(
            f"Skipped: {skipped}"
        )