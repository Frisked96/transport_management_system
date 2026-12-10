"""
Bill CRUD views, Print/Annexure views, and Bulk Printing views.
"""
from django.views.generic import ListView, DetailView, CreateView, UpdateView, DeleteView
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.contrib.auth.decorators import login_required
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse_lazy
from django.contrib import messages
from django.db.models import Q, Sum, F, DecimalField, Value, Case, When, OuterRef, Count, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone
from decimal import Decimal, InvalidOperation, DecimalException
from datetime import datetime
import json
from itertools import groupby
from django.http import JsonResponse, HttpResponse
import os
import logging
import re

logger = logging.getLogger(__name__)

from ledger.models import FinancialRecord, Party, CompanyAccount, TripAllocation, TransactionCategory, Bill, BillTrip
from ledger.forms import BillForm, VendorBillUpdateForm, VendorBillBookingForm
from trips.models import Trip
from ledger.views.base import BaseLedgerPermissionMixin
from ledger.utils import format_indian_comma, format_balance, sort_bill_trips, sort_trips_for_bill_generation
from transport_mgmt.utils import get_local_date

class BillListView(LoginRequiredMixin, PermissionRequiredMixin, BaseLedgerPermissionMixin, ListView):
    model = Bill
    template_name = 'ledger/bill_list.html'
    context_object_name = 'bills'
    permission_required = 'ledger.view_bill'
    paginate_by = 25
    
    def get_queryset(self):
        if self.has_driver_permission():
            return Bill.objects.none()

        trips_count_subquery = (
            BillTrip.objects.filter(bill_id=OuterRef('pk'))
            .values('bill_id')
            .annotate(c=Count('id'))
            .values('c')[:1]
        )
        queryset = (
            Bill.objects.all()
            .select_related('party', 'issuer', 'category', 'customer_bill')
            .annotate(annotated_trips_count=Coalesce(Subquery(trips_count_subquery), Value(0)))
            .order_by('-date', '-category__name', '-bill_no')
        )
        
        # Filter by Issuer (Company Account)
        issuer_id = self.request.GET.get('issuer')
        if issuer_id:
            queryset = queryset.filter(issuer_id=issuer_id)
            
        # Filter by Party
        party_id = self.request.GET.get('party')
        if party_id:
            queryset = queryset.filter(party_id=party_id)

        # Search filter
        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(
                Q(bill_number__icontains=search) |
                Q(creditor_invoice_number__icontains=search) |
                Q(party__name__icontains=search) |
                Q(issuer__name__icontains=search)
            )
            
        # Filter by Bill Nature (Customer Invoices vs Vendor Bills)
        bill_kind = self.request.GET.get('bill_kind')
        if bill_kind == 'customer':
            queryset = queryset.filter(customer_bill__isnull=True).exclude(party__party_type=Party.TYPE_CREDITOR)
        elif bill_kind == 'vendor':
            queryset = queryset.filter(Q(customer_bill__isnull=False) | Q(party__party_type=Party.TYPE_CREDITOR))

        # Filter by Category (Invoice Type)
        cat_filter = self.request.GET.get('category')
        if cat_filter == 'invoice':
            queryset = queryset.exclude(category__name__in=['Credit Note', 'Debit Note'])
        elif cat_filter == 'credit':
            queryset = queryset.filter(category__name='Credit Note')
        elif cat_filter == 'debit':
            queryset = queryset.filter(category__name='Debit Note')

        # Filter by Payment Status (Settlements/Adjustments are not pending/paid invoices)
        status_filter = self.request.GET.get('payment_status')
        if status_filter == 'pending':
            queryset = queryset.exclude(category__name__in=['Credit Note', 'Debit Note']).filter(outstanding_balance_cached__gt=0)
        elif status_filter == 'paid':
            queryset = queryset.exclude(category__name__in=['Credit Note', 'Debit Note']).filter(outstanding_balance_cached__lte=0)

        # Filter by Date Range
        start_date = self.request.GET.get('start_date')
        end_date = self.request.GET.get('end_date')
        if start_date:
            queryset = queryset.filter(date__gte=start_date)
        if end_date:
            queryset = queryset.filter(date__lte=end_date)
            
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['issuers'] = CompanyAccount.objects.all().order_by('name')
        context['parties'] = Party.objects.all().order_by('name')
        context['current_issuer'] = self.request.GET.get('issuer', '')
        context['current_party'] = self.request.GET.get('party', '')
        context['current_status'] = self.request.GET.get('payment_status', '')
        context['current_bill_kind'] = self.request.GET.get('bill_kind', '')
        context['search'] = self.request.GET.get('search', '')
        context['start_date'] = self.request.GET.get('start_date', '')
        context['end_date'] = self.request.GET.get('end_date', '')
        return context

