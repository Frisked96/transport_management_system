"""
Core CRUD views for Trip model.
"""
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
from django.views.generic import View, ListView, DetailView, CreateView, UpdateView, DeleteView, FormView
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.contrib import messages
from django.db.models import Q, Sum
from django.db import transaction
from django.utils import timezone
from transport_mgmt.utils import get_local_date
from django.forms import modelformset_factory
from django.core.cache import cache

from trips.models import Trip, Route
from trips.forms import TripForm, BaseTripFormSet
from .mixins import BaseTripPermissionMixin


class TripListView(LoginRequiredMixin, BaseTripPermissionMixin, ListView):
    """
    List view for trips, showing all trips in a list with filters and sorting.
    """
    model = Trip
    template_name = 'trips/trip_list.html'
    context_object_name = 'trips'
    paginate_by = 25
    
    def get_queryset(self):
        """Filter and sort trips based on user input and permissions"""
        queryset = self.get_queryset_for_user().with_payment_info().with_billing_info().select_related(
            'vehicle', 'vehicle__company_account', 'party', 'route', 'company_account'
        ).prefetch_related('lorry_receipts')
        
        # Search functionality
        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(
                Q(trip_number__icontains=search) |
                Q(party__name__icontains=search) |
                Q(pickup_location__icontains=search) |
                Q(delivery_location__icontains=search) |
                Q(route__pickup_location__icontains=search) |
                Q(route__delivery_location__icontains=search) |
                Q(vehicle__registration_plate__icontains=search) |
                Q(lr_no__icontains=search)
            )

        # LR Number Specific Search
        lr_search = self.request.GET.get('lr_search')
        if lr_search:
            queryset = queryset.filter(lr_no__icontains=lr_search)
        
        # Party filter
        party_id = self.request.GET.get('party')
        if party_id:
            queryset = queryset.filter(party_id=party_id)

        # Status filter (payment-based)
        status = self.request.GET.get('status')
        if status:
            queryset = queryset.filter(annotated_status=status)

        # Billing Status filter
        billing_status = self.request.GET.get('billing_status')
        if billing_status == 'unbilled':
            queryset = queryset.filter(annotated_is_billed=False)
        elif billing_status == 'billed':
            queryset = queryset.filter(annotated_is_billed=True)

        # GST Filter
        gst_filter = self.request.GET.get('gst_filter')
        if gst_filter == 'gst':
            queryset = queryset.filter(annotated_gst_type__in=['GST', 'IGST'])
        elif gst_filter == 'non_gst':
            queryset = queryset.filter(annotated_gst_type='NONE')
            
        # Quick Date filter
        date_filter = self.request.GET.get('date_filter')
        today = timezone.now().date()
        if date_filter == 'today':
            queryset = queryset.filter(date=today)
        elif date_filter == 'yesterday':
            queryset = queryset.filter(date=today - timedelta(days=1))
        elif date_filter == 'last_7_days':
            queryset = queryset.filter(date__gte=today - timedelta(days=7))

        # Date range filtering
        start_date = self.request.GET.get('start_date')
        end_date = self.request.GET.get('end_date')
        exact_date = self.request.GET.get('exact_date')
        
        if exact_date:
            try:
                queryset = queryset.filter(date=exact_date)
            except (ValueError, TypeError):
                pass
        else:
            if start_date:
                try:
                    queryset = queryset.filter(date__gte=start_date)
                except (ValueError, TypeError):
                    pass
            if end_date:
                try:
                    queryset = queryset.filter(date__lte=end_date)
                except (ValueError, TypeError):
                    pass

        # Sorting
        sort = self.request.GET.get('sort', '-date')
        sort_mapping = {
            'date': 'date',
            '-date': '-date',
            'trip_number': 'trip_number',
            '-trip_number': '-trip_number',
            'weight': 'weight',
            '-weight': '-weight',
            'revenue': 'annotated_revenue',
            '-revenue': '-annotated_revenue',
        }
        
        if sort in sort_mapping:
            queryset = queryset.order_by(sort_mapping[sort], '-created_at')
        else:
            queryset = queryset.order_by('-date', '-created_at')
            
        return queryset
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['status_choices'] = Trip.PAYMENT_STATUS_CHOICES
        context['current_status'] = self.request.GET.get('status', '')
        context['current_billing_status'] = self.request.GET.get('billing_status', '')
        context['current_gst_filter'] = self.request.GET.get('gst_filter', '')
        context['search_term'] = self.request.GET.get('search', '')
        context['current_lr_search'] = self.request.GET.get('lr_search', '')
        context['start_date'] = self.request.GET.get('start_date', '')
        context['end_date'] = self.request.GET.get('end_date', '')
        context['exact_date'] = self.request.GET.get('exact_date', '')
        context['current_sort'] = self.request.GET.get('sort', '-date')
        context['current_party'] = self.request.GET.get('party', '')
        context['date_filter'] = self.request.GET.get('date_filter', '')
        
        # Summary for the filtered queryset
        base_qs = self.object_list
        context['total_weight'] = base_qs.aggregate(total_weight=Sum('weight'))['total_weight'] or 0
        context['total_count'] = context['paginator'].count if 'paginator' in context else base_qs.count()
        
        return context


