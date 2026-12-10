from django.test import TestCase, Client
from django.utils import timezone
from django.db import models
from django.urls import reverse
import datetime
from decimal import Decimal
from ledger.models import (
    Bill, Party, CompanyAccount, TransactionCategory, FinancialRecord,
    TripAllocation, BillAllocation
)
from ledger.services import BalanceService, BillingService, TripFinancialService
from django.contrib.auth.models import User, Permission
from trips.models import Trip, Route
from fleet.models import Vehicle

class CreditorAttachedVehicleBillingTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        self.user = User.objects.create_superuser(username='adminuser', password='password123')
        self.client.force_login(self.user)

        self.issuer = CompanyAccount.objects.create(
            name="Alpha Logistics",
            invoice_prefix="INV-{YYYY}/",
            cn_prefix="CN-{YYYY}/",
            dn_prefix="DN-{YYYY}/"
        )
        self.debtor = Party.objects.create(name="Customer Corp", party_type='Debtor')
        self.creditor = Party.objects.create(
            name="Vendor Trucking Services",
            party_type='Creditor',
            bank_name="HDFC Bank",
            account_number="9876543210",
            ifsc_code="HDFC0001234",
            bank_branch="Kolkata"
        )

        self.cat_trip_payment, _ = TransactionCategory.objects.get_or_create(name='Trip Payment', type='Income')
        self.cat_lorry_hire, _ = TransactionCategory.objects.get_or_create(name='Lorry Hire', type='Expense')
        self.cat_payment_out, _ = TransactionCategory.objects.get_or_create(name='Payment Out', type='Expense')
        self.cat_tds, _ = TransactionCategory.objects.get_or_create(name='TDS', type='Expense')
        self.cat_cn, _ = TransactionCategory.objects.get_or_create(name='Credit Note', defaults={'type': 'Expense'})
        self.cat_dn, _ = TransactionCategory.objects.get_or_create(name='Debit Note', defaults={'type': 'Expense'})

        self.vehicle = Vehicle.objects.create(
            registration_plate="WB01AB9999",
            ownership='Attached',
            vendor=self.creditor
        )
        self.route = Route.objects.create(pickup_location="Kolkata", delivery_location="Patna")

    def test_attached_vehicle_trip_accrual_and_creditor_bill_creation(self):
        """
        Verify that:
        1. Trip creation on attached vehicle creates trip accruals in both debtor and creditor ledgers.
        2. Customer bill creation consolidates both and generates a linked Creditor Bill.
        """
        trip = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('20.00'),
            rate_per_ton=Decimal('1500.00'),
            vendor_hire_amount=Decimal('22000.00'),
            date=timezone.now().date()
        )

        # Accrual records before customer bill
        debtor_record = FinancialRecord.objects.filter(associated_trip=trip, party=self.debtor).first()
        creditor_record = FinancialRecord.objects.filter(associated_trip=trip, party=self.creditor).first()
        self.assertIsNotNone(debtor_record)
        self.assertIsNotNone(creditor_record)
        self.assertEqual(creditor_record.amount, Decimal('22000.00'))
        self.assertEqual(trip.is_billed, False)
        self.assertEqual(trip.is_creditor_billed, False)

        # Create customer bill
        customer_bill = Bill.objects.create(
            issuer=self.issuer,
            party=self.debtor,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_TRIP,
            category=self.cat_trip_payment,
            creditor_invoice_number="VENDOR-INV-101",
            creditor_invoice_date=timezone.now().date()
        )
        customer_bill.trips.add(trip)
        customer_bill.sync_to_ledger()

        # Check linked Creditor Bill was generated
        self.assertEqual(customer_bill.creditor_bills.count(), 1)
        creditor_bill = customer_bill.creditor_bills.first()
        self.assertEqual(creditor_bill.customer_bill, customer_bill)
        self.assertEqual(creditor_bill.party, self.creditor)
        self.assertEqual(creditor_bill.creditor_invoice_number, "VENDOR-INV-101")
        self.assertEqual(creditor_bill.display_invoice_number, "VENDOR-INV-101")
        self.assertEqual(creditor_bill.subtotal, Decimal('22000.00'))
        self.assertEqual(creditor_bill.rounded_total, Decimal('22000.00'))
        self.assertEqual(creditor_bill.outstanding_balance_cached, Decimal('22000.00'))
        self.assertEqual(creditor_bill.payment_status, 'Unpaid')

        # Check Trip status
        trip.refresh_from_db()
        self.assertTrue(trip.is_billed)
        self.assertTrue(trip.is_creditor_billed)
        self.assertEqual(trip.associated_bill, customer_bill)
        self.assertEqual(trip.creditor_bill, creditor_bill)

        # Check trip accruals removed and replaced with consolidated entries
        self.assertFalse(FinancialRecord.objects.filter(associated_trip=trip).exists())
        debtor_bill_record = FinancialRecord.objects.filter(associated_bill=customer_bill, party=self.debtor).first()
        self.assertIsNotNone(debtor_bill_record)
        creditor_bill_record = FinancialRecord.objects.filter(associated_bill=creditor_bill, party=self.creditor).first()
        self.assertIsNotNone(creditor_bill_record)
        self.assertEqual(creditor_bill_record.amount, Decimal('22000.00'))
        self.assertEqual(creditor_bill_record.category, self.cat_lorry_hire)

    def test_creditor_bill_payments_and_tds_settlement(self):
        """
        Verify that recording Payment Out and TDS reduces creditor bill outstanding
        and transitions payment status appropriately.
        """
        trip = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('20.00'),
            rate_per_ton=Decimal('1500.00'),
            vendor_hire_amount=Decimal('25000.00'),
            date=timezone.now().date()
        )
        customer_bill = Bill.objects.create(
            issuer=self.issuer,
            party=self.debtor,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_TRIP,
            category=self.cat_trip_payment,
            creditor_invoice_number="VEND-202"
        )
        customer_bill.trips.add(trip)
        customer_bill.sync_to_ledger()

        creditor_bill = customer_bill.creditor_bills.first()
        self.assertEqual(creditor_bill.outstanding_balance_cached, Decimal('25000.00'))

        # Record partial payment out: ₹15,000
        p1 = FinancialRecord.objects.create(
            party=self.creditor,
            account=self.issuer,
            record_type='Expense',
            category=self.cat_payment_out,
            amount=Decimal('15000.00'),
            associated_bill=creditor_bill,
            date=timezone.now().date()
        )
        creditor_bill.refresh_from_db()
        self.assertEqual(creditor_bill.amount_received_cached, Decimal('15000.00'))
        self.assertEqual(creditor_bill.outstanding_balance_cached, Decimal('10000.00'))
        self.assertEqual(creditor_bill.payment_status, 'Partially Paid')

        # Record TDS: ₹2,500
        p2 = FinancialRecord.objects.create(
            party=self.creditor,
            account=self.issuer,
            record_type='Expense',
            category=self.cat_tds,
            amount=Decimal('2500.00'),
            associated_bill=creditor_bill,
            date=timezone.now().date()
        )
        creditor_bill.refresh_from_db()
        self.assertEqual(creditor_bill.amount_received_cached, Decimal('17500.00'))
        self.assertEqual(creditor_bill.outstanding_balance_cached, Decimal('7500.00'))
        self.assertEqual(creditor_bill.payment_status, 'Partially Paid')

        # Record final payment out: ₹7,500
        p3 = FinancialRecord.objects.create(
            party=self.creditor,
            account=self.issuer,
            record_type='Expense',
            category=self.cat_payment_out,
            amount=Decimal('7500.00'),
            associated_bill=creditor_bill,
            date=timezone.now().date()
        )
        creditor_bill.refresh_from_db()
        self.assertEqual(creditor_bill.amount_received_cached, Decimal('25000.00'))
        self.assertEqual(creditor_bill.outstanding_balance_cached, Decimal('0.00'))
        self.assertEqual(creditor_bill.payment_status, 'Paid')

    def test_customer_bill_deletion_cascades_and_restores_accruals(self):
        """
        Verify that deleting the customer bill deletes the linked Creditor Bill
        and automatically restores unbilled trip accruals for both Debtor and Creditor.
        """
        trip = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('10.00'),
            rate_per_ton=Decimal('1000.00'),
            vendor_hire_amount=Decimal('8000.00'),
            date=timezone.now().date()
        )
        customer_bill = Bill.objects.create(
            issuer=self.issuer,
            party=self.debtor,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_TRIP,
            category=self.cat_trip_payment,
            creditor_invoice_number="VEND-303"
        )
        customer_bill.trips.add(trip)
        customer_bill.sync_to_ledger()

        creditor_bill = customer_bill.creditor_bills.first()
        creditor_bill_id = creditor_bill.pk

        # Delete customer bill
        customer_bill.delete()

        # Creditor bill must be deleted
        self.assertFalse(Bill.objects.filter(pk=creditor_bill_id).exists())

        # Trip must be restored to unbilled
        trip.refresh_from_db()
        self.assertFalse(trip.is_billed)
        self.assertFalse(trip.is_creditor_billed)
        self.assertIsNone(trip.associated_bill)
        self.assertIsNone(trip.creditor_bill)

        # Accruals restored
        self.assertTrue(FinancialRecord.objects.filter(associated_trip=trip, party=self.debtor).exists())
        self.assertTrue(FinancialRecord.objects.filter(associated_trip=trip, party=self.creditor).exists())

    def test_creditor_bill_views_and_filters(self):
        """
        Test bill-list filtering, bill-detail rendering, and party-detail tabs for creditor billing.
        """
        from django.urls import reverse
        trip = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('15.00'),
            rate_per_ton=Decimal('2000.00'),
            vendor_hire_amount=Decimal('24000.00'),
            date=timezone.now().date()
        )
        customer_bill = Bill.objects.create(
            issuer=self.issuer,
            party=self.debtor,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_TRIP,
            category=self.cat_trip_payment,
            creditor_invoice_number="VEND-VIEW-999"
        )
        customer_bill.trips.add(trip)
        customer_bill.sync_to_ledger()

        creditor_bill = customer_bill.creditor_bills.first()

        # 1. bill-list with bill_kind=customer
        resp_cust = self.client.get(reverse('bill-list') + '?bill_kind=customer')
        self.assertEqual(resp_cust.status_code, 200)
        self.assertContains(resp_cust, customer_bill.bill_number)
        self.assertNotContains(resp_cust, "VEND-VIEW-999")

        # 2. bill-list with bill_kind=vendor
        resp_vend = self.client.get(reverse('bill-list') + '?bill_kind=vendor')
        self.assertEqual(resp_vend.status_code, 200)
        self.assertContains(resp_vend, "VEND-VIEW-999")
        self.assertContains(resp_vend, "Vendor Bill")

        # 3. Search by creditor invoice number
        resp_search = self.client.get(reverse('bill-list') + '?search=VEND-VIEW-999')
        self.assertEqual(resp_search.status_code, 200)
        self.assertContains(resp_search, "VEND-VIEW-999")

        # 4. Customer bill detail renders linked creditor bill
        resp_cust_detail = self.client.get(reverse('bill-detail', kwargs={'pk': customer_bill.pk}))
        self.assertEqual(resp_cust_detail.status_code, 200)
        self.assertContains(resp_cust_detail, "Linked Vendor Bills (Attached)")
        self.assertContains(resp_cust_detail, "VEND-VIEW-999")

        # 5. Creditor bill detail renders vendor bill format
        resp_vend_detail = self.client.get(reverse('bill-detail', kwargs={'pk': creditor_bill.pk}))
        self.assertEqual(resp_vend_detail.status_code, 200)
        self.assertContains(resp_vend_detail, "Vendor Bill / Lorry Hire Invoice")
        self.assertContains(resp_vend_detail, "VEND-VIEW-999")
        self.assertContains(resp_vend_detail, customer_bill.bill_number)
        self.assertContains(resp_vend_detail, "1,600.00")

        # 6. Creditor party detail renders operations and invoices
        resp_party = self.client.get(reverse('party-detail', kwargs={'pk': self.creditor.pk}))
        self.assertEqual(resp_party.status_code, 200)
        self.assertContains(resp_party, "Operations")
        self.assertContains(resp_party, "Invoices")
        self.assertContains(resp_party, "VEND-VIEW-999")

    def test_migrate_attached_creditor_bills_dry_run(self):
        """
        Verify that migrate_attached_creditor_bills with --dry-run previews
        without persisting any creditor bills or hire amounts.
        """
        from django.core.management import call_command
        import io

        trip = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('10.00'),
            rate_per_ton=Decimal('2000.00'),
            vendor_hire_amount=Decimal('0.00'),
            date=timezone.now().date()
        )
        customer_bill = Bill.objects.create(
            issuer=self.issuer,
            party=self.debtor,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_TRIP,
            category=self.cat_trip_payment,
            gst_rate=18,
            gst_type=Bill.GST_TYPE_GST
        )
        customer_bill.trips.add(trip)
        customer_bill.sync_to_ledger()

        # Initially 0 creditor bills
        self.assertEqual(Bill.objects.filter(customer_bill__isnull=False).count(), 0)

        out = io.StringIO()
        call_command('migrate_attached_creditor_bills', '--dry-run', stdout=out)

        # Still 0 creditor bills after dry-run
        self.assertEqual(Bill.objects.filter(customer_bill__isnull=False).count(), 0)
        trip.refresh_from_db()
        self.assertEqual(trip.vendor_hire_amount, Decimal('0.00'))
        self.assertIn("DRY-RUN COMPLETE", out.getvalue())

    def test_migrate_attached_creditor_bills_commit(self):
        """
        Verify that migrate_attached_creditor_bills with --commit generates
        creditor bills including GST, backfills hire amounts, and updates vendor balances.
        Also verifies idempotency on repeated execution.
        """
        from django.core.management import call_command
        import io

        trip = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('20.00'),
            rate_per_ton=Decimal('1500.00'),
            vendor_hire_amount=Decimal('0.00'),
            date=timezone.now().date()
        )
        # Revenue = 20 * 1500 = 30,000
        customer_bill = Bill.objects.create(
            issuer=self.issuer,
            party=self.debtor,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_TRIP,
            category=self.cat_trip_payment,
            gst_rate=18,
            gst_type=Bill.GST_TYPE_GST
        )
        customer_bill.trips.add(trip)
        customer_bill.sync_to_ledger()

        out = io.StringIO()
        call_command('migrate_attached_creditor_bills', '--commit', stdout=out)

        # 1. Trip vendor_hire_amount backfilled to base revenue (30,000)
        trip.refresh_from_db()
        self.assertEqual(trip.vendor_hire_amount, Decimal('30000.00'))

        # 2. Creditor bill created with 18% GST
        creditor_bills = Bill.objects.filter(customer_bill=customer_bill)
        self.assertEqual(creditor_bills.count(), 1)
        cr_bill = creditor_bills.first()
        self.assertEqual(cr_bill.party, self.creditor)
        self.assertEqual(cr_bill.subtotal_cached, Decimal('30000.00'))
        self.assertEqual(cr_bill.gst_rate, 18)
        self.assertEqual(cr_bill.gst_type, Bill.GST_TYPE_GST)
        # 30000 * 18% = 5400 GST, Total = 35400
        self.assertEqual(cr_bill.gst_amount_cached, Decimal('5400.00'))
        self.assertEqual(cr_bill.total_amount_cached, Decimal('35400.00'))

        # 3. FinancialRecord has full amount with GST
        fr = FinancialRecord.objects.filter(associated_bill=cr_bill, party=self.creditor).first()
        self.assertIsNotNone(fr)
        self.assertEqual(fr.amount, Decimal('35400.00'))

        # 4. Vendor balance reflects full credit including GST
        self.creditor.refresh_from_db()
        self.assertEqual(self.creditor.total_credit_amount, Decimal('35400.00'))
        self.assertEqual(self.creditor.current_balance_cached, Decimal('-35400.00'))

        # 5. Idempotent re-run
        call_command('migrate_attached_creditor_bills', '--commit', stdout=out)
        self.assertEqual(Bill.objects.filter(customer_bill=customer_bill).count(), 1)
        self.assertEqual(FinancialRecord.objects.filter(associated_bill=cr_bill, party=self.creditor).count(), 1)
        self.creditor.refresh_from_db()
        self.assertEqual(self.creditor.current_balance_cached, Decimal('-35400.00'))

    def test_auto_mirror_customer_credit_note_as_creditor_debit_note(self):
        """
        Verify that creating a Customer Credit Note against a customer bill with attached trips
        automatically generates a mirrored Debit Note for the vendor, properly reducing
        the vendor bill's outstanding balance and vendor ledger balance.
        Also verifies deletion of the Customer CN cascades and restores vendor balance.
        """
        trip = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('20.00'),
            rate_per_ton=Decimal('1000.00'),
            vendor_hire_amount=Decimal('20000.00'),
            date=timezone.now().date()
        )
        customer_bill = Bill.objects.create(
            issuer=self.issuer,
            party=self.debtor,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_TRIP,
            category=self.cat_trip_payment,
            gst_rate=18,
            gst_type=Bill.GST_TYPE_GST
        )
        customer_bill.trips.add(trip)
        customer_bill.sync_to_ledger()

        creditor_bill = customer_bill.creditor_bills.first()
        self.assertEqual(creditor_bill.total_amount_cached, Decimal('23600.00')) # 20000 + 3600 GST
        self.assertEqual(creditor_bill.outstanding_balance_cached, Decimal('23600.00'))

        # Create Customer Credit Note for Shortage: ₹2,000 subtotal + 18% GST = ₹2,360
        cat_cn = self.cat_cn
        cust_cn = Bill.objects.create(
            issuer=self.issuer,
            party=self.debtor,
            original_bill=customer_bill,
            bill_type=Bill.TYPE_STANDARD,
            category=cat_cn,
            date=timezone.now().date(),
            item_type="SHORTAGE",
            amount_override=Decimal('2000.00'),
            gst_rate=18,
            gst_type=Bill.GST_TYPE_GST
        )
        cust_cn.sync_to_ledger()

        # 1. Mirrored Debit Note created for Creditor
        mirrored_dn = Bill.objects.filter(customer_bill=cust_cn, party=self.creditor).first()
        self.assertIsNotNone(mirrored_dn)
        self.assertEqual(mirrored_dn.original_bill, creditor_bill)
        self.assertEqual(mirrored_dn.category.name, 'Debit Note')
        self.assertEqual(mirrored_dn.total_amount_cached, Decimal('23600.00') if False else Decimal('2360.00'))
        self.assertEqual(mirrored_dn.item_type, 'SHORTAGE')

        # 2. Creditor Bill outstanding reduced
        creditor_bill.refresh_from_db()
        self.assertEqual(creditor_bill.amount_received_cached, Decimal('2360.00'))
        self.assertEqual(creditor_bill.outstanding_balance_cached, Decimal('21240.00')) # 23600 - 2360

        # 3. Vendor balance updated (Net Liability: 23600 - 2360 = 21240 Cr)
        self.creditor.refresh_from_db()
        self.assertEqual(self.creditor.total_debit_amount, Decimal('2360.00'))
        self.assertEqual(self.creditor.total_credit_amount, Decimal('23600.00'))
        self.assertEqual(self.creditor.current_balance_cached, Decimal('-21240.00'))

        # 4. Deleting Customer Credit Note cascades and deletes mirrored Debit Note
        cust_cn_pk = cust_cn.pk
        cust_cn.delete()
        self.assertFalse(Bill.objects.filter(customer_bill_id=cust_cn_pk).exists())

        # Parent creditor bill restored
        creditor_bill.refresh_from_db()
        self.assertEqual(creditor_bill.amount_received_cached, Decimal('0.00'))
        self.assertEqual(creditor_bill.outstanding_balance_cached, Decimal('23600.00'))

        # Vendor balance restored
        self.creditor.refresh_from_db()
        self.assertEqual(self.creditor.current_balance_cached, Decimal('-23600.00'))

    def test_vendor_bill_direct_update_view_and_form(self):
        """
        Verify that a vendor bill can be directly updated with vendor bill no and date,
        updating the creditor bill, ledger entry, and synced customer bill.
        """
        trip = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('10.00'),
            rate_per_ton=Decimal('2000.00'),
            vendor_hire_amount=Decimal('15000.00'),
            date=timezone.now().date()
        )
        customer_bill = Bill.objects.create(
            issuer=self.issuer,
            party=self.debtor,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_TRIP,
            category=self.cat_trip_payment,
        )
        customer_bill.trips.add(trip)
        customer_bill.sync_to_ledger()

        creditor_bill = customer_bill.creditor_bills.first()
        self.assertIsNotNone(creditor_bill)
        self.assertFalse(creditor_bill.creditor_invoice_number)

        # 1. GET vendor-bill-update
        get_url = reverse('vendor-bill-update', kwargs={'pk': creditor_bill.pk})
        resp_get = self.client.get(get_url)
        self.assertEqual(resp_get.status_code, 200)
        self.assertContains(resp_get, "Update Vendor Bill")
        self.assertContains(resp_get, self.vehicle.registration_plate)
        self.assertContains(resp_get, "id_creditor_invoice_number")
        self.assertContains(resp_get, "id_creditor_invoice_date")

        # 2. POST updates
        new_date = datetime.date(2026, 10, 15)
        resp_post = self.client.post(get_url, {
            'creditor_invoice_number': 'PHYSICAL-VB-777',
            'creditor_invoice_date': new_date.strftime('%Y-%m-%d'),
        })
        self.assertRedirects(resp_post, reverse('bill-detail', kwargs={'pk': creditor_bill.pk}))

        # 3. Verify creditor_bill updated
        creditor_bill.refresh_from_db()
        self.assertEqual(creditor_bill.creditor_invoice_number, 'PHYSICAL-VB-777')
        self.assertEqual(creditor_bill.creditor_invoice_date, new_date)
        self.assertEqual(creditor_bill.date, new_date)
        self.assertEqual(creditor_bill.display_invoice_number, 'PHYSICAL-VB-777')

        # 4. Verify associated ledger entry updated
        ledger_entry = FinancialRecord.objects.filter(associated_bill=creditor_bill, record_type=FinancialRecord.RECORD_TYPE_INVOICE).first()
        self.assertIsNotNone(ledger_entry)
        self.assertEqual(ledger_entry.date, new_date)
        self.assertIn('PHYSICAL-VB-777', ledger_entry.description)

        # 5. Verify customer bill synced
        customer_bill.refresh_from_db()
        self.assertEqual(customer_bill.creditor_invoice_number, 'PHYSICAL-VB-777')
        self.assertEqual(customer_bill.creditor_invoice_date, new_date)

    def test_bill_update_view_redirects_creditor_bill_to_vendor_update(self):
        """
        Verify that accessing bill-update on a creditor bill redirects to vendor-bill-update.
        """
        trip = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('5.00'),
            rate_per_ton=Decimal('2000.00'),
            vendor_hire_amount=Decimal('8000.00'),
            date=timezone.now().date()
        )
        customer_bill = Bill.objects.create(
            issuer=self.issuer,
            party=self.debtor,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_TRIP,
            category=self.cat_trip_payment,
        )
        customer_bill.trips.add(trip)
        customer_bill.sync_to_ledger()

        creditor_bill = customer_bill.creditor_bills.first()
        resp = self.client.get(reverse('bill-update', kwargs={'pk': creditor_bill.pk}))
        self.assertRedirects(resp, reverse('vendor-bill-update', kwargs={'pk': creditor_bill.pk}))

    def test_customer_bill_resave_preserves_vendor_bill_details(self):
        """
        Verify that saving a customer bill with empty creditor_invoice_number does not
        erase a previously set vendor bill number on creditor bill.
        """
        trip = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('10.00'),
            rate_per_ton=Decimal('2000.00'),
            vendor_hire_amount=Decimal('12000.00'),
            date=timezone.now().date()
        )
        customer_bill = Bill.objects.create(
            issuer=self.issuer,
            party=self.debtor,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_TRIP,
            category=self.cat_trip_payment,
        )
        customer_bill.trips.add(trip)
        customer_bill.sync_to_ledger()

        creditor_bill = customer_bill.creditor_bills.first()
        creditor_bill.creditor_invoice_number = "DIRECT-VEND-123"
        creditor_bill.creditor_invoice_date = datetime.date(2026, 10, 10)
        creditor_bill.save()

        # Re-sync/save customer bill
        customer_bill.sync_to_ledger()

        creditor_bill.refresh_from_db()
        self.assertEqual(creditor_bill.creditor_invoice_number, "DIRECT-VEND-123")
        self.assertEqual(creditor_bill.creditor_invoice_date, datetime.date(2026, 10, 10))

    def test_customer_bill_with_auto_generate_disabled_mixed_fleet(self):
        """
        Mixed customer bill (owned + vendor) with auto_generate_creditor_bill=False
        must NOT create a creditor bill, keeps vendor Lorry Hire accrual active,
        and tags the vendor trip as 'Customer Billed' in the vendor's party detail.
        """
        owned_vehicle = Vehicle.objects.create(
            registration_plate='MH12OW0001',
            ownership='Owned',
            company_account=self.issuer,
        )
        t_owned = Trip.objects.create(
            vehicle=owned_vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('10.00'),
            rate_per_ton=Decimal('2000.00'),
            date=timezone.now().date()
        )
        t_vendor = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('10.00'),
            rate_per_ton=Decimal('2500.00'),
            vendor_hire_amount=Decimal('18000.00'),
            date=timezone.now().date()
        )

        customer_bill = Bill.objects.create(
            issuer=self.issuer,
            party=self.debtor,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_TRIP,
            category=self.cat_trip_payment,
            auto_generate_creditor_bill=False,
        )
        customer_bill.trips.add(t_owned, t_vendor)
        customer_bill.sync_to_ledger()

        # No creditor bill generated
        self.assertEqual(customer_bill.creditor_bills.count(), 0)
        self.assertEqual(Bill.objects.filter(party=self.creditor).count(), 0)

        t_vendor.refresh_from_db()
        self.assertTrue(t_vendor.is_billed)
        self.assertFalse(t_vendor.is_creditor_billed)

        # Customer accrual is superseded, vendor Lorry Hire accrual remains active
        self.assertFalse(
            FinancialRecord.objects.filter(
                associated_trip=t_vendor, party=self.debtor, record_type=FinancialRecord.RECORD_TYPE_INVOICE
            ).exists()
        )
        vendor_acc = FinancialRecord.objects.filter(
            associated_trip=t_vendor, party=self.creditor, category=self.cat_lorry_hire
        ).first()
        self.assertIsNotNone(vendor_acc)
        self.assertIsNone(vendor_acc.superseded_by_bill_id)

        self.creditor.refresh_from_db()
        self.assertEqual(self.creditor.current_balance_cached, Decimal('-18000.00'))

        # Vendor party detail shows Customer Billed reference tag & includes trip in unbilled + customer_billed filters
        resp_unbilled = self.client.get(reverse('party-detail', kwargs={'pk': self.creditor.pk}) + '?billed=unbilled&tab=trips')
        self.assertContains(resp_unbilled, t_vendor.trip_number)
        self.assertContains(resp_unbilled, 'Customer Billed')

        resp_cust_billed = self.client.get(reverse('party-detail', kwargs={'pk': self.creditor.pk}) + '?billed=customer_billed&tab=trips')
        self.assertContains(resp_cust_billed, t_vendor.trip_number)

        resp_vend_billed = self.client.get(reverse('party-detail', kwargs={'pk': self.creditor.pk}) + '?billed=billed&tab=trips')
        self.assertNotContains(resp_vend_billed, t_vendor.trip_number)

    def test_deleting_existing_creditor_bill_marks_customer_billed_and_restores_accrual(self):
        """
        Deleting an existing linked Creditor Bill unlinks its trips so they remain
        tagged 'Customer Billed' (reference), become vendor-unbilled, and restore
        their individual vendor Lorry Hire accruals without affecting the customer bill.
        """
        trip = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('10.00'),
            rate_per_ton=Decimal('2200.00'),
            vendor_hire_amount=Decimal('16000.00'),
            date=timezone.now().date()
        )
        customer_bill = Bill.objects.create(
            issuer=self.issuer,
            party=self.debtor,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_TRIP,
            category=self.cat_trip_payment,
        )
        customer_bill.trips.add(trip)
        customer_bill.sync_to_ledger()

        creditor_bill = customer_bill.creditor_bills.first()
        self.assertIsNotNone(creditor_bill)

        # Delete the creditor bill via BillDeleteView
        resp = self.client.post(reverse('bill-delete', kwargs={'pk': creditor_bill.pk}))
        self.assertEqual(resp.status_code, 302)

        self.assertFalse(Bill.objects.filter(pk=creditor_bill.pk).exists())
        self.assertTrue(Bill.objects.filter(pk=customer_bill.pk).exists())

        trip.refresh_from_db()
        self.assertTrue(trip.is_billed)
        self.assertFalse(trip.is_creditor_billed)
        self.assertIsNone(trip.creditor_bill)

        # Vendor Lorry Hire accrual is restored while customer accrual remains handed off
        vendor_acc = FinancialRecord.objects.filter(
            associated_trip=trip, party=self.creditor, category=self.cat_lorry_hire
        ).first()
        self.assertIsNotNone(vendor_acc)
        self.assertIsNone(vendor_acc.superseded_by_bill_id)
        self.assertFalse(
            FinancialRecord.objects.filter(
                associated_trip=trip, party=self.debtor, record_type=FinancialRecord.RECORD_TYPE_INVOICE
            ).exists()
        )

        self.creditor.refresh_from_db()
        self.assertEqual(self.creditor.current_balance_cached, Decimal('-16000.00'))

        resp_party = self.client.get(reverse('party-detail', kwargs={'pk': self.creditor.pk}) + '?billed=unbilled&tab=trips')
        self.assertContains(resp_party, trip.trip_number)
        self.assertContains(resp_party, 'Customer Billed')

    def test_vendor_bill_booking_create_and_edit_with_rate_and_trip_changes(self):
        """
        Verify VendorBillCreateView and VendorBillUpdateView allow creating and editing
        standalone vendor bills (adding/removing trips, editing per-trip hire amount/rate,
        LR no., invoice number, date, GST) with accurate ledger & balance invariants.
        """
        import json

        t1 = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('10.00'),
            rate_per_ton=Decimal('2500.00'),
            vendor_hire_amount=Decimal('18000.00'),
            lr_no='LR-101',
            date=datetime.date(2026, 11, 1)
        )
        t2 = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('12.00'),
            rate_per_ton=Decimal('2500.00'),
            vendor_hire_amount=Decimal('20000.00'),
            lr_no='LR-102',
            date=datetime.date(2026, 11, 2)
        )

        # Customer bills t1 without auto-generating vendor bill
        cust_bill = Bill.objects.create(
            issuer=self.issuer,
            party=self.debtor,
            date=datetime.date(2026, 11, 5),
            bill_type=Bill.TYPE_TRIP,
            category=self.cat_trip_payment,
            auto_generate_creditor_bill=False,
        )
        cust_bill.trips.add(t1)
        cust_bill.sync_to_ledger()

        create_url = reverse('vendor-bill-create', kwargs={'party_id': self.creditor.pk})
        resp_get = self.client.get(create_url + f'?trip_ids={t1.pk}')
        self.assertEqual(resp_get.status_code, 200)
        self.assertContains(resp_get, 'Customer Billed')
        self.assertContains(resp_get, t1.trip_number)
        self.assertContains(resp_get, t2.trip_number)

        # Book standalone vendor bill for t1 with edited hire amount (19,000) and 5% GST
        payload_create = [
            {
                'trip_id': t1.pk,
                'lr_no': 'LR-101-V',
                'vendor_hire_amount': '19000.00',
                'discount': '0.00',
            }
        ]
        resp_post = self.client.post(create_url, {
            'issuer': self.issuer.pk,
            'date': '2026-11-10',
            'creditor_invoice_number': 'VB-STANDALONE-01',
            'gst_rate': '5',
            'gst_type': Bill.GST_TYPE_GST,
            'use_roundoff': 'on',
            'discount': '0.00',
            'discount_label': 'Discount',
            'trips_data': json.dumps(payload_create),
        })
        self.assertEqual(resp_post.status_code, 302)

        vendor_bill = Bill.objects.get(creditor_invoice_number='VB-STANDALONE-01')
        self.assertIsNone(vendor_bill.customer_bill)
        self.assertEqual(vendor_bill.party, self.creditor)
        self.assertEqual(vendor_bill.subtotal_cached, Decimal('19000.00'))
        self.assertEqual(vendor_bill.total_amount_cached, Decimal('19950.00'))  # 19000 + 5% = 19950

        t1.refresh_from_db()
        self.assertEqual(t1.vendor_hire_amount, Decimal('19000.00'))
        self.assertTrue(t1.is_billed)
        self.assertTrue(t1.is_creditor_billed)

        # Vendor accrual for t1 superseded by vendor_bill; t2 accrual still active (20,000)
        self.assertFalse(
            FinancialRecord.objects.filter(
                associated_trip=t1, party=self.creditor, category=self.cat_lorry_hire
            ).exists()
        )
        self.creditor.refresh_from_db()
        self.assertEqual(self.creditor.current_balance_cached, Decimal('-39950.00'))

        # Verify bill-list filtering
        resp_list_vend = self.client.get(reverse('bill-list') + '?bill_kind=vendor')
        self.assertContains(resp_list_vend, 'VB-STANDALONE-01')
        resp_list_cust = self.client.get(reverse('bill-list') + '?bill_kind=customer')
        self.assertNotContains(resp_list_cust, 'VB-STANDALONE-01')

        # Edit standalone vendor bill: remove t1, add t2 with new hire amount 22,000, 0% GST
        edit_url = reverse('vendor-bill-update', kwargs={'pk': vendor_bill.pk})
        resp_edit_get = self.client.get(edit_url)
        self.assertEqual(resp_edit_get.status_code, 200)
        self.assertContains(resp_edit_get, 'Edit Vendor Bill')

        payload_edit = [
            {
                'trip_id': t2.pk,
                'lr_no': 'LR-102-V',
                'vendor_hire_amount': '22000.00',
                'discount': '0.00',
            }
        ]
        resp_edit_post = self.client.post(edit_url, {
            'issuer': self.issuer.pk,
            'date': '2026-11-12',
            'creditor_invoice_number': 'VB-STANDALONE-01-REV',
            'gst_rate': '0',
            'gst_type': Bill.GST_TYPE_NONE,
            'use_roundoff': 'on',
            'discount': '0.00',
            'discount_label': 'Discount',
            'trips_data': json.dumps(payload_edit),
        })
        self.assertEqual(resp_edit_post.status_code, 302)

        vendor_bill.refresh_from_db()
        t1.refresh_from_db()
        t2.refresh_from_db()
        self.assertFalse(t1.is_creditor_billed)
        self.assertTrue(t1.is_billed)
        self.assertTrue(t2.is_creditor_billed)
        self.assertEqual(t2.vendor_hire_amount, Decimal('22000.00'))
        self.assertEqual(vendor_bill.total_amount_cached, Decimal('22000.00'))

        # t1 accrual (19,000) restored + t2 vendor bill (22,000) = 41,000 Cr
        self.creditor.refresh_from_db()
        self.assertEqual(self.creditor.current_balance_cached, Decimal('-41000.00'))

    def test_trip_detail_shows_dual_rates_and_deletion_blocked_while_billed(self):
        """
        Verify TripDetailView displays both Customer Rate and Vendor Rate/Hire,
        and Trip deletion is blocked until linked Customer and Vendor bills are deleted.
        """
        from django.core.exceptions import ValidationError

        trip = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('10.00'),
            rate_per_ton=Decimal('2000.00'),
            vendor_hire_amount=Decimal('15000.00'),
            date=timezone.now().date()
        )
        cust_bill = Bill.objects.create(
            issuer=self.issuer,
            party=self.debtor,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_TRIP,
            category=self.cat_trip_payment,
        )
        cust_bill.trips.add(trip)
        cust_bill.sync_to_ledger()
        vend_bill = cust_bill.creditor_bills.first()

        # Trip detail renders both Customer and Vendor rates
        resp_detail = self.client.get(reverse('trip-detail', kwargs={'pk': trip.pk}))
        self.assertEqual(resp_detail.status_code, 200)
        self.assertContains(resp_detail, 'Customer Weight / Rate')
        self.assertContains(resp_detail, '2,000.00/MT')
        self.assertContains(resp_detail, 'Vendor Rate')
        self.assertContains(resp_detail, '1,500.00/MT')

        # Deletion blocked at model level and view level
        with self.assertRaises(ValidationError):
            trip.delete()

        delete_url = reverse('trip-delete', kwargs={'pk': trip.pk})
        resp_del_get = self.client.get(delete_url)
        self.assertContains(resp_del_get, 'Trip Deletion Blocked')
        resp_del_post = self.client.post(delete_url)
        self.assertRedirects(resp_del_post, reverse('trip-detail', kwargs={'pk': trip.pk}))
        self.assertTrue(Trip.objects.filter(pk=trip.pk).exists())

        # Delete vendor bill only -> still blocked by customer bill
        vend_bill.delete()
        resp_del_post2 = self.client.post(delete_url)
        self.assertRedirects(resp_del_post2, reverse('trip-detail', kwargs={'pk': trip.pk}))
        self.assertTrue(Trip.objects.filter(pk=trip.pk).exists())

        # Delete customer bill -> now trip deletion succeeds
        cust_bill.delete()
        resp_del_post3 = self.client.post(delete_url)
        self.assertEqual(resp_del_post3.status_code, 302)
        self.assertFalse(Trip.objects.filter(pk=trip.pk).exists())

    def test_bill_create_and_update_views_toggle_auto_creditor_bill_and_avoid_duplicates(self):
        """
        Verify BillCreateView and BillUpdateView respect auto_generate_creditor_bill checkbox,
        and syncing a customer bill skips trips already covered by a standalone vendor bill.
        """
        import json

        trip = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('10.00'),
            rate_per_ton=Decimal('2500.00'),
            vendor_hire_amount=Decimal('18000.00'),
            date=datetime.date(2026, 12, 1)
        )

        # 1. Create Customer Bill via BillCreateView with auto_generate_creditor_bill UNCHECKED (omitted)
        create_url = reverse('bill-create')
        resp_create = self.client.post(create_url, {
            'bill_type': Bill.TYPE_TRIP,
            'issuer': self.issuer.pk,
            'party': self.debtor.pk,
            'bill_no': 101,
            'date': '2026-12-02',
            'gst_rate': '0',
            'gst_type': Bill.GST_TYPE_NONE,
            'discount': '0.00',
            'discount_label': 'Discount',
            'use_roundoff': 'on',
            'trips': [trip.pk],
            'trips_data': json.dumps({}),
        })
        self.assertEqual(resp_create.status_code, 302)
        cust_bill = Bill.objects.get(party=self.debtor, bill_no=101)
        self.assertFalse(cust_bill.auto_generate_creditor_bill)
        self.assertEqual(cust_bill.creditor_bills.count(), 0)

        # 2. Create standalone Vendor Bill for this trip
        resp_vb = self.client.post(
            reverse('vendor-bill-create', kwargs={'party_id': self.creditor.pk}),
            {
                'issuer': self.issuer.pk,
                'date': '2026-12-03',
                'creditor_invoice_number': 'VB-SOLO-55',
                'gst_rate': '0',
                'gst_type': Bill.GST_TYPE_NONE,
                'use_roundoff': 'on',
                'discount': '0.00',
                'discount_label': 'Discount',
                'trips_data': json.dumps([
                    {'trip_id': trip.pk, 'lr_no': '', 'vendor_hire_amount': '18000.00', 'discount': '0.00'}
                ]),
            }
        )
        self.assertEqual(resp_vb.status_code, 302)
        self.assertEqual(Bill.objects.filter(party=self.creditor).count(), 1)

        # 3. Edit customer bill with auto_generate_creditor_bill CHECKED -> must NOT duplicate vendor bill!
        update_url = reverse('bill-update', kwargs={'pk': cust_bill.pk})
        resp_update = self.client.post(update_url, {
            'bill_type': Bill.TYPE_TRIP,
            'issuer': self.issuer.pk,
            'party': self.debtor.pk,
            'bill_no': 101,
            'date': '2026-12-02',
            'gst_rate': '0',
            'gst_type': Bill.GST_TYPE_NONE,
            'discount': '0.00',
            'discount_label': 'Discount',
            'use_roundoff': 'on',
            'auto_generate_creditor_bill': 'on',
            'trips': [trip.pk],
            'trips_data': json.dumps({}),
        })
        self.assertEqual(resp_update.status_code, 302)
        self.assertEqual(Bill.objects.filter(party=self.creditor).count(), 1)
        self.assertEqual(cust_bill.creditor_bills.count(), 0)

        # 4. Delete customer bill -> manually booked standalone vendor bill MUST remain intact with no double-counting
        cust_bill.delete()
        self.assertFalse(Bill.objects.filter(pk=cust_bill.pk).exists())
        self.assertEqual(Bill.objects.filter(party=self.creditor).count(), 1)

        trip.refresh_from_db()
        self.assertFalse(trip.is_billed)
        self.assertTrue(trip.is_creditor_billed)

        # Customer accrual restored, vendor Lorry Hire accrual still superseded by standalone vendor bill
        self.assertTrue(
            FinancialRecord.objects.filter(
                associated_trip=trip, party=self.debtor, record_type=FinancialRecord.RECORD_TYPE_INVOICE
            ).exists()
        )
        self.assertFalse(
            FinancialRecord.objects.filter(
                associated_trip=trip, party=self.creditor, category=self.cat_lorry_hire
            ).exists()
        )
        self.creditor.refresh_from_db()
        self.assertEqual(self.creditor.current_balance_cached, Decimal('-18000.00'))

    def test_multi_trip_vendor_payment_updates_vendor_bill_detail_and_isolates_customer_side(self):
        """
        Verify that a payment (Payment Out) allocated across multiple vendor trips:
        - Is returned by get-party-unpaid-trips for the Creditor
        - Reduces the Vendor Bill's Total Paid Out & Outstanding Payable (even if paid before Vendor Bill creation)
        - Is shown in the Vendor Bill's BillDetailView Payment History
        - Never leaks into Customer Trip balances or Customer Bill Payment History (and vice versa)
        """
        import json
        from ledger.models import TripAllocation

        t1 = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('10.00'),
            rate_per_ton=Decimal('3000.00'),
            vendor_hire_amount=Decimal('20000.00'),
            date=datetime.date(2026, 12, 1)
        )
        t2 = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('10.00'),
            rate_per_ton=Decimal('3000.00'),
            vendor_hire_amount=Decimal('15000.00'),
            date=datetime.date(2026, 12, 2)
        )

        # Customer bills both trips (without auto-generating vendor bill)
        cust_bill = Bill.objects.create(
            issuer=self.issuer,
            party=self.debtor,
            date=datetime.date(2026, 12, 3),
            bill_type=Bill.TYPE_TRIP,
            category=self.cat_trip_payment,
            gst_rate=0,
            gst_type=Bill.GST_TYPE_NONE,
            auto_generate_creditor_bill=False,
        )
        cust_bill.trips.add(t1, t2)
        cust_bill.sync_to_ledger()

        # Customer pays ₹10,000 towards t1
        cat_trip_pay, _ = TransactionCategory.objects.get_or_create(name='Trip Payment', type='Income')
        cust_pay = FinancialRecord.objects.create(
            date=datetime.date(2026, 12, 4),
            account=self.issuer,
            party=self.debtor,
            category=cat_trip_pay,
            amount=Decimal('10000.00'),
        )
        TripAllocation.objects.create(financial_record=cust_pay, trip=t1, amount=Decimal('10000.00'))

        # Verify get-party-unpaid-trips for creditor lists t1 (20,000) and t2 (15,000)
        api_resp = self.client.get(reverse('get-party-unpaid-trips'), {'party_id': self.creditor.pk})
        self.assertEqual(api_resp.status_code, 200)
        api_trips = {item['id']: item for item in api_resp.json()['trips']}
        self.assertEqual(api_trips[t1.pk]['balance'], 20000.0)
        self.assertEqual(api_trips[t2.pk]['balance'], 15000.0)

        # Record a single Vendor Payment Out of ₹12,000 split across t1 (₹7,000) and t2 (₹5,000)
        # BEFORE creating the Vendor Bill
        resp_pay = self.client.post(reverse('financialrecord-create'), {
            'date': '2026-12-05',
            'record_type': 'Transaction',
            'account': self.issuer.pk,
            'party': self.creditor.pk,
            'category': self.cat_payment_out.pk,
            'amount': '12000.00',
            'payment_distribution': json.dumps([
                {'trip_id': t1.pk, 'payment': '7000.00', 'tds': 0, 'deduction': 0},
                {'trip_id': t2.pk, 'payment': '5000.00', 'tds': 0, 'deduction': 0},
            ]),
        })
        self.assertEqual(resp_pay.status_code, 302)

        # Customer trip & customer bill balances MUST be completely unaffected by vendor payout
        t1.refresh_from_db()
        t2.refresh_from_db()
        cust_bill.refresh_from_db()
        self.assertEqual(t1.amount_received_cached, Decimal('10000.00'))
        self.assertEqual(t2.amount_received_cached, Decimal('0.00'))
        self.assertEqual(cust_bill.amount_received_cached, Decimal('10000.00'))
        self.assertEqual(cust_bill.outstanding_balance_cached, Decimal('50000.00'))

        # Now book Vendor Bill covering t1 + t2 (Total: 35,000)
        resp_vb = self.client.post(
            reverse('vendor-bill-create', kwargs={'party_id': self.creditor.pk}),
            {
                'issuer': self.issuer.pk,
                'date': '2026-12-06',
                'creditor_invoice_number': 'VB-TRIP-PAY-01',
                'gst_rate': '0',
                'gst_type': Bill.GST_TYPE_NONE,
                'use_roundoff': 'on',
                'discount': '0.00',
                'discount_label': 'Discount',
                'trips_data': json.dumps([
                    {'trip_id': t1.pk, 'lr_no': '', 'vendor_hire_amount': '20000.00', 'discount': '0.00'},
                    {'trip_id': t2.pk, 'lr_no': '', 'vendor_hire_amount': '15000.00', 'discount': '0.00'},
                ]),
            }
        )
        self.assertEqual(resp_vb.status_code, 302)

        vendor_bill = Bill.objects.get(creditor_invoice_number='VB-TRIP-PAY-01')
        self.assertEqual(vendor_bill.total_amount_cached, Decimal('35000.00'))
        self.assertEqual(vendor_bill.amount_received_cached, Decimal('12000.00'))
        self.assertEqual(vendor_bill.outstanding_balance_cached, Decimal('23000.00'))
        self.assertEqual(vendor_bill.payment_status_cached, Bill.PAYMENT_STATUS_PARTIAL)

        # Vendor Bill Detail View shows the ₹12,000 multi-trip payout and NOT customer's ₹10,000
        vb_detail = self.client.get(reverse('bill-detail', kwargs={'pk': vendor_bill.pk}))
        self.assertEqual(vb_detail.status_code, 200)
        self.assertEqual(len(vb_detail.context['payments']), 1)
        self.assertEqual(vb_detail.context['payments'][0]['amount'], Decimal('12000.00'))
        self.assertEqual(vb_detail.context['payments'][0]['financial_record'].party, self.creditor)
        self.assertContains(vb_detail, '12,000.00')
        self.assertContains(vb_detail, '23,000.00')

        # Customer Bill Detail View shows ONLY customer's ₹10,000 and NOT vendor's ₹12,000
        cb_detail = self.client.get(reverse('bill-detail', kwargs={'pk': cust_bill.pk}))
        self.assertEqual(len(cb_detail.context['payments']), 1)
        self.assertEqual(cb_detail.context['payments'][0]['amount'], Decimal('10000.00'))
        self.assertEqual(cb_detail.context['payments'][0]['financial_record'].party, self.debtor)

        # Subsequent vendor payout against t2 (₹3,000) refreshes Vendor Bill caches via signals
        vend_pay2 = FinancialRecord.objects.create(
            date=datetime.date(2026, 12, 7),
            account=self.issuer,
            party=self.creditor,
            category=self.cat_payment_out,
            amount=Decimal('3000.00'),
        )
        TripAllocation.objects.create(financial_record=vend_pay2, trip=t2, amount=Decimal('3000.00'))

        vendor_bill.refresh_from_db()
        self.assertEqual(vendor_bill.amount_received_cached, Decimal('15000.00'))
        self.assertEqual(vendor_bill.outstanding_balance_cached, Decimal('20000.00'))


    def test_delete_customer_bill_with_duplicate_vendor_accruals_does_not_crash(self):
        """
        Regression test: Deleting a customer bill whose attached-vehicle trip has
        historical soft-deleted or duplicate Lorry Hire accrual records must not
        raise FinancialRecord.MultipleObjectsReturned, and must leave exactly one
        active customer accrual and one active vendor accrual with accurate balances.
        """
        trip = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('10.00'),
            rate_per_ton=Decimal('2500.00'),
            vendor_hire_amount=Decimal('18000.00'),
            date=timezone.now().date(),
        )
        cust_bill = Bill.objects.create(
            issuer=self.issuer,
            party=self.debtor,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_TRIP,
            category=self.cat_trip_payment,
        )
        cust_bill.trips.add(trip)
        cust_bill.sync_to_ledger()

        # Simulate historical soft-deleted + active duplicate Lorry Hire records on this trip
        FinancialRecord.objects.create(
            associated_trip=trip,
            record_type=FinancialRecord.RECORD_TYPE_INVOICE,
            party=self.creditor,
            date=trip.date,
            category=self.cat_lorry_hire,
            amount=Decimal('18000.00'),
            is_deleted=True,
        )
        FinancialRecord.objects.create(
            associated_trip=trip,
            record_type=FinancialRecord.RECORD_TYPE_INVOICE,
            party=self.creditor,
            date=trip.date,
            category=self.cat_lorry_hire,
            amount=Decimal('18000.00'),
        )

        # Delete customer bill via BillDeleteView (also cascades to linked creditor bill)
        resp = self.client.post(reverse('bill-delete', kwargs={'pk': cust_bill.pk}))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(Bill.objects.filter(pk=cust_bill.pk).exists())

        # Exactly one active customer accrual and one active vendor Lorry Hire accrual remain
        cust_accs = FinancialRecord.objects.filter(
            associated_trip=trip,
            record_type=FinancialRecord.RECORD_TYPE_INVOICE,
            party=self.debtor,
        ).exclude(category=self.cat_lorry_hire)
        vend_accs = FinancialRecord.objects.filter(
            associated_trip=trip,
            record_type=FinancialRecord.RECORD_TYPE_INVOICE,
            party=self.creditor,
            category=self.cat_lorry_hire,
        )
        self.assertEqual(cust_accs.count(), 1)
        self.assertEqual(vend_accs.count(), 1)
        self.assertEqual(vend_accs.first().amount, Decimal('18000.00'))

        self.debtor.refresh_from_db()
        self.creditor.refresh_from_db()
        self.assertEqual(self.debtor.current_balance_cached, trip.total_revenue)
        self.assertEqual(self.creditor.current_balance_cached, Decimal('-18000.00'))

    def test_same_party_as_customer_and_vendor_accrual_and_bill_delete(self):
        """
        Regression test: When trip.party equals trip.vehicle.vendor, customer
        (Trip Payment) and vendor (Lorry Hire) accruals must remain distinct and
        deleting the customer bill must not collide or raise MultipleObjectsReturned.
        """
        trip = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.creditor,
            route=self.route,
            weight=Decimal('10.00'),
            rate_per_ton=Decimal('2500.00'),
            vendor_hire_amount=Decimal('18000.00'),
            date=timezone.now().date(),
        )
        self.assertEqual(
            FinancialRecord.objects.filter(
                associated_trip=trip,
                record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                party=self.creditor,
                category=self.cat_trip_payment,
            ).count(),
            1,
        )
        self.assertEqual(
            FinancialRecord.objects.filter(
                associated_trip=trip,
                record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                party=self.creditor,
                category=self.cat_lorry_hire,
            ).count(),
            1,
        )

        cust_bill = Bill.objects.create(
            issuer=self.issuer,
            party=self.creditor,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_TRIP,
            category=self.cat_trip_payment,
        )
        cust_bill.trips.add(trip)
        cust_bill.sync_to_ledger()

        resp = self.client.post(reverse('bill-delete', kwargs={'pk': cust_bill.pk}))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(Bill.objects.filter(pk=cust_bill.pk).exists())
        self.assertEqual(
            FinancialRecord.objects.filter(
                associated_trip=trip,
                record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                party=self.creditor,
                category=self.cat_trip_payment,
            ).count(),
            1,
        )
        self.assertEqual(
            FinancialRecord.objects.filter(
                associated_trip=trip,
                record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                party=self.creditor,
                category=self.cat_lorry_hire,
            ).count(),
            1,
        )

    def test_vendor_bill_payment_with_tds_and_deductions(self):
        """
        Verify paying a Vendor Bill with Payment Out + TDS + Deductions (Shortage/Charges),
        as well as a non-cash deduction-only vendor bill settlement & edit.
        """
        import json
        from ledger.models import BillAllocation

        trip1 = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('10.00'),
            rate_per_ton=Decimal('1200.00'),
            vendor_hire_amount=Decimal('10000.00'),
            date=datetime.date(2026, 12, 1),
        )
        trip2 = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.debtor,
            route=self.route,
            weight=Decimal('10.00'),
            rate_per_ton=Decimal('1000.00'),
            vendor_hire_amount=Decimal('5000.00'),
            date=datetime.date(2026, 12, 2),
        )

        # Create two standalone Creditor Bills (₹10,000 and ₹5,000)
        for inv_num, trip, amt in [
            ('VB-DED-01', trip1, '10000.00'),
            ('VB-DED-02', trip2, '5000.00'),
        ]:
            resp_vb = self.client.post(
                reverse('vendor-bill-create', kwargs={'party_id': self.creditor.pk}),
                {
                    'issuer': self.issuer.pk,
                    'date': '2026-12-03',
                    'creditor_invoice_number': inv_num,
                    'gst_rate': '0',
                    'gst_type': Bill.GST_TYPE_NONE,
                    'use_roundoff': 'on',
                    'discount': '0.00',
                    'discount_label': 'Discount',
                    'trips_data': json.dumps([
                        {'trip_id': trip.pk, 'lr_no': '', 'vendor_hire_amount': amt, 'discount': '0.00'}
                    ]),
                },
            )
            self.assertEqual(resp_vb.status_code, 302)

        vb1 = Bill.objects.get(creditor_invoice_number='VB-DED-01')
        vb2 = Bill.objects.get(creditor_invoice_number='VB-DED-02')

        # 1. Record Payment Out screen from vb1 shows deductions UI & opens in vendor/invoices mode
        get_pay = self.client.get(
            reverse('financialrecord-create'),
            {'party': self.creditor.pk, 'associated_bill': vb1.pk, 'amount': '10000.00'},
        )
        self.assertEqual(get_pay.status_code, 200)
        self.assertEqual(get_pay.context['initial_mode'], 'vendor')
        self.assertEqual(get_pay.context['initial_subtab'], 'invoices')
        self.assertContains(get_pay, 'inp-bill-shortage')
        self.assertContains(get_pay, 'vendor-direct-deduction')

        # 2. Submit Payment Out (8500) + TDS (1000) + Deductions (500: Shortage 300, Charges 200)
        self.issuer.refresh_from_db()
        issuer_before = self.issuer.current_balance_cached
        resp_pay = self.client.post(reverse('financialrecord-create'), {
            'date': '2026-12-05',
            'record_type': 'Transaction',
            'account': self.issuer.pk,
            'party': self.creditor.pk,
            'category': self.cat_payment_out.pk,
            'amount': '8500.00',
            'deduction_amount': '500.00',
            'deduction_notes': 'Shortage: ₹300, Charges: ₹200',
            'bill_distribution': json.dumps([
                {
                    'bill_id': vb1.pk,
                    'payment': '8500.00',
                    'amount': '8500.00',
                    'tds': '1000.00',
                    'deduction': '500.00',
                    'deduction_notes': 'Shortage: ₹300, Charges: ₹200',
                }
            ]),
        })
        self.assertEqual(resp_pay.status_code, 302)

        vb1.refresh_from_db()
        self.assertEqual(vb1.amount_received_cached, Decimal('10000.00'))
        self.assertEqual(vb1.outstanding_balance_cached, Decimal('0.00'))
        self.assertEqual(vb1.payment_status_cached, Bill.PAYMENT_STATUS_PAID)

        allocs = list(vb1.payment_allocations.select_related('financial_record__category'))
        self.assertEqual(len(allocs), 3)
        by_cat = {a.financial_record.category.name: a for a in allocs}
        self.assertEqual(by_cat['Payment Out'].amount, Decimal('8500.00'))
        self.assertEqual(by_cat['TDS'].amount, Decimal('1000.00'))
        self.assertEqual(by_cat['Deductions'].amount, Decimal('500.00'))
        self.assertIsNone(by_cat['Deductions'].financial_record.account)
        self.assertIn('Shortage: ₹300', by_cat['Deductions'].financial_record.description)

        # Only cash Payment Out decreases bank balance
        self.issuer.refresh_from_db()
        self.assertEqual(self.issuer.current_balance_cached, issuer_before - Decimal('8500.00'))

        # Bill detail displays all 3 settlement components
        vb1_detail = self.client.get(reverse('bill-detail', kwargs={'pk': vb1.pk}))
        self.assertEqual(vb1_detail.status_code, 200)
        self.assertEqual(len(vb1_detail.context['payments']), 3)
        self.assertContains(vb1_detail, '[Deductions]')

        # 3. Non-cash deduction-only settlement on vb2 (0 payment, 600 deduction)
        resp_ded_only = self.client.post(reverse('financialrecord-create'), {
            'date': '2026-12-06',
            'record_type': 'Transaction',
            'account': self.issuer.pk,
            'party': self.creditor.pk,
            'category': self.cat_payment_out.pk,
            'amount': '0.00',
            'deduction_amount': '600.00',
            'bill_distribution': json.dumps([
                {
                    'bill_id': vb2.pk,
                    'payment': '0.00',
                    'amount': '0.00',
                    'tds': '0.00',
                    'deduction': '600.00',
                    'deduction_notes': 'Shortage: ₹600',
                }
            ]),
        })
        self.assertEqual(resp_ded_only.status_code, 302)

        vb2.refresh_from_db()
        self.assertEqual(vb2.amount_received_cached, Decimal('600.00'))
        self.assertEqual(vb2.outstanding_balance_cached, Decimal('4400.00'))
        ded_rec = BillAllocation.objects.get(bill=vb2).financial_record
        self.assertEqual(ded_rec.category.name, 'Deductions')

        # 4. Edit the Deductions record and update allocated bill deduction to 800
        edit_url = reverse('financialrecord-update', kwargs={'pk': ded_rec.pk})
        edit_get = self.client.get(edit_url)
        self.assertEqual(edit_get.status_code, 200)
        initial_bdist = json.loads(edit_get.context['form'].initial['bill_distribution'])
        self.assertEqual(initial_bdist[0]['shortage'], 600.0)

        edit_post = self.client.post(edit_url, {
            'date': '2026-12-06',
            'record_type': 'Transaction',
            'party': self.creditor.pk,
            'category': ded_rec.category_id,
            'amount': '800.00',
            'bill_distribution': json.dumps([
                {'bill_id': vb2.pk, 'payment': '0.00', 'amount': '0.00', 'tds': '0.00', 'deduction': '800.00'}
            ]),
        })
        self.assertEqual(edit_post.status_code, 302)
        vb2.refresh_from_db()
        self.assertEqual(vb2.amount_received_cached, Decimal('800.00'))
        self.assertEqual(vb2.outstanding_balance_cached, Decimal('4200.00'))