class BillCreateView(LoginRequiredMixin, PermissionRequiredMixin, CreateView):
    model = Bill
    form_class = BillForm
    template_name = 'ledger/bill_form.html'
    permission_required = 'ledger.add_bill'
    success_url = reverse_lazy('bill-list')

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        if self.request.method == 'GET':
            if 'initial' not in kwargs:
                kwargs['initial'] = {}

            if 'party' in self.request.GET:
                kwargs['initial']['party'] = self.request.GET.get('party')

            if 'trip_ids' in self.request.GET:
                # Handle multiple values for checkboxes
                kwargs['initial']['trips'] = self.request.GET.getlist('trip_ids')
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from fleet.models import Vehicle
        vehicles = list(Vehicle.objects.all().order_by('registration_plate').values('id', 'registration_plate', 'ownership'))
        context['vehicles'] = vehicles
        context['vehicles_json'] = json.dumps(vehicles)
        return context

    def form_valid(self, form):
        form.instance.created_by = self.request.user
        response = super().form_valid(form)
        # sync_to_ledger is already called inside BillForm.save()

        messages.success(self.request, 'Bill created successfully!')

        if 'save_print' in self.request.POST:
            return redirect('bill-detail', pk=self.object.pk)

        return response
class BillUpdateView(LoginRequiredMixin, PermissionRequiredMixin, UpdateView):
    model = Bill
    form_class = BillForm
    template_name = 'ledger/bill_form.html'
    permission_required = 'ledger.change_bill'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from fleet.models import Vehicle
        vehicles = list(Vehicle.objects.all().order_by('registration_plate').values('id', 'registration_plate', 'ownership'))
        context['vehicles'] = vehicles
        context['vehicles_json'] = json.dumps(vehicles)
        return context

    def dispatch(self, request, *args, **kwargs):
        obj = self.get_object()
        if obj.is_creditor_bill:
            return redirect('vendor-bill-update', pk=obj.pk)
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        return reverse_lazy('bill-detail', kwargs={'pk': self.object.pk})

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, 'Bill updated successfully!')
        
        if 'save_print' in self.request.POST:
            return redirect('bill-detail', pk=self.object.pk)
            
        return response


def _build_vendor_bill_trips_rows(trips, bill=None, submitted_trips_data=None, preselected_ids=None):
    """Build per-trip row dicts for VendorBillCreateView and standalone VendorBillUpdateView."""
    submitted_map = {}
    if submitted_trips_data:
        try:
            parsed = json.loads(submitted_trips_data)
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict) and item.get('trip_id'):
                        submitted_map[int(item['trip_id'])] = item
        except (json.JSONDecodeError, TypeError, ValueError):
            submitted_map = {}

    bt_map = {bt.trip_id: bt for bt in bill.bill_trips.all()} if bill and bill.pk else {}
    preselected_ids = preselected_ids or set()

    rows = []
    for trip in trips:
        weight = trip.weight or Decimal('0.00')
        if submitted_trips_data is not None:
            item = submitted_map.get(trip.pk)
            selected = item is not None
            lr_no = (item.get('lr_no') if item else None) or trip.lr_no or ''
            try:
                hire_amount = Decimal(str(item.get('vendor_hire_amount'))) if (item and item.get('vendor_hire_amount') not in (None, '')) else (trip.vendor_hire_amount or Decimal('0.00'))
            except (InvalidOperation, ValueError):
                hire_amount = trip.vendor_hire_amount or Decimal('0.00')
            try:
                discount = Decimal(str(item.get('discount'))) if (item and item.get('discount') not in (None, '')) else Decimal('0.00')
            except (InvalidOperation, ValueError):
                discount = Decimal('0.00')
        elif bill and bill.pk:
            bt = bt_map.get(trip.pk)
            selected = bt is not None
            lr_no = (bt.lr_no if bt else None) or trip.lr_no or ''
            hire_amount = trip.vendor_hire_amount or Decimal('0.00')
            discount = (bt.discount if bt else None) or Decimal('0.00')
        else:
            selected = trip.pk in preselected_ids
            lr_no = trip.lr_no or ''
            hire_amount = trip.vendor_hire_amount or Decimal('0.00')
            discount = Decimal('0.00')

        vendor_rate = (hire_amount / weight).quantize(Decimal('0.01')) if weight > 0 and hire_amount else Decimal('0.00')
        is_customer_billed = trip.is_billed
        customer_bill = trip.associated_bill if is_customer_billed else None

        rows.append({
            'trip': trip,
            'selected': selected,
            'lr_no': lr_no,
            'weight': weight,
            'vendor_rate': vendor_rate,
            'vendor_hire_amount': hire_amount,
            'discount': discount,
            'is_customer_billed': is_customer_billed,
            'customer_bill': customer_bill,
        })
    return rows


