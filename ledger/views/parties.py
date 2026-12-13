"""
Party CRUD views and Party AJAX endpoints.
"""
from django.views.generic import ListView, DetailView, CreateView, UpdateView, DeleteView
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.contrib.auth.decorators import login_required
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse_lazy
from django.contrib import messages
from django.db.models import Q, Sum, F, DecimalField, Value, Case, When, OuterRef, Count, prefetch_related_objects
from django.utils import timezone
from decimal import Decimal, InvalidOperation, DecimalException
from datetime import datetime
import json
from django.http import JsonResponse, HttpResponse

from ledger.models import FinancialRecord, Party, CompanyAccount, TripAllocation, TransactionCategory, Bill, BillTrip
from ledger.forms import PartyForm
from trips.models import Trip
from ledger.views.base import BaseLedgerPermissionMixin
from ledger.utils import format_indian_comma, format_balance, sort_trips_for_bill_generation

class PartyListView(LoginRequiredMixin, PermissionRequiredMixin, BaseLedgerPermissionMixin, ListView):
    """
    List view for parties
    """
    model = Party
    template_name = 'ledger/party_list.html'
    context_object_name = 'parties'
    permission_required = 'ledger.view_party'
    paginate_by = 25
    
    def get_queryset(self):
        # Drivers have no access
        if self.has_driver_permission():
            return Party.objects.none()
            
        queryset = Party.objects.all()
        
        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) |
                Q(phone_number__icontains=search) |
                Q(state__icontains=search)
            )
            
        sort = self.request.GET.get('sort', 'name')
        if sort == 'most_outstanding':
            queryset = queryset.order_by('-current_balance_cached')
        elif sort == 'most_payable':
            queryset = queryset.order_by('current_balance_cached')
        elif sort == 'name':
            queryset = queryset.order_by('name')
        else:
            queryset = queryset.order_by('name')

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['current_sort'] = self.request.GET.get('sort', 'name')
        return context

from django.core.paginator import Paginator