class TripDetailView(LoginRequiredMixin, BaseTripPermissionMixin, DetailView):
    """
    Detail view for a single trip.
    Uses prefetching + model properties to avoid parser stack overflow.
    """
    model = Trip
    template_name = 'trips/trip_detail.html'
    context_object_name = 'trip'
    
    def get_queryset(self):
        """
        Optimized queryset for detail view.
        We avoid complex annotations (with_payment_info) and use prefetching instead.
        """
        return self.get_queryset_for_user().select_related(
            'vehicle', 'vehicle__company_account', 'vehicle__vendor', 'party', 'driver', 'route', 'company_account'
        ).prefetch_related(
            'lorry_receipts',
            'lorry_receipts__company_account',
            'bills',
            'bills__party',
            'bills__category',
            'bills__financial_records',
            'bills__financial_records__category',
            'bills__financial_records__voucher',
            'bills__trips',
            'bills__adjustment_bills',
            'bills__adjustment_bills__category',
            'financial_records',
            'financial_records__category',
            'financial_records__party',
            'financial_records__voucher',
            'payment_allocations',
            'payment_allocations__financial_record',
            'payment_allocations__financial_record__category',
            'payment_allocations__financial_record__party',
            'payment_allocations__financial_record__voucher'
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        trip = self.object
        next_trip = trip.get_next_trip()
        toll_entries = list(trip.get_toll_entries(next_trip=next_trip))
        total_tolls = sum((t.amount for t in toll_entries), Decimal('0.00'))
        vendor_hire = trip.vendor_hire_amount or Decimal('0.00')
        total_expenses = total_tolls + vendor_hire
        net_profit = trip.total_revenue - total_expenses

        context['next_trip'] = next_trip
        context['toll_entries'] = toll_entries
        context['total_tolls'] = total_tolls
        context['toll_count'] = len(toll_entries)
        context['vendor_hire'] = vendor_hire
        context['total_expenses'] = total_expenses
        context['net_profit'] = net_profit
        context['net_trip_profit'] = net_profit
        voucher = trip.voucher
        context['voucher'] = voucher
        context['reference_number'] = voucher.voucher_number if voucher else None

        # Reuse prefetched payment allocations & direct records instead of re-querying
        all_allocs = list(trip.payment_allocations.all())
        alloc_fr_ids = {ta.financial_record_id for ta in all_allocs}
        direct_records = list(trip.financial_records.all())
        context['direct_trip_records'] = [
            rec for rec in direct_records
            if rec.record_type != 'Invoice' and rec.pk not in alloc_fr_ids and (not trip.party_id or rec.party_id == trip.party_id)
        ]
        context['customer_payment_allocations'] = [
            ta for ta in all_allocs
            if not trip.party_id or ta.financial_record.party_id == trip.party_id
        ]
        vendor_id = trip.vehicle.vendor_id if (trip.vehicle and trip.vehicle.is_attached) else None
        context['vendor_payment_allocations'] = [
            ta for ta in all_allocs
            if vendor_id and ta.financial_record.party_id == vendor_id
        ]
        context['vendor_direct_records'] = [
            rec for rec in direct_records
            if vendor_id and rec.record_type != 'Invoice' and rec.pk not in alloc_fr_ids and rec.party_id == vendor_id
        ]
        return context


TripFormSet = modelformset_factory(
    Trip,
    form=TripForm,
    formset=BaseTripFormSet,
    extra=1,
    can_delete=True
)


class TripCreateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """
    Consolidated dynamic trip entry view.
    Acts as both single and multi-trip creation interface.
    """
    permission_required = 'trips.add_trip'
    template_name = 'trips/trip_bulk_form.html'
    success_url = reverse_lazy('trip-list')

    def get_initial_data(self):
        initial = {}
        date_str = self.request.GET.get('date')
        if date_str:
            try:
                initial['date'] = datetime.strptime(date_str, '%Y-%m-%d').date()
            except (ValueError, TypeError):
                pass
        party_id = self.request.GET.get('party')
        if party_id:
            initial['party'] = party_id
        vehicle_id = self.request.GET.get('vehicle')
        if vehicle_id:
            initial['vehicle'] = vehicle_id
        route_id = self.request.GET.get('route')
        if route_id:
            initial['route'] = route_id
        return initial

    def get_context_data(self, **kwargs):
        context = kwargs
        routes = Route.objects.all().values('id', 'default_rate', 'route_type')
        route_rates = {str(r['id']): float(r['default_rate'] or 0) for r in routes}
        route_gst_types = {}
        for r in routes:
            if r['route_type'] == 'intra':
                route_gst_types[str(r['id'])] = 'IGST'
            elif r['route_type'] == 'none':
                route_gst_types[str(r['id'])] = 'NONE'
            else:
                route_gst_types[str(r['id'])] = 'GST'

        context['route_rates'] = route_rates
        context['route_gst_types'] = route_gst_types
        return context

    def get(self, request, *args, **kwargs):
        initial_list = [self.get_initial_data()]
        formset = TripFormSet(queryset=Trip.objects.none(), initial=initial_list)
        context = self.get_context_data(form=formset)
        return render(request, self.template_name, context)

    def post(self, request, *args, **kwargs):
        # Prevent rapid duplicate submissions
        post_data = request.POST.copy()
        post_data.pop('csrfmiddlewaretoken', None)
        fingerprint = hashlib.md5(str(sorted(post_data.items())).encode('utf-8')).hexdigest()
        cache_key = f"trip_submit_{request.user.id}_{fingerprint}"
        
        if not cache.add(cache_key, '1', timeout=10):
            messages.warning(request, "Your trips have already been submitted.")
            return redirect(self.success_url)

        # Handle legacy or direct single-form POST if formset management form is missing
        if 'form-TOTAL_FORMS' not in request.POST:
            form = TripForm(request.POST)
            if form.is_valid():
                trip = form.save(commit=False)
                trip.created_by = request.user
                if not trip.date:
                    trip.date = timezone.now().date()
                trip.save()
                messages.success(request, f'Trip {trip.trip_number} created successfully!')
                if '_save_new_date' in request.POST:
                    return redirect(f"{request.path}?date={trip.date.strftime('%Y-%m-%d')}")
                elif '_save_new_party' in request.POST and trip.party_id:
                    return redirect(f"{request.path}?party={trip.party_id}")
                return redirect(self.success_url)
            else:
                context = self.get_context_data(form=form)
                return render(request, 'trips/trip_form.html', context)

        # Standard formset processing
        formset = TripFormSet(request.POST, queryset=Trip.objects.none())
        if formset.is_valid():
            from accounts.signals import deferred_activity_logging
            from ledger.models import Sequence
            from ledger.signals import deferred_ledger_refresh

            with transaction.atomic():
                instances = formset.save(commit=False)
                if not instances:
                    return redirect(self.success_url)

                batch_voucher = None
                if len(instances) > 1:
                    from ledger.services import VoucherService
                    from ledger.models import FinancialVoucher
                    first_party = instances[0].party
                    same_party = all(inst.party == first_party for inst in instances)
                    batch_party = first_party if same_party else None
                    first_date = instances[0].date or get_local_date()
                    veh_accounts = {
                        inst.effective_company_account
                        for inst in instances
                        if inst.effective_company_account
                    }
                    account = next(iter(veh_accounts)) if len(veh_accounts) == 1 else None

                    batch_voucher = VoucherService.create_voucher(
                        date=first_date,
                        voucher_type=FinancialVoucher.VOUCHER_TYPE_TRIP_ACCRUAL,
                        created_by=request.user,
                        party=batch_party,
                        account=account,
                        description=f"Bulk Trip Creation ({len(instances)} Trips)"
                    )

                seq_counts = Counter()
                entry_records_needed = 0
                for inst in instances:
                    if not inst.trip_number and inst.vehicle_id:
                        seq_counts[f"trip_total_{inst.vehicle_id}"] += 1
                    if inst.party_id:
                        entry_records_needed += 1
                    if (
                        inst.vehicle_id
                        and inst.vehicle.is_attached
                        and inst.vehicle.vendor_id
                        and (inst.vendor_hire_amount or 0) > 0
                    ):
                        entry_records_needed += 1
                if entry_records_needed:
                    seq_counts['financial_record_entry_number'] = entry_records_needed

                with deferred_ledger_refresh(), deferred_activity_logging(), Sequence.reserve_batch(seq_counts):
                    if batch_voucher:
                        batch_voucher._defer_totals_update = True
                    try:
                        for instance in instances:
                            instance.created_by = request.user
                            if not instance.date:
                                instance.date = timezone.now().date()
                            if batch_voucher:
                                instance._batch_voucher = batch_voucher
                            instance._defer_trip_number_recalc = True
                            try:
                                instance.save()
                            finally:
                                if hasattr(instance, '_defer_trip_number_recalc'):
                                    del instance._defer_trip_number_recalc
                    finally:
                        if batch_voucher and hasattr(batch_voucher, '_defer_totals_update'):
                            del batch_voucher._defer_totals_update

                    # Recalculate trip numbers once per vehicle if any trip was inserted before an existing date
                    min_date_by_vehicle = {}
                    vehicles_by_id = {}
                    for inst in instances:
                        if inst.vehicle_id and inst.date:
                            vehicles_by_id[inst.vehicle_id] = inst.vehicle
                            prev_min = min_date_by_vehicle.get(inst.vehicle_id)
                            if prev_min is None or inst.date < prev_min:
                                min_date_by_vehicle[inst.vehicle_id] = inst.date
                    if min_date_by_vehicle:
                        from django.db.models import Q
                        out_of_order_q = Q()
                        for vid, min_dt in min_date_by_vehicle.items():
                            out_of_order_q |= Q(vehicle_id=vid, date__gt=min_dt)
                        vehicles_needing_recalc = set(
                            Trip.objects.filter(out_of_order_q).values_list('vehicle_id', flat=True).distinct()
                        )
                        for vid in vehicles_needing_recalc:
                            Trip.recalculate_vehicle_trip_numbers(vehicles_by_id[vid])

                    if batch_voucher:
                        batch_voucher.update_totals()

            count = len(instances)
            trip_str = "Trip" if count == 1 else "Trips"
            messages.success(request, f'{count} {trip_str} created successfully!')

            if '_save_and_add' in request.POST and instances:
                last_trip = instances[-1]
                return redirect(f"{request.path}?date={last_trip.date.strftime('%Y-%m-%d')}&party={last_trip.party_id}")

            return redirect(self.success_url)
        else:
            messages.error(request, "There were errors saving the trips. Please correct the highlighted fields below.")
            context = self.get_context_data(form=formset)
            return render(request, self.template_name, context)


TripBulkCreateView = TripCreateView


class TripUpdateView(LoginRequiredMixin, PermissionRequiredMixin, UpdateView):
    """
    Update view for existing trips.
    """
    model = Trip
    form_class = TripForm
    template_name = 'trips/trip_form.html'
    permission_required = 'trips.change_trip'

    def _redirect_if_billed(self, request):
        trip = self.get_object()
        if trip.is_billed:
            messages.error(
                request,
                f"Trip {trip.trip_number} is already billed and cannot be edited. Delete the associated bill first."
            )
            return redirect('trip-detail', pk=trip.pk)
        return None

    def get(self, request, *args, **kwargs):
        guard = self._redirect_if_billed(request)
        if guard:
            return guard
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        guard = self._redirect_if_billed(request)
        if guard:
            return guard
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, 'Trip updated successfully!')
        return response
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        routes = Route.objects.all().values('id', 'default_rate', 'route_type')
        context['route_rates'] = {str(r['id']): float(r['default_rate'] or 0) for r in routes}
        route_gst_types = {}
        for r in routes:
            if r['route_type'] == 'intra':
                route_gst_types[str(r['id'])] = 'IGST'
            elif r['route_type'] == 'none':
                route_gst_types[str(r['id'])] = 'NONE'
            else:
                route_gst_types[str(r['id'])] = 'GST'
        context['route_gst_types'] = route_gst_types
        return context

    def get_success_url(self):
        return reverse_lazy('trip-detail', kwargs={'pk': self.object.pk})