class VendorBillCreateView(LoginRequiredMixin, PermissionRequiredMixin, CreateView):
    """
    Bill-booking-style view accessible from a Creditor's Party Detail page
    to create a standalone Vendor Bill by selecting vendor trips and editing rates/amounts.
    """
    model = Bill
    form_class = VendorBillBookingForm
    template_name = 'ledger/vendor_bill_booking.html'
    permission_required = 'ledger.add_bill'

    def dispatch(self, request, *args, **kwargs):
        self.vendor = get_object_or_404(Party, pk=kwargs['party_id'], party_type=Party.TYPE_CREDITOR)
        return super().dispatch(request, *args, **kwargs)

    def _get_available_trips(self):
        qs = Trip.objects.filter(
            vehicle__vendor=self.vendor
        ).select_related('vehicle', 'party', 'route').prefetch_related(
            'bills', 'bills__party', 'bills__category'
        ).with_billing_info().filter(
            annotated_is_creditor_billed=False
        ).order_by('-date', '-created_at')
        return sort_trips_for_bill_generation(list(qs))

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['vendor'] = self.vendor
        kwargs['available_trips'] = self._get_available_trips()
        if self.request.method == 'GET':
            kwargs.setdefault('initial', {})
            kwargs['initial'].setdefault('date', get_local_date())
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        trips = self._get_available_trips()
        preselected_ids = set()
        for tid in self.request.GET.getlist('trip_ids'):
            if str(tid).isdigit():
                preselected_ids.add(int(tid))

        submitted_data = self.request.POST.get('trips_data') if self.request.method == 'POST' else None
        context['vendor'] = self.vendor
        context['is_edit'] = False
        context['trips_rows'] = _build_vendor_bill_trips_rows(
            trips,
            submitted_trips_data=submitted_data,
            preselected_ids=preselected_ids,
        )
        return context

    def get_success_url(self):
        return reverse_lazy('bill-detail', kwargs={'pk': self.object.pk})

    def form_valid(self, form):
        form.instance.created_by = self.request.user
        response = super().form_valid(form)
        messages.success(self.request, f"Vendor Bill {self.object.display_invoice_number} created successfully!")
        return response


class VendorBillUpdateView(LoginRequiredMixin, PermissionRequiredMixin, UpdateView):
    """
    Updates Creditor/Vendor Bills.
    - Standalone vendor trip bills use the full bill-booking form (add/remove trips, edit rates).
    - Customer-linked vendor bills use the focused VendorBillUpdateForm (number & date).
    """
    model = Bill
    form_class = VendorBillUpdateForm
    template_name = 'ledger/vendor_bill_form.html'
    permission_required = 'ledger.change_bill'

    def get_queryset(self):
        return Bill.objects.filter(
            Q(customer_bill__isnull=False) | Q(party__party_type=Party.TYPE_CREDITOR)
        ).select_related('party', 'customer_bill', 'issuer')

    def _is_standalone_booking(self):
        return self.object.customer_bill_id is None and self.object.bill_type == Bill.TYPE_TRIP

    def _get_available_trips(self):
        qs = Trip.objects.filter(
            vehicle__vendor=self.object.party
        ).select_related('vehicle', 'party', 'route').prefetch_related(
            'bills', 'bills__party', 'bills__category'
        ).with_billing_info().filter(
            Q(annotated_is_creditor_billed=False) | Q(bills=self.object)
        ).distinct().order_by('-date', '-created_at')
        bt_map = {bt.trip_id: bt.lr_no for bt in self.object.bill_trips.all()}
        return sort_trips_for_bill_generation(list(qs), bill_trips_map=bt_map)

    def get_template_names(self):
        if self._is_standalone_booking():
            return ['ledger/vendor_bill_booking.html']
        return ['ledger/vendor_bill_form.html']

    def get_form_class(self):
        if self._is_standalone_booking():
            return VendorBillBookingForm
        return VendorBillUpdateForm

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        if self._is_standalone_booking():
            kwargs['vendor'] = self.object.party
            kwargs['available_trips'] = self._get_available_trips()
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        bill = self.object
        if self._is_standalone_booking():
            trips = self._get_available_trips()
            submitted_data = self.request.POST.get('trips_data') if self.request.method == 'POST' else None
            context['vendor'] = bill.party
            context['is_edit'] = True
            context['trips_rows'] = _build_vendor_bill_trips_rows(
                trips,
                bill=bill,
                submitted_trips_data=submitted_data,
            )
            return context

        bill_trips = sort_bill_trips(bill.bill_trips.select_related('trip', 'trip__vehicle', 'trip__route'))
        context['bill_trips'] = bill_trips
        context['bill_trips_count'] = len(bill_trips)
        context['total_hire'] = sum((bt.trip.vendor_hire_amount or Decimal('0')) for bt in bill_trips if bt.trip)
        return context

    def get_success_url(self):
        return reverse_lazy('bill-detail', kwargs={'pk': self.object.pk})

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Vendor bill {self.object.display_invoice_number} updated successfully!")
        return response