class PartyDetailView(LoginRequiredMixin, PermissionRequiredMixin, BaseLedgerPermissionMixin, DetailView):
    """
    Detail view for a party
    """
    model = Party
    template_name = 'ledger/party_detail.html'
    context_object_name = 'party'
    permission_required = 'ledger.view_party'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        
        # 1. Trips Pagination (Operations Tab)
        # Optimized with prefetching for bills and allocations to support accurate Python-side balance calculations
        is_creditor = (self.object.party_type == Party.TYPE_CREDITOR)
        if is_creditor:
            trips_base_qs = Trip.objects.filter(vehicle__vendor=self.object)
        else:
            trips_base_qs = Trip.objects.filter(party=self.object)

        trips_qs = trips_base_qs.select_related(
            'vehicle', 'route', 'party'
        ).prefetch_related(
            'bills',
            'bills__party',
            'bills__category'
        ).with_payment_info().with_billing_info().order_by('-date', '-created_at')

        billed_filter = self.request.GET.get('billed')
        if billed_filter == 'unbilled':
            if is_creditor:
                trips_qs = trips_qs.filter(annotated_is_creditor_billed=False)
            else:
                trips_qs = trips_qs.filter(annotated_is_billed=False)
        elif billed_filter == 'customer_billed' and is_creditor:
            trips_qs = trips_qs.filter(annotated_is_billed=True, annotated_is_creditor_billed=False)
        elif billed_filter == 'billed':
            if is_creditor:
                trips_qs = trips_qs.filter(annotated_is_creditor_billed=True)
            else:
                trips_qs = trips_qs.filter(annotated_is_billed=True)

        trips_paginator = Paginator(trips_qs, 25)
        trips_page_num = self.request.GET.get('page')
        context['trips'] = trips_paginator.get_page(trips_page_num)
        context['billed_filter'] = billed_filter

        # 2. Financial Records Pagination (Ledger Tab)
        # We need a separate page parameter for ledger
        ledger_page_num = self.request.GET.get('ledger_page', 1)
        ledger_page_size = 50

        # Compute running balances using lightweight scalar tuples so only the current
        # page's FinancialRecord objects are instantiated from the database.
        party_type = self.object.party_type
        chronological_rows = list(
            self.object.financial_records.order_by('date', 'created_at', 'id').values_list(
                'id',
                'amount',
                'record_type',
                'category__name',
                'category__type',
                'associated_bill__category__name',
                'associated_bill__customer_bill_id',
            )
        )
        running_bal = self.object.opening_balance
        id_and_balances = []
        for rec_id, amount, record_type, cat_name, cat_type, bill_cat_name, customer_bill_id in chronological_rows:
            debit, credit = FinancialRecord.compute_party_debit_credit(
                party_type=party_type,
                amount=amount,
                is_invoice=(record_type == FinancialRecord.RECORD_TYPE_INVOICE),
                cat_name=cat_name,
                cat_type=cat_type,
                bill_cat_name=bill_cat_name,
                is_lorry_hire_bill=(customer_bill_id is not None),
            )
            running_bal += (debit or Decimal('0')) - (credit or Decimal('0'))
            id_and_balances.append((rec_id, running_bal))

        # Sort back to newest-first and paginate before hydrating full model instances
        id_and_balances.reverse()
        ledger_paginator = Paginator(id_and_balances, ledger_page_size)
        ledger_page = ledger_paginator.get_page(ledger_page_num)

        page_pairs = list(ledger_page.object_list)
        if page_pairs:
            page_ids = [rec_id for rec_id, _ in page_pairs]
            records_by_id = self.object.financial_records.select_related(
                'category',
                'party',
                'account',
                'paid_by_party',
                'adjustment_target_party',
                'associated_tyre',
                'associated_trip',
                'associated_bill',
                'associated_bill__category',
                'associated_bill__original_bill',
            ).in_bulk(page_ids)
            page_records = []
            for rec_id, bal in page_pairs:
                rec = records_by_id.get(rec_id)
                if rec is not None:
                    rec.running_balance = bal
                    page_records.append(rec)

            # Prefetch linked allocations & trips only for the current page slice
            prefetch_related_objects(
                page_records,
                'bill_allocations__bill',
                'bill_allocations__bill__original_bill',
                'allocations__trip__bills__party',
                'allocations__trip__bills__category',
                'associated_trip__bills__party',
                'associated_trip__bills__category',
            )
            ledger_page.object_list = page_records
        else:
            ledger_page.object_list = []

        context['financial_records'] = ledger_page
        context['ledger_page_obj'] = ledger_page

        # Get Bills with prefetching
        bills_qs = self.object.bills.select_related('issuer', 'category', 'customer_bill').prefetch_related(
            'trips'
        ).with_payment_info().order_by('-date', '-category__name', '-bill_no')
        
        bills_page_num = self.request.GET.get('bills_page', 1)
        bills_paginator = Paginator(bills_qs, 25)
        context['bills'] = bills_paginator.get_page(bills_page_num)
        # Use model properties for accurate totals (They are more inclusive of manual entries)
        context['total_revenue'] = self.object.total_billed
        context['total_received'] = self.object.total_received
        context['balance'] = self.object.current_balance
        context['payment_out_category'] = TransactionCategory.objects.filter(name='Payment Out').first()
        context['company_accounts'] = CompanyAccount.objects.all().order_by('name')
        
        return context

class PartyCreateView(LoginRequiredMixin, PermissionRequiredMixin, CreateView):
    """
    Create view for new party
    """
    model = Party
    form_class = PartyForm
    template_name = 'ledger/party_form.html'
    permission_required = 'ledger.add_party'
    
    def get_success_url(self):
        return reverse_lazy('party-detail', kwargs={'pk': self.object.pk})
        
    def form_valid(self, form):
        messages.success(self.request, 'Party created successfully!')
        return super().form_valid(form)

class PartyUpdateView(LoginRequiredMixin, PermissionRequiredMixin, UpdateView):
    """
    Update view for existing party
    """
    model = Party
    form_class = PartyForm
    template_name = 'ledger/party_form.html'
    permission_required = 'ledger.change_party'
    
    def get_success_url(self):
        return reverse_lazy('party-detail', kwargs={'pk': self.object.pk})

    def form_valid(self, form):
        messages.success(self.request, 'Party updated successfully!')
        return super().form_valid(form)

class PartyDeleteView(LoginRequiredMixin, PermissionRequiredMixin, DeleteView):
    """
    Delete view for party
    """
    model = Party
    template_name = 'ledger/party_confirm_delete.html'
    permission_required = 'ledger.delete_party'
    success_url = reverse_lazy('party-list')
    
    def delete(self, request, *args, **kwargs):
        messages.success(self.request, 'Party deleted successfully!')
        return super().delete(request, *args, **kwargs)


