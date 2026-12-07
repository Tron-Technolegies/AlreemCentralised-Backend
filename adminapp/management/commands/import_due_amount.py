
from pathlib import Path
from decimal import Decimal, InvalidOperation

import pandas as pd

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from adminapp.models import Member


def normalize_id(value):
    if pd.isna(value):
        return None

    value = str(value).strip()

    if not value:
        return None

    try:
        number = Decimal(value)

        if number == number.to_integral_value():
            return str(int(number))

    except InvalidOperation:
        pass

    return value


def convert_amount(value):
    if pd.isna(value):
        return None

    try:
        amount = Decimal(str(value).strip())

        if not amount.is_finite() or amount < 0:
            return None

        return amount

    except (InvalidOperation, ValueError):
        return None


class Command(BaseCommand):

    help = "Update only Member.due_amount from MEMBERSHIPS Excel"

    def add_arguments(self, parser):

        parser.add_argument(
            "excel_file",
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

        excel_file = Path(options["excel_file"])
        tenant_id = options["tenant_id"]
        dry_run = options["dry_run"]

        if not excel_file.exists():
            raise CommandError(
                f"Excel file not found: {excel_file}"
            )

        # -------------------------------------
        # VALIDATE TENANT
        # -------------------------------------

        try:
            tenant = Member._meta.get_field(
                "tenant"
            ).remote_field.model.objects.get(
                pk=tenant_id
            )
        except Exception as e:
            raise CommandError(
                f"Invalid tenant: {e}"
            )

        # -------------------------------------
        # READ EXCEL
        # -------------------------------------

        try:
            df = pd.read_excel(
                excel_file,
                engine="xlrd"
                if excel_file.suffix.lower() == ".xls"
                else "openpyxl",
                dtype=object
            )

        except Exception as e:
            raise CommandError(
                f"Excel reading error: {e}"
            )

        df.columns = [
            str(col).strip().upper()
            for col in df.columns
        ]

        required_columns = [
            "MSMEMBER",
            "MSTOTALFEE",
            "MSRECEIVEDAMT"
        ]

        for column in required_columns:

            if column not in df.columns:
                raise CommandError(
                    f"Missing column: {column}"
                )

        # -------------------------------------
        # SELECT LATEST MEMBERSHIP
        # -------------------------------------

        if "VID" in df.columns:

            df["_vid"] = pd.to_numeric(
                df["VID"],
                errors="coerce"
            )

        else:
            df["_vid"] = range(len(df))

        if "MSSTARTDT" in df.columns:

            df["_start"] = pd.to_datetime(
                df["MSSTARTDT"],
                errors="coerce"
            )

            df = df.sort_values(
                ["_start", "_vid"],
                na_position="first",
                kind="stable"
            )

        else:

            df = df.sort_values(
                "_vid",
                na_position="first",
                kind="stable"
            )

        df["_mbid"] = df["MSMEMBER"].apply(
            normalize_id
        )

        df = df.dropna(
            subset=["_mbid"]
        )

        df = df.drop_duplicates(
            subset=["_mbid"],
            keep="last"
        )

        # -------------------------------------
        # EXISTING MEMBER LOOKUP
        # -------------------------------------

        members = Member.objects.filter(
            tenant=tenant
        )

        member_lookup = {}

        for member in members:

            mbid = normalize_id(member.mbid)

            if mbid:
                member_lookup.setdefault(
                    mbid, []
                ).append(member)

        # -------------------------------------
        # UPDATE DUE AMOUNT ONLY
        # -------------------------------------

        updated = 0
        unchanged = 0
        not_found = 0
        skipped = 0
        zero_due = 0

        self.stdout.write(
            self.style.WARNING(
                f"Processing due amounts for tenant {tenant_id}"
            )
        )

        if dry_run:
            self.stdout.write(
                self.style.WARNING(
                    "DRY RUN - No database changes"
                )
            )

        with transaction.atomic():

            for _, row in df.iterrows():

                mbid = row["_mbid"]

                total_fee = convert_amount(
                    row["MSTOTALFEE"]
                )

                received_amount = convert_amount(
                    row["MSRECEIVEDAMT"]
                )

                if total_fee is None or received_amount is None:
                    skipped += 1
                    continue

                if received_amount > total_fee:
                    skipped += 1
                    self.stdout.write(
                        self.style.WARNING(
                            f"MBID {mbid}: Received amount "
                            f"exceeds total fee. Skipped."
                        )
                    )
                    continue

                # Calculate outstanding balance
                due_amount = max(
                    total_fee - received_amount,
                    Decimal("0")
                )

                matches = member_lookup.get(
                    mbid, []
                )

                if not matches:

                    not_found += 1
                    continue

                if len(matches) > 1:

                    skipped += 1
                    self.stdout.write(
                        self.style.WARNING(
                            f"Duplicate MBID: {mbid}"
                        )
                    )
                    continue

                member = matches[0]

                if due_amount == 0:
                    zero_due += 1

                if Decimal(str(member.due_amount)) == due_amount:

                    unchanged += 1
                    continue

                self.stdout.write(
                    f"MBID: {mbid} | "
                    f"{member.name} | "
                    f"Total: {total_fee} | "
                    f"Received: {received_amount} | "
                    f"Due: {due_amount}"
                )

                if not dry_run:

                    Member.objects.filter(
                        pk=member.pk,
                        tenant=tenant
                    ).update(
                        due_amount=float(due_amount)
                    )

                updated += 1

        # -------------------------------------
        # FINAL REPORT
        # -------------------------------------

        self.stdout.write("")

        self.stdout.write(
            self.style.SUCCESS(
                "Due amount import completed!"
            )
        )

        self.stdout.write(
            f"{'Would update' if dry_run else 'Updated'}: {updated}"
        )

        self.stdout.write(
            f"Already same amount: {unchanged}"
        )

        self.stdout.write(
            f"Members not found: {not_found}"
        )

        self.stdout.write(
            f"Skipped: {skipped}"
        )

        self.stdout.write(
            f"Zero due amount: {zero_due}"
        )