class BillDeleteView(LoginRequiredMixin, PermissionRequiredMixin, DeleteView):
    model = Bill
    template_name = 'ledger/bill_confirm_delete.html'
    permission_required = 'ledger.delete_bill'
    success_url = reverse_lazy('bill-list')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        bill = self.object
        impact = []
        impact.append(f"The consolidated Ledger Entry (Invoice) for ₹{bill.rounded_total:,.2f} will be DELETED.")
        if bill.is_creditor_bill:
            impact.append(
                f"{bill.trips.count()} trip(s) will be unlinked from this vendor bill and restored as vendor-unbilled "
                "(trips billed to a customer will retain the 'Customer Billed' reference tag)."
            )
        else:
            impact.append(f"{bill.trips.count()} trips will become UNBILLED.")
        
        payments = bill.amount_received
        if payments > 0:
            impact.append(f"₹{payments:,.2f} in payments made against these trips will REMAIN in the system as Payments In/Deductions, protecting your cash balance.")
            
        impact.append("The consolidated entry will be soft-deleted and archived under its voucher.")
        context['impact_statements'] = impact
        return context

    def get_success_url(self):
        if getattr(self, '_deleted_was_creditor', False):
            return reverse_lazy('bill-list') + '?bill_kind=vendor'
        return reverse_lazy('bill-list')

    def form_valid(self, form):
        self._deleted_was_creditor = self.object.is_creditor_bill
        bill_label = self.object.display_invoice_number
        response = super().form_valid(form)
        messages.success(self.request, f"Bill {bill_label} deleted successfully.")
        return response