# --- Account Views ---



def _collect_record_target_contributions(record, fk_id_attr, alloc_rel, alloc_target_id_attr):
    """
    Collects deduplicated target IDs and per-target contribution amounts for a
    FinancialRecord being edited. Allocations take precedence over the direct FK,
    so a record carrying both never double-counts the same target.
    """
    include_ids = set()
    contributions = {}
    if not record or record.record_type == FinancialRecord.RECORD_TYPE_INVOICE:
        return include_ids, contributions

    rec_amount = record.amount or Decimal('0')
    alloc_targets = {}
    for alloc in getattr(record, alloc_rel).all():
        target_id = getattr(alloc, alloc_target_id_attr, None)
        if target_id:
            include_ids.add(target_id)
            alloc_targets[target_id] = alloc_targets.get(target_id, Decimal('0')) + (alloc.amount or Decimal('0'))

    contributions.update(alloc_targets)

    direct_target_id = getattr(record, fk_id_attr, None)
    if direct_target_id:
        include_ids.add(direct_target_id)
        if direct_target_id not in alloc_targets:
            contributions[direct_target_id] = contributions.get(direct_target_id, Decimal('0')) + rec_amount

    # Sibling fallback for TDS/deduction records without a direct target link
    if not include_ids and record.voucher:
        sibling_target_ids = set()
        v_records = record.voucher.financial_records.exclude(pk=record.pk).prefetch_related(alloc_rel).all()
        for vr in v_records:
            vr_direct_id = getattr(vr, fk_id_attr, None)
            if vr_direct_id:
                sibling_target_ids.add(vr_direct_id)
            for va in getattr(vr, alloc_rel).all():
                va_target_id = getattr(va, alloc_target_id_attr, None)
                if va_target_id:
                    sibling_target_ids.add(va_target_id)
        for tid in sibling_target_ids:
            include_ids.add(tid)
            contributions[tid] = contributions.get(tid, Decimal('0')) + rec_amount

    return include_ids, contributions


