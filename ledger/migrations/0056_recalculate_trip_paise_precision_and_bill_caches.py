from decimal import Decimal, ROUND_HALF_UP
from django.db import migrations
from django.db.models import Case, DecimalField, F, Q, Sum, Value, When
from django.db.models.functions import Coalesce


def recalculate_trip_and_bill_caches(apps, schema_editor):
    Trip = apps.get_model('trips', 'Trip')
    Bill = apps.get_model('ledger', 'Bill')
    BillTrip = apps.get_model('ledger', 'BillTrip')
    FinancialRecord = apps.get_model('ledger', 'FinancialRecord')
    FinancialVoucher = apps.get_model('ledger', 'FinancialVoucher')
    Party = apps.get_model('ledger', 'Party')

    # 1. Identify customer bills per trip (ignoring creditor/vendor bills)
    trip_customer_bill = {}
    for bt in (
        BillTrip.objects.select_related('bill', 'bill__category', 'bill__party', 'trip')
        .filter(bill__customer_bill_id__isnull=True)
        .exclude(bill__category__name='Lorry Hire')
    ):
        b = bt.bill
        t = bt.trip
        if b.party_id == t.party_id or (b.party and b.party.party_type != 'Creditor'):
            if bt.trip_id not in trip_customer_bill:
                trip_customer_bill[bt.trip_id] = b

    affected_bill_ids = set()
    affected_voucher_ids = set()
    affected_party_ids = set()

    # 2. Refresh Trips whose revenue_cached differs from 2-decimal precision calculation
    trips_to_update = []
    for trip in Trip.objects.select_related('route').filter(revenue_type='per_ton'):
        if not trip.weight or not trip.rate_per_ton:
            continue
        new_rev = (Decimal(str(trip.weight)) * Decimal(str(trip.rate_per_ton))).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
        old_rev = (trip.revenue_cached or Decimal('0.00')).quantize(Decimal('0.01'))
        if new_rev == old_rev:
            continue

        cust_bill = trip_customer_bill.get(trip.pk)
        if cust_bill is not None:
            gst_rate = Decimal(cust_bill.gst_rate or 0)
        else:
            gst_type = trip.gst_type_snapshot
            if not gst_type and trip.route:
                if trip.route.route_type == 'intra':
                    gst_type = 'IGST'
                elif trip.route.route_type == 'none':
                    gst_type = 'NONE'
                else:
                    gst_type = 'GST'
            elif not gst_type:
                gst_type = 'GST'
            gst_rate = Decimal('18') if gst_type in ('GST', 'IGST') else Decimal('0')

        new_gst = (new_rev * (gst_rate / Decimal('100'))).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
        new_total = (new_rev + new_gst).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        received = trip.amount_received_cached or Decimal('0.00')
        if cust_bill is not None and cust_bill.payment_status_cached == 'Paid':
            received = new_total
        outstanding = new_total - received
        if new_total <= 0:
            status = 'Unpaid'
        elif received >= new_total:
            status = 'Paid'
        elif received > 0:
            status = 'Partial'
        else:
            status = 'Unpaid'

        trip.revenue_cached = new_rev
        trip.gst_amount_cached = new_gst
        trip.total_revenue_cached = new_total
        trip.amount_received_cached = received
        trip.outstanding_balance_cached = outstanding
        trip.payment_status_cached = status
        trips_to_update.append(trip)

        if cust_bill is not None:
            affected_bill_ids.add(cust_bill.pk)
        if trip.party_id:
            affected_party_ids.add(trip.party_id)

        # Update unbilled customer accrual FinancialRecord (if any)
        if cust_bill is None and trip.party_id:
            for fr in FinancialRecord.objects.filter(
                associated_trip_id=trip.pk,
                record_type='Invoice',
                party_id=trip.party_id,
                is_deleted=False,
                superseded_by_bill_id__isnull=True,
            ):
                if fr.amount != new_total:
                    fr.amount = new_total
                    fr.save(update_fields=['amount'])
                    if fr.voucher_id:
                        affected_voucher_ids.add(fr.voucher_id)

    if trips_to_update:
        Trip.objects.bulk_update(
            trips_to_update,
            [
                'revenue_cached',
                'gst_amount_cached',
                'total_revenue_cached',
                'amount_received_cached',
                'outstanding_balance_cached',
                'payment_status_cached',
            ],
        )

    # 3. Also check all customer trip-based bills whose subtotal_cached is out of sync
    if affected_bill_ids:
        bills_qs = Bill.objects.select_related('category', 'party').filter(pk__in=affected_bill_ids)
        for bill in bills_qs:
            bts = list(BillTrip.objects.select_related('trip').filter(bill_id=bill.pk))
            trip_sub = Decimal('0.00')
            for bt in bts:
                trip_sub += (Decimal(str(bt.trip.revenue_cached or 0)) - Decimal(str(bt.discount or 0)))
            subtotal = max(Decimal('0.00'), trip_sub - Decimal(str(bill.discount or 0)))
            gst = (subtotal * (Decimal(bill.gst_rate or 0) / Decimal('100'))).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP
            )
            total_raw = subtotal + gst
            total = (
                total_raw.quantize(Decimal('1'), rounding=ROUND_HALF_UP)
                if bill.use_roundoff
                else total_raw.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            )

            bill.subtotal_cached = subtotal
            bill.gst_amount_cached = gst
            bill.total_amount_cached = total

            cat_name = bill.category.name if bill.category else ''
            if cat_name not in ('Credit Note', 'Debit Note'):
                received = bill.amount_received_cached or Decimal('0.00')
                bill.outstanding_balance_cached = total - received
                if total <= 0:
                    bill.payment_status_cached = 'Unpaid'
                elif received >= total:
                    bill.payment_status_cached = 'Paid'
                elif received > 0:
                    bill.payment_status_cached = 'Partial'
                else:
                    bill.payment_status_cached = 'Unpaid'

            bill.save(update_fields=[
                'subtotal_cached',
                'gst_amount_cached',
                'total_amount_cached',
                'outstanding_balance_cached',
                'payment_status_cached',
            ])

            if bill.party_id:
                affected_party_ids.add(bill.party_id)

            for fr in FinancialRecord.objects.filter(
                associated_bill_id=bill.pk,
                record_type='Invoice',
                party_id=bill.party_id,
                is_deleted=False,
                superseded_by_bill_id__isnull=True,
            ):
                if fr.amount != total:
                    fr.amount = total
                    fr.save(update_fields=['amount'])
                    if fr.voucher_id:
                        affected_voucher_ids.add(fr.voucher_id)

    # 4. Update affected voucher totals
    for v_id in affected_voucher_ids:
        voucher = FinancialVoucher.objects.filter(pk=v_id).first()
        if not voucher:
            continue
        if voucher.voucher_type == 'trip_accrual' and voucher.verification_status != 'deleted':
            records = list(
                FinancialRecord.objects.filter(voucher_id=v_id, is_deleted=False).select_related('category')
            )
        else:
            records = list(
                FinancialRecord.objects.filter(
                    voucher_id=v_id, is_deleted=False, superseded_by_bill_id__isnull=True
                ).select_related('category')
            )
        payment_amt = Decimal('0.00')
        tds_amt = Decimal('0.00')
        ded_amt = Decimal('0.00')
        invoice_amt = Decimal('0.00')
        for r in records:
            cat_name = (r.category.name if r.category else '').lower()
            amt = r.amount or Decimal('0.00')
            if r.record_type == 'Invoice':
                invoice_amt += amt
            elif 'tds' in cat_name:
                tds_amt += amt
            elif 'deduction' in cat_name or 'shortage' in cat_name:
                ded_amt += amt
            else:
                payment_amt += amt

        voucher.total_payment_amount = payment_amt
        voucher.total_tds_amount = tds_amt
        voucher.total_deduction_amount = ded_amt
        if voucher.voucher_type in ('trip_accrual', 'bill_invoice'):
            voucher.total_settled_amount = invoice_amt
        elif voucher.voucher_type == 'inter_party_settlement':
            voucher.total_payment_amount = Decimal('0.00')
            voucher.total_settled_amount = (payment_amt / 2) if payment_amt > 0 else payment_amt
        else:
            voucher.total_settled_amount = payment_amt + tds_amt + ded_amt
        voucher.save(update_fields=[
            'total_payment_amount',
            'total_tds_amount',
            'total_deduction_amount',
            'total_settled_amount',
        ])

    # 5. Refresh affected party balances
    for party in Party.objects.filter(pk__in=affected_party_ids):
        base_debit = party.opening_balance if party.opening_balance > 0 else Decimal('0')
        base_credit = abs(party.opening_balance) if party.opening_balance < 0 else Decimal('0')

        if party.party_type == 'Debtor':
            debit_cond = Case(
                When(record_type='Invoice', associated_bill__category__name='Credit Note', then=Value(Decimal('0'))),
                When(record_type='Invoice', then=F('amount')),
                When(Q(category__type='Expense') & ~Q(category__name__in=['Deductions', 'TDS', 'Shortage']), then=F('amount')),
                default=Value(Decimal('0')),
                output_field=DecimalField(),
            )
            credit_cond = Case(
                When(Q(category__type='Income') & ~Q(record_type='Invoice'), then=F('amount')),
                When(category__name__in=['Deductions', 'TDS', 'Shortage'], then=F('amount')),
                When(record_type='Invoice', associated_bill__category__name='Credit Note', then=F('amount')),
                default=Value(Decimal('0')),
                output_field=DecimalField(),
            )
        elif party.party_type == 'Both':
            is_creditor_inv = (
                Q(associated_bill__customer_bill__isnull=False)
                | Q(associated_bill__category__name='Lorry Hire')
                | Q(category__name='Lorry Hire')
            )
            debit_cond = Case(
                When(Q(record_type='Invoice') & ~is_creditor_inv & ~Q(associated_bill__category__name='Credit Note'), then=F('amount')),
                When(category__name='Payment Out', then=F('amount')),
                When(record_type='Invoice', associated_bill__category__name='Debit Note', then=F('amount')),
                When(Q(category__type='Expense') & ~Q(category__name__in=['Deductions', 'TDS', 'Shortage', 'Payment Out', 'Lorry Hire']), then=F('amount')),
                default=Value(Decimal('0')),
                output_field=DecimalField(),
            )
            credit_cond = Case(
                When(Q(category__type='Income') & ~Q(record_type='Invoice'), then=F('amount')),
                When(category__name__in=['Deductions', 'TDS', 'Shortage'], then=F('amount')),
                When(record_type='Invoice', associated_bill__category__name='Credit Note', then=F('amount')),
                When(Q(record_type='Invoice') & is_creditor_inv & ~Q(associated_bill__category__name='Debit Note'), then=F('amount')),
                When(Q(category__type='Expense') & Q(category__name='Lorry Hire') & ~Q(record_type='Invoice'), then=F('amount')),
                default=Value(Decimal('0')),
                output_field=DecimalField(),
            )
        else:
            debit_cond = Case(
                When(Q(category__type='Income') & ~Q(record_type='Invoice'), then=F('amount')),
                When(category__name__in=['Deductions', 'TDS', 'Shortage', 'Payment Out'], then=F('amount')),
                When(record_type='Invoice', associated_bill__category__name='Debit Note', then=F('amount')),
                default=Value(Decimal('0')),
                output_field=DecimalField(),
            )
            credit_cond = Case(
                When(record_type='Invoice', associated_bill__category__name='Debit Note', then=Value(Decimal('0'))),
                When(record_type='Invoice', then=F('amount')),
                When(Q(category__type='Expense') & ~Q(category__name__in=['Deductions', 'TDS', 'Shortage', 'Payment Out']), then=F('amount')),
                When(record_type='Invoice', associated_bill__category__name='Credit Note', then=F('amount')),
                default=Value(Decimal('0')),
                output_field=DecimalField(),
            )

        res = FinancialRecord.objects.filter(
            party_id=party.pk,
            is_deleted=False,
            superseded_by_bill_id__isnull=True,
        ).aggregate(
            debit=Coalesce(Sum(debit_cond), Value(Decimal('0'))),
            credit=Coalesce(Sum(credit_cond), Value(Decimal('0'))),
        )
        party.total_debit_amount = base_debit + res['debit']
        party.total_credit_amount = base_credit + res['credit']
        party.current_balance_cached = party.total_debit_amount - party.total_credit_amount
        party.save(update_fields=['total_debit_amount', 'total_credit_amount', 'current_balance_cached'])


class Migration(migrations.Migration):

    dependencies = [
        ('ledger', '0055_bill_auto_generate_creditor_bill'),
        ('trips', '0022_lorryreceipt_gst_type_lorryreceipt_rate'),
    ]

    operations = [
        migrations.RunPython(recalculate_trip_and_bill_caches, migrations.RunPython.noop),
    ]