class BillDetailView(LoginRequiredMixin, PermissionRequiredMixin, BaseLedgerPermissionMixin, DetailView):
    model = Bill
    template_name = 'ledger/bill_detail.html'
    context_object_name = 'bill'
    permission_required = 'ledger.view_bill'

    def get_queryset(self):
        return Bill.objects.select_related(
            'party', 'issuer', 'category', 'original_bill', 'customer_bill', 'created_by'
        ).prefetch_related('items', 'items__vehicle')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        bill = self.object
        if not bill.is_creditor_bill:
            context['creditor_bills'] = list(bill.creditor_bills.select_related('party').all())
        else:
            context['creditor_bills'] = []
        bill_trips = sort_bill_trips(bill.bill_trips.select_related('trip', 'trip__vehicle', 'trip__vehicle__vendor'))
        context['bill_trips'] = bill_trips
        context['bill_trips_count'] = len(bill_trips)

        # Add the same summarized items used in the print view, reusing pre-fetched bill_trips
        invoice_items = group_trips_for_bill(bill, bill_trips=bill_trips)
        context['invoice_items'] = invoice_items

        # Detect if we should show Discount or LR columns
        has_discount = False
        if bill.bill_type == 'Standard':
            has_discount = (bill.discount or 0) > 0
        else:
            has_discount = any((bt.discount or 0) > 0 for bt in bill_trips)

        has_lr = False
        if bill.bill_type != 'Standard':
            has_lr = any(bt.lr_no or (bt.trip and bt.trip.lr_no) for bt in bill_trips)
        else:
            has_lr = any(bool(item.lr_no) for item in bill.items.all())

        context['has_discount'] = has_discount
        context['has_lr'] = has_lr

        # Precompute total weight in memory without extra queries
        if bill.bill_type == 'Standard':
            items = list(bill.items.all())
            total_weight = sum((it.quantity or Decimal('0')) for it in items) if items else (bill.standard_weight or 0)
        else:
            total_weight = sum((bt.trip.weight or 0) for bt in bill_trips if bt.trip)
        context['total_weight'] = total_weight

        # Extract unique vendors for all attached vehicles in this bill
        associated_vendors = set()
        for bt in bill_trips:
            if bt.trip and bt.trip.vehicle and bt.trip.vehicle.ownership == 'Attached' and bt.trip.vehicle.vendor:
                associated_vendors.add(bt.trip.vehicle.vendor)
        context['associated_vendors'] = list(associated_vendors)

        # Related ledger entries for internal summary - fetch once in a single query
        all_bill_records = list(bill.financial_records.select_related('category', 'party').all())
        context['invoice_record'] = next((r for r in all_bill_records if r.record_type == 'Invoice' and r.party_id == bill.party_id), None)
        
        # Get vendor specific invoice records (Lorry Hire accruals)
        vendor_records = [r for r in all_bill_records if r.record_type == 'Invoice' and r.party_id != bill.party_id]
        context['vendor_records'] = vendor_records

        # Comprehensive list of payments/credits contributing to this bill
        related_payments = []
        seen_records = set()

        # 1. Bill Allocations (authoritative allocated amount per record for this bill)
        alloc_fr_ids = set()
        for alloc in bill.payment_allocations.select_related('financial_record', 'financial_record__category').all():
            related_payments.append({
                'financial_record': alloc.financial_record,
                'amount': alloc.amount,
                'type': 'Allocated'
            })
            seen_records.add(alloc.financial_record_id)
            alloc_fr_ids.add(alloc.financial_record_id)

        # 2. Direct Ledger Entries (where associated_bill = bill, excluding records already allocated via BillAllocation)
        direct_records = [
            r for r in all_bill_records
            if r.record_type != 'Invoice' and r.pk not in alloc_fr_ids
        ]
        for rec in direct_records:
            related_payments.append({
                'financial_record': rec,
                'amount': rec.amount,
                'type': 'Direct'
            })
            seen_records.add(rec.pk)

        # 3. Trip-based Payments (for trip-based bills, strictly scoped to bill.party)
        if bill.bill_type != 'Standard':
            trip_ids = [bt.trip_id for bt in bill_trips if bt.trip_id]
            if trip_ids and bill.party_id:
                # Trip Allocations (excluding records already accounted for directly or via BillAllocation)
                trip_allocations = TripAllocation.objects.filter(
                    trip_id__in=trip_ids,
                    financial_record__party_id=bill.party_id,
                ).exclude(
                    financial_record_id__in=seen_records
                ).select_related('financial_record', 'financial_record__category', 'trip', 'trip__vehicle')

                trip_alloc_seen = {}
                for ta in trip_allocations:
                    vehicle_plate = ta.trip.vehicle.registration_plate if (ta.trip and ta.trip.vehicle) else (ta.trip.trip_number if ta.trip else '')
                    if ta.financial_record_id not in trip_alloc_seen:
                        entry = {
                            'financial_record': ta.financial_record,
                            'amount': ta.amount,
                            'plates': [vehicle_plate] if vehicle_plate else [],
                            'type': f"Trip {vehicle_plate or (ta.trip.pk if ta.trip else '')}".strip()
                        }
                        related_payments.append(entry)
                        trip_alloc_seen[ta.financial_record_id] = entry
                        seen_records.add(ta.financial_record_id)
                    else:
                        entry = trip_alloc_seen[ta.financial_record_id]
                        entry['amount'] += ta.amount
                        if vehicle_plate and vehicle_plate not in entry['plates']:
                            entry['plates'].append(vehicle_plate)
                        entry['type'] = f"{len(entry['plates'])} Trips ({', '.join(entry['plates'][:2])}{'...' if len(entry['plates']) > 2 else ''})"

                # Direct Trip Records (scoped to bill.party and valid payment/deduction categories)
                if bill.is_creditor_bill:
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

                direct_trip_records = FinancialRecord.objects.filter(
                    associated_trip_id__in=trip_ids,
                    party_id=bill.party_id,
                ).filter(cat_q).exclude(
                    Q(record_type='Invoice') |
                    Q(associated_bill=bill) |
                    Q(bill_allocations__bill=bill) |
                    Q(allocations__trip_id__in=trip_ids) |
                    Q(pk__in=seen_records)
                ).select_related('category', 'associated_trip', 'associated_trip__vehicle')
                
                for tr in direct_trip_records:
                    vehicle_plate = tr.associated_trip.vehicle.registration_plate if (tr.associated_trip and tr.associated_trip.vehicle) else (tr.associated_trip.trip_number if tr.associated_trip else '')
                    related_payments.append({
                        'financial_record': tr,
                        'amount': tr.amount,
                        'type': f"Trip {vehicle_plate or (tr.associated_trip.pk if tr.associated_trip else '')}".strip()
                    })
                    seen_records.add(tr.pk)

        # Sort payments by date
        related_payments.sort(key=lambda x: (x['financial_record'].date, x['financial_record'].created_at), reverse=True)
        context['payments'] = related_payments
        context['adjustments'] = bill.adjustment_bills.select_related('category').all()

        return context