def get_party_unpaid_trips(request):
    """
    AJAX endpoint to get unpaid trips for a party (used in payment distribution).
    Supports both Debtor (customer) parties and Creditor (vendor) parties.
    """
    party_id = request.GET.get('target_party_id') or request.GET.get('party_id')
    if not party_id:
        return JsonResponse({'trips': []})
    
    record_id = request.GET.get('record_id')
    include_trip_id = request.GET.get('include_trip_id')
    role = request.GET.get('role')
    
    include_ids = set()
    record_contributions = {}
    
    if include_trip_id:
        for part in str(include_trip_id).split(','):
            part = part.strip()
            if part.isdigit():
                include_ids.add(int(part))
                
    if record_id:
        try:
            record = FinancialRecord.objects.filter(pk=record_id).select_related(
                'associated_trip', 'category', 'voucher'
            ).prefetch_related('allocations').first()
            rec_ids, rec_contribs = _collect_record_target_contributions(
                record, 'associated_trip_id', 'allocations', 'trip_id'
            )
            include_ids.update(rec_ids)
            for k, v in rec_contribs.items():
                record_contributions[k] = record_contributions.get(k, Decimal('0')) + v
        except Exception:
            pass
    
    try:
        from django.db import models
        from django.db.models import Sum
        from ledger.models import TransactionCategory

        party_obj = Party.objects.filter(pk=party_id).first()
        is_vendor_mode = bool(
            party_obj and (
                party_obj.party_type == Party.TYPE_CREDITOR or
                (party_obj.party_type == Party.TYPE_BOTH and role == 'vendor')
            )
        )

        if is_vendor_mode:
            base_filter = models.Q(vehicle__vendor_id=party_id)
            if include_ids:
                base_filter |= models.Q(id__in=include_ids)
            trips = list(
                Trip.objects.filter(base_filter)
                .select_related('vehicle', 'route', 'party')
                .prefetch_related('bills', 'bills__party', 'bills__category')
                .order_by('date')
            )

            trip_ids = [t.id for t in trips]
            allocs_map = {}
            directs_map = {}
            if trip_ids:
                for row in (
                    TripAllocation.objects.filter(trip_id__in=trip_ids, financial_record__party_id=party_id)
                    .values('trip_id')
                    .annotate(total=Sum('amount'))
                ):
                    allocs_map[row['trip_id']] = Decimal(str(row['total'] or 0))

                for row in (
                    FinancialRecord.objects.filter(associated_trip_id__in=trip_ids, party_id=party_id)
                    .exclude(record_type=FinancialRecord.RECORD_TYPE_INVOICE)
                    .exclude(allocations__trip_id__in=trip_ids)
                    .filter(
                        models.Q(category__name='Payment Out') |
                        models.Q(category__type=TransactionCategory.TYPE_INCOME) |
                        models.Q(category__name__in=["Deductions", "TDS", "Shortage", "Debit Note"])
                    )
                    .values('associated_trip_id')
                    .annotate(total=Sum('amount'))
                ):
                    directs_map[row['associated_trip_id']] = Decimal(str(row['total'] or 0))

            data = []
            for trip in trips:
                contributed = record_contributions.get(trip.id, Decimal('0'))
                total_hire = Decimal(str(trip.vendor_hire_amount or 0))
                orig_received = allocs_map.get(trip.id, Decimal('0')) + directs_map.get(trip.id, Decimal('0'))
                orig_balance = max(Decimal('0'), total_hire - orig_received)

                adj_received = max(Decimal('0'), orig_received - contributed)
                adj_balance = max(Decimal('0'), orig_balance + contributed)

                if trip.id not in include_ids and (total_hire <= Decimal('0') or adj_balance <= Decimal('0')):
                    continue

                cr_bill = trip.creditor_bill
                data.append({
                    'id': trip.id,
                    'trip_number': trip.trip_number,
                    'lr_no': trip.lr_no or '',
                    'vehicle': trip.vehicle.registration_plate if trip.vehicle else 'No Vehicle',
                    'date': trip.date.strftime('%d/%m/%Y') if trip.date else '',
                    'route': str(trip.route) if trip.route else (f"{trip.pickup_location} → {trip.delivery_location}" if trip.pickup_location else ''),
                    'customer_name': trip.party.name if trip.party else '',
                    'creditor_bill_no': cr_bill.display_invoice_number if cr_bill else '',
                    'total': float(total_hire),
                    'received': float(adj_received),
                    'balance': float(adj_balance),
                    'label': f"{(trip.date.strftime('%d/%m/%Y') if trip.date else '')} - {trip.vehicle.registration_plate if trip.vehicle else ''} (Vendor Due: ₹{adj_balance:,.2f})",
                })
            return JsonResponse({'trips': data})

        base_filter = models.Q(party_id=party_id)
        if include_ids:
            base_filter |= models.Q(id__in=include_ids)
        base_qs = Trip.objects.with_payment_info().filter(base_filter)
        if include_ids:
            trips = base_qs.filter(
                models.Q(id__in=include_ids) | ~models.Q(annotated_status=Trip.PAYMENT_STATUS_PAID)
            ).select_related('vehicle', 'route').order_by('date')
        else:
            trips = base_qs.exclude(
                annotated_status=Trip.PAYMENT_STATUS_PAID
            ).select_related('vehicle', 'route').order_by('date')
        
        data = []
        for trip in trips:
            contributed = record_contributions.get(trip.id, Decimal('0'))
            
            orig_received = Decimal(str(trip.amount_received))
            orig_balance = Decimal(str(trip.outstanding_balance))
            
            adj_received = max(Decimal('0'), orig_received - contributed)
            adj_balance = max(Decimal('0'), orig_balance + contributed)
            
            # If not in include_ids and adjusted balance is 0 or less, skip it
            if trip.id not in include_ids and adj_balance <= Decimal('0'):
                continue
                
            data.append({
                'id': trip.id,
                'trip_number': trip.trip_number,
                'lr_no': trip.lr_no or '',
                'vehicle': trip.vehicle.registration_plate if trip.vehicle else 'No Vehicle',
                'date': trip.date.strftime('%d/%m/%Y') if trip.date else '',
                'route': str(trip.route) if trip.route else (f"{trip.pickup_location} → {trip.delivery_location}" if trip.pickup_location else ''),
                'total': float(trip.total_revenue),
                'received': float(adj_received),
                'balance': float(adj_balance),
                'label': f"{(trip.date.strftime('%d/%m/%Y') if trip.date else '')} - {trip.vehicle.registration_plate if trip.vehicle else ''} (Pending: ₹{adj_balance:,.2f})",
            })
        
        return JsonResponse({'trips': data})
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return JsonResponse({'error': str(e), 'detail': 'Check server logs for traceback'}, status=400)

