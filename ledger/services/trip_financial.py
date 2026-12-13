"""
Financial calculations and ledger synchronization for Trips.
"""
from decimal import Decimal
import uuid
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, Sum
from django.utils import timezone
from transport_mgmt.utils import get_local_date, get_local_iso_timestamp


class TripFinancialService:
    """
    Handles financial calculations and sync for Trips.
    """
    
    @staticmethod
    def sync_trip_accrual(trip):
        """
        Manage accrual-based revenue for this trip.
        Also manages vendor hire accruals for attached vehicles.
        """
        from ledger.models import FinancialRecord, FinancialVoucher, TransactionCategory
        from ledger.services import VoucherService
        from ledger.signals.context import (
            get_cached_transaction_category,
            is_ledger_refresh_deferred,
            queue_party_refresh,
        )

        if trip.is_billed:
            bill = trip.associated_bill
            cust_accruals = list(
                FinancialRecord.all_objects.filter(
                    associated_trip=trip,
                    record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                    is_deleted=False,
                ).exclude(category__name='Lorry Hire').select_related('voucher')
            )
            newly_handed_off_ids = [
                r.pk for r in cust_accruals if r.superseded_by_bill_id != (bill.pk if bill else None)
            ]
            if newly_handed_off_ids and bill:
                FinancialRecord.all_objects.filter(pk__in=newly_handed_off_ids).update(
                    superseded_by_bill=bill
                )
                if trip.party_id:
                    if is_ledger_refresh_deferred():
                        queue_party_refresh(trip.party_id)
                    else:
                        trip.party.refresh_balance()

            bill_voucher = None
            if bill:
                bill_rec = FinancialRecord.all_objects.filter(
                    associated_bill=bill,
                    record_type=FinancialRecord.RECORD_TYPE_INVOICE
                ).select_related('voucher').first()
                bill_voucher = bill_rec.voucher if bill_rec else None

            touched_vouchers = {r.voucher for r in cust_accruals if r.voucher_id}
            if bill_voucher and touched_vouchers:
                bill_voucher.source_vouchers.add(*touched_vouchers)
            for tv in touched_vouchers:
                tv.update_totals()

            # Vendor (Lorry Hire) accrual handling when trip is customer-billed
            TripFinancialService._sync_vendor_accrual_state(trip)
            return

        if not trip.party:
            FinancialRecord.objects.filter(
                associated_trip=trip,
                record_type=FinancialRecord.RECORD_TYPE_INVOICE
            ).delete()
            return

        category = get_cached_transaction_category(
            'Trip Payment',
            defaults={'type': TransactionCategory.TYPE_INCOME},
        )

        # Resolve effective company account: explicit trip company_account, else owned vehicle's account.
        account = getattr(trip, 'effective_company_account', None)
        if account is None and trip.vehicle and trip.vehicle.company_account_id:
            account = trip.vehicle.company_account

        trip_date = trip.date or get_local_date()
        user = trip.created_by or getattr(trip, '_current_user', None)

        batch_voucher = getattr(trip, '_batch_voucher', None)
        if getattr(trip, '_is_new_trip_accrual', False):
            existing_rec = None
        else:
            customer_accrual_qs = FinancialRecord.all_objects.filter(
                associated_trip=trip,
                record_type=FinancialRecord.RECORD_TYPE_INVOICE,
            ).exclude(category__name='Lorry Hire').select_related('voucher')

            # Restore only a single canonical customer accrual and soft-delete any active duplicates
            existing_rec = TripFinancialService._resolve_canonical_accrual(
                customer_accrual_qs, preferred_party=trip.party
            )

        if existing_rec and existing_rec.voucher:
            voucher = existing_rec.voucher
            voucher_updates = []
            if voucher.verification_status == FinancialVoucher.STATUS_DELETED:
                voucher.verification_status = FinancialVoucher.STATUS_PENDING
                voucher.deleted_by = None
                voucher.deleted_at = None
                voucher.deletion_reason = ''
                voucher_updates.extend(['verification_status', 'deleted_by', 'deleted_at', 'deletion_reason'])
            if voucher.party_id != trip.party_id:
                voucher.party = trip.party
                voucher_updates.append('party')
            if voucher.account_id != (account.pk if account else None):
                voucher.account = account
                voucher_updates.append('account')
            if voucher_updates:
                voucher.save(update_fields=voucher_updates)
        elif batch_voucher:
            voucher = batch_voucher
        else:
            voucher = VoucherService.create_voucher(
                date=trip_date,
                voucher_type=FinancialVoucher.VOUCHER_TYPE_TRIP_ACCRUAL,
                created_by=user,
                party=trip.party,
                account=account,
                description=f"Trip #{trip.trip_number} Accrual"
            )

        # Customer revenue accrual (update in-place if party changed so old party balance is refreshed)
        if existing_rec:
            field_diffs = {}
            if existing_rec.amount != trip.total_revenue:
                field_diffs['amount'] = (existing_rec.amount, trip.total_revenue)
            if existing_rec.party_id != trip.party_id:
                old_party_name = existing_rec.party.name if existing_rec.party_id else 'None'
                field_diffs['party'] = (old_party_name, trip.party.name)
            if existing_rec.date != trip_date:
                field_diffs['date'] = (existing_rec.date, trip_date)

            existing_rec.party = trip.party
            existing_rec.date = trip_date
            existing_rec.account = account
            existing_rec.category = category
            existing_rec.amount = trip.total_revenue
            existing_rec.description = f"Accrual for Trip {trip.trip_number}"
            existing_rec.voucher = voucher
            existing_rec.recorded_by = user
            existing_rec.verification_status = FinancialVoucher.STATUS_PENDING
            existing_rec.save()

            if field_diffs and voucher.verification_status == FinancialVoucher.STATUS_VERIFIED:
                VoucherService.record_alteration(voucher, user, field_diffs)
        else:
            FinancialRecord.objects.create(
                associated_trip=trip,
                record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                party=trip.party,
                date=trip_date,
                account=account,
                category=category,
                amount=trip.total_revenue,
                description=f"Accrual for Trip {trip.trip_number}",
                voucher=voucher,
                recorded_by=user,
                verification_status=FinancialVoucher.STATUS_PENDING,
            )

        # Vendor hire accrual for attached vehicles (keeps superseded if creditor-billed)
        TripFinancialService._sync_vendor_accrual_state(trip, voucher=voucher)

    @staticmethod
    def _resolve_canonical_accrual(accrual_qs, preferred_party=None):
        """
        Select one canonical accrual record from `accrual_qs`, soft-delete any
        extra non-deleted duplicates, and reactivate the canonical record if it
        was superseded or soft-deleted.
        """
        from ledger.models import FinancialRecord

        canonical = None
        if preferred_party is not None:
            canonical = (
                accrual_qs.filter(
                    party=preferred_party, is_deleted=False, superseded_by_bill__isnull=True
                ).order_by('id').first()
                or accrual_qs.filter(party=preferred_party, is_deleted=False).order_by('id').first()
                or accrual_qs.filter(party=preferred_party).order_by('-id').first()
            )
        if canonical is None:
            canonical = (
                accrual_qs.filter(is_deleted=False, superseded_by_bill__isnull=True).order_by('id').first()
                or accrual_qs.filter(is_deleted=False).order_by('id').first()
                or accrual_qs.order_by('-id').first()
            )

        if not canonical:
            return None

        extra_active = list(
            accrual_qs.filter(is_deleted=False).exclude(pk=canonical.pk).select_related('party', 'voucher')
        )
        if extra_active:
            extra_vouchers = {r.voucher for r in extra_active if r.voucher_id}
            extra_parties = {
                r.party for r in extra_active
                if r.party_id and (preferred_party is None or r.party_id != preferred_party.pk)
            }
            FinancialRecord.all_objects.filter(pk__in=[r.pk for r in extra_active]).update(
                superseded_by_bill=None,
                is_deleted=True,
                deleted_at=timezone.now(),
                deletion_reason='Duplicate trip accrual cleaned up',
            )
            for v in extra_vouchers:
                v.update_totals()
            for p in extra_parties:
                p.refresh_balance()

        if canonical.superseded_by_bill_id is not None or canonical.is_deleted:
            FinancialRecord.all_objects.filter(pk=canonical.pk).update(
                superseded_by_bill=None,
                is_deleted=False,
                deleted_at=None,
                deleted_by=None,
                deletion_reason='',
            )
            canonical.refresh_from_db()

        return canonical

    @staticmethod
    def _sync_vendor_accrual_state(trip, voucher=None):
        """
        Keep vendor Lorry Hire accrual superseded when creditor-billed,
        otherwise ensure it is active and synced to trip.vendor_hire_amount.
        """
        from ledger.models import FinancialRecord

        if trip.is_creditor_billed:
            cr_bill = trip.creditor_bill
            vendor_accruals = list(
                FinancialRecord.all_objects.filter(
                    associated_trip=trip,
                    record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                    category__name='Lorry Hire',
                    is_deleted=False,
                ).select_related('voucher')
            )
            cr_handoff_ids = [
                r.pk for r in vendor_accruals if r.superseded_by_bill_id != (cr_bill.pk if cr_bill else None)
            ]
            if cr_handoff_ids and cr_bill:
                FinancialRecord.all_objects.filter(pk__in=cr_handoff_ids).update(
                    superseded_by_bill=cr_bill
                )
                if cr_bill.party_id:
                    from ledger.signals.context import is_ledger_refresh_deferred, queue_party_refresh
                    if is_ledger_refresh_deferred():
                        queue_party_refresh(cr_bill.party_id)
                    else:
                        cr_bill.party.refresh_balance()
            for r in vendor_accruals:
                if r.voucher_id:
                    r.voucher.update_totals()
            if voucher and not getattr(voucher, '_defer_totals_update', False):
                voucher.update_totals()
            return

        TripFinancialService._sync_vendor_hire_accrual(trip, voucher=voucher)

    @staticmethod
    def _sync_vendor_hire_accrual(trip, voucher=None):
        """
        Ensure vendor Lorry Hire accrual for an attached-vehicle trip (when not creditor-billed)
        is active and matches trip.vendor_hire_amount.
        """
        from ledger.models import FinancialRecord, FinancialVoucher, TransactionCategory
        from ledger.services import VoucherService
        from ledger.signals.context import get_cached_transaction_category

        account = getattr(trip, 'effective_company_account', None)
        if account is None and trip.vehicle and trip.vehicle.company_account_id:
            account = trip.vehicle.company_account
        trip_date = trip.date or get_local_date()
        user = trip.created_by or getattr(trip, '_current_user', None)

        if (trip.vehicle and trip.vehicle.is_attached and
                trip.vehicle.vendor and trip.vendor_hire_amount > 0):
            vendor = trip.vehicle.vendor
            lorry_hire_cat = get_cached_transaction_category(
                'Lorry Hire',
                defaults={'type': TransactionCategory.TYPE_EXPENSE},
            )
            if getattr(trip, '_is_new_trip_accrual', False):
                existing_vendor_rec = None
            else:
                vendor_accrual_qs = FinancialRecord.all_objects.filter(
                    associated_trip=trip,
                    record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                    category=lorry_hire_cat,
                ).select_related('voucher')
                existing_vendor_rec = TripFinancialService._resolve_canonical_accrual(
                    vendor_accrual_qs, preferred_party=vendor
                )

            if voucher is None:
                if existing_vendor_rec and existing_vendor_rec.voucher:
                    voucher = existing_vendor_rec.voucher
                else:
                    cust_rec = FinancialRecord.all_objects.filter(
                        associated_trip=trip,
                        record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                    ).exclude(category=lorry_hire_cat).select_related('voucher').first()
                    if cust_rec and cust_rec.voucher:
                        voucher = cust_rec.voucher
                    else:
                        voucher = VoucherService.create_voucher(
                            date=trip_date,
                            voucher_type=FinancialVoucher.VOUCHER_TYPE_TRIP_ACCRUAL,
                            created_by=user,
                            party=trip.party,
                            account=account,
                            description=f"Trip #{trip.trip_number} Accrual"
                        )

            if voucher.verification_status == FinancialVoucher.STATUS_DELETED:
                voucher.verification_status = FinancialVoucher.STATUS_PENDING
                voucher.deleted_by = None
                voucher.deleted_at = None
                voucher.deletion_reason = ''
                voucher.save(update_fields=['verification_status', 'deleted_by', 'deleted_at', 'deletion_reason'])

            if existing_vendor_rec:
                old_voucher = (
                    existing_vendor_rec.voucher
                    if existing_vendor_rec.voucher_id and existing_vendor_rec.voucher_id != voucher.pk
                    else None
                )
                existing_vendor_rec.party = vendor
                existing_vendor_rec.date = trip_date
                existing_vendor_rec.account = account
                existing_vendor_rec.category = lorry_hire_cat
                existing_vendor_rec.amount = trip.vendor_hire_amount
                existing_vendor_rec.description = f"Lorry Hire accrual for Trip {trip.trip_number}"
                existing_vendor_rec.voucher = voucher
                existing_vendor_rec.recorded_by = user
                existing_vendor_rec.verification_status = FinancialVoucher.STATUS_PENDING
                existing_vendor_rec.save()
                if old_voucher:
                    old_voucher.update_totals()
            else:
                FinancialRecord.objects.create(
                    associated_trip=trip,
                    record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                    party=vendor,
                    date=trip_date,
                    account=account,
                    category=lorry_hire_cat,
                    amount=trip.vendor_hire_amount,
                    description=f"Lorry Hire accrual for Trip {trip.trip_number}",
                    voucher=voucher,
                    recorded_by=user,
                    verification_status=FinancialVoucher.STATUS_PENDING,
                )
            if not getattr(voucher, '_defer_totals_update', False):
                voucher.update_totals()
        else:
            if not getattr(trip, '_is_new_trip_accrual', False):
                lorry_hire_cat = TransactionCategory.objects.filter(
                    name='Lorry Hire'
                ).first()
                if lorry_hire_cat:
                    FinancialRecord.objects.filter(
                        associated_trip=trip,
                        record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                        category=lorry_hire_cat
                    ).delete()
            if voucher and not getattr(voucher, '_defer_totals_update', False):
                voucher.update_totals()

    @staticmethod
    def update_trip_financial_caches(trip, bill_pool_cache=None):
        """
        Recalculate and update cached received amount and outstanding balance.
        """
        if not trip.pk:
            return

        received = TripFinancialService.calculate_trip_received_amount(
            trip, bill_pool_cache=bill_pool_cache
        )
        total_rev = trip.total_revenue_cached
        
        trip.amount_received_cached = received
        trip.outstanding_balance_cached = total_rev - received
        
        if total_rev <= 0:
            trip.payment_status_cached = trip.PAYMENT_STATUS_UNPAID
        elif received >= total_rev:
            trip.payment_status_cached = trip.PAYMENT_STATUS_PAID
        elif received > 0:
            trip.payment_status_cached = trip.PAYMENT_STATUS_PARTIAL
        else:
            trip.payment_status_cached = trip.PAYMENT_STATUS_UNPAID
            
        trip._updating_financial_caches = True
        try:
            trip.save(update_fields=[
                'amount_received_cached', 'outstanding_balance_cached', 'payment_status_cached'
            ])
        finally:
            del trip._updating_financial_caches

    @staticmethod
    def _get_bill_pool(bill, bill_pool_cache=None):
        """Compute total payments/adjustments pool for a bill once, with optional caching."""
        from ledger.models import FinancialRecord, TransactionCategory

        if bill_pool_cache is not None and bill.pk in bill_pool_cache:
            return bill_pool_cache[bill.pk]

        direct_bill = bill.financial_records.exclude(
            record_type=FinancialRecord.RECORD_TYPE_INVOICE
        ).exclude(
            bill_allocations__bill=bill
        ).filter(
            Q(category__type=TransactionCategory.TYPE_INCOME) |
            Q(category__name__in=["Deductions", "TDS", "Shortage", "Credit Note", "Debit Note"])
        ).aggregate(total=Sum('amount'))['total'] or 0

        bill_allocs = bill.payment_allocations.aggregate(
            total=Sum('amount')
        )['total'] or 0

        adjustments = 0
        for adj in bill.adjustment_bills.select_related('category').all():
            if adj.category:
                if adj.category.name == 'Credit Note':
                    adjustments += adj.rounded_total
                elif adj.category.name == 'Debit Note':
                    adjustments -= adj.rounded_total

        bill_pool = direct_bill + bill_allocs + adjustments
        if bill_pool_cache is not None:
            bill_pool_cache[bill.pk] = bill_pool
        return bill_pool

    @staticmethod
    def bulk_update_trip_financial_caches(trips, trip_bill_map=None, bill_pool_cache=None):
        """
        Batch-recalculate and bulk-update payment caches for a collection of trips
        using O(1) SQL aggregations instead of per-trip queries.
        """
        from ledger.models import BillTrip, FinancialRecord, TransactionCategory, TripAllocation
        from trips.models import Trip

        trip_list = [t for t in trips if t.pk]
        if not trip_list:
            return

        trip_ids = [t.pk for t in trip_list]

        direct_rows = (
            FinancialRecord.objects.filter(
                associated_trip_id__in=trip_ids,
                party_id=F('associated_trip__party_id'),
            )
            .exclude(record_type=FinancialRecord.RECORD_TYPE_INVOICE)
            .exclude(
                Exists(
                    TripAllocation.objects.filter(
                        financial_record_id=OuterRef('pk'),
                        trip_id=OuterRef('associated_trip_id'),
                    )
                )
            )
            .filter(
                Q(category__type=TransactionCategory.TYPE_INCOME)
                | Q(category__name__in=["Deductions", "TDS", "Shortage"])
            )
            .values('associated_trip_id')
            .annotate(total=Sum('amount'))
        )
        direct_by_trip = {r['associated_trip_id']: r['total'] or Decimal('0') for r in direct_rows}

        alloc_rows = (
            TripAllocation.objects.filter(
                trip_id__in=trip_ids,
                financial_record__party_id=F('trip__party_id'),
            )
            .values('trip_id')
            .annotate(total=Sum('amount'))
        )
        alloc_by_trip = {r['trip_id']: r['total'] or Decimal('0') for r in alloc_rows}

        if trip_bill_map is None:
            trip_bill_map = {}
            for bt in (
                BillTrip.objects.filter(
                    trip_id__in=trip_ids,
                    bill__customer_bill__isnull=True,
                )
                .exclude(bill__category__name='Lorry Hire')
                .filter(Q(bill__party=F('trip__party')) | ~Q(bill__party__party_type='Creditor'))
                .select_related('bill__category', 'bill__party')
            ):
                if bt.trip_id not in trip_bill_map:
                    trip_bill_map[bt.trip_id] = bt.bill

        if bill_pool_cache is None:
            bill_pool_cache = {}

        changed_trips = []
        for trip in trip_list:
            if not trip.party_id:
                received = Decimal('0')
            else:
                direct = direct_by_trip.get(trip.pk, 0)
                allocated = alloc_by_trip.get(trip.pk, 0)
                bill = trip_bill_map.get(trip.pk)
                if bill:
                    if bill.payment_status_cached == 'Paid':
                        received = trip.total_revenue_cached
                    else:
                        bill_pool = TripFinancialService._get_bill_pool(
                            bill, bill_pool_cache=bill_pool_cache
                        )
                        if bill_pool > 0 and bill.total_amount_cached > 0:
                            share = (trip.total_revenue_cached / bill.total_amount_cached) * bill_pool
                            received = direct + allocated + share
                        else:
                            received = direct + allocated
                else:
                    received = direct + allocated

            total_rev = trip.total_revenue_cached
            outstanding = total_rev - received
            if total_rev <= 0:
                status = trip.PAYMENT_STATUS_UNPAID
            elif received >= total_rev:
                status = trip.PAYMENT_STATUS_PAID
            elif received > 0:
                status = trip.PAYMENT_STATUS_PARTIAL
            else:
                status = trip.PAYMENT_STATUS_UNPAID

            if (
                trip.amount_received_cached != received
                or trip.outstanding_balance_cached != outstanding
                or trip.payment_status_cached != status
            ):
                trip.amount_received_cached = received
                trip.outstanding_balance_cached = outstanding
                trip.payment_status_cached = status
                changed_trips.append(trip)

        if changed_trips:
            Trip.objects.bulk_update(
                changed_trips,
                ['amount_received_cached', 'outstanding_balance_cached', 'payment_status_cached'],
            )

    @staticmethod
    def calculate_trip_received_amount(trip, bill_pool_cache=None):
        """
        Helper to calculate amount received.
        """
        from ledger.models import FinancialRecord, TransactionCategory
        
        if not trip.pk or not trip.party_id:
            return 0

        # Direct links (scoped to customer party, excluding records already accounted for via TripAllocation)
        direct = trip.financial_records.filter(
            party_id=trip.party_id
        ).exclude(
            record_type=FinancialRecord.RECORD_TYPE_INVOICE
        ).exclude(
            allocations__trip=trip
        ).filter(
            Q(category__type=TransactionCategory.TYPE_INCOME) | 
            Q(category__name__in=["Deductions", "TDS", "Shortage"])
        ).aggregate(total=Sum('amount'))['total'] or 0
        
        # M2M Allocations (scoped to customer party so vendor payouts do not reduce customer receivable)
        allocated = trip.payment_allocations.filter(
            financial_record__party_id=trip.party_id
        ).aggregate(
            total=Sum('amount')
        )['total'] or 0
        
        # Share of Bill Payments/Adjustments
        bill = trip.associated_bill
        if bill:
            if bill.payment_status_cached == 'Paid':
                return trip.total_revenue_cached

            bill_pool = TripFinancialService._get_bill_pool(
                bill, bill_pool_cache=bill_pool_cache
            )

            if bill_pool > 0:
                bill_total = bill.total_amount_cached
                if bill_total > 0:
                    share = (trip.total_revenue_cached / bill_total) * bill_pool
                    return direct + allocated + share

        return direct + allocated

    @staticmethod
    def recalculate_vehicle_trip_numbers(vehicle):
        """
        Recalculate and update all trip numbers for a specific vehicle.
        """
        from trips.models import Trip
        from ledger.models import Sequence
        
        trips = Trip.objects.filter(vehicle=vehicle).order_by('date', 'created_at')
        reg_plate = vehicle.registration_plate
        
        total_count = 0
        trips_to_update = []
        
        for trip in trips:
            total_count += 1
            new_number = f"{reg_plate}-{total_count}"
            if trip.trip_number != new_number:
                trip.trip_number = new_number
                trips_to_update.append(trip)
        
        if trips_to_update:
            with transaction.atomic():
                # Step 1: Temporary numbers
                for trip in trips_to_update:
                    trip._target_number = trip.trip_number
                    trip.trip_number = f"TEMP-{uuid.uuid4().hex[:8]}-{trip.pk}"
                Trip.objects.bulk_update(trips_to_update, ['trip_number'])
                
                # Step 2: Final numbers
                for trip in trips_to_update:
                    trip.trip_number = trip._target_number
                Trip.objects.bulk_update(trips_to_update, ['trip_number'])
        
        # Update sequences
        Sequence.objects.filter(key=f"trip_total_{vehicle.pk}").update(value=total_count)