def group_trips_for_bill(bill, bill_trips=None):
    """
    Groups bill_trips by (Pickup, Delivery, Rate) and returns a list of dictionaries.
    """
    if bill_trips is None:
        bill_trips = list(bill.bill_trips.select_related('trip', 'trip__vehicle').all())
    else:
        bill_trips = list(bill_trips)

    # Pre-calculate sort key values
    def get_sort_key(bt):
        trip = bt.trip
        rate = (trip.vendor_rate if bill.is_creditor_bill else trip.rate_per_ton) or 0
        return (
            trip.pickup_location or '',
            trip.delivery_location or '',
            rate
        )

    # Sort bill_trips
    bill_trips.sort(key=get_sort_key)

    grouped_items = []

    for key, group in groupby(bill_trips, key=get_sort_key):
        items = list(group)
        pickup, delivery, rate = key

        # Build Description
        if bill.is_creditor_bill:
            if pickup and delivery:
                desc = f"Lorry Hire: {pickup} to {delivery}"
            elif pickup:
                desc = f"Lorry Hire from {pickup}"
            elif delivery:
                desc = f"Lorry Hire to {delivery}"
            else:
                desc = "Lorry Hire Charges"
        else:
            if pickup and delivery:
                desc = f"Freight charges from {pickup} to {delivery}"
            elif pickup:
                desc = f"Freight charges from {pickup}"
            elif delivery:
                desc = f"Freight charges to {delivery}"
            else:
                desc = "Transportation Charges"

        total_weight = sum((bt.trip.weight or 0) for bt in items)
        total_discount = sum((bt.discount or 0) for bt in items)
        if bill.is_creditor_bill:
            total_amount = sum((bt.trip.vendor_hire_amount or 0) for bt in items) - total_discount
        else:
            total_amount = sum((bt.trip.revenue or 0) for bt in items) - total_discount

        grouped_items.append({
            'description': desc,
            'rate': rate,
            'weight': total_weight,
            'discount': total_discount,
            'amount': total_amount,
            'count': len(items),
            'bill_trips': sort_bill_trips(items), # Keep track of actual bill_trips in this group
        })

    return grouped_items

def _get_combined_bill_context(bill):
    """Helper to construct context for invoice & annexure print view."""
    # For annexure
    bill_trips = sort_bill_trips(bill.bill_trips.select_related('trip', 'trip__vehicle'))

    # For invoice section
    invoice_items = group_trips_for_bill(bill, bill_trips=bill_trips)
    date_groups = []
    sorted_by_date = sorted(bill_trips, key=lambda bt: bt.trip.date if (bt.trip and bt.trip.date) else datetime.min.date())
    for date, group in groupby(sorted_by_date, key=lambda bt: bt.trip.date if bt.trip else None):
        bt_list = list(group)
        date_groups.append({
            'date': date,
            'bill_trips': bt_list,
            'total_weight': sum(bt.trip.weight or 0 for bt in bt_list),
            'total_amount': sum(
                ((bt.trip.vendor_hire_amount if bill.is_creditor_bill else bt.trip.revenue) or 0)
                for bt in bt_list
            ),
        })

    # Detect if we should show Discount or LR columns
    has_discount = False
    if bill.bill_type == 'Standard':
        has_discount = (bill.discount or 0) > 0
    else:
        has_discount = any((bt.discount or 0) > 0 for bt in bill_trips)

    has_lr = False
    if bill.bill_type != 'Standard':
        has_lr = any(bt.lr_no or (bt.trip and bt.trip.lr_no) for bt in bill_trips)
    else:
        has_lr = any(bool(item.lr_no) for item in bill.items.all())

    if bill.bill_type == 'Standard':
        items = list(bill.items.all())
        total_weight = sum((it.quantity or Decimal('0')) for it in items) if items else (bill.standard_weight or 0)
    else:
        total_weight = sum(bt.trip.weight or 0 for bt in bill_trips if bt.trip)

    return {
        'bill': bill,
        'invoice_items': invoice_items,
        'date_groups': date_groups,
        'bill_trips': bill_trips,
        'has_discount': has_discount,
        'has_lr': has_lr,
        'total_weight': total_weight,
    }

