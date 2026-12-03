from decimal import Decimal
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import F

from ledger.models import Bill, BillAllocation, FinancialRecord, TripAllocation
from ledger.services import BillingService, TripFinancialService
from trips.models import Trip


class Command(BaseCommand):
    help = (
        "Audits (and optionally repairs with --apply) duplicate direct+allocation links, "
        "lingering allocations on soft-deleted records, and Bill/Trip cached balance mismatches."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Apply repairs to the database. Without --apply, runs in dry-run mode.',
        )

    def handle(self, *args, **options):
        apply_fixes = options['apply']
        mode_label = "APPLY" if apply_fixes else "DRY-RUN"
        self.stdout.write(self.style.NOTICE(f"=== Allocation & Cache Audit ({mode_label}) ==="))

        # 1. Duplicate BillAllocation + associated_bill on the same FinancialRecord
        dup_bas = list(
            BillAllocation.objects.select_related('financial_record', 'bill')
            .filter(financial_record__associated_bill_id=F('bill_id'))
        )
        self.stdout.write(f"1. Duplicate associated_bill + BillAllocation: {len(dup_bas)}")
        for ba in dup_bas:
            self.stdout.write(
                f"   - BA#{ba.pk} | FR#{ba.financial_record_id} | Bill#{ba.bill_id} ({ba.bill.bill_number}) | amt={ba.amount}"
            )

        # 2. Duplicate TripAllocation + associated_trip on the same FinancialRecord
        dup_tas = list(
            TripAllocation.objects.select_related('financial_record', 'trip')
            .filter(financial_record__associated_trip_id=F('trip_id'))
        )
        self.stdout.write(f"2. Duplicate associated_trip + TripAllocation: {len(dup_tas)}")
        for ta in dup_tas:
            self.stdout.write(
                f"   - TA#{ta.pk} | FR#{ta.financial_record_id} | Trip#{ta.trip_id} ({ta.trip.trip_number}) | amt={ta.amount}"
            )

        # 3. Lingering allocations on soft-deleted FinancialRecords
        del_bas = list(BillAllocation.objects.filter(financial_record__is_deleted=True))
        del_tas = list(TripAllocation.objects.filter(financial_record__is_deleted=True))
        self.stdout.write(
            f"3. Lingering allocations on soft-deleted FRs: BillAlloc={len(del_bas)}, TripAlloc={len(del_tas)}"
        )

        # 4. Bill cache mismatches
        bill_mismatches = []
        for bill in Bill.objects.prefetch_related('adjustment_bills__category').all():
            if bill.is_adjustment:
                continue
            expected = BillingService.calculate_bill_received_amount(bill)
            cached = bill.amount_received_cached or Decimal('0.00')
            if abs(cached - expected) > Decimal('0.01'):
                bill_mismatches.append((bill, cached, expected))
        self.stdout.write(f"4. Bill cache mismatches: {len(bill_mismatches)}")
        for bill, cached, expected in bill_mismatches:
            self.stdout.write(
                f"   - Bill#{bill.pk} ({bill.bill_number}): cached={cached}, expected={expected}"
            )

        # 5. Trip cache mismatches
        trip_mismatches = []
        for trip in Trip.objects.all():
            expected = Decimal(str(TripFinancialService.calculate_trip_received_amount(trip)))
            cached = trip.amount_received_cached or Decimal('0.00')
            if abs(cached - expected) > Decimal('0.01'):
                trip_mismatches.append((trip, cached, expected))
        self.stdout.write(f"5. Trip cache mismatches: {len(trip_mismatches)}")
        for trip, cached, expected in trip_mismatches:
            self.stdout.write(
                f"   - Trip#{trip.pk} ({trip.trip_number}): cached={cached}, expected={expected}"
            )

        if not apply_fixes:
            self.stdout.write(self.style.WARNING("Dry-run complete. Re-run with --apply to commit repairs."))
            return

        with transaction.atomic():
            affected_bills = {ba.bill for ba in dup_bas} | {b for b, _, _ in bill_mismatches}
            affected_trips = {ta.trip for ta in dup_tas} | {t for t, _, _ in trip_mismatches}

            if dup_bas:
                fr_ids = [ba.financial_record_id for ba in dup_bas]
                FinancialRecord.all_objects.filter(pk__in=fr_ids).update(associated_bill=None)

            if dup_tas:
                fr_ids = [ta.financial_record_id for ta in dup_tas]
                FinancialRecord.all_objects.filter(pk__in=fr_ids).update(associated_trip=None)

            if del_bas:
                BillAllocation.objects.filter(pk__in=[x.pk for x in del_bas]).delete()
            if del_tas:
                TripAllocation.objects.filter(pk__in=[x.pk for x in del_tas]).delete()

            for bill in affected_bills:
                BillingService.update_bill_financial_caches(bill, update_trips=False)
            for trip in affected_trips:
                TripFinancialService.update_trip_financial_caches(trip)

        self.stdout.write(self.style.SUCCESS("Repairs applied successfully."))
