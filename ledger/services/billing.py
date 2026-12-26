"""
Billing generation, numbering, and financial ledger synchronization service.
"""
from decimal import Decimal, ROUND_HALF_UP
from collections import defaultdict
from django.db import transaction, models
from django.db.models import F, Sum, Q
from django.utils import timezone
from transport_mgmt.utils import get_local_iso_timestamp

from .trip_financial import TripFinancialService


class BillingService:
    """
    Handles bill generation, numbering, and financial synchronization.
    """
    
    @staticmethod
    def get_next_available_no(issuer, date=None, category=None):
        """
        Finds the next numeric invoice number for the specific prefix series.
        Uses select_for_update on CompanyAccount to prevent concurrency race conditions.
        """
        from ledger.models import Bill, CompanyAccount
        
        if not issuer:
            return 1
            
        with transaction.atomic():
            try:
                issuer_obj = CompanyAccount.objects.select_for_update().get(pk=issuer.pk)
            except (CompanyAccount.DoesNotExist, Exception):
                issuer_obj = issuer

            dt = date or timezone.now()
            year = dt.year
            
            if category:
                if category.name == 'Credit Note':
                    prefix = issuer_obj.cn_prefix.replace("{YYYY}", str(year))
                elif category.name == 'Debit Note':
                    prefix = issuer_obj.dn_prefix.replace("{YYYY}", str(year))
                else:
                    prefix = issuer_obj.invoice_prefix.replace("{YYYY}", str(year))
            else:
                prefix = issuer_obj.invoice_prefix.replace("{YYYY}", str(year))
            
            max_no = Bill.objects.filter(
                bill_number__startswith=prefix
            ).aggregate(max_val=models.Max('bill_no'))['max_val']
            
            if max_no is not None:
                return max_no + 1
            
            return issuer_obj.invoice_sequence_start

    @staticmethod
    def _handoff_source_vouchers(voucher, accruals, bill, inv_disp, summary_template, set_vouchers=False):
        """
        Link source trip accrual vouchers to `voucher`, record a single hand-off audit event
        per voucher if missing, and refresh their totals in batch when multiple vouchers exist.
        """
        from ledger.models import FinancialRecord, FinancialVoucher

        source_trip_vouchers = {r.voucher for r in accruals if r.voucher_id}
        if set_vouchers:
            voucher.source_vouchers.set(source_trip_vouchers)
        elif source_trip_vouchers:
            voucher.source_vouchers.add(*source_trip_vouchers)

        if not source_trip_vouchers:
            return

        actor = bill.created_by.username if bill.created_by else 'System'
        ts = get_local_iso_timestamp()
        summary = summary_template.format(inv_disp=inv_disp, bill_voucher=voucher.voucher_number)
        vouchers_audit_changed = []
        for tv in source_trip_vouchers:
            already_logged = any(
                ev.get('action') == 'handed_off_to_bill'
                and ev.get('bill_id') == bill.pk
                and ev.get('bill_voucher') == voucher.voucher_number
                for ev in (tv.audit_log or [])
            )
            if not already_logged:
                tv.audit_log = list(tv.audit_log or []) + [{
                    'timestamp': ts,
                    'action': 'handed_off_to_bill',
                    'user': actor,
                    'bill_id': bill.pk,
                    'bill_number': inv_disp,
                    'bill_voucher': voucher.voucher_number,
                    'summary': summary,
                }]
                vouchers_audit_changed.append(tv)

        if len(vouchers_audit_changed) == 1:
            vouchers_audit_changed[0].save(update_fields=['audit_log'])
        elif len(vouchers_audit_changed) > 1:
            FinancialVoucher.objects.bulk_update(vouchers_audit_changed, ['audit_log'])

        if len(source_trip_vouchers) == 1:
            next(iter(source_trip_vouchers)).update_totals()
        else:
            # Batch-recompute totals for multiple source vouchers in one grouped query
            voucher_ids = [tv.pk for tv in source_trip_vouchers]
            trip_accrual_ids = [
                tv.pk for tv in source_trip_vouchers
                if tv.voucher_type == FinancialVoucher.VOUCHER_TYPE_TRIP_ACCRUAL
                and tv.verification_status != FinancialVoucher.STATUS_DELETED
            ]
            other_vouchers = [tv for tv in source_trip_vouchers if tv.pk not in set(trip_accrual_ids)]
            for tv in other_vouchers:
                tv.update_totals()

            if trip_accrual_ids:
                inv_totals = dict(
                    FinancialRecord.all_objects.filter(
                        voucher_id__in=trip_accrual_ids,
                        is_deleted=False,
                        record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                    )
                    .values('voucher_id')
                    .annotate(total=Sum('amount'))
                    .values_list('voucher_id', 'total')
                )
                vouchers_to_update = []
                for tv in source_trip_vouchers:
                    if tv.pk in set(trip_accrual_ids):
                        tv.total_payment_amount = Decimal('0.00')
                        tv.total_tds_amount = Decimal('0.00')
                        tv.total_deduction_amount = Decimal('0.00')
                        tv.total_settled_amount = inv_totals.get(tv.pk) or Decimal('0.00')
                        vouchers_to_update.append(tv)
                if vouchers_to_update:
                    FinancialVoucher.objects.bulk_update(
                        vouchers_to_update,
                        ['total_payment_amount', 'total_tds_amount', 'total_deduction_amount', 'total_settled_amount'],
                    )

    @staticmethod
    def sync_bill_to_ledger(bill):
        """
        Synchronize the bill to the ledger by creating/updating a consolidated invoice record.
        """
        from ledger.models import FinancialRecord, FinancialVoucher, TransactionCategory, BillTrip, Bill
        from ledger.services import VoucherService
        from ledger.signals.context import (
            deferred_ledger_refresh,
            get_cached_transaction_category,
            queue_party_refresh,
        )

        if not bill.pk:
            return

        with transaction.atomic(), deferred_ledger_refresh():
            lorry_hire_cat = get_cached_transaction_category(
                'Lorry Hire',
                defaults={'type': TransactionCategory.TYPE_EXPENSE},
            )

            # Resolve or create voucher for this bill
            voucher = None
            if bill.customer_bill:
                cust_rec = FinancialRecord.all_objects.filter(associated_bill=bill.customer_bill).first()
                if cust_rec and cust_rec.voucher:
                    voucher = cust_rec.voucher

            if not voucher:
                existing_rec = FinancialRecord.all_objects.filter(associated_bill=bill).first()
                if existing_rec and existing_rec.voucher:
                    voucher = existing_rec.voucher
                else:
                    voucher = VoucherService.create_voucher(
                        date=bill.date,
                        voucher_type=FinancialVoucher.VOUCHER_TYPE_BILL_INVOICE,
                        created_by=bill.created_by or getattr(bill, '_current_user', None),
                        party=bill.party,
                        account=bill.issuer,
                        description=f"Bill #{bill.bill_number or 'Draft'}"
                    )

            # Case A: If this bill is a Creditor Bill or Creditor Debit Note (linked or standalone)
            if bill.customer_bill or bill.is_creditor_bill:
                cat = bill.category or lorry_hire_cat
                inv_disp = bill.creditor_invoice_number or bill.bill_number or 'Pending'
                if bill.customer_bill:
                    cust_ref = bill.customer_bill.bill_number or f"Draft-{bill.customer_bill.pk}"
                    if cat.name == 'Debit Note':
                        parent_ref = bill.original_bill.bill_number if bill.original_bill else cust_ref
                        desc = f"Debit Note #{inv_disp} (Against Bill {parent_ref})"
                        if bill.item_type:
                            desc += f": {bill.item_type}"
                    else:
                        desc = f"Lorry Hire Inv #{inv_disp} (Against Bill {cust_ref})"
                else:
                    if cat.name in ['Credit Note', 'Debit Note']:
                        against_info = ""
                        if bill.original_bill:
                            against_info = f"Against Invoice {bill.original_bill.display_invoice_number}: "
                        elif bill.manual_original_bill_number:
                            against_info = f"Against Invoice {bill.manual_original_bill_number}: "
                        desc = f"{against_info}{cat.name} #{inv_disp}"
                        if bill.item_type:
                            desc += f": {bill.item_type}"
                    elif bill.bill_type == Bill.TYPE_TRIP:
                        desc = f"Vendor Bill #{inv_disp} ({bill.trips.count()} trips)"
                    else:
                        desc = f"Vendor Bill #{inv_disp}"
                        if bill.item_type:
                            desc += f": {bill.item_type}"

                FinancialRecord.objects.update_or_create(
                    associated_bill=bill,
                    record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                    party=bill.party,
                    defaults={
                        'date': bill.date,
                        'account': bill.issuer,
                        'category': cat,
                        'amount': bill.rounded_total,
                        'description': desc,
                        'voucher': voucher,
                        'recorded_by': bill.created_by or getattr(bill, '_current_user', None),
                        'verification_status': FinancialVoucher.STATUS_PENDING,
                    }
                )

                # For standalone trip-based creditor bills, hand off vendor Lorry Hire trip accruals
                if not bill.customer_bill and bill.bill_type == Bill.TYPE_TRIP:
                    stale_handed_off = list(
                        FinancialRecord.all_objects.filter(
                            superseded_by_bill=bill,
                            is_deleted=False,
                        ).exclude(associated_trip__in=bill.trips.all()).select_related('associated_trip', 'voucher')
                    )
                    if stale_handed_off:
                        FinancialRecord.all_objects.filter(
                            pk__in=[r.pk for r in stale_handed_off]
                        ).update(superseded_by_bill=None)
                        for r in stale_handed_off:
                            if r.voucher_id:
                                voucher.source_vouchers.remove(r.voucher)
                                r.voucher.update_totals()
                            if r.associated_trip:
                                TripFinancialService.sync_trip_accrual(r.associated_trip)

                    vendor_accruals = list(
                        FinancialRecord.all_objects.filter(
                            associated_trip__in=bill.trips.all(),
                            record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                            party=bill.party,
                            category=lorry_hire_cat,
                            is_deleted=False,
                        ).select_related('voucher')
                    )
                    newly_handed_off_ids = [r.pk for r in vendor_accruals if r.superseded_by_bill_id != bill.pk]
                    if newly_handed_off_ids:
                        FinancialRecord.all_objects.filter(pk__in=newly_handed_off_ids).update(
                            superseded_by_bill=bill
                        )
                    source_trip_vouchers = {r.voucher for r in vendor_accruals if r.voucher_id}
                    BillingService._handoff_source_vouchers(
                        voucher=voucher,
                        accruals=vendor_accruals,
                        bill=bill,
                        inv_disp=inv_disp,
                        summary_template="Vendor hire billed under Vendor Bill {inv_disp} (Voucher {bill_voucher})",
                        set_vouchers=True,
                    )

                voucher.update_totals()
                if bill.original_bill:
                    BillingService.update_bill_financial_caches(bill.original_bill)
                if bill.party_id:
                    queue_party_refresh(bill.party_id)
                return

            # Case B: Customer / Standard Bill
            # 1. Update/Create consolidated record for Customer
            category = bill.category
            if not category:
                category = get_cached_transaction_category(
                    'Trip Payment',
                    defaults={'type': TransactionCategory.TYPE_INCOME},
                )

            total_revenue = bill.rounded_total

            if bill.bill_type == bill.TYPE_TRIP:
                description = f"Invoice {bill.bill_number or 'Draft'} for {bill.trips.count()} trips"
            else:
                against_info = ""
                if category.name in ['Credit Note', 'Debit Note']:
                    if bill.original_bill:
                        against_info = f"Against Invoice {bill.original_bill.bill_number}: "
                    elif bill.manual_original_bill_number:
                        against_info = f"Against Invoice {bill.manual_original_bill_number}: "
                
                description = f"{against_info}{category.name} {bill.bill_number or 'Draft'}"
                if bill.item_type:
                    description = f"{description}: {bill.item_type}"

            FinancialRecord.objects.update_or_create(
                associated_bill=bill,
                record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                party=bill.party,
                defaults={
                    'date': bill.date,
                    'account': bill.issuer,
                    'category': category,
                    'amount': total_revenue,
                    'description': description,
                    'voucher': voucher,
                    'recorded_by': bill.created_by or getattr(bill, '_current_user', None),
                    'verification_status': FinancialVoucher.STATUS_PENDING,
                }
            )
            voucher.update_totals()

            # Auto-mirror Customer Credit Notes as Debit Notes for Creditors of attached vehicles
            if bill.category and bill.category.name == 'Credit Note' and bill.original_bill:
                parent_cust_bill = bill.original_bill
                debit_note_cat, _ = TransactionCategory.objects.get_or_create(
                    name='Debit Note',
                    defaults={'type': TransactionCategory.TYPE_INCOME}
                )
                for cr_bill in parent_cust_bill.creditor_bills.all():
                    cr_dn = Bill.objects.filter(customer_bill=bill, party=cr_bill.party).first()
                    base_no = bill.bill_number or f"DRAFT-{bill.pk}"
                    cr_dn_number = f"DN-{base_no}"
                    if not cr_dn:
                        cr_dn = Bill(
                            customer_bill=bill,
                            party=cr_bill.party,
                            original_bill=cr_bill,
                            bill_type=Bill.TYPE_STANDARD,
                            category=debit_note_cat,
                            date=bill.date,
                            issuer=bill.issuer,
                            bill_number=cr_dn_number,
                            item_type=bill.item_type or "Shortage",
                            amount_override=bill.subtotal,
                            gst_rate=bill.gst_rate,
                            gst_type=bill.gst_type,
                            use_roundoff=bill.use_roundoff,
                        )
                        cr_dn.save()
                    else:
                        cr_dn.original_bill = cr_bill
                        cr_dn.date = bill.date
                        cr_dn.item_type = bill.item_type or "Shortage"
                        cr_dn.amount_override = bill.subtotal
                        cr_dn.gst_rate = bill.gst_rate
                        cr_dn.gst_type = bill.gst_type
                        cr_dn.use_roundoff = bill.use_roundoff
                        if not cr_dn.bill_number or cr_dn.bill_number.startswith("DN-DRAFT-"):
                            cr_dn.bill_number = cr_dn_number
                        cr_dn.save()

                    # Also sync line items to cr_dn if customer credit note has items
                    from ledger.models import BillItem
                    cr_dn.items.all().delete()
                    if bill.items.exists():
                        new_items = [
                            BillItem(
                                bill=cr_dn,
                                vehicle=ci.vehicle,
                                vehicle_number=ci.vehicle_number,
                                description=ci.description,
                                quantity=ci.quantity,
                                rate=ci.rate,
                                amount=ci.amount,
                                lr_no=ci.lr_no
                            )
                            for ci in bill.items.all()
                        ]
                        BillItem.objects.bulk_create(new_items)

                    BillingService.update_bill_financial_caches(cr_dn, update_trips=False)
                    cr_dn.sync_to_ledger()
                    BillingService.update_bill_financial_caches(cr_bill, update_trips=False)
                    if cr_bill.party_id:
                        queue_party_refresh(cr_bill.party_id)

            if bill.category and bill.category.name in ['Credit Note', 'Debit Note']:
                if bill.party_id:
                    queue_party_refresh(bill.party_id)
                return

            if bill.bill_type != Bill.TYPE_TRIP:
                if bill.party_id:
                    queue_party_refresh(bill.party_id)
                return

            # Fetch customer bill trips once with vehicle & vendor preloaded
            bill_trips_list = list(bill.trips.select_related('vehicle__vendor').all())
            bill_trip_ids = [t.pk for t in bill_trips_list]

            # 2. Hand off individual CUSTOMER trip accruals to this Bill
            # without soft-deleting their trip_accrual vouchers.
            # Vendor (Lorry Hire) accruals are only superseded by a Creditor Bill.
            trip_accruals = (
                list(
                    FinancialRecord.all_objects.filter(
                        associated_trip_id__in=bill_trip_ids,
                        record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                        is_deleted=False,
                    ).exclude(category=lorry_hire_cat).select_related('voucher')
                )
                if bill_trip_ids
                else []
            )
            newly_handed_off_ids = [r.pk for r in trip_accruals if r.superseded_by_bill_id != bill.pk]
            if newly_handed_off_ids:
                FinancialRecord.all_objects.filter(pk__in=newly_handed_off_ids).update(
                    superseded_by_bill=bill
                )

            if bill.party_id:
                queue_party_refresh(bill.party_id)

            bill_ref = bill.bill_number or f"Draft-{bill.pk}"
            BillingService._handoff_source_vouchers(
                voucher=voucher,
                accruals=trip_accruals,
                bill=bill,
                inv_disp=bill_ref,
                summary_template="Trips billed under Invoice {inv_disp} (Voucher {bill_voucher})",
                set_vouchers=True,
            )

            # Clean up any legacy direct-linked vendor records on customer bill
            FinancialRecord.objects.filter(
                associated_bill=bill,
                record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                category=lorry_hire_cat
            ).delete()

            # 3. Create or update linked Creditor Bills for attached vehicles (if enabled)
            if not bill.auto_generate_creditor_bill:
                for stale_cb in list(bill.creditor_bills.all()):
                    stale_cb.delete()
                # Ensure vendor Lorry Hire accruals on these trips are not stuck superseded by customer bill
                if bill_trip_ids:
                    stale_vendor_accruals = FinancialRecord.all_objects.filter(
                        associated_trip_id__in=bill_trip_ids,
                        record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                        category=lorry_hire_cat,
                        superseded_by_bill=bill,
                    )
                    if stale_vendor_accruals.exists():
                        stale_vendor_accruals.update(superseded_by_bill=None)
                for t in bill_trips_list:
                    if t.vehicle and t.vehicle.is_attached and t.vehicle.vendor and not t.is_creditor_billed:
                        TripFinancialService.sync_trip_accrual(t)
                return

            attached_candidates = [
                trip for trip in bill_trips_list
                if trip.vehicle and trip.vehicle.is_attached and trip.vehicle.vendor and trip.vendor_hire_amount > 0
            ]
            already_vendor_billed_ids = set()
            if attached_candidates:
                candidate_ids = [t.pk for t in attached_candidates]
                already_vendor_billed_ids = set(
                    BillTrip.objects.filter(trip_id__in=candidate_ids)
                    .filter(
                        Q(bill__party_id=F('trip__vehicle__vendor_id'))
                        | Q(bill__category__name='Lorry Hire')
                    )
                    .exclude(bill__customer_bill=bill)
                    .values_list('trip_id', flat=True)
                )

            vendor_trips = defaultdict(list)
            for trip in attached_candidates:
                if trip.pk not in already_vendor_billed_ids:
                    vendor_trips[trip.vehicle.vendor].append(trip)

            # Remove stale creditor bills if vendors were removed
            current_vendor_pks = [v.pk for v in vendor_trips.keys()]
            stale_creditor_bills = list(bill.creditor_bills.exclude(party_id__in=current_vendor_pks))
            for stale_cb in stale_creditor_bills:
                stale_cb.delete()

            cust_lr_by_trip = (
                dict(bill.bill_trips.values_list('trip_id', 'lr_no'))
                if vendor_trips
                else {}
            )
            existing_creditor_bills_by_vendor = (
                {
                    cb.party_id: cb
                    for cb in Bill.objects.filter(customer_bill=bill, party_id__in=current_vendor_pks)
                }
                if vendor_trips
                else {}
            )
            cust_credit_notes = (
                list(bill.adjustment_bills.filter(category__name='Credit Note'))
                if vendor_trips
                else []
            )

            for vendor, trips_list in vendor_trips.items():
                base_no = bill.bill_number or f"DRAFT-{bill.pk}"
                creditor_bill_no = f"CR-{base_no}" if len(vendor_trips) == 1 else f"CR-{vendor.pk}-{base_no}"

                creditor_bill = existing_creditor_bills_by_vendor.get(vendor.pk)
                if not creditor_bill:
                    creditor_bill = Bill(
                        customer_bill=bill,
                        party=vendor,
                        bill_type=Bill.TYPE_TRIP,
                        category=lorry_hire_cat,
                        date=bill.creditor_invoice_date or bill.date,
                        issuer=bill.issuer,
                        creditor_invoice_number=bill.creditor_invoice_number,
                        creditor_invoice_date=bill.creditor_invoice_date or bill.date,
                        bill_number=creditor_bill_no,
                        use_roundoff=bill.use_roundoff,
                        gst_rate=bill.gst_rate,
                        gst_type=bill.gst_type,
                    )
                    creditor_bill.save()
                else:
                    if bill.creditor_invoice_number:
                        creditor_bill.creditor_invoice_number = bill.creditor_invoice_number
                    if bill.creditor_invoice_date:
                        creditor_bill.creditor_invoice_date = bill.creditor_invoice_date
                        creditor_bill.date = bill.creditor_invoice_date
                    elif not creditor_bill.creditor_invoice_date:
                        creditor_bill.date = bill.date
                        creditor_bill.creditor_invoice_date = bill.date
                    creditor_bill.issuer = bill.issuer
                    creditor_bill.use_roundoff = bill.use_roundoff
                    creditor_bill.gst_rate = bill.gst_rate
                    creditor_bill.gst_type = bill.gst_type
                    if not creditor_bill.bill_number or creditor_bill.bill_number.startswith("CR-DRAFT-"):
                        creditor_bill.bill_number = creditor_bill_no
                    creditor_bill.save()

                    if len(vendor_trips) == 1 and creditor_bill.creditor_invoice_number and not bill.creditor_invoice_number:
                        bill.creditor_invoice_number = creditor_bill.creditor_invoice_number
                        bill.creditor_invoice_date = creditor_bill.creditor_invoice_date
                        Bill.objects.filter(pk=bill.pk).update(
                            creditor_invoice_number=creditor_bill.creditor_invoice_number,
                            creditor_invoice_date=creditor_bill.creditor_invoice_date
                        )

                # Sync BillTrip relationships for creditor bill in bulk
                creditor_bill._suppress_billtrip_sync = True
                try:
                    trip_ids_list = [t.pk for t in trips_list]
                    existing_bts = {
                        bt.trip_id: bt
                        for bt in creditor_bill.bill_trips.all()
                    }
                    stale_bt_ids = [
                        bt.pk for tid, bt in existing_bts.items() if tid not in set(trip_ids_list)
                    ]
                    if stale_bt_ids:
                        BillTrip.objects.filter(pk__in=stale_bt_ids).delete()

                    bts_to_create = []
                    bts_to_update = []
                    for t in trips_list:
                        lr_no = cust_lr_by_trip.get(t.pk) or t.lr_no
                        existing_bt = existing_bts.get(t.pk)
                        if existing_bt:
                            if existing_bt.lr_no != lr_no or existing_bt.discount != Decimal('0'):
                                existing_bt.lr_no = lr_no
                                existing_bt.discount = Decimal('0')
                                bts_to_update.append(existing_bt)
                        else:
                            bts_to_create.append(BillTrip(
                                bill=creditor_bill,
                                trip=t,
                                lr_no=lr_no,
                                discount=Decimal('0'),
                            ))
                    if bts_to_create:
                        BillTrip.objects.bulk_create(bts_to_create)
                    if bts_to_update:
                        BillTrip.objects.bulk_update(bts_to_update, ['lr_no', 'discount'])
                finally:
                    del creditor_bill._suppress_billtrip_sync

                # Recalculate creditor bill caches (customer trip caches do not depend on creditor bills)
                BillingService.update_bill_financial_caches(creditor_bill, update_trips=False)

                # Hand off vendor Lorry Hire trip accruals specifically to this creditor_bill
                vendor_accruals = list(
                    FinancialRecord.all_objects.filter(
                        associated_trip_id__in=trip_ids_list,
                        record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                        party=vendor,
                        category=lorry_hire_cat,
                        is_deleted=False,
                    ).select_related('voucher')
                )
                vendor_handoff_ids = [r.pk for r in vendor_accruals if r.superseded_by_bill_id != creditor_bill.pk]
                if vendor_handoff_ids:
                    FinancialRecord.all_objects.filter(pk__in=vendor_handoff_ids).update(
                        superseded_by_bill=creditor_bill
                    )
                queue_party_refresh(vendor.pk)

                vendor_source_vouchers = {r.voucher for r in vendor_accruals if r.voucher_id}
                if vendor_source_vouchers:
                    voucher.source_vouchers.add(*vendor_source_vouchers)
                    # Only recompute totals for vouchers not already recomputed in customer hand-off
                    already_recomputed = {r.voucher_id for r in trip_accruals if r.voucher_id}
                    remaining_vouchers = [tv for tv in vendor_source_vouchers if tv.pk not in already_recomputed]
                    for tv in remaining_vouchers:
                        tv.update_totals()

                # Create or update consolidated financial record for vendor
                inv_disp = creditor_bill.creditor_invoice_number or creditor_bill.bill_number or 'Pending'
                cust_ref = bill.bill_number or f"Draft-{bill.pk}"
                FinancialRecord.objects.update_or_create(
                    associated_bill=creditor_bill,
                    record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                    party=vendor,
                    defaults={
                        'date': creditor_bill.date,
                        'account': bill.issuer,
                        'category': lorry_hire_cat,
                        'amount': creditor_bill.rounded_total,
                        'description': f"Lorry Hire Inv #{inv_disp} (Against Bill {cust_ref})",
                        'voucher': voucher,
                    }
                )

                # Mirror any customer credit notes against this bill as debit notes on creditor_bill
                for cust_cn in cust_credit_notes:
                    cust_cn.sync_to_ledger()

    @staticmethod
    def update_bill_financial_caches(bill, update_trips=True):
        """
        Recalculate and update all cached financial fields for the bill.
        """
        bill._bypass_cache = True
        try:
            subtotal = bill._calculate_subtotal()
            gst = (subtotal * (Decimal(bill.gst_rate) / Decimal(100))).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP
            )
            total_raw = subtotal + gst
            total = (
                total_raw.quantize(Decimal('1'), rounding=ROUND_HALF_UP)
                if bill.use_roundoff
                else total_raw
            )
            bill.subtotal_cached = subtotal
            bill.gst_amount_cached = gst
            bill.total_amount_cached = total
            
            if bill.is_adjustment:
                bill.amount_received_cached = Decimal('0.00')
                bill.outstanding_balance_cached = Decimal('0.00')
                bill.payment_status_cached = 'Applied'
            else:
                received = BillingService.calculate_bill_received_amount(bill)
                total = bill.total_amount_cached
                
                bill.amount_received_cached = received
                bill.outstanding_balance_cached = total - received
                
                if total <= 0:
                    bill.payment_status_cached = bill.PAYMENT_STATUS_UNPAID
                elif received >= total:
                    bill.payment_status_cached = bill.PAYMENT_STATUS_PAID
                elif received > 0:
                    bill.payment_status_cached = bill.PAYMENT_STATUS_PARTIAL
                else:
                    bill.payment_status_cached = bill.PAYMENT_STATUS_UNPAID
        finally:
            del bill._bypass_cache
            
        bill._updating_financial_caches = True
        try:
            bill.save(update_fields=[
                'subtotal_cached', 'gst_amount_cached', 'total_amount_cached',
                'amount_received_cached', 'outstanding_balance_cached', 'payment_status_cached'
            ])
        finally:
            del bill._updating_financial_caches
        
        if update_trips:
            trips_list = list(bill.trips.select_related('vehicle', 'party', 'route').all())
            if trips_list:
                trip_bill_map = (
                    {t.pk: bill for t in trips_list}
                    if not bill.is_creditor_bill
                    else None
                )
                # Refresh revenue/GST caches on linked trips so trip-level caches stay
                # consistent with the bill (e.g. if gst_rate changed or trip revenue precision updated).
                rev_changed_trips = []
                for t in trips_list:
                    t._bypass_cache = True
                    try:
                        rev = Decimal(str(t._calculate_revenue() or 0)).quantize(
                            Decimal('0.01'), rounding=ROUND_HALF_UP
                        )
                        if trip_bill_map is not None:
                            t_gst = (rev * (Decimal(bill.gst_rate) / Decimal(100))).quantize(
                                Decimal('0.01'), rounding=ROUND_HALF_UP
                            )
                        else:
                            t_gst = Decimal(str(t._calculate_gst_amount() or 0)).quantize(
                                Decimal('0.01'), rounding=ROUND_HALF_UP
                            )
                        total_rev = (rev + t_gst).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                    finally:
                        del t._bypass_cache
                    if (
                        t.revenue_cached != rev
                        or t.gst_amount_cached != t_gst
                        or t.total_revenue_cached != total_rev
                    ):
                        t.revenue_cached = rev
                        t.gst_amount_cached = t_gst
                        t.total_revenue_cached = total_rev
                        rev_changed_trips.append(t)
                if rev_changed_trips:
                    from trips.models import Trip
                    Trip.objects.bulk_update(
                        rev_changed_trips,
                        ['revenue_cached', 'gst_amount_cached', 'total_revenue_cached'],
                    )
                TripFinancialService.bulk_update_trip_financial_caches(
                    trips_list, trip_bill_map=trip_bill_map, bill_pool_cache={}
                )

    @staticmethod
    def _sum_bill_adjustments(bill, is_creditor):
        adj_iter = (
            bill.adjustment_bills.all()
            if hasattr(bill, '_prefetched_objects_cache') and 'adjustment_bills' in bill._prefetched_objects_cache
            else bill.adjustment_bills.select_related('category').all()
        )
        adjustments = Decimal('0')
        positive_name = 'Debit Note' if is_creditor else 'Credit Note'
        negative_name = 'Credit Note' if is_creditor else 'Debit Note'
        for adj in adj_iter:
            if adj.category:
                if adj.category.name == positive_name:
                    adjustments += adj.total_amount_cached
                elif adj.category.name == negative_name:
                    adjustments -= adj.total_amount_cached
        return adjustments

    @staticmethod
    def _sum_bill_trip_payments(bill, is_creditor):
        """
        Sum party-scoped trip-level payments (TripAllocation + direct associated_trip records)
        for trips belonging to this trip-based bill.
        """
        from ledger.models import FinancialRecord, TransactionCategory, TripAllocation

        if bill.bill_type != bill.TYPE_TRIP or not bill.party_id:
            return Decimal('0')

        if hasattr(bill, '_prefetched_objects_cache') and 'bill_trips' in bill._prefetched_objects_cache:
            trip_ids = [bt.trip_id for bt in bill.bill_trips.all() if bt.trip_id]
        else:
            trip_ids = list(bill.trips.values_list('id', flat=True))

        if not trip_ids:
            return Decimal('0')

        trip_payments = TripAllocation.objects.filter(
            trip_id__in=trip_ids,
            financial_record__party_id=bill.party_id,
        ).aggregate(total=Sum('amount'))['total'] or 0

        if is_creditor:
            cat_q = (
                Q(category__name='Payment Out') |
                Q(category__type=TransactionCategory.TYPE_INCOME) |
                Q(category__name__in=["Deductions", "TDS", "Shortage", "Debit Note"])
            )
        else:
            cat_q = (
                Q(category__type=TransactionCategory.TYPE_INCOME) |
                Q(category__name__in=["Deductions", "TDS", "Shortage", "Credit Note", "Debit Note"])
            )

        direct_trip_payments = FinancialRecord.objects.filter(
            associated_trip_id__in=trip_ids,
            party_id=bill.party_id,
        ).exclude(
            Q(record_type=FinancialRecord.RECORD_TYPE_INVOICE) |
            Q(associated_bill=bill) |
            Q(bill_allocations__bill=bill) |
            Q(allocations__trip_id__in=trip_ids)
        ).filter(cat_q).aggregate(total=Sum('amount'))['total'] or 0

        return Decimal(str(trip_payments)) + Decimal(str(direct_trip_payments))

    @staticmethod
    def calculate_bill_received_amount(bill):
        """
        Helper to calculate amount received/paid against a bill.
        For debtor bills: income, deductions, TDS, shortage, credit note/debit note + party trip payments.
        For creditor bills: payment out, deductions, TDS, shortage, debit note + party trip payments.
        """
        from ledger.models import FinancialRecord, TransactionCategory, Party
        
        if not bill.pk:
            return Decimal('0')

        is_creditor = bool(
            bill.customer_bill_id or 
            (bill.category and bill.category.name in ['Lorry Hire', 'Expense', 'Payment Out', 'Tyre Purchase']) or 
            (bill.party and bill.party.party_type == Party.TYPE_CREDITOR)
        )

        if is_creditor:
            # Direct links for creditor bill
            direct = bill.financial_records.exclude(
                record_type=FinancialRecord.RECORD_TYPE_INVOICE
            ).exclude(
                bill_allocations__bill=bill
            ).filter(
                Q(category__name='Payment Out') |
                Q(category__type=TransactionCategory.TYPE_INCOME) |
                Q(category__name__in=["Deductions", "TDS", "Shortage", "Debit Note"])
            ).aggregate(total=Sum('amount'))['total'] or 0

            bill_allocations = bill.payment_allocations.aggregate(total=Sum('amount'))['total'] or 0
            trip_payments = BillingService._sum_bill_trip_payments(bill, is_creditor=True)
            adjustments = BillingService._sum_bill_adjustments(bill, is_creditor=True)

            return Decimal(str(direct)) + Decimal(str(bill_allocations)) + trip_payments + adjustments

        # Direct links for debtor bill
        direct = bill.financial_records.exclude(
            record_type=FinancialRecord.RECORD_TYPE_INVOICE
        ).exclude(
            bill_allocations__bill=bill
        ).filter(
            Q(category__type=TransactionCategory.TYPE_INCOME) | 
            Q(category__name__in=["Deductions", "TDS", "Shortage", "Credit Note", "Debit Note"])
        ).aggregate(total=Sum('amount'))['total'] or 0

        bill_allocations = bill.payment_allocations.aggregate(total=Sum('amount'))['total'] or 0
        trip_payments = BillingService._sum_bill_trip_payments(bill, is_creditor=False)
        adjustments = BillingService._sum_bill_adjustments(bill, is_creditor=False)

        return Decimal(str(direct)) + Decimal(str(bill_allocations)) + trip_payments + adjustments