@login_required
def print_invoice(request, pk):
    """Render print‑optimized invoice using the combined format."""
    return print_combined_bill(request, pk)

@login_required
def print_annexure(request, pk):
    """Render annexure using the combined format (legacy link support)."""
    return print_combined_bill(request, pk)

@login_required
def print_combined_bill(request, pk):
    """Render a combined invoice and annexure for printing (requires authentication)."""
    bill = get_object_or_404(Bill, pk=pk)
    context = _get_combined_bill_context(bill)
    return render(request, 'ledger/combined_bill_print.html', context)

def shared_bill_view(request, token):
    """
    Public view for client invoice sharing using a cryptographically signed token.
    Does not require login, preventing unauthorized sequential ID guessing (IDOR).
    """
    from django.core import signing
    from django.http import Http404
    try:
        bill_pk = signing.loads(token, salt='bill-share')
        bill = get_object_or_404(Bill, pk=bill_pk)
    except (signing.BadSignature, signing.SignatureExpired, ValueError, TypeError):
        raise Http404("Invalid or expired invoice link.")

    context = _get_combined_bill_context(bill)
    return render(request, 'ledger/combined_bill_print.html', context)


def get_next_invoice_number(request):
    """
    Returns the next available invoice number for a given issuer via AJAX.
    """
    issuer_id = request.GET.get('issuer_id')
    date_str = request.GET.get('date')
    category_id = request.GET.get('category_id')
    
    if not issuer_id:
        return JsonResponse({'error': 'No issuer ID provided'}, status=400)
    
    import datetime
    
    issuer = CompanyAccount.objects.filter(pk=issuer_id).first()
    if not issuer:
        return JsonResponse({'error': 'Issuer not found'}, status=404)
    
    # Parse date if provided
    date_obj = None
    if date_str:
        try:
            date_obj = datetime.datetime.strptime(date_str, '%Y-%m-%d')
        except ValueError:
            pass

    category = None
    if category_id:
        category = TransactionCategory.objects.filter(pk=category_id).first()

    # Use the gap-filling logic
    next_no = Bill.get_next_available_no(issuer, date_obj, category)
    
    # Get current prefix based on date_obj or now
    from django.utils import timezone
    dt = date_obj or timezone.now()
    year = dt.year
    
    if category:
        if category.name == 'Credit Note':
            prefix = issuer.cn_prefix.replace("{YYYY}", str(year))
        elif category.name == 'Debit Note':
            prefix = issuer.dn_prefix.replace("{YYYY}", str(year))
        else:
            prefix = issuer.invoice_prefix.replace("{YYYY}", str(year))
    else:
        prefix = issuer.invoice_prefix.replace("{YYYY}", str(year))
    
    return JsonResponse({
        'bill_no': next_no,
        'prefix': prefix
    })


def parse_number_range(range_str):
    """
    Parses a string like "1, 3, 5-8, 12", "1 to 5, 8", or "1 2 3" into a sorted list of unique integers.
    """
    if not range_str:
        return []
    
    # Normalize 'to' to '-'
    normalized = re.sub(r'\s+to\s+', '-', str(range_str), flags=re.IGNORECASE)
    # Split by commas, semicolons, or whitespace (while keeping '-' ranges intact)
    parts = [p.strip() for p in re.split(r'[,;\s]+', normalized) if p.strip()]

    nums = set()
    for part in parts:
        if '-' in part:
            try:
                subparts = part.split('-')
                if len(subparts) == 2:
                    start = int(subparts[0].strip())
                    end = int(subparts[1].strip())
                    if start <= end:
                        nums.update(range(start, end + 1))
            except (ValueError, TypeError):
                continue
        else:
            try:
                nums.add(int(part))
            except (ValueError, TypeError):
                continue
    return sorted(list(nums))