@login_required
def get_bill_balance(request):
    """
    AJAX endpoint to get outstanding balance for a bill
    """
    bill_id = request.GET.get('bill_id')
    if not bill_id:
        return JsonResponse({'balance': 0})

    try:
        bill = get_object_or_404(Bill, pk=bill_id)
        return JsonResponse({
            'balance': float(bill.outstanding_balance),
            'total': float(bill.rounded_total),
            'received': float(bill.amount_received),
            'subtotal': float(bill.subtotal),
        })
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return JsonResponse({'error': str(e), 'detail': 'Check server logs for traceback'}, status=400)

@login_required
def get_trip_balance(request):
    """
    AJAX endpoint to get outstanding balance and details for a trip
    """
    trip_id = request.GET.get('trip_id')
    if not trip_id:
        return JsonResponse({'balance': 0})

    try:
        trip = get_object_or_404(
            Trip.objects.with_payment_info().select_related('vehicle', 'route', 'party'),
            pk=trip_id
        )
        return JsonResponse({
            'id': trip.id,
            'trip_number': trip.trip_number,
            'vehicle': trip.vehicle.registration_plate if trip.vehicle else 'No Vehicle',
            'date': trip.date.strftime('%d/%m/%Y') if trip.date else '',
            'route': str(trip.route) if trip.route else (f"{trip.pickup_location} → {trip.delivery_location}" if trip.pickup_location else ''),
            'party_id': trip.party_id,
            'party_name': trip.party.name if trip.party else '',
            'total': float(trip.total_revenue),
            'received': float(trip.amount_received),
            'balance': float(trip.outstanding_balance),
            'lr_no': trip.lr_no or '',
        })
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return JsonResponse({'error': str(e), 'detail': 'Check server logs for traceback'}, status=400)

@login_required
def get_party_unbilled_trips(request):
    """
    AJAX endpoint to get unbilled/available trips for a party
    """
    party_id = request.GET.get('party_id')
    bill_id = request.GET.get('bill_id')
    
    if not party_id:
        return JsonResponse({'trips': []})
    
    try:
        # Show trips for this party with vehicle and vendor pre-fetched
        qs = Trip.objects.filter(party_id=party_id).select_related('vehicle', 'vehicle__vendor')
        
        if bill_id:
            # Include currently selected trips for this bill + unbilled ones
            qs = qs.filter(Q(bills__isnull=True) | Q(bills__id=bill_id))
        else:
            qs = qs.filter(bills__isnull=True)
            
        trips = list(qs.distinct().order_by('-date', '-created_at'))
        
        # Batch fetch BillTrip data if bill_id provided to avoid N queries in loop
        bill_trips_map = {}
        if bill_id and trips:
            for bt in BillTrip.objects.filter(bill_id=bill_id, trip__in=trips):
                bill_trips_map[bt.trip_id] = bt

        trips = sort_trips_for_bill_generation(trips, bill_trips_map=bill_trips_map)

        data = []
        for trip in trips:
            lr_no = trip.lr_no or ''
            discount = 0.0

            # If editing a bill, get the specific LR No or Discount saved for this bill
            if bill_id:
                bt = bill_trips_map.get(trip.id)
                if bt:
                    lr_no = bt.lr_no or ''
                    discount = float(bt.discount or 0)

            is_attached = bool(trip.vehicle and trip.vehicle.is_attached)
            vendor_name = trip.vehicle.vendor.name if (is_attached and trip.vehicle.vendor) else ''
            vendor_id = trip.vehicle.vendor_id if (is_attached and trip.vehicle.vendor) else None
            vendor_hire_amount = float(trip.vendor_hire_amount or 0)

            data.append({
                'id': trip.id,
                'date': trip.date.strftime('%d %b %Y') if trip.date else '',
                'vehicle': trip.vehicle.registration_plate,
                'pickup': trip.pickup_location,
                'delivery': trip.delivery_location,
                'weight': float(trip.weight or 0),
                'rate': float(trip.rate_per_ton or 0),
                'revenue': float(trip.revenue or 0),
                'gst_type': trip.gst_type, # IGST or GST
                'lr_no': lr_no,
                'discount': discount,
                'is_attached': is_attached,
                'vendor_id': vendor_id,
                'vendor_name': vendor_name,
                'vendor_hire_amount': vendor_hire_amount,
            })        
        return JsonResponse({'trips': data})
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return JsonResponse({'error': str(e), 'detail': 'Check server logs for traceback'}, status=400)


