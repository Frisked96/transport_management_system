import datetime
import io
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from fleet.models import Vehicle
from ledger.forms import FinancialRecordForm
from ledger.models import (
    Bill,
    BillAllocation,
    CompanyAccount,
    FinancialRecord,
    FinancialVoucher,
    Party,
    TransactionCategory,
    TripAllocation,
)
from ledger.services import BalanceService, BillingService, TripFinancialService
from trips.models import Route, Trip


class AllocationIntegrityAndHandoffTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('integrity_admin', 'int@test.com', 'pass123')
        self.client.login(username='integrity_admin', password='pass123')

        self.firm_old = CompanyAccount.objects.create(
            name='GS KHALSA ROADLINES',
            invoice_prefix='GS-KRL-26-27/',
        )
        self.firm_latest = CompanyAccount.objects.create(
            name='GSR',
            invoice_prefix='GSR-26-27/',
        )
        self.party = Party.objects.create(
            name='LLOYDS METALS AND ENERGY LIMITED',
            party_type=Party.TYPE_DEBTOR,
        )
        self.vendor = Party.objects.create(
            name='SS MAJHA',
            party_type=Party.TYPE_CREDITOR,
        )
        self.cat_inv_pay, _ = TransactionCategory.objects.get_or_create(
            name='Invoice Payment', defaults={'type': TransactionCategory.TYPE_INCOME}
        )
        self.cat_trip_pay, _ = TransactionCategory.objects.get_or_create(
            name='Trip Payment', defaults={'type': TransactionCategory.TYPE_INCOME}
        )
        self.cat_tds, _ = TransactionCategory.objects.get_or_create(
            name='TDS', defaults={'type': TransactionCategory.TYPE_EXPENSE}
        )
        self.attached_vehicle = Vehicle.objects.create(
            registration_plate='MH 40 DC 6322',
            ownership=Vehicle.OWNERSHIP_ATTACHED,
            vendor=self.vendor,
        )
        self.owned_vehicle = Vehicle.objects.create(
            registration_plate='CG 04 NS 0782',
            ownership=Vehicle.OWNERSHIP_OWNED,
            company_account=self.firm_old,
        )

    def test_single_bill_distribution_with_tds_no_double_count(self):
        """
        Regression test for Invoice 193:
        Creating a single-bill payment + TDS via bill_distribution must not create
        duplicate associated_bill + BillAllocation links or double-count amounts in
        BillDetailView or get-party-bills.
        """
        bill = Bill.objects.create(
            bill_number='GS-KRL-26-27/193',
            bill_type=Bill.TYPE_STANDARD,
            issuer=self.firm_old,
            party=self.party,
            date=datetime.date(2026, 10, 16),
            amount_override=Decimal('141312.00'),
            gst_rate=0,
            use_roundoff=False,
        )
        bill.sync_to_ledger()

        post_data = {
            'date': '2026-11-20',
            'record_type': 'Transaction',
            'account': self.firm_old.id,
            'party': self.party.id,
            'category': self.cat_inv_pay.id,
            'amount': '140114.00',
            'tds_amount': '1198.00',
            'associated_bill': str(bill.id),  # Simulate legacy/extra POST field
            'bill_distribution': json.dumps([
                {'bill_id': bill.id, 'payment': 140114.00, 'amount': 140114.00, 'tds': 1198.00}
            ]),
        }
        resp = self.client.post(reverse('financialrecord-create'), post_data)
        self.assertEqual(resp.status_code, 302)

        pay_rec = FinancialRecord.objects.get(
            party=self.party, category=self.cat_inv_pay, amount=Decimal('140114.00')
        )
        tds_rec = FinancialRecord.objects.get(
            party=self.party, category=self.cat_tds, amount=Decimal('1198.00')
        )
        # Canonical rule: BillAllocation is used, associated_bill is None
        self.assertIsNone(pay_rec.associated_bill_id)
        self.assertIsNone(tds_rec.associated_bill_id)
        self.assertEqual(pay_rec.bill_allocations.count(), 1)
        self.assertEqual(tds_rec.bill_allocations.count(), 1)
        self.assertEqual(pay_rec.linked_bill, bill)

        bill.refresh_from_db()
        self.assertEqual(bill.amount_received_cached, Decimal('141312.00'))
        self.assertEqual(bill.outstanding_balance_cached, Decimal('0.00'))

        # BillDetailView must display 140114.00 and 1198.00 (never 280228 / 2396)
        detail_resp = self.client.get(reverse('bill-detail', kwargs={'pk': bill.pk}))
        self.assertEqual(detail_resp.status_code, 200)
        payments = detail_resp.context['payments']
        self.assertEqual(len(payments), 2)
        amounts_by_cat = {p['financial_record'].category.name: p['amount'] for p in payments}
        self.assertEqual(amounts_by_cat['Invoice Payment'], Decimal('140114.00'))
        self.assertEqual(amounts_by_cat['TDS'], Decimal('1198.00'))

        # get-party-bills with record_id=pay_rec.pk must return Due on Bill == 140114.0
        api_resp = self.client.get(reverse('get-party-bills'), {
            'party_id': self.party.id,
            'unpaid_only': 'true',
            'record_id': pay_rec.pk,
        })
        self.assertEqual(api_resp.status_code, 200)
        bills_json = api_resp.json()['bills']
        self.assertEqual(len(bills_json), 1)
        self.assertEqual(bills_json[0]['outstanding'], 140114.0)

    def test_duplicate_links_resilience_and_audit_command(self):
        """
        Even if duplicate associated_bill+BillAllocation or associated_trip+TripAllocation
        rows exist (e.g. inserted via bulk_create), views/APIs/services must never double-count,
        and audit_allocations --apply must repair them.
        """
        bill = Bill.objects.create(
            bill_number='GS-KRL-26-27/999',
            bill_type=Bill.TYPE_STANDARD,
            issuer=self.firm_old,
            party=self.party,
            date=datetime.date(2026, 10, 16),
            amount_override=Decimal('100000.00'),
            gst_rate=0,
            use_roundoff=False,
        )
        pay = FinancialRecord.objects.create(
            date=datetime.date(2026, 11, 20),
            account=self.firm_old,
            party=self.party,
            category=self.cat_inv_pay,
            amount=Decimal('100000.00'),
            associated_bill=bill,
        )
        # Bypass save() with bulk_create to simulate legacy duplicate state
        BillAllocation.objects.bulk_create([
            BillAllocation(financial_record=pay, bill=bill, amount=Decimal('100000.00'))
        ])
        BillingService.update_bill_financial_caches(bill)

        detail_resp = self.client.get(reverse('bill-detail', kwargs={'pk': bill.pk}))
        self.assertEqual(detail_resp.context['payments'][0]['amount'], Decimal('100000.00'))

        api_resp = self.client.get(reverse('get-party-bills'), {
            'party_id': self.party.id,
            'unpaid_only': 'true',
            'record_id': pay.pk,
        })
        self.assertEqual(api_resp.json()['bills'][0]['outstanding'], 100000.0)

        # Trip duplicate link simulation
        trip = Trip.objects.create(
            vehicle=self.owned_vehicle,
            party=self.party,
            date=datetime.date(2026, 10, 10),
            revenue_type=Trip.REVENUE_FIXED,
            rate_per_ton=Decimal('50000.00'),
        )
        t_pay = FinancialRecord.objects.create(
            date=datetime.date(2026, 10, 15),
            account=self.firm_old,
            party=self.party,
            category=self.cat_trip_pay,
            amount=Decimal('50000.00'),
            associated_trip=trip,
        )
        TripAllocation.objects.bulk_create([
            TripAllocation(financial_record=t_pay, trip=trip, amount=Decimal('50000.00'))
        ])
        TripFinancialService.update_trip_financial_caches(trip)
        trip.refresh_from_db()
        # TripFinancialService must NOT double-count (50,000 + 18% GST = 59,000; paid 50,000 -> 9,000 due)
        self.assertEqual(trip.amount_received_cached, Decimal('50000.00'))
        self.assertEqual(trip.outstanding_balance_cached, Decimal('9000.00'))

        # Form dropdown & trip API must NOT double-count (59,000 pre-payment due, never 109,000)
        form = FinancialRecordForm(instance=t_pay)
        trip_label = dict(form.fields['associated_trip'].choices).get(trip.id, '')
        self.assertIn('59,000.00', trip_label)
        self.assertNotIn('109,000.00', trip_label)

        trip_api_resp = self.client.get(reverse('get-party-unpaid-trips'), {
            'party_id': self.party.id,
            'record_id': t_pay.pk,
        })
        self.assertEqual(trip_api_resp.json()['trips'][0]['balance'], 59000.0)

        trip_detail_resp = self.client.get(reverse('trip-detail', kwargs={'pk': trip.pk}))
        self.assertEqual(len(trip_detail_resp.context['direct_trip_records']), 0)

        # audit_allocations --apply clears redundant FKs
        out = io.StringIO()
        call_command('audit_allocations', apply=True, stdout=out)
        pay.refresh_from_db()
        t_pay.refresh_from_db()
        self.assertIsNone(pay.associated_bill_id)
        self.assertIsNone(t_pay.associated_trip_id)

    def test_allocation_save_auto_clears_redundant_fk(self):
        bill = Bill.objects.create(
            bill_number='GS-KRL-26-27/888',
            bill_type=Bill.TYPE_STANDARD,
            issuer=self.firm_old,
            party=self.party,
            date=datetime.date(2026, 10, 16),
            amount_override=Decimal('20000.00'),
            gst_rate=0,
        )
        rec = FinancialRecord.objects.create(
            date=datetime.date(2026, 10, 20),
            account=self.firm_old,
            party=self.party,
            category=self.cat_inv_pay,
            amount=Decimal('20000.00'),
            associated_bill=bill,
        )
        BillAllocation.objects.create(financial_record=rec, bill=bill, amount=Decimal('20000.00'))
        rec.refresh_from_db()
        self.assertIsNone(rec.associated_bill_id)

    def test_trip_accrual_account_and_bill_handoff_links_vouchers(self):
        """
        Attached vehicle trips must not default CompanyAccount to GSR (latest firm),
        owned vehicles use vehicle.company_account, and billing trips hands off
        accruals via superseded_by_bill while preserving & linking the trip_accrual voucher.
        """
        # 1. Attached vehicle -> account should be None (not firm_latest / GSR)
        t_att = Trip.objects.create(
            vehicle=self.attached_vehicle,
            party=self.party,
            date=datetime.date(2026, 11, 24),
            revenue_type=Trip.REVENUE_FIXED,
            rate_per_ton=Decimal('70000.00'),
            vendor_hire_amount=Decimal('60000.00'),
        )
        acc_rec = FinancialRecord.objects.get(
            associated_trip=t_att,
            record_type=FinancialRecord.RECORD_TYPE_INVOICE,
            party=self.party,
        )
        trip_voucher = acc_rec.voucher
        self.assertIsNotNone(trip_voucher)
        self.assertEqual(trip_voucher.voucher_type, FinancialVoucher.VOUCHER_TYPE_TRIP_ACCRUAL)
        self.assertIsNone(acc_rec.account)
        self.assertIsNone(trip_voucher.account)

        # 2. Owned vehicle -> account should be firm_old (from vehicle.company_account)
        t_own = Trip.objects.create(
            vehicle=self.owned_vehicle,
            party=self.party,
            date=datetime.date(2026, 11, 24),
            revenue_type=Trip.REVENUE_FIXED,
            rate_per_ton=Decimal('30000.00'),
        )
        own_rec = FinancialRecord.objects.get(
            associated_trip=t_own,
            record_type=FinancialRecord.RECORD_TYPE_INVOICE,
        )
        self.assertEqual(own_rec.account, self.firm_old)
        self.assertEqual(own_rec.voucher.account, self.firm_old)

        # 3. Bill attached trip -> trip_voucher is NOT deleted, is linked to bill_voucher, and balance has no double count
        bill = Bill.objects.create(
            issuer=self.firm_old,
            party=self.party,
            date=datetime.date(2026, 12, 3),
            bill_type=Bill.TYPE_TRIP,
            gst_rate=Bill.GST_RATE_0,
            use_roundoff=True,
        )
        bill.trips.add(t_att)
        bill.save()

        trip_voucher.refresh_from_db()
        acc_rec.refresh_from_db()
        self.assertNotEqual(trip_voucher.verification_status, FinancialVoucher.STATUS_DELETED)
        self.assertFalse(acc_rec.is_deleted)
        self.assertEqual(acc_rec.superseded_by_bill, bill)
        self.assertGreater(trip_voucher.total_settled_amount, Decimal('0.00'))

        # Active manager excludes superseded accruals (zero double counting)
        self.assertFalse(
            FinancialRecord.objects.filter(
                associated_trip=t_att, record_type=FinancialRecord.RECORD_TYPE_INVOICE
            ).exists()
        )
        self.party.refresh_balance()
        # 70,000 (billed t_att, 0% GST on bill) + 35,400 (unbilled t_own, 30,000 + 18% GST) = 105,400
        self.assertEqual(self.party.current_balance_cached, Decimal('105400.00'))

        bill_rec = FinancialRecord.objects.get(
            associated_bill=bill,
            record_type=FinancialRecord.RECORD_TYPE_INVOICE,
            party=self.party,
        )
        bill_voucher = bill_rec.voucher
        self.assertIn(trip_voucher, bill_voucher.source_vouchers.all())
        self.assertIn(bill_voucher, trip_voucher.billed_into_vouchers.all())

        # Review UI renders cross-links and "Unassigned (Pending Billing)"
        rev_resp = self.client.get(reverse('financial-entry-review') + f'?status=all&search={trip_voucher.voucher_number}')
        self.assertContains(rev_resp, bill_voucher.voucher_number)
        self.assertContains(rev_resp, 'Unassigned (Pending Billing)')

        # 4. Deleting Bill unsupersedes original record (preserving entry_number)
        orig_entry_num = acc_rec.entry_number
        bill.delete()
        acc_rec.refresh_from_db()
        self.assertIsNone(acc_rec.superseded_by_bill_id)
        self.assertEqual(acc_rec.entry_number, orig_entry_num)
        self.assertTrue(
            FinancialRecord.objects.filter(
                associated_trip=t_att, record_type=FinancialRecord.RECORD_TYPE_INVOICE
            ).exists()
        )

    def test_repair_trip_accrual_vouchers_command(self):
        """Verify repair_trip_accrual_vouchers repairs legacy soft-deleted trip_accrual vouchers."""
        t = Trip.objects.create(
            vehicle=self.attached_vehicle,
            party=self.party,
            date=datetime.date(2026, 11, 24),
            revenue_type=Trip.REVENUE_FIXED,
            rate_per_ton=Decimal('50000.00'),
        )
        acc = FinancialRecord.objects.get(
            associated_trip=t, record_type=FinancialRecord.RECORD_TYPE_INVOICE
        )
        tv = acc.voucher
        # Simulate legacy bogus GSR account + soft-delete during billing
        FinancialVoucher.objects.filter(pk=tv.pk).update(account=self.firm_latest)
        FinancialRecord.all_objects.filter(pk=acc.pk).update(account=self.firm_latest)

        bill = Bill.objects.create(
            issuer=self.firm_old,
            party=self.party,
            date=datetime.date(2026, 12, 3),
            bill_type=Bill.TYPE_TRIP,
            gst_rate=0,
        )
        bill.trips.add(t)
        bill.sync_to_ledger()

        # Manually force legacy deleted state
        FinancialRecord.all_objects.filter(pk=acc.pk).update(is_deleted=True, superseded_by_bill=None)
        FinancialVoucher.objects.filter(pk=tv.pk).update(
            verification_status=FinancialVoucher.STATUS_DELETED,
            total_settled_amount=Decimal('0.00'),
        )
        bill_rec = FinancialRecord.objects.get(associated_bill=bill, record_type=FinancialRecord.RECORD_TYPE_INVOICE)
        bill_rec.voucher.source_vouchers.clear()

        out = io.StringIO()
        call_command('repair_trip_accrual_vouchers', apply=True, stdout=out)

        tv.refresh_from_db()
        acc.refresh_from_db()
        self.assertEqual(tv.verification_status, FinancialVoucher.STATUS_PENDING)
        self.assertIsNone(tv.account)
        self.assertIsNone(acc.account)
        self.assertFalse(acc.is_deleted)
        self.assertEqual(acc.superseded_by_bill, bill)
        self.assertIn(tv, bill_rec.voucher.source_vouchers.all())
        self.assertEqual(tv.total_settled_amount, Decimal('59000.00'))

    def test_partial_bill_allocation_updates_trip_pro_rata_received(self):
        """
        Partially paid Bill settled via BillAllocation (without associated_bill FK)
        must still credit pro-rata received amount to its constituent Trips.
        """
        route_nongst = Route.objects.create(
            pickup_location='A',
            delivery_location='B',
            route_type=Route.ROUTE_TYPE_NONE,
            default_rate=Decimal('1000.00'),
        )
        trip = Trip.objects.create(
            vehicle=self.owned_vehicle,
            party=self.party,
            route=route_nongst,
            date=datetime.date(2026, 10, 1),
            revenue_type=Trip.REVENUE_FIXED,
            rate_per_ton=Decimal('40000.00'),
        )
        bill = Bill.objects.create(
            issuer=self.firm_old,
            party=self.party,
            date=datetime.date(2026, 10, 5),
            bill_type=Bill.TYPE_TRIP,
            gst_rate=0,
        )
        bill.trips.add(trip)
        bill.save()

        pay = FinancialRecord.objects.create(
            date=datetime.date(2026, 10, 10),
            account=self.firm_old,
            party=self.party,
            category=self.cat_inv_pay,
            amount=Decimal('25000.00'),
        )
        BillAllocation.objects.create(financial_record=pay, bill=bill, amount=Decimal('25000.00'))

        trip.refresh_from_db()
        bill.refresh_from_db()
        self.assertEqual(bill.payment_status_cached, Bill.PAYMENT_STATUS_PARTIAL)
        self.assertEqual(trip.amount_received_cached, Decimal('25000.00'))
        self.assertEqual(trip.outstanding_balance_cached, Decimal('15000.00'))

    def test_changing_trip_party_updates_accrual_in_place_without_duplicates(self):
        """
        Verify that changing a trip's party updates the canonical accrual in-place
        without leaving an orphaned active accrual on the old party.
        """
        old_party = Party.objects.create(name='Old Customer Co', party_type=Party.TYPE_DEBTOR)
        new_party = Party.objects.create(name='New Customer Co', party_type=Party.TYPE_DEBTOR)
        trip = Trip.objects.create(
            vehicle=self.owned_vehicle,
            party=old_party,
            date=datetime.date(2026, 10, 15),
            gst_type_snapshot=Bill.GST_TYPE_NONE,
            revenue_type=Trip.REVENUE_FIXED,
            rate_per_ton=Decimal('40000.00'),
        )
        old_party.refresh_from_db()
        self.assertEqual(old_party.current_balance_cached, Decimal('40000.00'))

        trip.party = new_party
        trip.save()

        active_recs = list(
            FinancialRecord.objects.filter(
                associated_trip=trip,
                record_type=FinancialRecord.RECORD_TYPE_INVOICE,
            )
        )
        self.assertEqual(len(active_recs), 1)
        self.assertEqual(active_recs[0].party_id, new_party.pk)

        old_party.refresh_from_db()
        new_party.refresh_from_db()
        self.assertEqual(old_party.current_balance_cached, Decimal('0.00'))
        self.assertEqual(new_party.current_balance_cached, Decimal('40000.00'))

    def test_repair_duplicate_trip_accruals_command_dry_run_and_apply(self):
        """
        Verify repair_duplicate_trip_accruals cleans up legacy duplicate accruals
        on old parties, archives empty orphan vouchers, and fixes party balances.
        """
        from ledger.services import VoucherService

        old_party = Party.objects.create(name='Legacy Old Party', party_type=Party.TYPE_DEBTOR)
        new_party = Party.objects.create(name='Current Trip Party', party_type=Party.TYPE_DEBTOR)
        trip = Trip.objects.create(
            vehicle=self.owned_vehicle,
            party=new_party,
            date=datetime.date(2026, 9, 21),
            gst_type_snapshot=Bill.GST_TYPE_NONE,
            revenue_type=Trip.REVENUE_FIXED,
            rate_per_ton=Decimal('45000.00'),
        )
        # Inject legacy duplicate accrual belonging to old_party on its own orphan voucher
        orphan_voucher = VoucherService.create_voucher(
            date=trip.date,
            voucher_type=FinancialVoucher.VOUCHER_TYPE_TRIP_ACCRUAL,
            party=old_party,
            description='Legacy orphan accrual',
        )
        stale_fr = FinancialRecord.objects.create(
            associated_trip=trip,
            record_type=FinancialRecord.RECORD_TYPE_INVOICE,
            party=old_party,
            date=trip.date,
            category=self.cat_trip_pay,
            amount=Decimal('45000.00'),
            voucher=orphan_voucher,
            verification_status=FinancialVoucher.STATUS_VERIFIED,
        )
        orphan_voucher.verification_status = FinancialVoucher.STATUS_VERIFIED
        orphan_voucher.update_totals(save=False)
        orphan_voucher.save()

        old_party.refresh_from_db()
        self.assertEqual(old_party.current_balance_cached, Decimal('45000.00'))

        # Dry-run must leave DB untouched
        out_dry = io.StringIO()
        call_command('repair_duplicate_trip_accruals', stdout=out_dry)
        stale_fr.refresh_from_db()
        self.assertFalse(stale_fr.is_deleted)

        # --apply removes duplicate, archives empty orphan voucher, refreshes old_party
        out_apply = io.StringIO()
        call_command('repair_duplicate_trip_accruals', apply=True, stdout=out_apply)
        stale_fr.refresh_from_db()
        orphan_voucher.refresh_from_db()
        old_party.refresh_from_db()
        new_party.refresh_from_db()

        self.assertTrue(stale_fr.is_deleted)
        self.assertEqual(orphan_voucher.verification_status, FinancialVoucher.STATUS_DELETED)
        self.assertEqual(orphan_voucher.total_settled_amount, Decimal('0.00'))
        self.assertEqual(old_party.current_balance_cached, Decimal('0.00'))
        self.assertEqual(new_party.current_balance_cached, Decimal('45000.00'))
        self.assertEqual(
            FinancialRecord.objects.filter(
                associated_trip=trip,
                record_type=FinancialRecord.RECORD_TYPE_INVOICE,
            ).count(),
            1,
        )