def get_bulk_invoices_context(request):
    """
    Helper to get the context for multiple invoices based on request filters.
    """
    issuer_id = request.GET.get('issuer')
    party_id = request.GET.get('party')
    category_id = request.GET.get('category_id') 
    category_name = request.GET.get('category') 
    bill_kind = request.GET.get('bill_kind', 'customer')
    start_date_str = request.GET.get('start_date')
    end_date_str = request.GET.get('end_date')
    bill_numbers_str = request.GET.get('bill_numbers')

    if not issuer_id:
        return None, "Please select a Company Account."

    # Logic to determine category
    category = None
    if category_id:
        category = get_object_or_404(TransactionCategory, pk=category_id)
    elif category_name:
        if category_name == 'credit':
            category = TransactionCategory.objects.filter(name='Credit Note').first()
        elif category_name == 'debit':
            category = TransactionCategory.objects.filter(name='Debit Note').first()

    queryset = Bill.objects.filter(issuer_id=issuer_id)

    # Filter by Bill Nature (Customer Invoices vs Vendor Bills)
    if bill_kind == 'customer':
        queryset = queryset.filter(customer_bill__isnull=True).exclude(party__party_type=Party.TYPE_CREDITOR)
    elif bill_kind == 'vendor':
        queryset = queryset.filter(Q(customer_bill__isnull=False) | Q(party__party_type=Party.TYPE_CREDITOR))

    if party_id:
        # Match party directly OR matching customer bills carrying that vendor's attached vehicles
        queryset = queryset.filter(
            Q(party_id=party_id) | Q(trips__vehicle__vendor_id=party_id)
        ).distinct()

    if category:
        queryset = queryset.filter(category=category)
    elif category_name == 'invoice':
        queryset = queryset.exclude(category__name__in=['Credit Note', 'Debit Note'])

    if start_date_str:
        queryset = queryset.filter(date__gte=start_date_str)
    if end_date_str:
        queryset = queryset.filter(date__lte=end_date_str)

    if bill_numbers_str:
        bill_nos = parse_number_range(bill_numbers_str)
        if bill_nos:
            if bill_kind in ('vendor', 'all'):
                queryset = queryset.filter(
                    Q(bill_no__in=bill_nos) | Q(customer_bill__bill_no__in=bill_nos)
                )
            else:
                queryset = queryset.filter(bill_no__in=bill_nos)

    bills = queryset.select_related('party', 'issuer', 'category', 'customer_bill').prefetch_related(
        'trips', 'bill_trips', 'bill_trips__trip', 'bill_trips__trip__vehicle'
    ).order_by(
        F('bill_no').asc(nulls_last=True),
        F('customer_bill__bill_no').asc(nulls_last=True),
        'date'
    )

    if not bills.exists():
        return None, "No invoices found matching the selected criteria."

    all_bill_contexts = []
    for bill in bills:
        bill_trips = sort_bill_trips(bill.bill_trips.select_related('trip', 'trip__vehicle'))
        invoice_items = group_trips_for_bill(bill, bill_trips=bill_trips)

        has_discount = False
        if bill.bill_type == 'Standard':
            has_discount = (bill.discount or 0) > 0
        else:
            has_discount = any((bt.discount or 0) > 0 for bt in bill_trips)

        has_lr = False
        if bill.bill_type != 'Standard':
            has_lr = any(bt.lr_no or (bt.trip and bt.trip.lr_no) for bt in bill_trips)

        total_weight = bill.standard_weight or 0 if bill.bill_type == 'Standard' else sum((bt.trip.weight or 0) for bt in bill_trips if bt.trip)

        all_bill_contexts.append({
            'bill': bill,
            'invoice_items': invoice_items,
            'bill_trips': bill_trips,
            'has_discount': has_discount,
            'has_lr': has_lr,
            'total_weight': total_weight,
        })

    return {
        'bill_contexts': all_bill_contexts,
        'issuer_id': issuer_id,
        'bill_kind': bill_kind,
        'is_bulk': True,
    }, None

@login_required
def bulk_print_invoices(request):
    """
    Renders an HTML page for browser printing of multiple invoices.
    """
    context, error = get_bulk_invoices_context(request)
    if error:
        messages.error(request, error)
        return redirect('bill-list')
    
    return render(request, 'ledger/bulk_bill_print_html.html', context)