# --- Bill Views ---



def get_party_bills(request):
    """
    AJAX endpoint to get bills for a party (excluding adjustment notes).
    Supports target_party_id for on-behalf third-party payments.
    Can include bills associated with a specific FinancialRecord being edited,
    or explicitly included bill IDs, with balances adjusted to reflect their pending
    amount before this record was applied.
    Uses prefetching + Python calculation to avoid SQLite parser stack overflow.
    """
    party_id = request.GET.get('target_party_id') or request.GET.get('party_id')
    unpaid_only = request.GET.get('unpaid_only') == 'true'
    include_bill_id = request.GET.get('include_bill_id')
    record_id = request.GET.get('record_id')

    if not party_id:
        return JsonResponse({'bills': []})

    include_ids = set()
    record_contributions = {}

    if include_bill_id:
        for part in str(include_bill_id).split(','):
            part = part.strip()
            if part.isdigit():
                include_ids.add(int(part))

    if record_id:
        try:
            record = FinancialRecord.objects.filter(pk=record_id).select_related(
                'associated_bill', 'category', 'voucher'
            ).prefetch_related('bill_allocations').first()
            rec_ids, rec_contribs = _collect_record_target_contributions(
                record, 'associated_bill_id', 'bill_allocations', 'bill_id'
            )
            include_ids.update(rec_ids)
            for k, v in rec_contribs.items():
                record_contributions[k] = record_contributions.get(k, Decimal('0')) + v
        except Exception:
            pass

    try:
        from django.db import models
        
        base_filter = models.Q(party_id=party_id)
        if include_ids:
            base_filter |= models.Q(id__in=include_ids)

        if unpaid_only:
            if include_ids:
                base_filter &= (models.Q(outstanding_balance_cached__gt=0) | models.Q(id__in=include_ids))
            else:
                base_filter &= models.Q(outstanding_balance_cached__gt=0)

        bills_qs = Bill.objects.filter(
            base_filter
        ).select_related('issuer', 'category', 'party').filter(
            models.Q(category__isnull=True) | ~models.Q(category__name__in=['Credit Note', 'Debit Note'])
        ).order_by('-date', '-id')

        bills_list = list(bills_qs)
        veh_map = {}
        if bills_list:
            bill_ids = [b.id for b in bills_list]
            seen_v_by_bill = {}
            for b_id, bt_lr, trip_lr, v_id, v_plate in BillTrip.objects.filter(
                bill_id__in=bill_ids
            ).values_list(
                'bill_id',
                'lr_no',
                'trip__lr_no',
                'trip__vehicle_id',
                'trip__vehicle__registration_plate',
            ):
                if not v_id:
                    continue
                seen = seen_v_by_bill.setdefault(b_id, set())
                if v_id not in seen:
                    seen.add(v_id)
                    veh_map.setdefault(b_id, []).append({
                        'id': v_id,
                        'plate': v_plate or '',
                        'lr_no': bt_lr or trip_lr or '',
                    })

        data = []
        for bill in bills_list:
            # Python-side calculation using prefetched / cached bill values
            orig_outstanding = bill.outstanding_balance
            contributed = record_contributions.get(bill.id, Decimal('0'))
            adj_outstanding = max(Decimal('0'), orig_outstanding + contributed)
            
            # Skip paid bills UNLESS specifically requested to include it (for editing)
            if unpaid_only and bill.id not in include_ids and adj_outstanding <= 0:
                continue

            data.append({
                'id': bill.id,
                'bill_number': bill.bill_number or 'Draft',
                'date': bill.date.strftime('%d/%m/%Y'),
                'outstanding': float(adj_outstanding),
                'total': float(bill.rounded_total),
                'subtotal': float(bill.subtotal),
                'label': f"{bill.bill_number or 'Draft'} - {bill.date.strftime('%d/%m/%Y')} (Pending: ₹{adj_outstanding:,.2f})",
                'vehicles': veh_map.get(bill.id, [])
            })

        return JsonResponse({'bills': data})
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return JsonResponse({'error': str(e), 'detail': 'Check server logs for traceback'}, status=400)

