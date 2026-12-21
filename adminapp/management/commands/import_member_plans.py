
from pathlib import Path
from collections import defaultdict
from decimal import Decimal, InvalidOperation
import re

import pandas as pd

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from adminapp.models import Member, Plan, Tenant


def normalize_id(value):

    if pd.isna(value):
        return None

    value = str(value).strip()

    try:

        number = Decimal(value)

        if (
            number.is_finite()
            and number == number.to_integral_value()
            and number >= 0
        ):
            return str(int(number))

    except (InvalidOperation, ValueError):
        pass

    return None


def normalize_name(value):

    if pd.isna(value):
        return ""

    return re.sub(
        r"\s+",
        " ",
        str(value).strip()
    ).casefold()


class Command(BaseCommand):

    help = "Map existing MR Gym members to existing membership plans"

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

        mode = parser.add_mutually_exclusive_group()

        mode.add_argument(
            "--dry-run",
            action="store_true"
        )

        mode.add_argument(
            "--apply",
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

        apply = options["apply"]

        # -----------------------------------------
        # VALIDATE TENANT AND FILES
        # -----------------------------------------

        if not Tenant.objects.filter(
            pk=tenant_id
        ).exists():

            raise CommandError("Invalid tenant ID.")

        if not memberships_file.is_file():

            raise CommandError(
                f"Members file not found: {memberships_file}"
            )

        if not schemes_file.is_file():

            raise CommandError(
                f"Schemes file not found: {schemes_file}"
            )

        # -----------------------------------------
        # READ MEMBERS EXCEL
        # -----------------------------------------

        memberships = pd.read_excel(
            memberships_file,
            engine=(
                "xlrd"
                if memberships_file.suffix.lower() == ".xls"
                else "openpyxl"
            ),
            dtype=object
        )

        memberships.columns = [
            str(col).strip().upper()
            for col in memberships.columns
        ]

        # -----------------------------------------
        # SUPPORT FRESH MEMBERS EXCEL
        # -----------------------------------------

        fresh_export = {
            "MBID",
            "MBMEMBERID",
            "MBSCHEME"
        }.issubset(memberships.columns)

        if fresh_export:

            memberships = memberships.rename(
                columns={
                    "MBMEMBERID": "MSMEMBER",
                    "MBSCHEME": "MSSCHEME"
                }
            )

            self.stdout.write(
                "Detected fresh MR Gym member export."
            )

        # -----------------------------------------
        # VALIDATE REQUIRED COLUMNS
        # -----------------------------------------

        required_columns = [
            "MSMEMBER",
            "MSSCHEME"
        ]

        for column in required_columns:

            if column not in memberships.columns:

                raise CommandError(
                    f"Missing required column: {column}"
                )

        memberships["_mbid"] = memberships[
            "MSMEMBER"
        ].apply(normalize_id)

        memberships["_scheme_id"] = memberships[
            "MSSCHEME"
        ].apply(normalize_id)

        # -----------------------------------------
        # VALIDATE FRESH MEMBER IDS
        # -----------------------------------------

        if fresh_export:

            memberships["_software_id"] = memberships[
                "MBID"
            ].apply(normalize_id)

            if memberships["_mbid"].isna().any():

                raise CommandError(
                    "Fresh Excel contains invalid biometric IDs."
                )

            if memberships["_software_id"].isna().any():

                raise CommandError(
                    "Fresh Excel contains invalid software IDs."
                )

            if memberships["_mbid"].duplicated().any():

                raise CommandError(
                    "Duplicate biometric IDs found in fresh Excel."
                )

            if memberships["_software_id"].duplicated().any():

                raise CommandError(
                    "Duplicate software IDs found in fresh Excel."
                )

        # -----------------------------------------
        # SUPPORT OLD MEMBERSHIPS EXCEL
        # -----------------------------------------

        else:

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
        # READ SCHEMES EXCEL
        # -----------------------------------------

        schemes = pd.read_excel(
            schemes_file,
            header=None,
            engine=(
                "xlrd"
                if schemes_file.suffix.lower() == ".xls"
                else "openpyxl"
            ),
            dtype=object
        )

        if schemes.shape[1] < 2:

            raise CommandError(
                "SCHEMES Excel must contain at least two columns."
            )

        # -----------------------------------------
        # BUILD ORIGINAL SCHEME LOOKUP
        # -----------------------------------------

        scheme_lookup = defaultdict(set)

        for _, row in schemes.iterrows():

            raw_scheme_id = str(row.iloc[0]).strip()

            scheme_id = normalize_id(raw_scheme_id)

            scheme_name = normalize_name(row.iloc[1])

            # Repair verified MR Gym scheme ID 9.
            if (
                raw_scheme_id == "��9"
                and scheme_name == "1 month only"
            ):
                scheme_id = "9"

            if not scheme_id or not scheme_name:
                continue

            scheme_lookup[scheme_id].add(
                scheme_name
            )

        # -----------------------------------------
        # FETCH EXISTING DJANGO PLANS
        # -----------------------------------------

        plan_lookup = defaultdict(list)

        plans = Plan.objects.filter(
            tenant_id=tenant_id
        )

        for plan in plans:

            plan_lookup[
                normalize_name(plan.name)
            ].append(plan)

        # -----------------------------------------
        # INITIALIZE COUNTERS
        # -----------------------------------------

        updated = 0
        unchanged = 0
        member_not_found = 0
        scheme_not_found = 0
        plan_not_found = 0
        ambiguous = 0
        invalid = 0

        review_reasons = defaultdict(int)

        mapping_summary = defaultdict(int)

        self.stdout.write(
            f"Tenant ID: {tenant_id}"
        )

        self.stdout.write(
            f"Excel member records: {len(memberships)}"
        )

        self.stdout.write(
            "APPLY MODE" if apply else
            "PREVIEW MODE - No database changes"
        )

        # -----------------------------------------
        # MAP MEMBER PLANS
        # -----------------------------------------

        with transaction.atomic():

            members = Member.objects.filter(
                tenant_id=tenant_id,
                is_deleted=False
            )

            if apply:

                members = members.select_for_update()

            member_lookup = defaultdict(list)

            for member in members:

                mbid = normalize_id(member.mbid)

                if mbid:

                    member_lookup[mbid].append(
                        member
                    )

            for _, row in memberships.iterrows():

                mbid = row["_mbid"]

                scheme_id = row["_scheme_id"]

                if not mbid or not scheme_id:

                    invalid += 1

                    continue

                # ---------------------------------
                # FIND EXISTING MEMBER
                # ---------------------------------

                matching_members = member_lookup.get(
                    mbid,
                    []
                )

                if not matching_members:

                    member_not_found += 1

                    continue

                if len(matching_members) != 1:

                    ambiguous += 1

                    continue

                member = matching_members[0]

                # Verify both IDs for fresh imports.

                if fresh_export:

                    if str(member.pk) != row["_software_id"]:

                        ambiguous += 1

                        self.stdout.write(
                            self.style.WARNING(
                                f"Software ID mismatch: MBID {mbid}"
                            )
                        )

                        continue

                # ---------------------------------
                # FIND ORIGINAL SCHEME
                # ---------------------------------

                scheme_names = scheme_lookup.get(
                    scheme_id,
                    set()
                )

                if not scheme_names:

                    scheme_not_found += 1

                    review_reasons[
                        f"Missing scheme ID {scheme_id}"
                    ] += 1

                    continue

                if len(scheme_names) != 1:

                    ambiguous += 1

                    review_reasons[
                        f"Ambiguous scheme ID {scheme_id}"
                    ] += 1

                    continue

                scheme_name = next(
                    iter(scheme_names)
                )

                # ---------------------------------
                # FIND DJANGO PLAN BY NAME
                # ---------------------------------

                matching_plans = plan_lookup.get(
                    scheme_name,
                    []
                )

                if not matching_plans:

                    plan_not_found += 1

                    review_reasons[
                        f"Missing plan: {scheme_name}"
                    ] += 1

                    continue

                if len(matching_plans) != 1:

                    ambiguous += 1

                    review_reasons[
                        f"Ambiguous plan: {scheme_name}"
                    ] += 1

                    continue

                plan = matching_plans[0]

                mapping_summary[plan.name] += 1

                # ---------------------------------
                # SKIP ALREADY CORRECT PLAN
                # ---------------------------------

                if member.plan_id == plan.pk:

                    unchanged += 1

                    continue

                # ---------------------------------
                # UPDATE ONLY PLAN ID
                # ---------------------------------

                if apply:

                    count = Member.objects.filter(
                        pk=member.pk,
                        tenant_id=tenant_id,
                        is_deleted=False,
                        mbid=member.mbid
                    ).update(
                        plan_id=plan.pk
                    )

                    if count != 1:

                        raise CommandError(
                            f"Member changed during import: {mbid}"
                        )

                updated += 1

        # -----------------------------------------
        # SHOW PLAN-WISE MEMBER COUNTS
        # -----------------------------------------

        self.stdout.write(
            "\n--- PLAN-WISE MEMBER COUNT ---"
        )

        for plan_name, count in sorted(
            mapping_summary.items()
        ):

            self.stdout.write(
                f"{plan_name}: {count}"
            )

        # -----------------------------------------
        # REVIEW MISSING SCHEMES OR PLANS
        # -----------------------------------------

        if review_reasons:

            self.stdout.write(
                "\n--- RECORDS REQUIRING REVIEW ---"
            )

            for reason, count in sorted(
                review_reasons.items()
            ):

                self.stdout.write(
                    f"{reason}: {count}"
                )

        # -----------------------------------------
        # FINAL SUMMARY
        # -----------------------------------------

        self.stdout.write(
            "\n--- MEMBER PLAN MAPPING SUMMARY ---"
        )

        self.stdout.write(
            f"{'Updated' if apply else 'Would update'}: {updated}"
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
            f"Ambiguous records: {ambiguous}"
        )

        self.stdout.write(
            f"Invalid records: {invalid}"
        )

        self.stdout.write(
            self.style.SUCCESS(
                "Member plan mapping completed!"
            )
        )
