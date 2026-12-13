import json
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fleet.models import Vehicle
from ledger.models import (
    Bill,
    BillTrip,
    CompanyAccount,
    FinancialRecord,
    Party,
    TransactionCategory,
)
from ledger.services import BalanceService
from ledger.signals import deferred_ledger_refresh
from trips.models import Route, Trip


class LedgerPerformanceOptimizationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(
            username='perf_admin',
            email='perf@example.com',
            password='password123',
        )
        self.client = Client()
        self.client.force_login(self.user)

        self.account = CompanyAccount.objects.create(
            name='Perf Transport Co',
            opening_balance=Decimal('10000.00'),
        )
        self.party = Party.objects.create(
            name='Perf Client Ltd',
            party_type=Party.TYPE_DEBTOR,
            opening_balance=Decimal('0.00'),
        )
        self.cat_trip, _ = TransactionCategory.objects.get_or_create(
            name='Trip Payment',
            defaults={'type': TransactionCategory.TYPE_INCOME},
        )
        self.cat_inv, _ = TransactionCategory.objects.get_or_create(
            name='Invoice Payment',
            defaults={'type': TransactionCategory.TYPE_INCOME},
        )
        self.vehicle = Vehicle.objects.create(registration_plate='MH12PERF1')
        self.route = Route.objects.create(
            pickup_location='Pune',
            delivery_location='Mumbai',
            default_rate=Decimal('1000.00'),
        )

    def _create_trip(self, weight=Decimal('10.00')):
        return Trip.objects.create(
            date=timezone.now().date(),
            vehicle=self.vehicle,
            route=self.route,
            party=self.party,
            weight=weight,
            rate_per_ton=Decimal('1000.00'),
            gst_type_snapshot=Bill.GST_TYPE_NONE,
            created_by=self.user,
        )

    def test_bill_list_view_avoids_n_plus_one_and_annotates_trips_count(self):
        def create_bill_with_trips(num_trips):
            bill = Bill.objects.create(
                issuer=self.account,
                party=self.party,
                date=timezone.now().date(),
                bill_type=Bill.TYPE_TRIP,
            )
            for _ in range(num_trips):
                BillTrip.objects.create(bill=bill, trip=self._create_trip())
            bill.refresh_from_db()
            return bill

        # Warm up ActiveUserMiddleware last_seen update so subsequent queries are deterministic
        self.client.get(reverse('bill-list'))

        b1 = create_bill_with_trips(2)
        with CaptureQueriesContext(connection) as ctx_small:
            resp_small = self.client.get(reverse('bill-list'))
        self.assertEqual(resp_small.status_code, 200)

        bills = [b1] + [create_bill_with_trips(idx + 1) for idx in range(2, 6)]
        with CaptureQueriesContext(connection) as ctx_large:
            resp_large = self.client.get(reverse('bill-list'))

        self.assertEqual(resp_large.status_code, 200)
        self.assertEqual(len(ctx_small), len(ctx_large))
        self.assertLessEqual(len(ctx_large), 12)

        page_bills = list(resp_large.context['bills'])
        self.assertEqual(len(page_bills), 5)
        counts_by_id = {b.id: b.trips_count for b in page_bills}
        for b in bills:
            self.assertEqual(counts_by_id[b.id], b.trips.count())

    def test_get_party_bills_unpaid_only_filters_paid_and_keeps_included(self):
        paid_bill = Bill.objects.create(
            issuer=self.account,
            party=self.party,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_STANDARD,
            amount_override=Decimal('5000.00'),
            use_roundoff=False,
        )
        rec = FinancialRecord.objects.create(
            date=timezone.now().date(),
            account=self.account,
            party=self.party,
            category=self.cat_inv,
            amount=Decimal('5000.00'),
            associated_bill=paid_bill,
        )
        unpaid_bill = Bill.objects.create(
            issuer=self.account,
            party=self.party,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_STANDARD,
            amount_override=Decimal('7500.00'),
            use_roundoff=False,
        )

        # unpaid_only=true skips paid_bill at SQL level
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(
                f"{reverse('get-party-bills')}?party_id={self.party.id}&unpaid_only=true"
            )
        self.assertEqual(resp.status_code, 200)
        self.assertLessEqual(len(ctx), 5)
        self.assertEqual(resp.status_code, 200)
        ids = [b['id'] for b in resp.json()['bills']]
        self.assertEqual(ids, [unpaid_bill.id])

        # When editing the payment on paid_bill, record_id brings paid_bill back with adjusted balance
        resp_edit = self.client.get(
            f"{reverse('get-party-bills')}?party_id={self.party.id}&unpaid_only=true&record_id={rec.id}"
        )
        self.assertEqual(resp_edit.status_code, 200)
        bills_by_id = {b['id']: b for b in resp_edit.json()['bills']}
        self.assertIn(paid_bill.id, bills_by_id)
        self.assertIn(unpaid_bill.id, bills_by_id)
        self.assertEqual(bills_by_id[paid_bill.id]['outstanding'], 5000.0)

    def test_deferred_ledger_refresh_batches_party_and_account_updates(self):
        trips = [self._create_trip() for _ in range(4)]
        dist = [
            {
                'trip_id': t.id,
                'payment': 2000,
                'tds': 100,
                'deduction': 50,
            }
            for t in trips
        ]

        with patch.object(
            BalanceService,
            'refresh_party_balance',
            wraps=BalanceService.refresh_party_balance,
        ) as mock_party_refresh, patch.object(
            BalanceService,
            'refresh_account_balance',
            wraps=BalanceService.refresh_account_balance,
        ) as mock_acct_refresh:
            resp = self.client.post(
                reverse('financialrecord-create'),
                data={
                    'date': timezone.now().date().isoformat(),
                    'record_type': FinancialRecord.RECORD_TYPE_TRANSACTION,
                    'account': self.account.id,
                    'party': self.party.id,
                    'category': self.cat_trip.id,
                    'amount': '8000.00',
                    'tds_amount': '400.00',
                    'deduction_amount': '200.00',
                    'payment_distribution': json.dumps(dist),
                },
            )
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(mock_party_refresh.call_count, 1)
            self.assertEqual(mock_acct_refresh.call_count, 1)

        self.party.refresh_from_db()
        self.account.refresh_from_db()
        # 4 trips * 10,000 = 40,000; settled 8,000 + 400 + 200 = 8,600 => 31,400 due
        self.assertEqual(self.party.current_balance_cached, Decimal('31400.00'))
        self.assertEqual(self.account.current_balance_cached, Decimal('18000.00'))
        for t in trips:
            t.refresh_from_db()
            self.assertEqual(t.amount_received_cached, Decimal('2150.00'))
            self.assertEqual(t.outstanding_balance_cached, Decimal('7850.00'))

    def test_deferred_ledger_refresh_clears_state_on_exception(self):
        with self.assertRaises(RuntimeError):
            with deferred_ledger_refresh():
                FinancialRecord.objects.create(
                    date=timezone.now().date(),
                    account=self.account,
                    party=self.party,
                    category=self.cat_trip,
                    amount=Decimal('100.00'),
                )
                raise RuntimeError('boom')

        # Subsequent saves outside context should work normally without leaking state
        with patch.object(
            BalanceService,
            'refresh_party_balance',
            wraps=BalanceService.refresh_party_balance,
        ) as mock_party_refresh:
            FinancialRecord.objects.create(
                date=timezone.now().date(),
                account=self.account,
                party=self.party,
                category=self.cat_trip,
                amount=Decimal('250.00'),
            )
            self.assertEqual(mock_party_refresh.call_count, 1)

    def test_financial_record_update_batches_refresh_and_updates_caches(self):
        b1 = Bill.objects.create(
            issuer=self.account,
            party=self.party,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_STANDARD,
            amount_override=Decimal('4000.00'),
            use_roundoff=False,
        )
        b2 = Bill.objects.create(
            issuer=self.account,
            party=self.party,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_STANDARD,
            amount_override=Decimal('6000.00'),
            use_roundoff=False,
        )
        resp_create = self.client.post(
            reverse('financialrecord-create'),
            data={
                'date': timezone.now().date().isoformat(),
                'record_type': FinancialRecord.RECORD_TYPE_TRANSACTION,
                'account': self.account.id,
                'party': self.party.id,
                'category': self.cat_inv.id,
                'amount': '3000.00',
                'bill_distribution': json.dumps([
                    {'bill_id': b1.id, 'amount': 2000},
                    {'bill_id': b2.id, 'amount': 1000},
                ]),
            },
        )
        self.assertEqual(resp_create.status_code, 302)
        rec = FinancialRecord.objects.order_by('-id').first()

        with patch.object(
            BalanceService,
            'refresh_party_balance',
            wraps=BalanceService.refresh_party_balance,
        ) as mock_party_refresh, patch.object(
            BalanceService,
            'refresh_account_balance',
            wraps=BalanceService.refresh_account_balance,
        ) as mock_acct_refresh:
            resp_update = self.client.post(
                reverse('financialrecord-update', kwargs={'pk': rec.pk}),
                data={
                    'date': timezone.now().date().isoformat(),
                    'record_type': FinancialRecord.RECORD_TYPE_TRANSACTION,
                    'account': self.account.id,
                    'party': self.party.id,
                    'category': self.cat_inv.id,
                    'amount': '5000.00',
                    'bill_distribution': json.dumps([
                        {'bill_id': b1.id, 'payment': 4000},
                        {'bill_id': b2.id, 'payment': 1000},
                    ]),
                },
            )
            self.assertEqual(resp_update.status_code, 302)
            self.assertEqual(mock_party_refresh.call_count, 1)
            self.assertEqual(mock_acct_refresh.call_count, 1)

        b1.refresh_from_db()
        b2.refresh_from_db()
        self.party.refresh_from_db()
        self.account.refresh_from_db()
        self.assertEqual(b1.outstanding_balance_cached, Decimal('0.00'))
        self.assertEqual(b1.payment_status_cached, Bill.PAYMENT_STATUS_PAID)
        self.assertEqual(b2.outstanding_balance_cached, Decimal('5000.00'))
        self.assertEqual(self.party.current_balance_cached, Decimal('5000.00'))
        self.assertEqual(self.account.current_balance_cached, Decimal('15000.00'))

    def test_bulk_100_trips_create_and_bill_query_budget_and_balance_integrity(self):
        """
        Regression test for 100-trip bulk creation + single consolidated billing:
        - Does not hit TooManyFieldsSent
        - Keeps query counts O(1) overhead per batch rather than N+1
        - Leaves debtor and creditor balances exact without manual refresh_balance()
        """
        from datetime import date, timedelta
        from django.contrib.admin.models import LogEntry
        from ledger.models import Sequence

        vendor = Party.objects.create(
            name='Perf Vendor Ltd',
            party_type=Party.TYPE_CREDITOR,
            opening_balance=Decimal('0.00'),
        )
        attached_vehicle = Vehicle.objects.create(
            registration_plate='MH12ATT1',
            ownership=Vehicle.OWNERSHIP_ATTACHED,
            vendor=vendor,
            company_account=self.account,
        )
        # Warm up ActiveUserMiddleware
        self.client.get(reverse('trip-list'))

        base_date = date(2026, 12, 1)
        post_trips = {
            'form-TOTAL_FORMS': '100',
            'form-INITIAL_FORMS': '0',
            'form-MIN_NUM_FORMS': '0',
            'form-MAX_NUM_FORMS': '1000',
        }
        for i in range(100):
            veh = self.vehicle if i < 50 else attached_vehicle
            p = f'form-{i}-'
            post_trips[p + 'date'] = (base_date + timedelta(days=i % 5)).isoformat()
            post_trips[p + 'lr_source'] = Trip.LR_SOURCE_OWN
            post_trips[p + 'lr_no'] = str(2000 + i)
            post_trips[p + 'vehicle'] = str(veh.pk)
            post_trips[p + 'party'] = str(self.party.pk)
            post_trips[p + 'route'] = str(self.route.pk)
            post_trips[p + 'gst_type_snapshot'] = Bill.GST_TYPE_GST
            post_trips[p + 'revenue_type'] = Trip.REVENUE_PER_TON
            post_trips[p + 'weight'] = '41.87' if i % 2 == 0 else '38.50'
            post_trips[p + 'rate_per_ton'] = '2450.00'
            if veh.is_attached:
                post_trips[p + 'vendor_hire_rate'] = '2300.00'
                post_trips[p + 'vendor_hire_amount'] = '0'
            else:
                post_trips[p + 'vendor_hire_amount'] = '0'

        with CaptureQueriesContext(connection) as trip_ctx:
            trip_resp = self.client.post(reverse('trip-create'), post_trips)
        self.assertEqual(trip_resp.status_code, 302)
        self.assertLessEqual(len(trip_ctx), 400)

        trips = list(Trip.objects.order_by('id'))
        self.assertEqual(len(trips), 100)
        self.assertEqual(
            Sequence.objects.get(key='financial_record_entry_number').value,
            150,
        )
        self.assertGreaterEqual(LogEntry.objects.filter(user=self.user).count(), 251)

        trips_data = json.dumps({str(t.pk): {'lr_no': t.lr_no, 'discount': 0} for t in trips})
        bill_post = {
            'issuer': str(self.account.pk),
            'party': str(self.party.pk),
            'date': '2026-12-12',
            'bill_type': Bill.TYPE_TRIP,
            'gst_type': Bill.GST_TYPE_GST,
            'gst_rate': '18',
            'use_roundoff': 'on',
            'auto_generate_creditor_bill': 'on',
            'trips': [str(t.pk) for t in trips],
            'trips_data': trips_data,
            'items_data': '[]',
        }
        with CaptureQueriesContext(connection) as bill_ctx:
            bill_resp = self.client.post(reverse('bill-create'), bill_post)
        self.assertEqual(bill_resp.status_code, 302)
        self.assertLessEqual(len(bill_ctx), 260)

        cust_bill = Bill.objects.get(customer_bill__isnull=True)
        creditor_bill = Bill.objects.get(customer_bill=cust_bill)
        self.party.refresh_from_db()
        vendor.refresh_from_db()
        # Debtor and vendor cached balances must match exact bill totals immediately (no double counting)
        self.assertEqual(self.party.current_balance_cached, cust_bill.rounded_total)
        self.assertEqual(vendor.current_balance_cached, -creditor_bill.rounded_total)

    def test_bulk_update_trip_financial_caches_matches_single_trip_calculation(self):
        """
        Verify TripFinancialService.bulk_update_trip_financial_caches produces exact
        parity with single-trip calculate_trip_received_amount across direct, allocated, and bill-pool shares.
        """
        from ledger.models import TripAllocation
        from ledger.services import TripFinancialService

        t1 = self._create_trip(weight=Decimal('10.00'))  # 10,000
        t2 = self._create_trip(weight=Decimal('20.00'))  # 20,000
        bill = Bill.objects.create(
            issuer=self.account,
            party=self.party,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_TRIP,
            gst_type=Bill.GST_TYPE_NONE,
            gst_rate=Decimal('0'),
            use_roundoff=False,
        )
        BillTrip.objects.create(bill=bill, trip=t1, lr_no='1')
        BillTrip.objects.create(bill=bill, trip=t2, lr_no='2')
        bill.update_financial_caches()

        # Direct payment on t1 (1,000) + TripAllocation on t2 (2,500) + Bill-level payment (3,000)
        FinancialRecord.objects.create(
            date=timezone.now().date(),
            account=self.account,
            party=self.party,
            category=self.cat_trip,
            associated_trip=t1,
            amount=Decimal('1000.00'),
        )
        rec_alloc = FinancialRecord.objects.create(
            date=timezone.now().date(),
            account=self.account,
            party=self.party,
            category=self.cat_trip,
            amount=Decimal('2500.00'),
        )
        TripAllocation.objects.create(financial_record=rec_alloc, trip=t2, amount=Decimal('2500.00'))
        FinancialRecord.objects.create(
            date=timezone.now().date(),
            account=self.account,
            party=self.party,
            category=self.cat_inv,
            associated_bill=bill,
            amount=Decimal('3000.00'),
        )

        t1.refresh_from_db()
        t2.refresh_from_db()
        expected_t1 = TripFinancialService.calculate_trip_received_amount(t1)
        expected_t2 = TripFinancialService.calculate_trip_received_amount(t2)

        TripFinancialService.bulk_update_trip_financial_caches([t1, t2])
        t1.refresh_from_db()
        t2.refresh_from_db()
        self.assertEqual(t1.amount_received_cached, expected_t1)
        self.assertEqual(t2.amount_received_cached, expected_t2)
        self.assertEqual(t1.payment_status_cached, Trip.PAYMENT_STATUS_PARTIAL)
        self.assertEqual(t2.payment_status_cached, Trip.PAYMENT_STATUS_PARTIAL)

    def test_account_detail_pagination_and_query_budget(self):
        """CompanyAccountDetailView paginates at 50 and prefetches allocations with O(1) queries."""
        from ledger.models import BillAllocation, TripAllocation

        bill = Bill.objects.create(
            issuer=self.account,
            party=self.party,
            date=timezone.now().date(),
            bill_type=Bill.TYPE_STANDARD,
            amount_override=Decimal('50000.00'),
            use_roundoff=False,
        )
        trips = [self._create_trip() for _ in range(15)]

        # Create 60 cash/bank transactions with both TripAllocation & BillAllocation links
        for i in range(60):
            rec = FinancialRecord.objects.create(
                date=timezone.now().date(),
                account=self.account,
                party=self.party,
                category=self.cat_trip if i % 2 == 0 else self.cat_inv,
                amount=Decimal('500.00'),
            )
            if i % 2 == 0:
                TripAllocation.objects.create(
                    financial_record=rec,
                    trip=trips[i % len(trips)],
                    amount=Decimal('500.00'),
                )
            else:
                BillAllocation.objects.create(
                    financial_record=rec,
                    bill=bill,
                    amount=Decimal('500.00'),
                )

        url = reverse('account-detail', kwargs={'pk': self.account.pk})
        # Warm session / auth once
        self.client.get(url)
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.context['financial_records']), 50)
        self.assertTrue(resp.context['financial_records'].has_next())
        self.assertLessEqual(len(ctx), 25)

    def test_party_detail_running_balance_parity_and_query_budget(self):
        """
        PartyDetailView scalar running-balance calculation matches FinancialRecord.debit_amount/credit_amount
        for Debtor, Creditor, and Both parties while keeping query count constant across allocations.
        """
        from ledger.models import BillAllocation

        cat_out, _ = TransactionCategory.objects.get_or_create(
            name='Payment Out', defaults={'type': TransactionCategory.TYPE_EXPENSE}
        )
        cat_exp, _ = TransactionCategory.objects.get_or_create(
            name='Other Expense', defaults={'type': TransactionCategory.TYPE_EXPENSE}
        )
        cat_tds, _ = TransactionCategory.objects.get_or_create(
            name='TDS', defaults={'type': TransactionCategory.TYPE_INCOME}
        )
        cat_cn, _ = TransactionCategory.objects.get_or_create(
            name='Credit Note', defaults={'type': TransactionCategory.TYPE_INCOME}
        )
        cat_dn, _ = TransactionCategory.objects.get_or_create(
            name='Debit Note', defaults={'type': TransactionCategory.TYPE_EXPENSE}
        )

        # Create bill, CN, DN, and multiple allocated payments for Debtor, Creditor, and Both
        for ptype in [Party.TYPE_DEBTOR, Party.TYPE_CREDITOR, Party.TYPE_BOTH]:
            party = self.party if ptype == Party.TYPE_DEBTOR else Party.objects.create(
                name=f'Test {ptype}', party_type=ptype, opening_balance=Decimal('1500.00')
            )
            bill = Bill.objects.create(
                issuer=self.account,
                party=party,
                date=timezone.now().date(),
                bill_type=Bill.TYPE_STANDARD,
                amount_override=Decimal('20000.00'),
                use_roundoff=False,
            )
            Bill.objects.create(
                issuer=self.account,
                party=party,
                date=timezone.now().date(),
                bill_type=Bill.TYPE_STANDARD,
                category=cat_cn if ptype != Party.TYPE_CREDITOR else cat_dn,
                original_bill=bill,
                amount_override=Decimal('1000.00'),
                use_roundoff=False,
            )
            for _ in range(15):
                pay = FinancialRecord.objects.create(
                    date=timezone.now().date(),
                    account=self.account,
                    party=party,
                    category=cat_out if ptype == Party.TYPE_CREDITOR else self.cat_inv,
                    amount=Decimal('500.00'),
                )
                BillAllocation.objects.create(financial_record=pay, bill=bill, amount=Decimal('500.00'))
            FinancialRecord.objects.create(
                date=timezone.now().date(),
                party=party,
                category=cat_tds,
                amount=Decimal('200.00'),
            )
            FinancialRecord.objects.create(
                date=timezone.now().date(),
                account=self.account,
                party=party,
                category=cat_exp,
                amount=Decimal('300.00'),
            )

            # Reference calculation using full model instances
            chron = list(
                party.financial_records.select_related('category', 'party', 'associated_bill__category')
                .order_by('date', 'created_at', 'id')
            )
            expected_by_id = {}
            bal = party.opening_balance
            for r in chron:
                bal += (r.debit_amount or Decimal('0')) - (r.credit_amount or Decimal('0'))
                expected_by_id[r.id] = bal

            url = reverse('party-detail', kwargs={'pk': party.pk})
            self.client.get(url)
            with CaptureQueriesContext(connection) as ctx:
                resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            self.assertLessEqual(len(ctx), 30)
            for rec in resp.context['financial_records']:
                self.assertEqual(rec.running_balance, expected_by_id[rec.id])

    def test_document_list_vehicle_detail_trip_detail_and_summary_query_budgets(self):
        """
        Regression test guaranteeing bounded query counts across document-list,
        vehicle-detail, trip-detail, manager-dashboard, and financial-summary.
        """
        from datetime import timedelta
        from django.core.files.uploadedfile import SimpleUploadedFile
        from documents.models import Document, DocumentFile, DocumentRenewal
        from fleet.models import MaintenanceRecord

        today = timezone.now().date()
        # Give existing vehicle renewals & files across its documents
        for idx, doc in enumerate(self.vehicle.documents.all()):
            doc.expiry_date = today + timedelta(days=5 if idx % 2 == 0 else -3)
            doc.save()
            ren = DocumentRenewal.objects.create(
                document=doc,
                valid_from=today - timedelta(days=30),
                valid_to=doc.expiry_date,
                cost=Decimal('1000.00'),
                payment_date=today - timedelta(days=30),
                company_account=self.account,
                receipt_file=SimpleUploadedFile(f'rec_{idx}.pdf', b'%PDF-1.4\n', content_type='application/pdf'),
            )
            DocumentFile.objects.create(
                document=doc,
                renewal=ren,
                file=SimpleUploadedFile(f'file_{idx}.pdf', b'%PDF-1.4\n', content_type='application/pdf'),
                upload_status='completed',
            )
        MaintenanceRecord.objects.create(
            vehicle=self.vehicle,
            name='Service Check',
            is_completed=False,
            expiry_date=today + timedelta(days=10),
        )
        t1 = self._create_trip()
        self._create_trip()
        FinancialRecord.objects.create(
            date=today,
            account=self.account,
            party=self.party,
            category=self.cat_inv,
            amount=Decimal('2500.00'),
        )

        # Warm session / auth
        self.client.get(reverse('trip-list'))

        budgets = [
            (reverse('document-list'), 22),
            (reverse('vehicle-detail', kwargs={'pk': self.vehicle.pk}), 30),
            (reverse('trip-detail', kwargs={'pk': t1.pk}), 28),
            (reverse('manager-dashboard'), 22),
            (reverse('financial-summary'), 18),
            (reverse('trip-create'), 20),
            (reverse('trip-bulk-create'), 20),
            (reverse('financialrecord-create'), 16),
        ]
        for url, max_q in budgets:
            with CaptureQueriesContext(connection) as ctx:
                resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, f"Unexpected status for {url}")
            self.assertLessEqual(len(ctx), max_q, f"{url} exceeded query budget: {len(ctx)} > {max_q}")

    def test_gzip_middleware_compresses_html_when_accepted(self):
        """GZipMiddleware compresses responses for clients sending Accept-Encoding: gzip."""
        resp = self.client.get(reverse('financial-summary'), headers={'Accept-Encoding': 'gzip'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get('Content-Encoding'), 'gzip')
