"""
Unit and integration tests for Toll Ledger System.
Tests initial starting balance, lumpsum recharges from Company Accounts,
vehicle toll consumption, balance integrity, and double-counting prevention.
"""
from decimal import Decimal
from django.test import TestCase, Client
from django.contrib.auth.models import User, Permission
from django.urls import reverse
from django.utils import timezone

from ledger.models import (
    TollAccount, TollRecharge, TollEntry, CompanyAccount,
    FinancialRecord, TransactionCategory
)
from fleet.models import Vehicle


class TollLedgerSystemTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(
            username='admin_toll',
            email='admin@test.com',
            password='password123'
        )
        self.client = Client()
        self.client.force_login(self.user)

        # 1. Company Account (Bank)
        self.company_account = CompanyAccount.objects.create(
            name='Test Firm HDFC Bank',
            opening_balance=Decimal('100000.00')
        )
        self.company_account.refresh_balance()

        # 2. Vehicle
        self.vehicle_1 = Vehicle.objects.create(
            registration_plate='HR-55-1234',
            make_model='Tata Signa',
            status=Vehicle.STATUS_ACTIVE,
            company_account=self.company_account
        )
        self.vehicle_2 = Vehicle.objects.create(
            registration_plate='DL-01-9999',
            make_model='Ashok Leyland',
            status=Vehicle.STATUS_ACTIVE,
            company_account=self.company_account
        )

        # 3. Toll Account with Initial Starting Balance
        self.toll_account = TollAccount.objects.create(
            name='Primary FASTag Wallet',
            provider='ICICI Bank FASTag',
            account_number='FASTAG-1001',
            opening_balance=Decimal('15000.00'),
            opening_balance_date=timezone.now().date(),
            is_default=True
        )

    def test_toll_account_initial_starting_balance(self):
        """Verify that opening_balance establishes the starting cached balance"""
        self.assertEqual(self.toll_account.current_balance_cached, Decimal('15000.00'))
        self.assertEqual(self.toll_account.total_recharged, Decimal('0.00'))
        self.assertEqual(self.toll_account.total_spent, Decimal('0.00'))

    def test_toll_recharge_reduces_company_account_and_increases_toll_balance(self):
        """
        Verify that adding lumpsum money from a Company Account:
        1. Reduces Company Account bank balance.
        2. Creates an associated FinancialRecord with category 'Toll Recharge'.
        3. Increases Toll Account balance.
        """
        recharge = TollRecharge.objects.create(
            toll_account=self.toll_account,
            company_account=self.company_account,
            date=timezone.now().date(),
            amount=Decimal('40000.00'),
            payment_mode=TollRecharge.MODE_BANK_TRANSFER,
            reference_number='UTR987654321',
            created_by=self.user
        )

        # Refresh instances from DB
        self.toll_account.refresh_from_db()
        self.company_account.refresh_from_db()

        # 1. Toll balance: 15,000 opening + 40,000 top-up = 55,000
        self.assertEqual(self.toll_account.current_balance_cached, Decimal('55000.00'))

        # 2. Company balance: 100,000 opening - 40,000 recharge = 60,000
        self.assertEqual(self.company_account.current_balance_cached, Decimal('60000.00'))

        # 3. Check FinancialRecord creation
        fin_rec = FinancialRecord.objects.filter(associated_toll_recharge=recharge).first()
        self.assertIsNotNone(fin_rec)
        self.assertEqual(fin_rec.amount, Decimal('40000.00'))
        self.assertEqual(fin_rec.account, self.company_account)
        self.assertEqual(fin_rec.category.name, 'Toll Recharge')
        self.assertEqual(fin_rec.category.type, TransactionCategory.TYPE_EXPENSE)

    def test_toll_recharge_deletion_restores_company_balance(self):
        """Deleting a recharge must restore the Company Account and Toll balance"""
        recharge = TollRecharge.objects.create(
            toll_account=self.toll_account,
            company_account=self.company_account,
            date=timezone.now().date(),
            amount=Decimal('25000.00'),
            created_by=self.user
        )
        self.company_account.refresh_from_db()
        self.toll_account.refresh_from_db()
        self.assertEqual(self.company_account.current_balance_cached, Decimal('75000.00'))
        self.assertEqual(self.toll_account.current_balance_cached, Decimal('40000.00'))

        # Delete recharge
        recharge.delete()

        self.company_account.refresh_from_db()
        self.toll_account.refresh_from_db()
        self.assertEqual(self.company_account.current_balance_cached, Decimal('100000.00'))
        self.assertEqual(self.toll_account.current_balance_cached, Decimal('15000.00'))
        self.assertFalse(FinancialRecord.objects.filter(associated_toll_recharge_id=recharge.pk).exists())

    def test_toll_entry_deducts_strictly_from_toll_balance_not_company_account(self):
        """
        CRITICAL BUSINESS LOGIC:
        Recording a vehicle toll expense MUST deduct from Toll balance,
        and MUST NOT deduct from Company Account again!
        """
        # 1. Fund the toll account with 40,000 from company account
        TollRecharge.objects.create(
            toll_account=self.toll_account,
            company_account=self.company_account,
            date=timezone.now().date(),
            amount=Decimal('40000.00'),
            created_by=self.user
        )
        self.company_account.refresh_from_db()
        self.toll_account.refresh_from_db()
        self.assertEqual(self.toll_account.current_balance_cached, Decimal('55000.00'))
        self.assertEqual(self.company_account.current_balance_cached, Decimal('60000.00'))

        company_fin_rec_count = FinancialRecord.objects.filter(account=self.company_account).count()

        # 2. Record Toll Entry of 450 for Vehicle 1
        toll_entry = TollEntry.objects.create(
            toll_account=self.toll_account,
            vehicle=self.vehicle_1,
            date=timezone.now().date(),
            amount=Decimal('450.00'),
            toll_plaza='Kherki Daula Toll Plaza',
            transaction_reference='SLIP-001',
            created_by=self.user
        )

        self.toll_account.refresh_from_db()
        self.company_account.refresh_from_db()

        # Toll balance is reduced from 55,000 to 54,550
        self.assertEqual(self.toll_account.current_balance_cached, Decimal('54550.00'))
        self.assertEqual(self.toll_account.total_spent, Decimal('450.00'))

        # COMPANY ACCOUNT IS STRICTLY UNTOUCHED!
        self.assertEqual(self.company_account.current_balance_cached, Decimal('60000.00'))
        # No extra FinancialRecord was created
        self.assertEqual(FinancialRecord.objects.filter(account=self.company_account).count(), company_fin_rec_count)

    def test_toll_entry_deletion_restores_toll_balance(self):
        """Deleting a toll entry restores the Toll balance"""
        toll_entry = TollEntry.objects.create(
            toll_account=self.toll_account,
            vehicle=self.vehicle_1,
            date=timezone.now().date(),
            amount=Decimal('800.00'),
            created_by=self.user
        )
        self.toll_account.refresh_from_db()
        self.assertEqual(self.toll_account.current_balance_cached, Decimal('14200.00'))

        toll_entry.delete()
        self.toll_account.refresh_from_db()
        self.assertEqual(self.toll_account.current_balance_cached, Decimal('15000.00'))

    def test_toll_bulk_entry_view(self):
        """Test bulk adding multiple vehicle toll entries via the web view"""
        url = reverse('toll-entry-bulk-create')
        data = {
            'toll_account': self.toll_account.pk,
            'date[]': [timezone.now().date().isoformat(), timezone.now().date().isoformat()],
            'vehicle[]': [self.vehicle_1.pk, self.vehicle_2.pk],
            'amount[]': ['350.00', '650.00'],
            'toll_plaza[]': ['Plaza A', 'Plaza B'],
            'reference[]': ['REF1', 'REF2'],
            'description[]': ['Trip 1 toll', 'Trip 2 toll'],
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)

        self.toll_account.refresh_from_db()
        # 15,000 - 350 - 650 = 14,000
        self.assertEqual(self.toll_account.current_balance_cached, Decimal('14000.00'))
        self.assertEqual(TollEntry.objects.filter(toll_account=self.toll_account).count(), 2)

    def test_toll_ledger_view_and_filtering(self):
        """Test accessing Toll Ledger dashboard and vehicle filtering"""
        # Create a toll entry for vehicle 1
        TollEntry.objects.create(
            toll_account=self.toll_account,
            vehicle=self.vehicle_1,
            date=timezone.now().date(),
            amount=Decimal('500.00'),
            toll_plaza='Main Plaza',
            created_by=self.user
        )

        # 1. Main ledger view
        url = reverse('toll-ledger')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Primary FASTag Wallet')
        self.assertContains(response, 'HR-55-1234')
        self.assertContains(response, '500.00')

        # 2. Filter by vehicle 1
        url_filtered = f"{reverse('toll-ledger')}?vehicle={self.vehicle_1.pk}"
        resp_filtered = self.client.get(url_filtered)
        self.assertEqual(resp_filtered.status_code, 200)
        self.assertContains(resp_filtered, 'HR-55-1234')

        # 3. Print statement view
        statement_url = f"{reverse('toll-statement-print')}?account={self.toll_account.pk}"
        resp_stmt = self.client.get(statement_url)
        self.assertEqual(resp_stmt.status_code, 200)
        self.assertContains(resp_stmt, 'TOLL & FASTAG LEDGER STATEMENT')

    def test_vehicle_detail_shows_toll_expenses(self):
        """Test that vehicle detail page displays toll expenses and recent charges"""
        TollEntry.objects.create(
            toll_account=self.toll_account,
            vehicle=self.vehicle_1,
            date=timezone.now().date(),
            amount=Decimal('720.00'),
            toll_plaza='Panipat Toll',
            created_by=self.user
        )

        veh_url = reverse('vehicle-detail', kwargs={'pk': self.vehicle_1.pk})
        response = self.client.get(veh_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Toll Expenses')
        self.assertContains(response, 'Panipat Toll')
        self.assertContains(response, '720.00')

    def test_toll_ledger_combined_view_multiple_accounts(self):
        """
        Verify that toll ledger view shows a combined view of all toll accounts:
        1. Default view shows transactions and consolidated balances across all accounts.
        2. Filter by specific account shows only that account.
        3. Filter by vehicle in combined view shows entries for that vehicle across all accounts.
        """
        # Create second Toll Account
        second_account = TollAccount.objects.create(
            name='Secondary IDFC Wallet',
            provider='IDFC Bank FASTag',
            account_number='FASTAG-2002',
            opening_balance=Decimal('25000.00'),
            opening_balance_date=timezone.now().date(),
            is_default=False
        )

        # Recharge account 1: 10,000
        TollRecharge.objects.create(
            toll_account=self.toll_account,
            company_account=self.company_account,
            date=timezone.now().date(),
            amount=Decimal('10000.00'),
            payment_mode=TollRecharge.MODE_BANK_TRANSFER,
            created_by=self.user
        )

        # Recharge account 2: 5,000
        TollRecharge.objects.create(
            toll_account=second_account,
            company_account=self.company_account,
            date=timezone.now().date(),
            amount=Decimal('5000.00'),
            payment_mode=TollRecharge.MODE_BANK_TRANSFER,
            created_by=self.user
        )

        # Toll Entry on account 1 for vehicle 1: 800
        TollEntry.objects.create(
            toll_account=self.toll_account,
            vehicle=self.vehicle_1,
            date=timezone.now().date(),
            amount=Decimal('800.00'),
            toll_plaza='Kherki Daula',
            created_by=self.user
        )

        # Toll Entry on account 2 for vehicle 1: 450
        TollEntry.objects.create(
            toll_account=second_account,
            vehicle=self.vehicle_1,
            date=timezone.now().date(),
            amount=Decimal('450.00'),
            toll_plaza='Manesar Plaza',
            created_by=self.user
        )

        # Toll Entry on account 2 for vehicle 2: 1,200
        TollEntry.objects.create(
            toll_account=second_account,
            vehicle=self.vehicle_2,
            date=timezone.now().date(),
            amount=Decimal('1200.00'),
            toll_plaza='Shahjahanpur Plaza',
            created_by=self.user
        )

        self.toll_account.refresh_from_db()
        second_account.refresh_from_db()

        # Account 1 balance: 15,000 + 10,000 - 800 = 24,200
        self.assertEqual(self.toll_account.current_balance_cached, Decimal('24200.00'))
        # Account 2 balance: 25,000 + 5,000 - 450 - 1,200 = 28,350
        self.assertEqual(second_account.current_balance_cached, Decimal('28350.00'))
        # Combined balance: 24,200 + 28,350 = 52,550

        # 1. Access toll ledger without 'account' param -> Combined View
        url = reverse('toll-ledger')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['is_combined'])
        self.assertEqual(response.context['current_balance'], Decimal('52550.00'))
        self.assertEqual(response.context['initial_starting_balance'], Decimal('40000.00'))
        self.assertContains(response, 'All Toll & FASTag Accounts')
        self.assertContains(response, 'Combined General View')
        self.assertContains(response, 'Primary FASTag Wallet')
        self.assertContains(response, 'Secondary IDFC Wallet')
        self.assertContains(response, 'Kherki Daula')
        self.assertContains(response, 'Manesar Plaza')
        self.assertContains(response, 'Shahjahanpur Plaza')

        # 2. Filter to single account 1 -> Single Account View
        url_acc1 = f"{reverse('toll-ledger')}?account={self.toll_account.pk}"
        resp_acc1 = self.client.get(url_acc1)
        self.assertEqual(resp_acc1.status_code, 200)
        self.assertFalse(resp_acc1.context['is_combined'])
        self.assertEqual(resp_acc1.context['current_balance'], Decimal('24200.00'))
        self.assertContains(resp_acc1, 'Kherki Daula')
        self.assertNotContains(resp_acc1, 'Manesar Plaza')
        self.assertNotContains(resp_acc1, 'Shahjahanpur Plaza')

        # 3. Filter to vehicle 1 in combined view -> shows vehicle 1 entries across BOTH accounts
        url_veh1 = f"{reverse('toll-ledger')}?vehicle={self.vehicle_1.pk}"
        resp_veh1 = self.client.get(url_veh1)
        self.assertEqual(resp_veh1.status_code, 200)
        self.assertTrue(resp_veh1.context['is_combined'])
        self.assertContains(resp_veh1, 'Kherki Daula')
        self.assertContains(resp_veh1, 'Manesar Plaza')
        self.assertNotContains(resp_veh1, 'Shahjahanpur Plaza')

        # 4. Statement print view in combined mode
        stmt_url = reverse('toll-statement-print')
        resp_stmt = self.client.get(stmt_url)
        self.assertEqual(resp_stmt.status_code, 200)
        self.assertTrue(resp_stmt.context['is_combined'])
        self.assertContains(resp_stmt, 'All Toll & FASTag Accounts (Combined View)')
        self.assertContains(resp_stmt, 'Primary FASTag Wallet')
        self.assertContains(resp_stmt, 'Secondary IDFC Wallet')

    def test_toll_account_delete_view_blocks_non_empty_account(self):
        """POST to TollAccountDeleteView must block deleting an account that has entries or recharges."""
        TollEntry.objects.create(
            toll_account=self.toll_account,
            vehicle=self.vehicle_1,
            date=timezone.now().date(),
            amount=Decimal('200.00'),
            created_by=self.user,
        )
        del_url = reverse('toll-account-delete', kwargs={'pk': self.toll_account.pk})
        resp = self.client.post(del_url)
        self.assertRedirects(resp, reverse('toll-ledger'))
        self.assertTrue(TollAccount.objects.filter(pk=self.toll_account.pk).exists())
        self.assertEqual(TollEntry.objects.filter(toll_account=self.toll_account).count(), 1)

        # Empty account CAN be deleted
        empty_acc = TollAccount.objects.create(name='Empty Wallet', opening_balance=Decimal('0.00'), is_default=False)
        resp_empty = self.client.post(reverse('toll-account-delete', kwargs={'pk': empty_acc.pk}))
        self.assertRedirects(resp_empty, reverse('toll-ledger'))
        self.assertFalse(TollAccount.objects.filter(pk=empty_acc.pk).exists())

    def test_toll_account_form_initial_funding_no_double_count(self):
        """Creating a TollAccount funded from a CompanyAccount must not double-count opening balance."""
        from ledger.models import FinancialVoucher
        resp = self.client.post(reverse('toll-account-create'), {
            'name': 'Funded Wallet',
            'provider': 'IDFC',
            'opening_balance': '10000.00',
            'opening_balance_date': timezone.now().date().isoformat(),
            'is_default': False,
            'deduct_from_company_account': self.company_account.pk,
        })
        self.assertRedirects(resp, reverse('toll-ledger'))

        wallet = TollAccount.objects.get(name='Funded Wallet')
        self.company_account.refresh_from_db()
        self.assertEqual(wallet.opening_balance, Decimal('0.00'))
        self.assertEqual(wallet.current_balance_cached, Decimal('10000.00'))
        self.assertEqual(self.company_account.current_balance_cached, Decimal('90000.00'))
        self.assertEqual(wallet.recharges.count(), 1)
        recharge = wallet.recharges.first()
        fin_rec = FinancialRecord.objects.get(associated_toll_recharge=recharge)
        self.assertIsNotNone(fin_rec.voucher)
        self.assertEqual(fin_rec.voucher.voucher_type, FinancialVoucher.VOUCHER_TYPE_TOLL_RECHARGE)

    def test_toll_entry_form_older_trip_and_nullable_vehicle(self):
        """TollEntryForm accepts trips older than the latest 50, and views handle vehicle=None."""
        from trips.models import Trip
        from ledger.models import Party
        from datetime import timedelta

        party = Party.objects.create(name='Old Trip Party', party_type=Party.TYPE_DEBTOR)
        base_date = timezone.now().date() - timedelta(days=200)
        old_trip = Trip.objects.create(
            vehicle=self.vehicle_1,
            party=party,
            date=base_date,
            revenue_type=Trip.REVENUE_FIXED,
            rate_per_ton=Decimal('10000.00'),
        )
        # Create 55 newer trips so old_trip falls outside latest 50
        Trip.objects.bulk_create([
            Trip(
                vehicle=self.vehicle_1,
                party=party,
                date=base_date + timedelta(days=i + 1),
                revenue_type=Trip.REVENUE_FIXED,
                rate_per_ton=Decimal('1000.00'),
                trip_number=f'BULK-OLD-{i}',
            )
            for i in range(55)
        ])

        # Create entry linked to old_trip via POST
        create_resp = self.client.post(reverse('toll-entry-create'), {
            'toll_account': self.toll_account.pk,
            'vehicle': self.vehicle_1.pk,
            'date': base_date.isoformat(),
            'amount': '425.00',
            'toll_plaza': 'Old Trip Plaza',
            'associated_trip': old_trip.pk,
        })
        self.assertRedirects(create_resp, reverse('toll-ledger'))
        entry = TollEntry.objects.get(toll_plaza='Old Trip Plaza')
        self.assertEqual(entry.associated_trip, old_trip)

        # Edit existing entry still validates old_trip
        update_resp = self.client.post(reverse('toll-entry-update', kwargs={'pk': entry.pk}), {
            'toll_account': self.toll_account.pk,
            'vehicle': self.vehicle_1.pk,
            'date': base_date.isoformat(),
            'amount': '450.00',
            'toll_plaza': 'Old Trip Plaza',
            'associated_trip': old_trip.pk,
        })
        self.assertRedirects(update_resp, reverse('toll-ledger'))
        entry.refresh_from_db()
        self.assertEqual(entry.amount, Decimal('450.00'))

        # Create & delete entry with vehicle=None (no AttributeError crash)
        no_veh_resp = self.client.post(reverse('toll-entry-create'), {
            'toll_account': self.toll_account.pk,
            'vehicle': '',
            'date': timezone.now().date().isoformat(),
            'amount': '120.00',
            'toll_plaza': 'General Tag Fee',
        })
        self.assertRedirects(no_veh_resp, reverse('toll-ledger'))
        fee_entry = TollEntry.objects.get(toll_plaza='General Tag Fee')
        self.assertIsNone(fee_entry.vehicle)

        del_resp = self.client.post(reverse('toll-entry-delete', kwargs={'pk': fee_entry.pk}))
        self.assertRedirects(del_resp, reverse('toll-ledger'))
        self.assertFalse(TollEntry.objects.filter(pk=fee_entry.pk).exists())

    def test_toll_recharge_voucher_sync_delete_and_finance_guard(self):
        """
        Updating/deleting TollRecharge keeps FinancialVoucher synced, prevents orphaned restore,
        and Finance Ledger blocks direct edit/delete of toll-linked FinancialRecords.
        """
        from ledger.models import FinancialVoucher
        recharge = TollRecharge.objects.create(
            toll_account=self.toll_account,
            company_account=self.company_account,
            date=timezone.now().date(),
            amount=Decimal('20000.00'),
            created_by=self.user,
        )
        fin_rec = FinancialRecord.objects.get(associated_toll_recharge=recharge)
        voucher = fin_rec.voucher
        self.assertIsNotNone(voucher)

        # Direct edit/delete from Finance Ledger redirects safely to Toll module
        edit_guard = self.client.get(reverse('financialrecord-update', kwargs={'pk': fin_rec.pk}))
        self.assertRedirects(edit_guard, reverse('toll-recharge-update', kwargs={'pk': recharge.pk}))
        del_guard = self.client.get(reverse('financialrecord-delete', kwargs={'pk': fin_rec.pk}))
        self.assertRedirects(del_guard, reverse('toll-ledger'))

        # Update via TollRechargeUpdateView updates voucher totals & audit_log
        upd_resp = self.client.post(reverse('toll-recharge-update', kwargs={'pk': recharge.pk}), {
            'toll_account': self.toll_account.pk,
            'company_account': self.company_account.pk,
            'date': timezone.now().date().isoformat(),
            'amount': '25000.00',
            'payment_mode': TollRecharge.MODE_UPI,
            'reference_number': 'UPD-UTR-1',
        })
        self.assertRedirects(upd_resp, reverse('toll-ledger'))
        voucher.refresh_from_db()
        self.assertEqual(voucher.total_payment_amount, Decimal('25000.00'))
        self.assertEqual(voucher.total_settled_amount, Decimal('25000.00'))
        self.assertTrue(any(e.get('action') == 'altered' for e in voucher.audit_log))

        # Delete via TollRechargeDeleteView soft-deletes record & marks voucher deleted
        del_resp = self.client.post(reverse('toll-recharge-delete', kwargs={'pk': recharge.pk}))
        self.assertRedirects(del_resp, reverse('toll-ledger'))
        voucher.refresh_from_db()
        self.assertEqual(voucher.verification_status, FinancialVoucher.STATUS_DELETED)
        self.assertEqual(voucher.total_payment_amount, Decimal('0.00'))
        self.company_account.refresh_from_db()
        self.assertEqual(self.company_account.current_balance_cached, Decimal('100000.00'))

        # Attempting to restore orphaned toll voucher in Review is blocked
        restore_resp = self.client.post(reverse('restore-financial-entry', kwargs={'pk': voucher.pk}))
        self.assertRedirects(restore_resp, reverse('financial-entry-review'))
        voucher.refresh_from_db()
        self.assertEqual(voucher.verification_status, FinancialVoucher.STATUS_DELETED)

    def test_toll_ledger_filtered_running_balance_and_bulk_error_preservation(self):
        """
        Filtered search/type disables misleading running balance;
        bulk entry errors preserve submitted rows; global_resync refreshes toll balances.
        """
        TollEntry.objects.create(
            toll_account=self.toll_account,
            vehicle=self.vehicle_1,
            date=timezone.now().date(),
            amount=Decimal('300.00'),
            toll_plaza='Filtered Plaza',
            created_by=self.user,
        )
        resp_search = self.client.get(reverse('toll-ledger'), {'search': 'Filtered Plaza'})
        self.assertEqual(resp_search.status_code, 200)
        self.assertFalse(resp_search.context['show_running_balance'])
        self.assertContains(resp_search, 'Filtered Net:')

        # Bulk entry error preserves posted rows
        bulk_resp = self.client.post(reverse('toll-entry-bulk-create'), {
            'toll_account': self.toll_account.pk,
            'date[]': [timezone.now().date().isoformat(), 'invalid-date'],
            'time[]': ['', ''],
            'vehicle[]': [str(self.vehicle_1.pk), str(self.vehicle_2.pk)],
            'amount[]': ['150.00', '250.00'],
            'toll_plaza[]': ['Valid Row Plaza', 'Bad Date Plaza'],
            'reference[]': ['R1', 'R2'],
            'description[]': ['', ''],
        })
        self.assertEqual(bulk_resp.status_code, 200)
        self.assertEqual(len(bulk_resp.context['submitted_rows']), 2)
        self.assertEqual(bulk_resp.context['submitted_rows'][0]['toll_plaza'], 'Valid Row Plaza')

        # Global resync refreshes corrupted toll wallet balance
        TollAccount.objects.filter(pk=self.toll_account.pk).update(current_balance_cached=Decimal('999999.00'))
        self.client.get(reverse('global-resync'))
        self.toll_account.refresh_from_db()
        self.assertEqual(self.toll_account.current_balance_cached, Decimal('14700.00'))

    def test_toll_receipt_proxy_and_driver_blocking(self):
        """Receipt proxy serves files only to authorized non-driver users; ledger avoids .url in loop."""
        from django.core.files.uploadedfile import SimpleUploadedFile
        from drivers.models import Driver
        from datetime import date

        receipt = SimpleUploadedFile('toll_slip.txt', b'receipt-bytes', content_type='text/plain')
        entry = TollEntry.objects.create(
            toll_account=self.toll_account,
            vehicle=self.vehicle_1,
            date=timezone.now().date(),
            amount=Decimal('210.00'),
            toll_plaza='Proxy Plaza',
            receipt_document=receipt,
            created_by=self.user,
        )

        # Ledger uses proxy URL
        ledger_resp = self.client.get(reverse('toll-ledger'))
        proxy_url = reverse('toll-entry-receipt', kwargs={'pk': entry.pk})
        self.assertContains(ledger_resp, proxy_url)

        # Proxy serves download cleanly
        dl_resp = self.client.get(f"{proxy_url}?download=1")
        self.assertEqual(dl_resp.status_code, 200)

        # Driver user blocked from all toll views even if granted permission
        driver_user = User.objects.create_user(username='drv_toll', password='password123')
        Driver.objects.create(
            user=driver_user,
            employee_id='DRV-T1',
            license_number='DL-T1',
            phone_number='9999999999',
            address='Test',
            joined_date=date(2026, 1, 1),
        )
        perm = Permission.objects.get(codename='view_tollaccount')
        driver_user.user_permissions.add(perm)
        self.client.force_login(driver_user)
        self.assertRedirects(self.client.get(reverse('toll-ledger')), reverse('trip-list'))
        self.assertRedirects(self.client.get(proxy_url), reverse('trip-list'))
        entry.delete()
