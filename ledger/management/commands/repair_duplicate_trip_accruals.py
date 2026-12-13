from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Count, F
from django.utils import timezone

from ledger.models import FinancialRecord, FinancialVoucher, Party
from ledger.services import BalanceService, TripFinancialService
from transport_mgmt.utils import get_local_iso_timestamp
from trips.models import Trip


class Command(BaseCommand):
    help = (
        "Audits (and repairs with --apply) duplicate active customer or vendor trip accruals, "
        "cleans up orphaned zero-record trip accrual vouchers, and refreshes affected party balances."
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
        self.stdout.write(self.style.NOTICE(f"=== Duplicate Trip Accrual & Party Balance Repair ({mode_label}) ==="))

        # 1. Trips with >1 active customer accrual
        dup_cust_ids = set(
            FinancialRecord.objects.filter(
                associated_trip__isnull=False,
                record_type=FinancialRecord.RECORD_TYPE_INVOICE,
            )
            .exclude(category__name='Lorry Hire')
            .values_list('associated_trip_id', flat=True)
            .annotate(cnt=Count('id'))
            .filter(cnt__gt=1)
        )

        # 2. Trips with >1 active vendor (Lorry Hire) accrual
        dup_cred_ids = set(
            FinancialRecord.objects.filter(
                associated_trip__isnull=False,
                record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                category__name='Lorry Hire',
            )
            .values_list('associated_trip_id', flat=True)
            .annotate(cnt=Count('id'))
            .filter(cnt__gt=1)
        )

        # 3. Single active customer accrual whose party differs from current trip.party
        mismatched_trip_ids = set(
            FinancialRecord.objects.filter(
                associated_trip__isnull=False,
                associated_trip__party__isnull=False,
                record_type=FinancialRecord.RECORD_TYPE_INVOICE,
            )
            .exclude(category__name='Lorry Hire')
            .exclude(party_id=F('associated_trip__party_id'))
            .values_list('associated_trip_id', flat=True)
        )

        affected_trip_ids = sorted(dup_cust_ids | dup_cred_ids | mismatched_trip_ids)
        affected_trips = list(
            Trip.objects.filter(pk__in=affected_trip_ids)
            .select_related('party', 'vehicle__vendor')
            .order_by('id')
        )

        self.stdout.write(
            f"1. Duplicate active customer accrual trips: {len(dup_cust_ids)}\n"
            f"2. Duplicate active vendor accrual trips: {len(dup_cred_ids)}\n"
            f"3. Trip accrual party mismatches: {len(mismatched_trip_ids)}"
        )

        impacted_parties = {}
        candidate_voucher_ids = set()
        for trip in affected_trips:
            recs = list(
                FinancialRecord.objects.filter(
                    associated_trip=trip,
                    record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                )
                .select_related('party', 'category', 'voucher')
                .order_by('id')
            )
            self.stdout.write(
                f"   - Trip #{trip.pk} ({trip.trip_number}, current party={trip.party}): {len(recs)} active accrual(s)"
            )
            for r in recs:
                if r.party_id:
                    impacted_parties[r.party_id] = r.party
                if r.voucher_id:
                    candidate_voucher_ids.add(r.voucher_id)
                self.stdout.write(
                    f"       FR #{r.pk} | cat={r.category.name if r.category else None} | "
                    f"party={r.party} | amt={r.amount:,.2f} | voucher={r.voucher.voucher_number if r.voucher else None}"
                )
            if trip.party_id:
                impacted_parties[trip.party_id] = trip.party
            if trip.vehicle and trip.vehicle.vendor_id:
                impacted_parties[trip.vehicle.vendor_id] = trip.vehicle.vendor

        # 4. Also detect any Party with stale cached balance
        stale_parties = []
        for p in Party.objects.all().order_by('id'):
            live_dr, live_cr = BalanceService.calculate_party_totals(p)
            live_bal = live_dr - live_cr
            if (
                p.current_balance_cached != live_bal
                or p.total_debit_amount != live_dr
                or p.total_credit_amount != live_cr
            ):
                stale_parties.append((p, p.current_balance_cached, live_bal))

        self.stdout.write(f"4. Parties with stale cached balance: {len(stale_parties)}")
        for p, cached, live in stale_parties:
            impacted_parties[p.pk] = p
            self.stdout.write(f"   - Party #{p.pk} ({p.name}): cached={cached:,.2f}, live={live:,.2f}")

        if not apply_fixes:
            self.stdout.write(self.style.WARNING("Dry-run complete. Re-run with --apply to commit repairs."))
            return

        with transaction.atomic():
            for trip in affected_trips:
                TripFinancialService.sync_trip_accrual(trip)

            # Archive any trip_accrual vouchers left with zero active records after cleanup
            empty_vouchers = []
            if candidate_voucher_ids:
                for v in FinancialVoucher.objects.filter(
                    pk__in=candidate_voucher_ids,
                    voucher_type=FinancialVoucher.VOUCHER_TYPE_TRIP_ACCRUAL,
                ).exclude(verification_status=FinancialVoucher.STATUS_DELETED):
                    active_count = FinancialRecord.all_objects.filter(
                        voucher=v,
                        is_deleted=False,
                    ).count()
                    if active_count == 0:
                        v.verification_status = FinancialVoucher.STATUS_DELETED
                        v.deleted_at = timezone.now()
                        v.deletion_reason = 'Duplicate trip accrual cleaned up'
                        v.verification_notes = 'All entries soft-deleted during duplicate accrual repair'
                        v.audit_log = list(v.audit_log or []) + [{
                            'timestamp': get_local_iso_timestamp(),
                            'action': 'voucher_deleted',
                            'user': 'System',
                            'summary': 'Archived empty trip accrual voucher after duplicate accrual repair',
                        }]
                        v.update_totals(save=False)
                        v.save()
                        empty_vouchers.append(v.voucher_number)

            # Refresh every impacted party balance once
            for party in impacted_parties.values():
                BalanceService.refresh_party_balance(party)

        self.stdout.write(
            self.style.SUCCESS(
                f"Repaired {len(affected_trips)} trip(s), archived {len(empty_vouchers)} empty voucher(s), "
                f"and refreshed {len(impacted_parties)} party balance(s)."
            )
        )