class TripDeleteView(LoginRequiredMixin, PermissionRequiredMixin, DeleteView):
    """
    Delete view for trips
    """
    model = Trip
    template_name = 'trips/trip_confirm_delete.html'
    permission_required = 'trips.delete_trip'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        trip = self.get_object()
        context['blocking_bills'] = list(
            trip.bills.select_related('party', 'category').order_by('customer_bill_id', 'date')
        )
        return context

    def get_success_url(self):
        return reverse_lazy('trip-list')

    def _block_if_billed(self, trip):
        blocking_bills = list(trip.bills.select_related('party', 'category'))
        if blocking_bills:
            bill_refs = ", ".join(b.display_invoice_number for b in blocking_bills)
            messages.error(
                self.request,
                f"Cannot delete Trip {trip.trip_number} because it is linked to bill(s): {bill_refs}. "
                "Please delete the linked Customer and/or Vendor bill(s) first."
            )
            return redirect('trip-detail', pk=trip.pk)
        return None

    def form_valid(self, form):
        self.object = self.get_object()
        blocked_resp = self._block_if_billed(self.object)
        if blocked_resp is not None:
            return blocked_resp
        messages.success(self.request, 'Trip deleted successfully!')
        return super().form_valid(form)

    def delete(self, request, *args, **kwargs):
        self.object = self.get_object()
        blocked_resp = self._block_if_billed(self.object)
        if blocked_resp is not None:
            return blocked_resp
        messages.success(self.request, 'Trip deleted successfully!')
        return super().delete(request, *args, **kwargs)
