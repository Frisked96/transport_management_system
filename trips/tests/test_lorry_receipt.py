"""
Comprehensive tests for the Lorry Receipt (LR Slip) system, covering:
- Mandatory trip_date and vehicle_number
- Snapshot integrity
- Per-CompanyAccount continuous & manual non-repeating LR numbers (including cancel/delete/trip-delete)
- Consignor & Consignee selection with single billed party (Consignor default, editable post-creation)
- Optional CompanyAccount on Trip creation & Other Transporter's LR workflow
- Backward compatibility with legacy Trip.lr_no and Billing
- Views, AJAX preview, on-demand A4 print, signed share view, and RBAC permissions
"""
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import Permission, User
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse

from accounts.forms import RoleForm
from fleet.models import Vehicle
from ledger.models import Bill, BillTrip, CompanyAccount, FinancialRecord, Party
from trips.forms import TripForm
from trips.forms_lr import LorryReceiptCreateForm, LorryReceiptUpdateForm
from trips.models import LRNumberRegistry, LorryReceipt, Route, Trip
from trips.services import LorryReceiptService


class LorryReceiptCoreTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('admin_lr', 'admin@example.com', 'pass1234')
        self.firm_a = CompanyAccount.objects.create(
            name='Firm Alpha Transport',
            address='100 Alpha Road',
            phone_number='9876543210',
            gstin='08AAAAA0000A1Z5',
            pan='AAAAA0000A',
            authorized_signatory='Alpha Manager',
            lr_prefix='LR/{YYYY}/',
            lr_padding=4,
            lr_sequence_start=1,
            lr_terms_and_conditions='1. Delivery at destination.\n2. Claims within 7 days.',
        )
        self.firm_b = CompanyAccount.objects.create(
            name='Firm Beta Logistics',
            lr_prefix='BETA-',
            lr_padding=3,
            lr_sequence_start=10,
        )
        self.vehicle_owned = Vehicle.objects.create(
            registration_plate='RJ14GA1111',
            make_model='Tata Prima',
            ownership=Vehicle.OWNERSHIP_OWNED,
            company_account=self.firm_a,
        )
        self.vendor = Party.objects.create(name='Market Owner', party_type=Party.TYPE_CREDITOR)
        self.vehicle_attached = Vehicle.objects.create(
            registration_plate='RJ14GB2222',
            make_model='Ashok Leyland',
            ownership=Vehicle.OWNERSHIP_ATTACHED,
            vendor=self.vendor,
        )
        self.party_consignor = Party.objects.create(
            name='Alpha Industries',
            party_type=Party.TYPE_DEBTOR,
            address='Jaipur Plant',
            gstin='08CONSG0001A1Z1',
        )
        self.party_consignee = Party.objects.create(
            name='Omega Constructions',
            party_type=Party.TYPE_DEBTOR,
            address='Udaipur Site',
            gstin='08CONSE0002B1Z2',
        )
        self.party_transporter = Party.objects.create(
            name='Partner Logistics Co',
            party_type=Party.TYPE_DEBTOR,
        )
        self.route = Route.objects.create(
            pickup_location='Jaipur',
            delivery_location='Udaipur',
            route_type=Route.ROUTE_TYPE_NONE,
            default_rate=Decimal('1000.00'),
        )

    def _make_trip(self, vehicle=None, party=None, trip_date=None, lr_source=Trip.LR_SOURCE_OWN, company_account=None, lr_no=None):
        return Trip.objects.create(
            vehicle=vehicle or self.vehicle_owned,
            party=party or self.party_consignor,
            route=self.route,
            date=trip_date or date(2026, 12, 4),
            revenue_type=Trip.REVENUE_PER_TON,
            weight=Decimal('20.00'),
            rate_per_ton=Decimal('1000.00'),
            lr_source=lr_source,
            company_account=company_account,
            lr_no=lr_no,
            created_by=self.user,
        )

    def test_mandatory_trip_date_and_vehicle_number(self):
        """trip_date and vehicle_number are mandatory and locked to the attached Trip."""
        trip = self._make_trip()

        # Disabled on form and ignores tampered POST values in favor of Trip's date & vehicle
        form = LorryReceiptCreateForm(
            data={
                'company_account': self.firm_a.pk,
                'number_mode': 'auto',
                'trip_date': '2099-01-01',
                'vehicle_number': 'TAMPERED-999',
                'billed_to': LorryReceipt.BILLED_CONSIGNOR,
                'consignor_party': self.party_consignor.pk,
                'consignee_party': self.party_consignee.pk,
            },
            trip=trip,
        )
        self.assertTrue(form.fields['trip_date'].disabled)
        self.assertTrue(form.fields['vehicle_number'].disabled)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['trip_date'], trip.date)
        self.assertEqual(form.cleaned_data['vehicle_number'], 'RJ14GA1111')

        # Missing trip date / blank vehicle plate on trip is rejected
        trip.date = None
        with self.assertRaises(ValidationError):
            LorryReceiptService.create_from_trip(
                trip=trip,
                company_account=self.firm_a,
                slip_data={
                    'billed_to': LorryReceipt.BILLED_CONSIGNOR,
                    'consignor_party': self.party_consignor,
                    'consignee_party': self.party_consignee,
                },
            )

        trip.date = date(2026, 12, 4)
        trip.vehicle.registration_plate = '   '
        with self.assertRaises(ValidationError):
            LorryReceiptService.create_from_trip(
                trip=trip,
                company_account=self.firm_a,
                slip_data={
                    'billed_to': LorryReceipt.BILLED_CONSIGNOR,
                    'consignor_party': self.party_consignor,
                    'consignee_party': self.party_consignee,
                },
            )

    def test_snapshot_integrity_across_firm_vehicle_and_party_edits(self):
        """Issued LR slips preserve historical firm, vehicle, and party snapshots."""
        trip = self._make_trip()
        lr = LorryReceiptService.create_from_trip(
            trip=trip,
            company_account=self.firm_a,
            user=self.user,
            slip_data={
                'billed_to': LorryReceipt.BILLED_CONSIGNOR,
                'consignor_party': self.party_consignor,
                'consignee_party': self.party_consignee,
                'material_description': 'OPC Cement Bags',
            },
        )
        self.assertEqual(lr.lr_number, 'LR/2026/0001')
        self.assertEqual(lr.issuer_name, 'Firm Alpha Transport')
        self.assertEqual(lr.issuer_pan, 'AAAAA0000A')
        self.assertEqual(lr.issuer_terms_and_conditions, '1. Delivery at destination.\n2. Claims within 7 days.')
        self.assertEqual(lr.vehicle_number, 'RJ14GA1111')
        self.assertEqual(lr.consignor_name, 'Alpha Industries')
        self.assertEqual(lr.consignee_name, 'Omega Constructions')

        # Mutate underlying records afterward
        self.firm_a.name = 'Renamed Alpha Corp'
        self.firm_a.pan = 'ZZZZZ9999Z'
        self.firm_a.lr_terms_and_conditions = 'Changed Terms'
        self.firm_a.save()
        self.vehicle_owned.registration_plate = 'RJ14XX9999'
        self.vehicle_owned.save()
        self.party_consignor.name = 'Renamed Consignor Ltd'
        self.party_consignor.save()

        lr.refresh_from_db()
        self.assertEqual(lr.issuer_name, 'Firm Alpha Transport')
        self.assertEqual(lr.issuer_pan, 'AAAAA0000A')
        self.assertEqual(lr.issuer_terms_and_conditions, '1. Delivery at destination.\n2. Claims within 7 days.')
        self.assertEqual(lr.vehicle_number, 'RJ14GA1111')
        self.assertEqual(lr.consignor_name, 'Alpha Industries')

    def test_per_company_account_sequences_and_non_repeating_invariants(self):
        """
        Each CompanyAccount maintains its own continuous non-repeating LR numbers.
        Manual numbers are skipped by auto-generation, duplicates are strictly blocked,
        and cancelled/deleted LRs or deleted Trips never allow a number to repeat.
        """
        t1 = self._make_trip()
        t2 = self._make_trip()
        t3 = self._make_trip()
        t4 = self._make_trip()
        t5 = self._make_trip()
        t6 = self._make_trip()
        tb1 = self._make_trip()

        base_payload = {
            'billed_to': LorryReceipt.BILLED_CONSIGNOR,
            'consignor_party': self.party_consignor,
            'consignee_party': self.party_consignee,
        }

        # 1. Continuous auto generation on Firm A
        lr1 = LorryReceiptService.create_from_trip(t1, self.firm_a, slip_data=base_payload)
        lr2 = LorryReceiptService.create_from_trip(t2, self.firm_a, slip_data=base_payload)
        self.assertEqual(lr1.lr_number, 'LR/2026/0001')
        self.assertEqual(lr2.lr_number, 'LR/2026/0002')

        # 2. Independent sequence on Firm B
        lrb1 = LorryReceiptService.create_from_trip(tb1, self.firm_b, slip_data=base_payload)
        self.assertEqual(lrb1.lr_number, 'BETA-010')

        # 3. Manual LR #4 entered ahead of auto cursor on Firm A
        lr_manual_4 = LorryReceiptService.create_from_trip(
            t3, self.firm_a, manual_lr_number='4', slip_data=base_payload
        )
        self.assertEqual(lr_manual_4.lr_number, '4')
        self.assertEqual(lr_manual_4.lr_seq_no, 4)
        self.assertTrue(lr_manual_4.is_manual_number)

        # 4. Auto generates 3, then SKIPS 4 and generates 5
        lr3 = LorryReceiptService.create_from_trip(t4, self.firm_a, slip_data=base_payload)
        lr5 = LorryReceiptService.create_from_trip(t5, self.firm_a, slip_data=base_payload)
        self.assertEqual(lr3.lr_number, 'LR/2026/0003')
        self.assertEqual(lr5.lr_number, 'LR/2026/0005')

        # 5. Duplicate attempts (exact, case-variant, numeric match) are all blocked
        for dup in ('LR/2026/0002', 'lr/2026/0002', '2', '4', 'LR/2026/0004'):
            with self.assertRaises(ValidationError):
                LorryReceiptService.create_from_trip(
                    t6, self.firm_a, manual_lr_number=dup, slip_data=base_payload
                )

        # 6. Cancelling LR #2 does NOT release #2 for reuse; replacement gets #6
        LorryReceiptService.cancel_lorry_receipt(lr2, user=self.user, reason='Mistake')
        t2.refresh_from_db()
        self.assertIsNone(t2.lr_no)

        with self.assertRaises(ValidationError):
            LorryReceiptService.create_from_trip(
                t2, self.firm_a, manual_lr_number='LR/2026/0002', slip_data=base_payload
            )
        lr6 = LorryReceiptService.create_from_trip(t2, self.firm_a, slip_data=base_payload)
        self.assertEqual(lr6.lr_number, 'LR/2026/0006')

        # 7. Hard-deleting an LR preserves LRNumberRegistry so number still cannot repeat
        lr3_pk = lr3.pk
        lr3.delete()
        self.assertTrue(
            LRNumberRegistry.objects.filter(
                company_account=self.firm_a,
                lr_number='LR/2026/0003',
                lorry_receipt__isnull=True,
            ).exists()
        )
        with self.assertRaises(ValidationError):
            LorryReceiptService.create_from_trip(
                t6, self.firm_a, manual_lr_number='LR/2026/0003', slip_data=base_payload
            )
        with self.assertRaises(IntegrityError):
            LorryReceipt.objects.create(
                company_account=self.firm_a,
                lr_number='LR/2026/0003',
                lr_seq_no=3,
                trip_date=date(2026, 12, 4),
                vehicle_number='RJ14GA1111',
                billed_to=LorryReceipt.BILLED_CONSIGNOR,
                consignor_party=self.party_consignor,
                consignee_party=self.party_consignee,
            )

        # 8. Deleting a Trip sets lr.trip = None without losing LR or registry entry
        lr1_id = lr1.pk
        t1.delete()
        lr1_after = LorryReceipt.objects.get(pk=lr1_id)
        self.assertIsNone(lr1_after.trip)
        with self.assertRaises(ValidationError):
            LorryReceiptService.create_from_trip(
                t6, self.firm_a, manual_lr_number='LR/2026/0001', slip_data=base_payload
            )

    def test_consignor_consignee_billing_and_manual_entry_rules(self):
        """
        - Billed side must come from Party list (cannot be manual).
        - Non-billed side can be manual.
        - Editing billed_to post-creation updates Trip.party & ledger accruals.
        - Blocked once the trip is billed.
        """
        trip = self._make_trip()

        # Cannot manually enter the billed party (Consignor)
        with self.assertRaises(ValidationError):
            LorryReceiptService.create_from_trip(
                trip,
                self.firm_a,
                slip_data={
                    'billed_to': LorryReceipt.BILLED_CONSIGNOR,
                    'consignor_is_manual': True,
                    'consignor_name': 'Manual Consignor',
                    'consignee_party': self.party_consignee,
                },
            )

        # Can manually enter Consignee while billing Consignor
        lr = LorryReceiptService.create_from_trip(
            trip,
            self.firm_a,
            slip_data={
                'billed_to': LorryReceipt.BILLED_CONSIGNOR,
                'consignor_party': self.party_consignor,
                'consignee_is_manual': True,
                'consignee_name': 'Walk-in Receiver',
                'consignee_address': 'Site 42',
            },
        )
        self.assertEqual(lr.billed_party, self.party_consignor)
        self.assertEqual(lr.consignee_name, 'Walk-in Receiver')

        self.party_consignor.refresh_from_db()
        self.party_consignee.refresh_from_db()
        self.assertEqual(self.party_consignor.current_balance_cached, Decimal('20000.00'))
        self.assertEqual(self.party_consignee.current_balance_cached, Decimal('0.00'))

        # Post-creation edit: switch to Consignee (selected from Party list), Consignor stays Party
        updated_lr = LorryReceiptService.update_lorry_receipt(
            lr,
            slip_data={
                'trip_date': lr.trip_date,
                'vehicle_number': lr.vehicle_number,
                'billed_to': LorryReceipt.BILLED_CONSIGNEE,
                'consignor_party': self.party_consignor,
                'consignor_is_manual': False,
                'consignee_party': self.party_consignee,
                'consignee_is_manual': False,
            },
            user=self.user,
        )
        self.assertEqual(updated_lr.billed_party, self.party_consignee)
        trip.refresh_from_db()
        self.assertEqual(trip.party, self.party_consignee)

        # Ledger accrual moved cleanly from Consignor to Consignee
        self.party_consignor.refresh_from_db()
        self.party_consignee.refresh_from_db()
        self.assertEqual(self.party_consignor.current_balance_cached, Decimal('0.00'))
        self.assertEqual(self.party_consignee.current_balance_cached, Decimal('20000.00'))
        self.assertEqual(
            FinancialRecord.objects.filter(associated_trip=trip, record_type=FinancialRecord.RECORD_TYPE_INVOICE).count(),
            1,
        )

        # Once Trip is billed, switching billed_to back to Consignor is blocked
        bill = Bill.objects.create(
            issuer=self.firm_a,
            party=self.party_consignee,
            date=date(2026, 12, 5),
            bill_type=Bill.TYPE_TRIP,
        )
        BillTrip.objects.create(bill=bill, trip=trip, lr_no=trip.lr_no)

        with self.assertRaises(ValidationError):
            LorryReceiptService.update_lorry_receipt(
                updated_lr,
                slip_data={
                    'trip_date': updated_lr.trip_date,
                    'vehicle_number': updated_lr.vehicle_number,
                    'billed_to': LorryReceipt.BILLED_CONSIGNOR,
                    'consignor_party': self.party_consignor,
                    'consignee_party': self.party_consignee,
                },
            )

        # Once Trip is billed, ALL LR edits (even non-billing fields) and cancellation are blocked
        with self.assertRaises(ValidationError):
            LorryReceiptService.update_lorry_receipt(
                updated_lr,
                slip_data={
                    'trip_date': updated_lr.trip_date,
                    'vehicle_number': updated_lr.vehicle_number,
                    'billed_to': LorryReceipt.BILLED_CONSIGNEE,
                    'consignor_party': self.party_consignor,
                    'consignee_party': self.party_consignee,
                    'material_description': 'Steel Coils',
                },
            )
        with self.assertRaises(ValidationError):
            LorryReceiptService.cancel_lorry_receipt(updated_lr, user=self.user, reason='Too late')

        # Once Trip is billed, non-financial trip edits are also blocked
        trip.refresh_from_db()
        trip.notes = 'Attempted edit after billing'
        with self.assertRaises(ValidationError):
            trip.save()

    def test_other_transporter_lr_and_optional_company_account(self):
        """
        Trips running on another transporter's LR bill the other transporter, store external lr_no,
        do NOT touch CompanyAccount sequence, and cannot generate an internal LorryReceipt.
        """
        trip_other = self._make_trip(
            vehicle=self.vehicle_attached,
            party=self.party_transporter,
            lr_source=Trip.LR_SOURCE_OTHER,
            company_account=self.firm_b,
            lr_no='EXT-TRANS-777',
        )
        self.assertEqual(trip_other.effective_company_account, self.firm_b)
        self.assertTrue(trip_other.is_other_transporter_lr)

        with self.assertRaises(ValidationError):
            LorryReceiptService.create_from_trip(trip_other, self.firm_b)

        self.firm_b.refresh_from_db()
        self.assertEqual(self.firm_b.lr_last_number, 0)
        self.assertFalse(LRNumberRegistry.objects.filter(company_account=self.firm_b).exists())

        # Backward compatibility: TripForm works without company_account or lr_source
        legacy_form = TripForm(data={
            'date': '2026-12-04',
            'lr_no': 'LEGACY-99',
            'vehicle': self.vehicle_attached.pk,
            'party': self.party_consignor.pk,
            'route': self.route.pk,
            'revenue_type': Trip.REVENUE_FIXED,
            'rate_per_ton': '5000.00',
            'vendor_hire_amount': '0.00',
        })
        self.assertTrue(legacy_form.is_valid(), legacy_form.errors)
        legacy_trip = legacy_form.save()
        self.assertIsNone(legacy_trip.company_account)
        self.assertEqual(legacy_trip.lr_source, Trip.LR_SOURCE_OWN)
        self.assertEqual(legacy_trip.lr_no, 'LEGACY-99')

    def test_syncs_trip_lr_no_and_bill_trip_lr_no(self):
        """Generating an LR slip syncs Trip.lr_no and existing BillTrip.lr_no."""
        trip = self._make_trip()
        bill = Bill.objects.create(
            issuer=self.firm_a,
            party=self.party_consignor,
            date=date(2026, 12, 5),
            bill_type=Bill.TYPE_TRIP,
        )
        bt = BillTrip.objects.create(bill=bill, trip=trip)

        lr = LorryReceiptService.create_from_trip(
            trip,
            self.firm_a,
            slip_data={
                'billed_to': LorryReceipt.BILLED_CONSIGNOR,
                'consignor_party': self.party_consignor,
                'consignee_party': self.party_consignee,
            },
        )
        trip.refresh_from_db()
        bt.refresh_from_db()
        self.assertEqual(trip.lr_no, lr.lr_number)
        self.assertEqual(bt.lr_no, lr.lr_number)


