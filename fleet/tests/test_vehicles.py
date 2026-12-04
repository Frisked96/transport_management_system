import os
import shutil
import tempfile
from decimal import Decimal
from datetime import timedelta
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.contrib.auth.models import User, Permission
from django.utils import timezone
from django.core.files.uploadedfile import SimpleUploadedFile
from fleet.models import Vehicle, MaintenanceRecord, TyreBrand, Tyre, TyreLog
from fleet.forms import VehicleForm, MaintenanceRecordForm, TyreForm
from ledger.models import Party, FinancialRecord, TransactionCategory
from fleet.services import (
    get_vehicle_tyre_layout,
    normalize_tyre_position,
    TYRE_POSITION_MAP,
)

class VehicleModelAndFormTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(
            username='adminuser',
            email='admin@example.com',
            password='password123'
        )
        self.client = Client()
        self.client.login(username='adminuser', password='password123')

    def test_vehicle_creation_without_optional_fields(self):
        """Test vehicle can be created without purchase_date, chassis_number, or engine_number"""
        vehicle = Vehicle.objects.create(
            registration_plate="RJ14-AB-1001",
            make_model="Tata 1618"
        )
        self.assertIsNone(vehicle.purchase_date)
        self.assertIsNone(vehicle.chassis_number)
        self.assertIsNone(vehicle.engine_number)
        self.assertEqual(vehicle.chassie_number, None)

    def test_vehicle_creation_with_optional_fields(self):
        """Test vehicle can be created with purchase_date, chassis_number, and engine_number"""
        today = timezone.now().date()
        vehicle = Vehicle.objects.create(
            registration_plate="RJ14-AB-1002",
            make_model="Ashok Leyland 4220",
            purchase_date=today,
            chassis_number="MB1A12345XYZ",
            engine_number="ENG987654"
        )
        self.assertEqual(vehicle.purchase_date, today)
        self.assertEqual(vehicle.chassis_number, "MB1A12345XYZ")
        self.assertEqual(vehicle.engine_number, "ENG987654")
        self.assertEqual(vehicle.chassie_number, "MB1A12345XYZ")

        # Test setter alias
        vehicle.chassie_number = "MB1A99999NEW"
        self.assertEqual(vehicle.chassis_number, "MB1A99999NEW")

    def test_vehicle_form_validation_optional_fields(self):
        """Test VehicleForm valid without purchase_date, chassis_number, or engine_number"""
        form_data = {
            'registration_plate': 'RJ14-AB-1003',
            'make_model': 'BharatBenz 2823',
            'current_odometer': 1500,
            'status': Vehicle.STATUS_ACTIVE,
            'ownership': Vehicle.OWNERSHIP_OWNED,
            'purchase_date': '',
            'chassis_number': '',
            'engine_number': '',
        }
        form = VehicleForm(data=form_data)
        self.assertTrue(form.is_valid(), form.errors)
        vehicle = form.save()
        self.assertIsNone(vehicle.purchase_date)
        # Empty string or None for CharField
        self.assertIn(vehicle.chassis_number, ['', None])
        self.assertIn(vehicle.engine_number, ['', None])

    def test_vehicle_form_validation_with_chassis_and_engine(self):
        """Test VehicleForm valid with chassis and engine numbers"""
        form_data = {
            'registration_plate': 'RJ14-AB-1004',
            'make_model': 'Tata Signa',
            'current_odometer': 5000,
            'status': Vehicle.STATUS_ACTIVE,
            'ownership': Vehicle.OWNERSHIP_OWNED,
            'purchase_date': '2025-01-15',
            'chassis_number': 'CHAS12345678',
            'engine_number': 'ENG87654321',
        }
        form = VehicleForm(data=form_data)
        self.assertTrue(form.is_valid(), form.errors)
        vehicle = form.save()
        self.assertEqual(str(vehicle.purchase_date), '2025-01-15')
        self.assertEqual(vehicle.chassis_number, 'CHAS12345678')
        self.assertEqual(vehicle.engine_number, 'ENG87654321')

    def test_vehicle_create_and_update_views(self):
        """Test creating and updating vehicle via HTTP views"""
        # Create
        create_url = reverse('vehicle-create')
        response = self.client.post(create_url, {
            'registration_plate': 'RJ14-VIEW-01',
            'make_model': 'Eicher Pro',
            'current_odometer': 0,
            'status': Vehicle.STATUS_ACTIVE,
            'ownership': Vehicle.OWNERSHIP_OWNED,
            'chassis_number': 'CHASSIS-VIEW-01',
            'engine_number': 'ENGINE-VIEW-01',
            'purchase_date': '',
        })
        self.assertEqual(response.status_code, 302)
        vehicle = Vehicle.objects.get(registration_plate='RJ14-VIEW-01')
        self.assertEqual(vehicle.chassis_number, 'CHASSIS-VIEW-01')
        self.assertEqual(vehicle.engine_number, 'ENGINE-VIEW-01')
        self.assertIsNone(vehicle.purchase_date)
        self.assertEqual(vehicle.created_by, self.user)

        # Update
        update_url = reverse('vehicle-update', kwargs={'pk': vehicle.pk})
        response = self.client.post(update_url, {
            'registration_plate': 'RJ14-VIEW-01',
            'make_model': 'Eicher Pro 3015',
            'current_odometer': 100,
            'status': Vehicle.STATUS_ACTIVE,
            'ownership': Vehicle.OWNERSHIP_OWNED,
            'chassis_number': 'CHASSIS-UPDATED',
            'engine_number': 'ENGINE-UPDATED',
            'purchase_date': '2024-06-10',
        })
        self.assertEqual(response.status_code, 302)
        vehicle.refresh_from_db()
        self.assertEqual(vehicle.chassis_number, 'CHASSIS-UPDATED')
        self.assertEqual(vehicle.engine_number, 'ENGINE-UPDATED')
        self.assertEqual(str(vehicle.purchase_date), '2024-06-10')
        self.assertEqual(vehicle.created_by, self.user)

    def test_vehicle_detail_view_renders_chassis_and_engine(self):
        """Test vehicle detail view displays chassis and engine numbers"""
        vehicle = Vehicle.objects.create(
            registration_plate='RJ14-DETAIL-01',
            make_model='Tata Prima',
            chassis_number='CHAS-DETAIL-999',
            engine_number='ENG-DETAIL-888'
        )
        url = reverse('vehicle-detail', kwargs={'pk': vehicle.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')
        self.assertIn('CHAS-DETAIL-999', content)
        self.assertIn('ENG-DETAIL-888', content)
        self.assertIn('Chassis No.', content)
        self.assertIn('Engine No.', content)

    def test_vehicle_detail_view_renders_created_by(self):
        """Test vehicle detail view displays creator when present and handles null gracefully"""
        # Vehicle with created_by
        vehicle_with_creator = Vehicle.objects.create(
            registration_plate='RJ14-DETAIL-02',
            make_model='Tata Signa',
            created_by=self.user
        )
        url = reverse('vehicle-detail', kwargs={'pk': vehicle_with_creator.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')
        self.assertIn('Created By', content)
        self.assertIn('adminuser', content)

        # Vehicle without created_by (e.g. historical data)
        vehicle_without_creator = Vehicle.objects.create(
            registration_plate='RJ14-DETAIL-03',
            make_model='BharatBenz',
            created_by=None
        )
        url_no_creator = reverse('vehicle-detail', kwargs={'pk': vehicle_without_creator.pk})
        response_no_creator = self.client.get(url_no_creator)
        self.assertEqual(response_no_creator.status_code, 200)
        content_no_creator = response_no_creator.content.decode('utf-8')
        self.assertIn('Created By', content_no_creator)

    def test_vehicle_search_by_chassis_and_engine(self):
        """Test vehicle list search finds vehicles by chassis or engine number"""
        Vehicle.objects.create(
            registration_plate='RJ14-SRCH-01',
            make_model='Mahindra Furio',
            chassis_number='UNIQUECHASSIS123',
            engine_number='ENG111'
        )
        Vehicle.objects.create(
            registration_plate='RJ14-SRCH-02',
            make_model='Mahindra Blazo',
            chassis_number='CHAS222',
            engine_number='UNIQUEENGINE999'
        )

        list_url = reverse('vehicle-list')
        
        # Search by chassis number
        response = self.client.get(list_url, {'search': 'UNIQUECHASSIS'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['vehicles']), 1)
        self.assertEqual(response.context['vehicles'][0].registration_plate, 'RJ14-SRCH-01')

        # Search by engine number
        response = self.client.get(list_url, {'search': 'UNIQUEENGINE'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['vehicles']), 1)
        self.assertEqual(response.context['vehicles'][0].registration_plate, 'RJ14-SRCH-02')




class VehicleModelTests(TestCase):
    def setUp(self):
        self.vendor = Party.objects.create(name='Global Fleet Solutions', party_type=Party.TYPE_CREDITOR)
        self.owned_veh = Vehicle.objects.create(
            registration_plate='DL 04 OW 1111',
            make_model='Tata Prima 4928',
            ownership=Vehicle.OWNERSHIP_OWNED,
            status=Vehicle.STATUS_ACTIVE,
            current_odometer=10000
        )
        self.attached_veh = Vehicle.objects.create(
            registration_plate='DL 04 AT 2222',
            make_model='Ashok Leyland 4020',
            ownership=Vehicle.OWNERSHIP_ATTACHED,
            status=Vehicle.STATUS_MAINTENANCE,
            vendor=self.vendor
        )

    def test_vehicle_str_representation(self):
        """Verify __str__ returns '{registration_plate} - {make_model}'."""
        self.assertEqual(str(self.owned_veh), 'DL 04 OW 1111 - Tata Prima 4928')

    def test_vehicle_properties(self):
        """Verify is_available and is_attached properties."""
        self.assertTrue(self.owned_veh.is_available)
        self.assertFalse(self.owned_veh.is_attached)

        self.assertFalse(self.attached_veh.is_available) # Status is Maintenance
        self.assertTrue(self.attached_veh.is_attached)

    def test_vehicle_chassis_number_alias(self):
        """Verify chassie_number getter and setter aliases chassis_number."""
        self.owned_veh.chassie_number = 'CHAS-XYZ-999'
        self.assertEqual(self.owned_veh.chassis_number, 'CHAS-XYZ-999')
        self.assertEqual(self.owned_veh.chassie_number, 'CHAS-XYZ-999')

    def test_vehicle_vendor_relationship(self):
        """Verify attached vehicle vendor assignment and SET_NULL on vendor delete."""
        self.assertEqual(self.attached_veh.vendor, self.vendor)
        self.vendor.delete()
        self.attached_veh.refresh_from_db()
        self.assertIsNone(self.attached_veh.vendor)

    def test_vehicle_company_account_assignment_and_mutual_exclusion(self):
        """Verify company_account assignment and mutual exclusion with vendor."""
        from ledger.models import CompanyAccount
        account = CompanyAccount.objects.create(name='M/S Apex Transport')
        
        # Owned vehicle can have company_account
        self.owned_veh.company_account = account
        self.owned_veh.save()
        self.owned_veh.refresh_from_db()
        self.assertEqual(self.owned_veh.company_account, account)
        self.assertIsNone(self.owned_veh.vendor)

        # Switching to attached clears company_account
        self.owned_veh.ownership = Vehicle.OWNERSHIP_ATTACHED
        self.owned_veh.vendor = self.vendor
        self.owned_veh.save()
        self.owned_veh.refresh_from_db()
        self.assertIsNone(self.owned_veh.company_account)
        self.assertEqual(self.owned_veh.vendor, self.vendor)

        # Switching back to owned clears vendor
        self.owned_veh.ownership = Vehicle.OWNERSHIP_OWNED
        self.owned_veh.company_account = account
        self.owned_veh.save()
        self.owned_veh.refresh_from_db()
        self.assertEqual(self.owned_veh.company_account, account)
        self.assertIsNone(self.owned_veh.vendor)

    def test_vehicle_delete_safeguard_flag(self):
        """Verify Vehicle.delete sets _is_being_deleted flag."""
        veh = self.owned_veh
        veh.delete()
        self.assertTrue(veh._is_being_deleted)

    def test_vehicle_created_by_relationship(self):
        """Verify created_by relationship, timestamps, and SET_NULL on user deletion."""
        user = User.objects.create_user(username='creator_test', password='password')
        vehicle = Vehicle.objects.create(
            registration_plate='DL 04 CB 3333',
            make_model='Tata Signa',
            created_by=user
        )
        self.assertEqual(vehicle.created_by, user)
        self.assertIsNotNone(vehicle.created_at)
        self.assertIsNotNone(vehicle.updated_at)
        
        user.delete()
        vehicle.refresh_from_db()
        self.assertIsNone(vehicle.created_by)


class VehicleListViewOwnershipFilterTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='fleet_manager', password='password123')
        view_perm = Permission.objects.get(codename='view_vehicle', content_type__app_label='fleet')
        self.user.user_permissions.add(view_perm)
        self.client = Client()
        self.client.login(username='fleet_manager', password='password123')

        self.owned_veh = Vehicle.objects.create(
            registration_plate='DL 01 AA 1111',
            make_model='Tata Prima',
            ownership=Vehicle.OWNERSHIP_OWNED,
            status=Vehicle.STATUS_ACTIVE
        )
        self.attached_veh = Vehicle.objects.create(
            registration_plate='DL 02 BB 2222',
            make_model='Ashok Leyland',
            ownership=Vehicle.OWNERSHIP_ATTACHED,
            status=Vehicle.STATUS_ACTIVE
        )

    def test_vehicle_list_defaults_to_company_owned(self):
        url = reverse('vehicle-list')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        vehicles = list(response.context['vehicles'])
        self.assertIn(self.owned_veh, vehicles)
        self.assertNotIn(self.attached_veh, vehicles)
        self.assertEqual(response.context['current_ownership'], 'owned')
        self.assertEqual(response.context['owned_count'], 1)
        self.assertEqual(response.context['attached_count'], 1)
        self.assertEqual(response.context['total_count'], 2)

    def test_vehicle_list_filter_attached(self):
        url = reverse('vehicle-list')
        response = self.client.get(url, {'ownership': 'attached'})
        self.assertEqual(response.status_code, 200)
        vehicles = list(response.context['vehicles'])
        self.assertIn(self.attached_veh, vehicles)
        self.assertNotIn(self.owned_veh, vehicles)
        self.assertEqual(response.context['current_ownership'], 'attached')

    def test_vehicle_list_filter_all(self):
        url = reverse('vehicle-list')
        response = self.client.get(url, {'ownership': 'all'})
        self.assertEqual(response.status_code, 200)
        vehicles = list(response.context['vehicles'])
        self.assertIn(self.owned_veh, vehicles)
        self.assertIn(self.attached_veh, vehicles)
        self.assertEqual(response.context['current_ownership'], 'all')


class VehicleDetailExpensesAndTripsPaginationTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(username='fleet_admin', password='password123')
        self.client = Client()
        self.client.login(username='fleet_admin', password='password123')

        self.vehicle = Vehicle.objects.create(
            registration_plate='MH 40 DC 9982',
            make_model='Tata Prima',
            ownership=Vehicle.OWNERSHIP_OWNED,
            status=Vehicle.STATUS_ACTIVE
        )

        from ledger.models import TollAccount, TollEntry, Party
        from documents.models import Document, DocumentRenewal
        from trips.models import Trip

        self.party = Party.objects.create(name='Test Customer', party_type=Party.TYPE_DEBTOR)

        # Toll Account & Tolls
        self.toll_account = TollAccount.objects.create(name='FASTag Wallet', provider='AXIS')
        self.toll1 = TollEntry.objects.create(
            toll_account=self.toll_account,
            vehicle=self.vehicle,
            date=timezone.now().date(),
            amount=Decimal('500.00'),
            toll_plaza='Plaza A'
        )
        self.toll2 = TollEntry.objects.create(
            toll_account=self.toll_account,
            vehicle=self.vehicle,
            date=timezone.now().date(),
            amount=Decimal('750.00'),
            toll_plaza='Plaza B'
        )

        # Document & Renewal
        self.doc = Document.objects.create(
            vehicle=self.vehicle,
            document_name='Insurance',
            expiry_date=timezone.now().date() + timedelta(days=180),
            cost=Decimal('15000.00')
        )
        self.renewal = DocumentRenewal.objects.create(
            document=self.doc,
            valid_from=timezone.now().date(),
            valid_to=timezone.now().date() + timedelta(days=180),
            cost=Decimal('15000.00')
        )

        # Create 20 trips with different dates to test pagination & latest-to-oldest sorting
        self.trips = []
        base_date = timezone.now().date() - timedelta(days=30)
        for i in range(20):
            t = Trip.objects.create(
                vehicle=self.vehicle,
                party=self.party,
                date=base_date + timedelta(days=i),
                trip_number=f"TRIP-{i+1:03d}",
                revenue_type=Trip.REVENUE_FIXED,
                rate_per_ton=Decimal('1000.00')
            )
            self.trips.append(t)

    def test_vehicle_detail_expenses_till_date(self):
        """Vehicle detail view provides total toll cost, document cost, and total expenses."""
        url = reverse('vehicle-detail', kwargs={'pk': self.vehicle.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        # Toll cost: 500 + 750 = 1250
        self.assertEqual(response.context['total_toll_cost'], Decimal('1250.00'))
        self.assertEqual(response.context['toll_entries_count'], 2)

        # Document cost: 15000
        self.assertEqual(response.context['total_doc_cost'], Decimal('15000.00'))

        # Total expenses: 1250 + 15000 = 16250
        self.assertEqual(response.context['total_vehicle_expenses'], Decimal('16250.00'))

        # Check HTML renders expenses card cleanly
        self.assertContains(response, 'Expenses Till Date')
        self.assertContains(response, '₹1,250')
        self.assertContains(response, '₹15,000')
        self.assertContains(response, '₹16,250')

    def test_vehicle_detail_trips_pagination_latest_to_oldest(self):
        """Vehicle detail view paginates all trips ordered latest to oldest."""
        url = reverse('vehicle-detail', kwargs={'pk': self.vehicle.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        self.assertEqual(response.context['total_trips_count'], 20)
        page_obj = response.context['trips_page_obj']
        self.assertEqual(len(page_obj.object_list), 15)  # 15 per page

        # Verify ordering is latest to oldest: first trip on page 1 should be the latest (self.trips[19])
        self.assertEqual(page_obj.object_list[0].pk, self.trips[19].pk)
        self.assertEqual(page_obj.object_list[-1].pk, self.trips[5].pk)

        # Check Page 2
        response_p2 = self.client.get(url, {'page': 2})
        self.assertEqual(response_p2.status_code, 200)
        page2_obj = response_p2.context['trips_page_obj']
        self.assertEqual(len(page2_obj.object_list), 5)
        self.assertEqual(page2_obj.object_list[0].pk, self.trips[4].pk)
        self.assertEqual(page2_obj.object_list[-1].pk, self.trips[0].pk)

    def test_vehicle_detail_collapsible_sections_with_summary_cards(self):
        """
        Vehicle detail view renders the 6 sections as collapsible cards,
        defaulting to collapsed with summary cards in each header.
        """
        url = reverse('vehicle-detail', kwargs={'pk': self.vehicle.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        # 1. Verify all 6 collapsible bodies are collapsed (hidden) by default
        self.assertContains(response, 'id="tyres-body" class="hidden')
        self.assertContains(response, 'id="maintenance-body" class="hidden')
        self.assertContains(response, 'id="docs-body" class="hidden')
        self.assertContains(response, 'id="expenses-body" class="hidden')
        self.assertContains(response, 'id="toll-body" class="hidden')
        self.assertContains(response, 'id="trips-body" class="hidden')

        # 2. Verify all 6 cards have the toggle button with "Expand" label
        self.assertContains(response, 'id="tyres-toggle-btn"')
        self.assertContains(response, 'id="maintenance-toggle-btn"')
        self.assertContains(response, 'id="docs-toggle-btn"')
        self.assertContains(response, 'id="expenses-toggle-btn"')
        self.assertContains(response, 'id="toll-toggle-btn"')
        self.assertContains(response, 'id="trips-toggle-btn"')

        # 3. Verify summary metric labels exist in the card headers
        self.assertContains(response, 'Mounted')
        self.assertContains(response, 'Vacant')
        self.assertContains(response, 'Lifetime Cost')
        self.assertContains(response, 'Total Tracked')
        self.assertContains(response, 'Total Tolls')
        self.assertContains(response, 'Total Trips')


class VehicleDuplicateRegistrationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(
            username='regadmin',
            email='regadmin@example.com',
            password='password123',
        )
        self.client = Client()
        self.client.force_login(self.user)
        self.existing = Vehicle.objects.create(
            registration_plate='MH 40 DC 8224',
            make_model='Tata Prima',
        )

    def test_model_blocks_normalized_duplicate_plates(self):
        from django.core.exceptions import ValidationError

        self.assertEqual(self.existing.registration_plate_normalized, 'MH40DC8224')
        for variant in ('MH40DC8224', 'mh 40 dc 8224', 'MH-40-DC-8224', '  mh40  dc8224 '):
            with self.assertRaises(ValidationError):
                Vehicle.objects.create(registration_plate=variant, make_model='Ashok Leyland')

        self.assertEqual(Vehicle.objects.count(), 1)

    def test_form_and_create_view_block_duplicate_registration(self):
        form = VehicleForm(data={
            'registration_plate': 'mh-40-dc-8224',
            'make_model': 'BharatBenz',
            'current_odometer': 0,
            'status': Vehicle.STATUS_ACTIVE,
            'ownership': Vehicle.OWNERSHIP_OWNED,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('registration_plate', form.errors)

        resp = self.client.post(reverse('vehicle-create'), {
            'registration_plate': 'MH40DC8224',
            'make_model': 'BharatBenz',
            'current_odometer': 0,
            'status': Vehicle.STATUS_ACTIVE,
            'ownership': Vehicle.OWNERSHIP_OWNED,
        })
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'already exists')
        self.assertEqual(Vehicle.objects.count(), 1)

    def test_update_allows_own_plate_reformat_but_blocks_other_vehicle_plate(self):
        other = Vehicle.objects.create(registration_plate='RJ 14 GA 1111', make_model='Eicher')

        # Reformatting own plate is allowed
        form_own = VehicleForm(
            instance=self.existing,
            data={
                'registration_plate': 'mh40-dc-8224',
                'make_model': 'Tata Prima',
                'current_odometer': 0,
                'status': Vehicle.STATUS_ACTIVE,
                'ownership': Vehicle.OWNERSHIP_OWNED,
            },
        )
        self.assertTrue(form_own.is_valid(), form_own.errors)

        # Changing to another vehicle's normalized plate is blocked
        form_conflict = VehicleForm(
            instance=other,
            data={
                'registration_plate': 'mh40dc8224',
                'make_model': 'Eicher',
                'current_odometer': 0,
                'status': Vehicle.STATUS_ACTIVE,
                'ownership': Vehicle.OWNERSHIP_OWNED,
            },
        )
        self.assertFalse(form_conflict.is_valid())
        self.assertIn('registration_plate', form_conflict.errors)

    def test_ajax_check_vehicle_registration_endpoint(self):
        url = reverse('vehicle-check-registration')

        resp_dup = self.client.get(url, {'registration_plate': 'mh-40 dc 8224'})
        self.assertEqual(resp_dup.status_code, 200)
        data_dup = resp_dup.json()
        self.assertTrue(data_dup['exists'])
        self.assertEqual(data_dup['existing_plate'], 'MH 40 DC 8224')
        self.assertEqual(data_dup['existing_id'], self.existing.pk)

        resp_self = self.client.get(url, {
            'registration_plate': 'MH40DC8224',
            'exclude_pk': self.existing.pk,
        })
        self.assertEqual(resp_self.status_code, 200)
        self.assertFalse(resp_self.json()['exists'])

        resp_new = self.client.get(url, {'registration_plate': 'KA 01 AB 9999'})
        self.assertEqual(resp_new.status_code, 200)
        self.assertFalse(resp_new.json()['exists'])

        self.client.logout()
        self.assertEqual(self.client.get(url, {'registration_plate': 'MH40DC8224'}).status_code, 302)




