
from pathlib import Path
import pandas as pd
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from adminapp.models import Member

class Command(BaseCommand):

    help = "Update only paid_amount using MSMEMBER and MBID"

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

    @transaction.atomic
    def handle(self, *args, **options):

        excel_file = Path(options["excel_file"])
        tenant_id = options["tenant_id"]

        if not excel_file.exists():
            raise CommandError(
                f"Excel file not found: {excel_file}"
            )

        try:
            df = pd.read_excel(
                excel_file,
                engine="xlrd" if excel_file.suffix.lower() == ".xls"
                else "openpyxl",
                dtype=object
            )
        except Exception as e:
            raise CommandError(str(e))

        df.columns = [
            str(col).strip().upper()
            for col in df.columns
        ]

        if "MSMEMBER" not in df.columns:
            raise CommandError("MSMEMBER column missing")

        if "MSRECEIVEDAMT" not in df.columns:
            raise CommandError("MSRECEIVEDAMT column missing")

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

            return value

        # Select latest membership record by start date
        # and VID, if available.
        if "VID" in df.columns:
            df["_vid"] = pd.to_numeric(
                df["VID"], errors="coerce"
            )
        else:
            df["_vid"] = range(len(df))

        if "MSSTARTDT" in df.columns:
            df["_start"] = pd.to_datetime(
                df["MSSTARTDT"], errors="coerce"
            )
            df = df.sort_values(
                ["_start", "_vid"],
                na_position="first"
            )
        else:
            df = df.sort_values(
                "_vid", na_position="first"
            )

        df["_mbid"] = df["MSMEMBER"].apply(normalize_id)
        df = df.dropna(subset=["_mbid"])
        df = df.drop_duplicates(subset=["_mbid"], keep="last")

        members = Member.objects.filter(
            tenant_id=tenant_id
        )

        member_lookup = {}
        for member in members:
            member_lookup.setdefault(
                normalize_id(member.mbid), []
            ).append(member)

        updated = 0
        not_found = 0
        skipped = 0

        for _, row in df.iterrows():

            mbid = row["_mbid"]
            received = row["MSRECEIVEDAMT"]

            if pd.isna(received):
                skipped += 1
                continue

            try:
                paid_amount = float(received)
                import math
                if not math.isfinite(paid_amount) or paid_amount < 0:
                    raise ValueError()
            except (ValueError, TypeError):
                skipped += 1
                continue

            matching_members = member_lookup.get(mbid, [])

            if len(matching_members) == 0:
                not_found += 1
                continue

            if len(matching_members) > 1:
                skipped += 1
                self.stdout.write(
                    f"Duplicate MBID: {mbid}"
                )
                continue

            member = matching_members[0]

            if member.paid_amount == paid_amount:
                skipped += 1
                continue

            # UPDATE ONLY paid_amount
            Member.objects.filter(
                pk=member.pk,
                tenant_id=tenant_id
            ).update(
                paid_amount=paid_amount
            )

            updated += 1

        self.stdout.write(
            self.style.SUCCESS(
                "Paid amount import completed!"
            )
        )

        self.stdout.write(f"Updated: {updated}")
        self.stdout.write(f"Not found: {not_found}")
        self.stdout.write(f"Skipped: {skipped}")