class LorryReceiptViewAndPermissionTests(TestCase):
    def setUp(self):
        self.firm = CompanyAccount.objects.create(
            name='View Test Firm',
            pan='VTFIR1234K',
            lr_prefix='VT-',
            lr_padding=3,
            lr_terms_and_conditions='Clause A: Goods carried at owner risk.\nClause B: Dispute subject to Nagpur jurisdiction.',
        )
        self.vehicle = Vehicle.objects.create(
            registration_plate='RJ14VT0001',
            make_model='BharatBenz',
            ownership=Vehicle.OWNERSHIP_OWNED,
            company_account=self.firm,
        )
        self.consignor = Party.objects.create(name='Sender Co', party_type=Party.TYPE_DEBTOR)
        self.consignee = Party.objects.create(name='Receiver Co', party_type=Party.TYPE_DEBTOR)
        self.route = Route.objects.create(pickup_location='A', delivery_location='B', default_rate=500)
        self.trip = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.consignor,
            route=self.route,
            date=date(2026, 12, 4),
            revenue_type=Trip.REVENUE_FIXED,
            rate_per_ton=Decimal('5000.00'),
        )
        self.plain_user = User.objects.create_user('plain_lr', 'plain@example.com', 'pass1234')
        self.lr_user = User.objects.create_user('clerk_lr', 'clerk@example.com', 'pass1234')
        for codename in ('view_lorryreceipt', 'add_lorryreceipt', 'change_lorryreceipt', 'delete_lorryreceipt'):
            perm = Permission.objects.get(content_type__app_label='trips', codename=codename)
            self.lr_user.user_permissions.add(perm)

    def test_role_form_exposes_lr_permissions(self):
        form = RoleForm()
        trips_section = next((s for s in form.module_sections if s['key'] == 'trips'), None)
        self.assertIsNotNone(trips_section)
        perm_keys = [item['key'] for item in trips_section['items']]
        self.assertIn('trips.view_lorryreceipt', perm_keys)
        self.assertIn('trips.add_lorryreceipt', perm_keys)
        self.assertIn('trips.change_lorryreceipt', perm_keys)
        self.assertIn('trips.delete_lorryreceipt', perm_keys)

    def test_permissions_and_end_to_end_views(self):
        create_url = reverse('lorry-receipt-create-from-trip', args=[self.trip.pk])

        # Unauthenticated redirects; unauthorized gets 403
        self.assertEqual(self.client.get(create_url).status_code, 302)
        self.client.force_login(self.plain_user)
        self.assertEqual(self.client.get(create_url).status_code, 403)

        # Authorized clerk creates LR slip via POST
        self.client.force_login(self.lr_user)
        resp_get = self.client.get(create_url)
        self.assertEqual(resp_get.status_code, 200)

        resp_ajax = self.client.get(reverse('get-next-lr-number'), {'company_account_id': self.firm.pk})
        self.assertEqual(resp_ajax.status_code, 200)
        self.assertEqual(resp_ajax.json()['lr_number'], 'VT-001')

        resp_post = self.client.post(create_url, {
            'company_account': self.firm.pk,
            'number_mode': 'auto',
            'trip_date': '2026-12-04',
            'vehicle_number': 'RJ14VT0001',
            'billed_to': 'consignor',
            'consignor_party': self.consignor.pk,
            'consignee_party': self.consignee.pk,
            'freight_basis': 'to_be_billed',
        })
        lr = LorryReceipt.objects.get(trip=self.trip)
        self.assertRedirects(resp_post, reverse('lorry-receipt-detail', args=[lr.pk]))
        self.assertEqual(lr.lr_number, 'VT-001')

        # List, Detail, Update, Print, Share
        self.assertEqual(self.client.get(reverse('lorry-receipt-list')).status_code, 200)
        detail_resp = self.client.get(reverse('lorry-receipt-detail', args=[lr.pk]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, 'BILLED PARTY')

        print_resp = self.client.get(reverse('lorry-receipt-print', args=[lr.pk]))
        self.assertEqual(print_resp.status_code, 200)
        self.assertContains(print_resp, 'Lorry Receipt')
        self.assertContains(print_resp, 'LR Date:')
        self.assertNotContains(print_resp, 'Trip Date:')
        self.assertNotContains(print_resp, 'BILLED PARTY')
        self.assertContains(print_resp, 'VT-001')
        self.assertContains(print_resp, 'RJ14VT0001')
        self.assertContains(print_resp, 'VTFIR1234K')
        self.assertContains(print_resp, 'Subject to Nagpur jurisdiction only.')
        self.assertContains(print_resp, 'Shortage allowed 1.5%.')
        self.assertContains(
            print_resp,
            'We have carefully read the terms and conditions on the back hereof and we undertake to abide by the said terms and conditions.',
        )
        self.assertContains(print_resp, 'id="lr-terms-sheet"')
        self.assertContains(print_resp, 'Clause A: Goods carried at owner risk.')
        self.assertContains(print_resp, 'Rate')
        self.assertContains(print_resp, '5,000.00')
        self.assertContains(print_resp, 'Yes (GST 18%)')
        self.assertNotContains(print_resp, 'Trip Ref:')
        self.assertNotContains(print_resp, 'Status:')

        # Edit billed_to -> consignee, rate, and gst_type -> NONE via POST
        upd_resp = self.client.post(reverse('lorry-receipt-update', args=[lr.pk]), {
            'trip_date': '2026-12-04',
            'vehicle_number': 'RJ14VT0001',
            'billed_to': 'consignee',
            'consignor_party': self.consignor.pk,
            'consignee_party': self.consignee.pk,
            'rate': '1250.00',
            'gst_type': 'NONE',
            'freight_basis': 'to_pay',
        })
        self.assertRedirects(upd_resp, reverse('lorry-receipt-detail', args=[lr.pk]))
        lr.refresh_from_db()
        self.assertEqual(lr.billed_party, self.consignee)
        self.assertEqual(lr.rate, Decimal('1250.00'))
        self.assertEqual(lr.gst_type, 'NONE')
        print_resp_after = self.client.get(reverse('lorry-receipt-print', args=[lr.pk]))
        self.assertContains(print_resp_after, '1,250.00')
        self.assertContains(print_resp_after, 'No (Non-GST)')

        # Public signed share link works without login; invalid token returns 404
        self.client.logout()
        share_resp = self.client.get(reverse('lorry-receipt-shared', args=[lr.share_token]))
        self.assertEqual(share_resp.status_code, 200)
        self.assertContains(share_resp, 'VT-001')
        self.assertEqual(self.client.get(reverse('lorry-receipt-shared', args=['bad-token'])).status_code, 404)

        # Cancel LR retires number
        self.client.force_login(self.lr_user)
        cancel_resp = self.client.post(reverse('lorry-receipt-cancel', args=[lr.pk]), {
            'cancellation_reason': 'Order cancelled',
        })
        self.assertRedirects(cancel_resp, reverse('lorry-receipt-detail', args=[lr.pk]))
        lr.refresh_from_db()
        self.assertTrue(lr.is_cancelled)
        self.assertTrue(LRNumberRegistry.objects.filter(company_account=self.firm, lr_number='VT-001').exists())

    def test_bidirectional_sync_unbilled_and_locks_when_billed(self):
        """
        Unbilled Trip <-> LR edits sync cleanly in both directions;
        once the Trip is billed, neither the Trip nor the LR can be edited or cancelled via views/forms/services.
        """
        from drivers.models import Driver
        driver_user = User.objects.create_user('drv_sync', 'drv@example.com', 'pass1234')
        driver = Driver.objects.create(user=driver_user, phone_number='9999988888')
        route2 = Route.objects.create(
            pickup_location='Delhi',
            delivery_location='Jaipur',
            route_type=Route.ROUTE_TYPE_INTRA,
            default_rate=Decimal('1500.00'),
        )
        vehicle2 = Vehicle.objects.create(
            registration_plate='RJ14VT0002',
            make_model='Tata Signa',
            ownership=Vehicle.OWNERSHIP_OWNED,
            company_account=self.firm,
        )
        trip = Trip.objects.create(
            vehicle=self.vehicle,
            party=self.consignor,
            route=self.route,
            date=date(2026, 12, 4),
            revenue_type=Trip.REVENUE_PER_TON,
            weight=Decimal('10.00'),
            rate_per_ton=Decimal('1000.00'),
            gst_type_snapshot='GST',
            notes='Initial trip note',
        )
        lr = LorryReceiptService.create_from_trip(
            trip,
            self.firm,
            slip_data={
                'billed_to': LorryReceipt.BILLED_CONSIGNOR,
                'consignor_party': self.consignor,
                'consignee_party': self.consignee,
            },
        )
        original_lr_number = lr.lr_number

        # 1. TripForm locks lr_source, lr_no, company_account when active LR exists
        trip_form = TripForm(instance=trip)
        self.assertTrue(trip_form.fields['lr_source'].disabled)
        self.assertTrue(trip_form.fields['lr_no'].disabled)
        self.assertTrue(trip_form.fields['company_account'].disabled)

        # Model validation also blocks switching lr_source to other or changing lr_no
        trip.lr_source = Trip.LR_SOURCE_OTHER
        with self.assertRaises(ValidationError):
            trip.clean()
        trip.refresh_from_db()

        # 2. Updating Trip syncs to active LR
        trip.date = date(2026, 12, 6)
        trip.vehicle = vehicle2
        trip.driver = driver
        trip.route = route2
        trip.party = self.consignee
        trip.weight = Decimal('15.00')
        trip.rate_per_ton = Decimal('1500.00')
        trip.gst_type_snapshot = 'IGST'
        trip.notes = 'Updated from trip'
        trip.save()

        lr.refresh_from_db()
        self.assertEqual(lr.lr_number, original_lr_number)
        self.assertEqual(lr.trip_date, date(2026, 12, 6))
        self.assertEqual(lr.vehicle, vehicle2)
        self.assertEqual(lr.vehicle_number, 'RJ14VT0002')
        self.assertEqual(lr.driver, driver)
        self.assertEqual(lr.driver_phone, '9999988888')
        self.assertEqual(lr.from_location, 'Delhi')
        self.assertEqual(lr.to_location, 'Jaipur')
        self.assertEqual(lr.billed_party, self.consignee)
        self.assertEqual(lr.consignor_party, self.consignee)
        self.assertEqual(lr.weight, Decimal('15.00'))
        self.assertEqual(lr.rate, Decimal('1500.00'))
        self.assertEqual(lr.gst_type, 'IGST')
        self.assertEqual(lr.remarks, 'Updated from trip')

        # 3. Updating LR syncs back to unbilled Trip (and recalculates revenue/party)
        LorryReceiptService.update_lorry_receipt(
            lr,
            slip_data={
                'trip_date': lr.trip_date,
                'vehicle_number': lr.vehicle_number,
                'billed_to': LorryReceipt.BILLED_CONSIGNEE,
                'consignor_party': self.consignor,
                'consignee_party': self.consignee,
                'weight': Decimal('20.00'),
                'rate': Decimal('2000.00'),
                'gst_type': LorryReceipt.GST_TYPE_NONE,
                'remarks': 'Updated from LR',
            },
        )
        trip.refresh_from_db()
        self.assertEqual(trip.party, self.consignee)
        self.assertEqual(trip.weight, Decimal('20.00'))
        self.assertEqual(trip.rate_per_ton, Decimal('2000.00'))
        self.assertEqual(trip.gst_type_snapshot, 'NONE')
        self.assertEqual(trip.notes, 'Updated from LR')
        self.assertEqual(trip.revenue_cached, Decimal('40000.00'))

        # 4. Once billed, views & forms block editing Trip or LR and block cancelling LR
        bill = Bill.objects.create(
            issuer=self.firm,
            party=self.consignee,
            date=date(2026, 12, 7),
            bill_type=Bill.TYPE_TRIP,
        )
        BillTrip.objects.create(bill=bill, trip=trip, lr_no=trip.lr_no)

        admin = User.objects.create_superuser('admin_sync', 'admin_sync@example.com', 'pass1234')
        self.client.force_login(admin)

        trip_upd_get = self.client.get(reverse('trip-update', args=[trip.pk]))
        self.assertRedirects(trip_upd_get, reverse('trip-detail', args=[trip.pk]))
        trip_upd_post = self.client.post(reverse('trip-update', args=[trip.pk]), {'notes': 'Hack'})
        self.assertRedirects(trip_upd_post, reverse('trip-detail', args=[trip.pk]))

        lr_upd_get = self.client.get(reverse('lorry-receipt-update', args=[lr.pk]))
        self.assertRedirects(lr_upd_get, reverse('lorry-receipt-detail', args=[lr.pk]))
        lr_upd_post = self.client.post(reverse('lorry-receipt-update', args=[lr.pk]), {'remarks': 'Hack'})
        self.assertRedirects(lr_upd_post, reverse('lorry-receipt-detail', args=[lr.pk]))

        lr_cancel_post = self.client.post(reverse('lorry-receipt-cancel', args=[lr.pk]), {'cancellation_reason': 'Hack'})
        self.assertRedirects(lr_cancel_post, reverse('lorry-receipt-detail', args=[lr.pk]))
        lr.refresh_from_db()
        self.assertEqual(lr.status, LorryReceipt.STATUS_ACTIVE)

        billed_trip_form = TripForm(instance=trip, data={'notes': 'Hack'})
        self.assertFalse(billed_trip_form.is_valid())
        billed_lr_form = LorryReceiptUpdateForm(instance=lr, data={'remarks': 'Hack'})
        self.assertFalse(billed_lr_form.is_valid())

    def test_lr_views_handle_invalid_query_params_gracefully(self):
        """Malformed filter or AJAX query parameters do not trigger 500 errors."""
        self.client.force_login(self.lr_user)
        list_resp = self.client.get(reverse('lorry-receipt-list'), {
            'company_account': 'not-an-id',
            'start_date': 'invalid-date',
            'end_date': '99/99/9999',
        })
        self.assertEqual(list_resp.status_code, 200)

        ajax_resp = self.client.get(reverse('get-next-lr-number'), {'company_account_id': 'bad-id'})
        self.assertEqual(ajax_resp.status_code, 400)
