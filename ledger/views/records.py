"""
FinancialRecord CRUD views and Financial Summary dashboard.
"""
from django.views.generic import ListView, DetailView, CreateView, UpdateView, DeleteView
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.contrib.auth.decorators import login_required, permission_required
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse_lazy
from django.contrib import messages
from django.db import transaction
from django.db.models import Q, Sum, F, DecimalField, Value, Case, When, OuterRef, Count, Max
from django.utils import timezone
from decimal import Decimal, InvalidOperation, DecimalException
from datetime import datetime
import json
from django.http import JsonResponse, HttpResponse

from ledger.models import FinancialRecord, FinancialVoucher, Party, CompanyAccount, TripAllocation, BillAllocation, TransactionCategory, Bill, BillTrip, TollRecharge
from ledger.forms import FinancialRecordForm
from trips.models import Trip
from ledger.services import BalanceService, BillingService, TripFinancialService
from ledger.signals import deferred_ledger_refresh
from ledger.signals.context import queue_bill_refresh, queue_trip_refresh
from ledger.views.base import BaseLedgerPermissionMixin
from ledger.utils import format_indian_comma, format_balance
from transport_mgmt.utils import get_local_iso_timestamp

class FinancialRecordListView(LoginRequiredMixin, PermissionRequiredMixin, BaseLedgerPermissionMixin, ListView):
    """
    List view for financial records with permission-based filtering.
    Acts as a Financial Dashboard.
    """
    model = FinancialRecord
    template_name = 'ledger/financialrecord_list.html'
    context_object_name = 'financial_records'
    permission_required = 'ledger.can_view_financial_records'
    paginate_by = 25
    
    def get_queryset(self):
        """Filter financial records based on user permissions"""
        # Drivers have no access to financial records
        if self.has_driver_profile():
            return FinancialRecord.objects.none()
        
        queryset = FinancialRecord.objects.all().select_related(
            'category', 'party', 'account', 'driver__user', 'voucher',
            'associated_trip__vehicle', 'associated_trip__route',
            'associated_bill__party', 'associated_bill__category',
            'associated_tyre', 'associated_document_renewal__document__vehicle'
        ).prefetch_related(
            'allocations__trip__vehicle', 'bill_allocations__bill'
        )
        
        # Category filter
        category_id = self.request.GET.get('category')
        if category_id:
            queryset = queryset.filter(category_id=category_id)

        # Account filter
        account_id = self.request.GET.get('account')
        if account_id:
            queryset = queryset.filter(account_id=account_id)
        
        # Trip filter
        trip_id = self.request.GET.get('trip')
        if trip_id:
            queryset = queryset.filter(associated_trip_id=trip_id)
        
        # Party filter
        party_id = self.request.GET.get('party')
        if party_id:
            queryset = queryset.filter(party_id=party_id)
        
        # Date range filter
        start_date = self.request.GET.get('start_date')
        end_date = self.request.GET.get('end_date')
        if start_date:
            queryset = queryset.filter(date__gte=start_date)
        if end_date:
            queryset = queryset.filter(date__lte=end_date)
        
        # General text search filter
        search = self.request.GET.get('search', '').strip()
        if search:
            search_q = (
                Q(description__icontains=search) |
                Q(party__name__icontains=search) |
                Q(account__name__icontains=search) |
                Q(category__name__icontains=search) |
                Q(voucher__voucher_number__icontains=search) |
                Q(associated_trip__trip_number__icontains=search) |
                Q(associated_trip__lr_no__icontains=search) |
                Q(associated_trip__vehicle__registration_plate__icontains=search) |
                Q(associated_bill__bill_number__icontains=search) |
                Q(allocations__trip__trip_number__icontains=search) |
                Q(bill_allocations__bill__bill_number__icontains=search)
            )
            if search.isdigit():
                search_q |= Q(entry_number=search) | Q(id=search)
            queryset = queryset.filter(search_q).distinct()

        # Strict newest to oldest ordering
        return queryset.order_by('-date', '-id')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['category_choices'] = TransactionCategory.objects.all()
        context['current_category'] = self.request.GET.get('category', '')
        context['account_choices'] = CompanyAccount.objects.all().order_by('name')
        context['current_account'] = self.request.GET.get('account', '')
        context['party_choices'] = Party.objects.all().order_by('name')
        context['current_party'] = self.request.GET.get('party', '')
        context['current_search'] = self.request.GET.get('search', '').strip()

        # 1. Financial Records Totals (Filtered)
        filtered_non_invoices = self.get_queryset().exclude(record_type='Invoice')
        totals = filtered_non_invoices.aggregate(
            tds=Sum('amount', filter=Q(category__name='TDS')),
            income_all=Sum('amount', filter=Q(category__type=TransactionCategory.TYPE_INCOME)),
            expenses=Sum('amount', filter=Q(category__type=TransactionCategory.TYPE_EXPENSE)),
        )

        total_tds = totals['tds'] or Decimal('0')
        total_income_all = totals['income_all'] or Decimal('0')
        total_expenses = totals['expenses'] or Decimal('0')
        total_income = total_income_all - total_tds

        context['total_tds'] = total_tds
        context['total_income'] = total_income
        context['total_expenses'] = total_expenses
        context['net_total'] = total_income_all - total_expenses

        # 2. Party Outstanding Dashboard (Optimized db-level aggregation)
        total_outstanding = Party.objects.filter(
            party_type=Party.TYPE_DEBTOR,
            current_balance_cached__gt=0
        ).aggregate(total=Sum('current_balance_cached'))['total'] or Decimal('0')

        # Top 10 parties with highest balances (both Debtors and Creditors by magnitude of outstanding)
        from django.db.models.functions import Abs
        top_parties = list(
            Party.objects.exclude(current_balance_cached=0).order_by(Abs('current_balance_cached').desc())[:10]
        )
        top_party_ids = [p.id for p in top_parties]

        last_payments = dict(
            FinancialRecord.objects.filter(
                party_id__in=top_party_ids
            ).exclude(
                record_type=FinancialRecord.RECORD_TYPE_INVOICE
            ).exclude(
                category__name__in=['Credit Note', 'Debit Note', 'Opening Balance']
            ).values('party_id').annotate(
                last_date=Max('date')
            ).values_list('party_id', 'last_date')
        )

        party_dashboard = []
        for p in top_parties:
            party_dashboard.append({
                'id': p.id,
                'name': p.name,
                'balance': p.current_balance_cached,
                'party_type': p.party_type,
                'last_payment_date': last_payments.get(p.id)
            })

        context['total_outstanding'] = total_outstanding
        context['party_dashboard'] = party_dashboard
        context['all_parties_dashboard'] = party_dashboard
        
        return context


class FinancialRecordDetailView(LoginRequiredMixin, PermissionRequiredMixin, BaseLedgerPermissionMixin, DetailView):
    """
    Detail view for a single financial record
    """
    model = FinancialRecord
    template_name = 'ledger/financialrecord_detail.html'
    context_object_name = 'record'
    permission_required = 'ledger.can_view_financial_records'
    
    def get_queryset(self):
        """Ensure user has permission to view financial records"""
        # Drivers cannot view financial records
        if self.has_driver_permission():
            return FinancialRecord.objects.none()
        
        return FinancialRecord.objects.all().select_related(
            'category', 'party', 'account', 'driver', 'associated_trip', 'associated_bill', 'associated_tyre', 'associated_document_renewal__document__vehicle', 'recorded_by'
        ).prefetch_related(
            'allocations__trip', 'bill_allocations__bill', 'associated_bill__original_bill'
        )



class FinancialFormContextMixin:
    """
    Mixin providing enriched JSON context for accounts, parties, and transaction modes.
    Enables client-side instant balance calculations without extra network requests.
    """
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        accounts = CompanyAccount.objects.all().order_by('name')
        context['accounts_json'] = json.dumps({
            str(a.id): {
                'id': a.id,
                'name': a.name
            } for a in accounts
        })

        parties = list(Party.objects.all().order_by('name'))
        context['parties_json'] = json.dumps({
            str(p.id): {
                'id': p.id,
                'name': p.name,
                'type': p.party_type
            } for p in parties
        })

        form = context.get('form')
        if form is not None:
            from django.forms.models import ModelChoiceIteratorValue

            def _apply_party_choices(field_name, party_objs):
                field = form.fields.get(field_name)
                if field is None:
                    return
                choices = [("", field.empty_label)] if field.empty_label is not None else []
                choices.extend((ModelChoiceIteratorValue(p.pk, p), str(p)) for p in party_objs)
                field.choices = choices

            _apply_party_choices('paid_by_party', parties)
            if 'adjustment_target_party' in form.fields:
                curr_obj_tmp = getattr(self, 'object', None)
                active_party_id = getattr(curr_obj_tmp, 'party_id', None) or self.request.GET.get('party')
                if active_party_id and str(active_party_id).isdigit():
                    excl_id = int(active_party_id)
                    _apply_party_choices('adjustment_target_party', [p for p in parties if p.pk != excl_id])
                elif not active_party_id:
                    _apply_party_choices('adjustment_target_party', parties)

        categories = TransactionCategory.objects.all().order_by('name')
        context['categories_json'] = json.dumps([
            {'id': c.id, 'name': c.name, 'type': c.type}
            for c in categories
        ])

        initial_mode = 'customer'
        req = self.request
        curr_obj = getattr(self, 'object', None)
        party_obj = getattr(curr_obj, 'party', None)
        driver_obj = getattr(curr_obj, 'driver', None)
        is_contra = getattr(curr_obj, 'is_inter_party_adjustment', False)
        cat_obj = getattr(curr_obj, 'category', None)

        p_id = req.GET.get('party')
        d_id = req.GET.get('driver')
        c_id = req.GET.get('category')
        t_id = req.GET.get('associated_trip')
        b_id = req.GET.get('associated_bill')
        mode_param = req.GET.get('mode')

        bill_obj = None
        if b_id:
            bill_obj = Bill.objects.select_related('party', 'category').filter(pk=b_id).first()
        elif curr_obj and curr_obj.associated_bill_id:
            bill_obj = curr_obj.associated_bill

        if mode_param in ['customer', 'vendor', 'expense', 'driver', 'contra']:
            initial_mode = mode_param
        elif is_contra or req.GET.get('is_inter_party_adjustment') == '1':
            initial_mode = 'contra'
        elif driver_obj or d_id:
            initial_mode = 'driver'
        elif (cat_obj and cat_obj.type == TransactionCategory.TYPE_EXPENSE and not party_obj and not p_id and not b_id and not t_id):
            initial_mode = 'expense'
        elif bill_obj and bill_obj.is_creditor_bill:
            initial_mode = 'vendor'
        elif party_obj:
            if party_obj.party_type == Party.TYPE_CREDITOR or (cat_obj and cat_obj.name == 'Payment Out'):
                initial_mode = 'vendor'
            else:
                initial_mode = 'customer'
        elif p_id:
            try:
                p = Party.objects.get(pk=p_id)
                if p.party_type == Party.TYPE_CREDITOR:
                    initial_mode = 'vendor'
                else:
                    initial_mode = 'customer'
            except Party.DoesNotExist:
                initial_mode = 'customer'
        elif bill_obj:
            initial_mode = 'vendor' if bill_obj.is_creditor_bill else 'customer'
        elif c_id:
            try:
                c = TransactionCategory.objects.get(pk=c_id)
                if c.name == 'Payment Out':
                    initial_mode = 'vendor'
                elif c.type == TransactionCategory.TYPE_EXPENSE:
                    initial_mode = 'expense'
            except TransactionCategory.DoesNotExist:
                pass

        context['initial_mode'] = initial_mode

        initial_subtab = 'invoices' if initial_mode == 'vendor' else 'trips'
        if curr_obj:
            if curr_obj.associated_bill_id or curr_obj.bill_allocations.exists():
                initial_subtab = 'invoices'
            elif curr_obj.associated_trip_id or curr_obj.allocations.exists():
                initial_subtab = 'trips'
            elif cat_obj and cat_obj.name == 'Invoice Payment':
                initial_subtab = 'invoices'
            elif cat_obj and cat_obj.name == 'Trip Payment':
                initial_subtab = 'trips'
            elif cat_obj and cat_obj.name in ['TDS', 'Deductions', 'Shortage']:
                if curr_obj.associated_bill_id or curr_obj.bill_allocations.exists():
                    initial_subtab = 'invoices'
                elif curr_obj.associated_trip_id or curr_obj.allocations.exists():
                    initial_subtab = 'trips'
                elif curr_obj.voucher:
                    v_has_bill = curr_obj.voucher.financial_records.exclude(pk=curr_obj.pk).filter(
                        Q(associated_bill__isnull=False) | Q(bill_allocations__isnull=False)
                    ).exists()
                    if v_has_bill:
                        initial_subtab = 'invoices'
        elif b_id or req.GET.get('associated_bill'):
            initial_subtab = 'invoices'
        elif t_id or req.GET.get('associated_trip'):
            initial_subtab = 'trips'
        elif req.GET.get('subtab') in ['trips', 'invoices', 'account']:
            initial_subtab = req.GET.get('subtab')

        context['initial_subtab'] = initial_subtab
        return context


class FinancialRecordCreateView(LoginRequiredMixin, PermissionRequiredMixin, FinancialFormContextMixin, CreateView):
    """
    Create view for new financial records
    Permission: Only admin and manager can create financial records
    """
    model = FinancialRecord
    form_class = FinancialRecordForm
    template_name = 'ledger/financialrecord_form.html'
    permission_required = 'ledger.add_financialrecord'
    
    def get_initial(self):
        initial = super().get_initial()
        
        party_id = self.request.GET.get('party')
        if party_id:
            try:
                party = Party.objects.get(pk=party_id)
                initial['party'] = party
            except Party.DoesNotExist:
                pass
                
        driver_id = self.request.GET.get('driver')
        if driver_id:
            try:
                from drivers.models import Driver
                from django.db.models import Q
                driver = Driver.objects.filter(Q(pk=driver_id) | Q(user_id=driver_id)).first()
                if driver:
                    initial['driver'] = driver
            except Exception:
                pass
                
        account_id = self.request.GET.get('account')
        if account_id:
            try:
                account = CompanyAccount.objects.get(pk=account_id)
                initial['account'] = account
            except CompanyAccount.DoesNotExist:
                pass

        trip_id = self.request.GET.get('associated_trip')
        if trip_id:
            try:
                trip = Trip.objects.get(pk=trip_id)
                initial['associated_trip'] = trip
                if 'party' not in initial and trip.party:
                    initial['party'] = trip.party
            except Trip.DoesNotExist:
                pass

        bill_id = self.request.GET.get('associated_bill')
        if bill_id:
            try:
                bill = Bill.objects.select_related('party', 'category').get(pk=bill_id)
                initial['associated_bill'] = bill
                if 'party' not in initial and bill.party:
                    initial['party'] = bill.party
                if 'category' not in initial and bill.is_creditor_bill:
                    p_out = TransactionCategory.objects.filter(name='Payment Out').first()
                    if p_out:
                        initial['category'] = p_out
            except Bill.DoesNotExist:
                pass

        category_id = self.request.GET.get('category')
        if category_id:
            try:
                category = TransactionCategory.objects.get(pk=category_id)
                initial['category'] = category
            except (TransactionCategory.DoesNotExist, ValueError):
                pass
        elif trip_id:
            try:
                initial['category'] = TransactionCategory.objects.get(name='Trip Payment')
            except TransactionCategory.DoesNotExist:
                pass

        if 'date' in self.request.GET:
            initial['date'] = self.request.GET.get('date')
        
        if 'amount' in self.request.GET:
            initial['amount'] = self.request.GET.get('amount')
            
        if 'description' in self.request.GET:
            initial['description'] = self.request.GET.get('description')
                
        return initial

    def form_valid(self, form):
        from decimal import InvalidOperation, Decimal
        import json

        distribution_json = form.cleaned_data.get('payment_distribution')
        bill_distribution_json = form.cleaned_data.get('bill_distribution')
        tds_amount = form.cleaned_data.get('tds_amount')
        deduction_amount = form.cleaned_data.get('deduction_amount')
        deduction_notes = form.cleaned_data.get('deduction_notes') or ''

        has_tds = bool(tds_amount and tds_amount > 0)
        has_deduction = bool(deduction_amount and deduction_amount > 0)

        is_inter_party = form.cleaned_data.get('is_inter_party_adjustment', False)
        paid_by_party = form.cleaned_data.get('paid_by_party')

        # Determine voucher type and generate unified voucher reference
        if is_inter_party:
            v_type = FinancialVoucher.VOUCHER_TYPE_INTER_PARTY_SETTLEMENT
        elif distribution_json:
            v_type = FinancialVoucher.VOUCHER_TYPE_TRIP_PAYMENT
        elif bill_distribution_json:
            v_type = FinancialVoucher.VOUCHER_TYPE_BILL_PAYMENT
        elif form.cleaned_data.get('associated_trip'):
            v_type = FinancialVoucher.VOUCHER_TYPE_TRIP_PAYMENT
        elif form.cleaned_data.get('associated_bill'):
            v_type = FinancialVoucher.VOUCHER_TYPE_BILL_PAYMENT
        elif form.cleaned_data.get('category') and form.cleaned_data['category'].name == 'Payment Out':
            v_type = FinancialVoucher.VOUCHER_TYPE_PAYMENT_OUT
        elif form.cleaned_data.get('category') and form.cleaned_data['category'].type == TransactionCategory.TYPE_EXPENSE:
            v_type = FinancialVoucher.VOUCHER_TYPE_EXPENSE
        elif form.cleaned_data.get('driver'):
            v_type = FinancialVoucher.VOUCHER_TYPE_DRIVER_SETTLEMENT
        else:
            v_type = FinancialVoucher.VOUCHER_TYPE_DIRECT

        def _create_voucher():
            voucher_ref = FinancialVoucher.generate_voucher_number()
            return FinancialVoucher.objects.create(
                voucher_number=voucher_ref,
                date=form.cleaned_data['date'],
                voucher_type=v_type,
                party=form.cleaned_data.get('party'),
                payer_party=paid_by_party or form.cleaned_data.get('party'),
                account=None if is_inter_party else form.cleaned_data.get('account'),
                driver=form.cleaned_data.get('driver'),
                created_by=self.request.user,
                verification_status=FinancialVoucher.STATUS_PENDING,
                description=form.cleaned_data.get('description') or '',
                document_ref=form.cleaned_data.get('document_ref'),
                audit_log=[{
                    'timestamp': get_local_iso_timestamp(),
                    'action': 'created',
                    'user': self.request.user.username,
                    'details': {
                        'voucher_type': v_type,
                        'reference': voucher_ref,
                    }
                }]
            )

        # 0. Inter-Party Contra Settlement Flow
        if is_inter_party:
            try:
                with transaction.atomic(), deferred_ledger_refresh():
                    voucher = _create_voucher()
                    source_party = form.cleaned_data.get('party')
                    target_party = form.cleaned_data.get('adjustment_target_party')
                    settle_amt = form.cleaned_data.get('amount') or Decimal('0.00')
                    if settle_amt <= 0:
                        raise ValueError("Please specify an adjustment amount greater than zero.")

                    cat_contra, _ = TransactionCategory.objects.get_or_create(
                        name='Payment Out' if (source_party and source_party.is_creditor) else 'Debit Note',
                        defaults={'type': TransactionCategory.TYPE_EXPENSE}
                    )
                    cat_credit, _ = TransactionCategory.objects.get_or_create(
                        name='Trip Payment' if (target_party and target_party.is_debtor) else 'Payment In',
                        defaults={'type': TransactionCategory.TYPE_INCOME}
                    )

                    desc_source = form.cleaned_data.get('description') or f"Inter-party set-off with {target_party.name}"
                    desc_target = form.cleaned_data.get('description') or f"Inter-party set-off adjusted by {source_party.name}"

                    # Leg 1: Source party (reducing vendor payable or charging debtor)
                    rec_source = FinancialRecord.objects.create(
                        date=form.cleaned_data['date'],
                        account=None,
                        party=source_party,
                        paid_by_party=source_party,
                        is_inter_party_adjustment=True,
                        adjustment_target_party=target_party,
                        record_type=FinancialRecord.RECORD_TYPE_TRANSACTION,
                        category=cat_contra,
                        amount=settle_amt,
                        description=desc_source,
                        recorded_by=self.request.user,
                        voucher=voucher,
                        verification_status=FinancialVoucher.STATUS_PENDING
                    )

                    # Leg 2: Target party (reducing customer receivable)
                    rec_target = FinancialRecord.objects.create(
                        date=form.cleaned_data['date'],
                        account=None,
                        party=target_party,
                        paid_by_party=source_party,
                        is_inter_party_adjustment=True,
                        adjustment_target_party=source_party,
                        associated_trip=form.cleaned_data.get('associated_trip'),
                        associated_bill=form.cleaned_data.get('associated_bill'),
                        record_type=FinancialRecord.RECORD_TYPE_TRANSACTION,
                        category=cat_credit,
                        amount=settle_amt,
                        description=desc_target,
                        recorded_by=self.request.user,
                        voucher=voucher,
                        verification_status=FinancialVoucher.STATUS_PENDING
                    )

                    if form.cleaned_data.get('associated_bill'):
                        queue_bill_refresh(form.cleaned_data['associated_bill'].pk)

                    if form.cleaned_data.get('associated_trip'):
                        queue_trip_refresh(form.cleaned_data['associated_trip'].pk)

                    voucher.update_totals()

                    self.object = rec_source
                    messages.success(self.request, f'Inter-Party Contra Settlement recorded between {source_party.name} and {target_party.name} under Reference #{voucher.voucher_number}.')
                    if '_save_same_party' in self.request.POST:
                        return self._redirect_same_party(form)
                    return redirect('party-detail', pk=source_party.pk)
            except Exception as e:
                form.add_error(None, f"Error processing inter-party adjustment: {str(e)}")
                return self.form_invalid(form)

        # 1. Multi-Trip Distribution Flow
        if distribution_json:
            try:
                with transaction.atomic(), deferred_ledger_refresh():
                    voucher = _create_voucher()
                    distribution_data = json.loads(distribution_json)
                    if not isinstance(distribution_data, list) or len(distribution_data) == 0:
                        raise ValueError("No trip allocation data found")

                    total_payment = sum(Decimal(str(item.get('payment', item.get('amount', 0)) or 0)) for item in distribution_data)
                    total_tds = sum(Decimal(str(item.get('tds', 0) or 0)) for item in distribution_data)
                    total_deduction = sum(Decimal(str(item.get('deduction', 0) or 0)) for item in distribution_data)

                    # Fallback to form-level values if per-trip was not provided
                    if total_tds == 0 and has_tds:
                        total_tds = tds_amount
                    if total_deduction == 0 and has_deduction:
                        total_deduction = deduction_amount

                    self.object = None

                    trip_ids = [item.get('trip_id') for item in distribution_data if item.get('trip_id')]
                    trips_by_id = Trip.objects.in_bulk(trip_ids)
                    trip_allocs = []
                    queued_trip_ids = set()

                    # Pre-compute auto description so we only save self.object once
                    paid_trip_nums = [
                        trips_by_id[item.get('trip_id')].trip_number
                        for item in distribution_data
                        if item.get('trip_id') in trips_by_id
                        and Decimal(str(item.get('payment', item.get('amount', 0)) or 0)) > 0
                    ]
                    auto_desc = f"Paid across trips: {', '.join(paid_trip_nums)}" if paid_trip_nums else ''

                    # 1.1 Bank Payment Record
                    # When advance allocation is enabled, preserve the full header amount
                    # (total bank inflow) instead of only the allocated portion
                    allow_advance = form.cleaned_data.get('allow_advance_allocation', False)
                    header_amount = form.cleaned_data.get('amount') or Decimal('0')
                    record_amount = header_amount if (allow_advance and header_amount > 0) else total_payment

                    if record_amount > 0:
                        self.object = form.save(commit=False)
                        self.object.associated_trip = None
                        self.object.associated_bill = None
                        self.object.amount = record_amount
                        if not self.object.description and auto_desc:
                            self.object.description = auto_desc
                        self.object.recorded_by = self.request.user
                        self.object.voucher = voucher
                        self.object.verification_status = FinancialVoucher.STATUS_PENDING
                        self.object.save()

                        for item in distribution_data:
                            trip_id = item.get('trip_id')
                            p_amt = Decimal(str(item.get('payment', item.get('amount', 0)) or 0))
                            if p_amt > 0 and trip_id in trips_by_id:
                                trip_allocs.append(TripAllocation(
                                    financial_record=self.object,
                                    trip=trips_by_id[trip_id],
                                    amount=p_amt
                                ))
                                queued_trip_ids.add(trip_id)

                    # 1.2 TDS Record
                    if total_tds > 0:
                        tds_category, _ = TransactionCategory.objects.get_or_create(
                            name='TDS',
                            defaults={'type': TransactionCategory.TYPE_EXPENSE, 'description': 'Tax Deducted at Source'}
                        )
                        tds_record = FinancialRecord.objects.create(
                            date=self.object.date if self.object else form.cleaned_data['date'],
                            account=None,
                            party=self.object.party if self.object else form.cleaned_data['party'],
                            driver=None,
                            record_type=self.object.record_type if self.object else form.cleaned_data.get('record_type', 'Transaction'),
                            category=tds_category,
                            amount=total_tds,
                            description=f"Auto-generated TDS for Trip Payment across {len(distribution_data)} trips",
                            recorded_by=self.request.user,
                            voucher=voucher,
                            verification_status=FinancialVoucher.STATUS_PENDING
                        )
                        if not self.object:
                            self.object = tds_record

                        # Allocate TDS per trip
                        has_explicit_tds = any(Decimal(str(item.get('tds', 0) or 0)) > 0 for item in distribution_data)
                        for item in distribution_data:
                            trip_id = item.get('trip_id')
                            trip = trips_by_id.get(trip_id)
                            if not trip:
                                continue
                            if has_explicit_tds:
                                t_amt = Decimal(str(item.get('tds', 0) or 0))
                                if t_amt > 0:
                                    trip_allocs.append(TripAllocation(financial_record=tds_record, trip=trip, amount=t_amt))
                                    queued_trip_ids.add(trip_id)
                            elif total_payment > 0:
                                p_amt = Decimal(str(item.get('payment', item.get('amount', 0)) or 0))
                                if p_amt > 0:
                                    ratio = p_amt / total_payment
                                    trip_allocs.append(TripAllocation(financial_record=tds_record, trip=trip, amount=total_tds * ratio))
                                    queued_trip_ids.add(trip_id)

                    # 1.3 Deductions Record
                    if total_deduction > 0:
                        deductions_category, _ = TransactionCategory.objects.get_or_create(
                            name='Deductions',
                            defaults={'type': TransactionCategory.TYPE_EXPENSE, 'description': 'Deductions (shortage, charges, etc.)'}
                        )
                        notes_list = [str(item.get('deduction_notes', '')).strip() for item in distribution_data if str(item.get('deduction_notes', '')).strip()]
                        if deduction_notes.strip():
                            notes_list.append(deduction_notes.strip())
                        ded_desc = f"Deductions: {', '.join(notes_list)}" if notes_list else f"Deductions across {len(distribution_data)} trips"

                        ded_record = FinancialRecord.objects.create(
                            date=self.object.date if self.object else form.cleaned_data['date'],
                            account=None,
                            party=self.object.party if self.object else form.cleaned_data['party'],
                            driver=None,
                            record_type=self.object.record_type if self.object else form.cleaned_data.get('record_type', 'Transaction'),
                            category=deductions_category,
                            amount=total_deduction,
                            description=ded_desc,
                            recorded_by=self.request.user,
                            voucher=voucher,
                            verification_status=FinancialVoucher.STATUS_PENDING
                        )
                        if not self.object:
                            self.object = ded_record

                        # Allocate Deductions per trip
                        has_explicit_ded = any(Decimal(str(item.get('deduction', 0) or 0)) > 0 for item in distribution_data)
                        for item in distribution_data:
                            trip_id = item.get('trip_id')
                            trip = trips_by_id.get(trip_id)
                            if not trip:
                                continue
                            if has_explicit_ded:
                                d_amt = Decimal(str(item.get('deduction', 0) or 0))
                                if d_amt > 0:
                                    trip_allocs.append(TripAllocation(financial_record=ded_record, trip=trip, amount=d_amt))
                                    queued_trip_ids.add(trip_id)
                            elif total_payment > 0:
                                p_amt = Decimal(str(item.get('payment', item.get('amount', 0)) or 0))
                                if p_amt > 0:
                                    ratio = p_amt / total_payment
                                    trip_allocs.append(TripAllocation(financial_record=ded_record, trip=trip, amount=total_deduction * ratio))
                                    queued_trip_ids.add(trip_id)

                    if trip_allocs:
                        TripAllocation.objects.bulk_create(trip_allocs)
                        for tid in queued_trip_ids:
                            queue_trip_refresh(tid)

                    # Fallback if no payment, tds, or deduction created an object
                    if not self.object:
                        self.object = form.save(commit=False)
                        self.object.recorded_by = self.request.user
                        self.object.voucher = voucher
                        self.object.verification_status = FinancialVoucher.STATUS_PENDING
                        self.object.save()

                    voucher.update_totals()
                    messages.success(self.request, f'Settlement recorded across {len(distribution_data)} trips under Reference #{voucher.voucher_number}. (Pending Verification)')
                    if '_save_same_party' in self.request.POST:
                        return self._redirect_same_party(form)
                    if self.object.party:
                        return redirect('party-detail', pk=self.object.party.pk)
                    return redirect('financialrecord-list')

            except Exception as e:
                form.add_error(None, f"Error processing trip distribution: {str(e)}")
                return self.form_invalid(form)

        # 2. Multi-Bill Distribution Flow
        if bill_distribution_json:
            try:
                with transaction.atomic(), deferred_ledger_refresh():
                    voucher = _create_voucher()
                    bill_data = json.loads(bill_distribution_json)
                    bill_ids = [item.get('bill_id') for item in bill_data if item.get('bill_id')]
                    bills_by_id = Bill.objects.select_related('party').in_bulk(bill_ids)

                    # Group bills by party to support multi-party remittances under single voucher
                    from collections import defaultdict
                    bills_by_party = defaultdict(list)
                    for item in bill_data:
                        b_id = item.get('bill_id')
                        if b_id in bills_by_id:
                            bills_by_party[bills_by_id[b_id].party].append((bills_by_id[b_id], item))

                    if len(bills_by_party) > 1:
                        # Multi-Party Split Payment Flow
                        self.object = None
                        remitter = paid_by_party or form.cleaned_data.get('party')
                        bill_allocs = []
                        queued_bill_ids = set()

                        for p, p_items in bills_by_party.items():
                            p_total = sum(Decimal(str(item.get('payment', item.get('amount', 0)) or 0)) for b, item in p_items)
                            p_rec = FinancialRecord.objects.create(
                                date=form.cleaned_data['date'],
                                account=form.cleaned_data.get('account'),
                                party=p,
                                paid_by_party=remitter,
                                record_type=form.cleaned_data.get('record_type', 'Transaction'),
                                category=form.cleaned_data['category'],
                                amount=p_total,
                                description=f"Paid across invoices (Payer: {remitter.name})" if remitter != p else (form.cleaned_data.get('description') or ''),
                                recorded_by=self.request.user,
                                voucher=voucher,
                                verification_status=FinancialVoucher.STATUS_PENDING
                            )
                            if not self.object:
                                self.object = p_rec

                            for b, item in p_items:
                                b_amt = Decimal(str(item.get('payment', item.get('amount', 0)) or 0))
                                if b_amt > 0:
                                    bill_allocs.append(BillAllocation(financial_record=p_rec, bill=b, amount=b_amt))
                                    queued_bill_ids.add(b.pk)

                        if bill_allocs:
                            BillAllocation.objects.bulk_create(bill_allocs)
                            for bid in queued_bill_ids:
                                queue_bill_refresh(bid)

                        voucher.update_totals()
                        messages.success(self.request, f'Payment recorded across {len(bill_data)} bills for {len(bills_by_party)} parties under Reference #{voucher.voucher_number}.')
                        if remitter:
                            return redirect('party-detail', pk=remitter.pk)
                        return redirect('financialrecord-list')

                    # Single-Party Distribution Flow
                    total_payment = sum(Decimal(str(item.get('payment', item.get('amount', 0)) or 0)) for item in bill_data)
                    total_tds = sum(Decimal(str(item.get('tds', 0) or 0)) for item in bill_data)
                    total_deduction = sum(Decimal(str(item.get('deduction', 0) or 0)) for item in bill_data)

                    if total_tds == 0 and has_tds:
                        total_tds = tds_amount
                    if total_deduction == 0 and has_deduction:
                        total_deduction = deduction_amount

                    allow_advance = form.cleaned_data.get('allow_advance_allocation', False)
                    header_amount = form.cleaned_data.get('amount') or Decimal('0')
                    record_amount = header_amount if (allow_advance and header_amount > 0) else total_payment

                    self.object = None
                    bill_allocs = []
                    queued_bill_ids = set()

                    if record_amount > 0:
                        self.object = form.save(commit=False)
                        self.object.associated_bill = None
                        self.object.associated_trip = None
                        self.object.amount = record_amount
                        self.object.paid_by_party = paid_by_party
                        self.object.recorded_by = self.request.user
                        self.object.voucher = voucher
                        self.object.verification_status = FinancialVoucher.STATUS_PENDING
                        if not self.object.description:
                            alloc_bill_nums = []
                            for item in bill_data:
                                bid = item.get('bill_id')
                                p_val = Decimal(str(item.get('payment', item.get('amount', 0)) or 0))
                                if p_val > 0 and bid in bills_by_id:
                                    alloc_bill_nums.append(bills_by_id[bid].bill_number or 'Draft')
                            if alloc_bill_nums:
                                payer_note = f" (Paid by {paid_by_party.name})" if paid_by_party and paid_by_party != self.object.party else ""
                                self.object.description = f"Paid across invoices: {', '.join(alloc_bill_nums)}{payer_note}"
                        self.object.save()

                        for item in bill_data:
                            bill_id = item.get('bill_id')
                            p_amt = Decimal(str(item.get('payment', item.get('amount', 0)) or 0))
                            if p_amt > 0 and bill_id in bills_by_id:
                                bill_allocs.append(BillAllocation(
                                    financial_record=self.object,
                                    bill=bills_by_id[bill_id],
                                    amount=p_amt
                                ))
                                queued_bill_ids.add(bill_id)

                    def _allocate_bill_component(comp_record, field_key, comp_total, has_explicit):
                        for item in bill_data:
                            bill_id = item.get('bill_id')
                            bill = bills_by_id.get(bill_id)
                            if not bill:
                                continue
                            if has_explicit:
                                val = Decimal(str(item.get(field_key, 0) or 0))
                                if val > 0:
                                    bill_allocs.append(BillAllocation(financial_record=comp_record, bill=bill, amount=val))
                                    queued_bill_ids.add(bill_id)
                            elif total_payment > 0:
                                p_amt = Decimal(str(item.get('payment', item.get('amount', 0)) or 0))
                                if p_amt > 0:
                                    bill_allocs.append(BillAllocation(
                                        financial_record=comp_record,
                                        bill=bill,
                                        amount=comp_total * (p_amt / total_payment)
                                    ))
                                    queued_bill_ids.add(bill_id)

                    if total_tds > 0:
                        tds_category, _ = TransactionCategory.objects.get_or_create(
                            name='TDS',
                            defaults={'type': TransactionCategory.TYPE_EXPENSE, 'description': 'Tax Deducted at Source'}
                        )
                        tds_record = FinancialRecord.objects.create(
                            date=self.object.date if self.object else form.cleaned_data['date'],
                            account=None,
                            party=self.object.party if self.object else form.cleaned_data['party'],
                            paid_by_party=paid_by_party,
                            driver=self.object.driver if self.object else form.cleaned_data.get('driver'),
                            associated_bill=None,
                            record_type=self.object.record_type if self.object else form.cleaned_data.get('record_type', 'Transaction'),
                            category=tds_category,
                            amount=total_tds,
                            description=f"Auto-generated TDS for Invoice settlement across {len(bill_data)} bill(s)",
                            recorded_by=self.request.user,
                            voucher=voucher,
                            verification_status=FinancialVoucher.STATUS_PENDING
                        )
                        if not self.object:
                            self.object = tds_record
                        has_explicit_tds = any(Decimal(str(item.get('tds', 0) or 0)) > 0 for item in bill_data)
                        _allocate_bill_component(tds_record, 'tds', total_tds, has_explicit_tds)

                    if total_deduction > 0:
                        deductions_category, _ = TransactionCategory.objects.get_or_create(
                            name='Deductions',
                            defaults={'type': TransactionCategory.TYPE_EXPENSE, 'description': 'Deductions (shortage, charges, etc.)'}
                        )
                        notes_list = [str(item.get('deduction_notes', '')).strip() for item in bill_data if str(item.get('deduction_notes', '')).strip()]
                        if deduction_notes.strip():
                            notes_list.append(deduction_notes.strip())
                        ded_desc = f"Deductions: {', '.join(notes_list)}" if notes_list else f"Deductions across {len(bill_data)} bill(s)"
                        ded_record = FinancialRecord.objects.create(
                            date=self.object.date if self.object else form.cleaned_data['date'],
                            account=None,
                            party=self.object.party if self.object else form.cleaned_data['party'],
                            paid_by_party=paid_by_party,
                            driver=self.object.driver if self.object else form.cleaned_data.get('driver'),
                            associated_bill=None,
                            record_type=self.object.record_type if self.object else form.cleaned_data.get('record_type', 'Transaction'),
                            category=deductions_category,
                            amount=total_deduction,
                            description=ded_desc,
                            recorded_by=self.request.user,
                            voucher=voucher,
                            verification_status=FinancialVoucher.STATUS_PENDING
                        )
                        if not self.object:
                            self.object = ded_record
                        has_explicit_ded = any(Decimal(str(item.get('deduction', 0) or 0)) > 0 for item in bill_data)
                        _allocate_bill_component(ded_record, 'deduction', total_deduction, has_explicit_ded)

                    if bill_allocs:
                        BillAllocation.objects.bulk_create(bill_allocs)
                        for bid in queued_bill_ids:
                            queue_bill_refresh(bid)

                    if not self.object:
                        self.object = form.save(commit=False)
                        self.object.recorded_by = self.request.user
                        self.object.voucher = voucher
                        self.object.verification_status = FinancialVoucher.STATUS_PENDING
                        self.object.save()

                    voucher.update_totals()
                    messages.success(self.request, f'Payment recorded across {len(bill_data)} bills under Reference #{voucher.voucher_number}. (Pending Verification)')
                    if '_save_same_party' in self.request.POST:
                        return self._redirect_same_party(form)
                    if self.object.party:
                        return redirect('party-detail', pk=self.object.party.pk)
                    return redirect('financialrecord-list')

            except Exception as e:
                form.add_error(None, f"Error processing bill distribution: {str(e)}")
                return self.form_invalid(form)

        # 3. Single Trip or Standard Financial Record Creation
        with transaction.atomic(), deferred_ledger_refresh():
            voucher = _create_voucher()
            payment_amount = form.cleaned_data.get('amount') or Decimal('0.00')
            self.object = None

            if payment_amount > 0:
                self.object = form.save(commit=False)
                self.object.paid_by_party = paid_by_party
                self.object.recorded_by = self.request.user
                self.object.voucher = voucher
                self.object.verification_status = FinancialVoucher.STATUS_PENDING
                if paid_by_party and paid_by_party != self.object.party and not self.object.description:
                    self.object.description = f"Payment from {paid_by_party.name}"
                self.object.save()

            # Auto-create TDS record if specified
            if has_tds:
                tds_category, _ = TransactionCategory.objects.get_or_create(
                    name='TDS',
                    defaults={'type': TransactionCategory.TYPE_EXPENSE, 'description': 'Tax Deducted at Source'}
                )
                tds_record = FinancialRecord.objects.create(
                    date=self.object.date if self.object else form.cleaned_data['date'],
                    account=None,
                    party=self.object.party if self.object else form.cleaned_data['party'],
                    driver=self.object.driver if self.object else form.cleaned_data.get('driver'),
                    associated_trip=form.cleaned_data.get('associated_trip'),
                    associated_bill=form.cleaned_data.get('associated_bill'),
                    record_type=self.object.record_type if self.object else form.cleaned_data.get('record_type', 'Transaction'),
                    category=tds_category,
                    amount=tds_amount,
                    description=f"Auto-generated TDS for {form.cleaned_data.get('associated_trip') or self.object or 'Trip'}",
                    recorded_by=self.request.user,
                    voucher=voucher,
                    verification_status=FinancialVoucher.STATUS_PENDING
                )
                if not self.object:
                    self.object = tds_record

            # Auto-create Deductions record if specified
            if has_deduction:
                deductions_category, _ = TransactionCategory.objects.get_or_create(
                    name='Deductions',
                    defaults={'type': TransactionCategory.TYPE_EXPENSE, 'description': 'Deductions (shortage, charges, etc.)'}
                )
                ded_desc = deduction_notes.strip() if deduction_notes.strip() else f"Deductions for {form.cleaned_data.get('associated_trip') or form.cleaned_data.get('associated_bill') or 'Party'}"
                ded_record = FinancialRecord.objects.create(
                    date=self.object.date if self.object else form.cleaned_data['date'],
                    account=None,
                    party=self.object.party if self.object else form.cleaned_data['party'],
                    driver=self.object.driver if self.object else form.cleaned_data.get('driver'),
                    associated_trip=form.cleaned_data.get('associated_trip'),
                    associated_bill=form.cleaned_data.get('associated_bill'),
                    record_type=self.object.record_type if self.object else form.cleaned_data.get('record_type', 'Transaction'),
                    category=deductions_category,
                    amount=deduction_amount,
                    description=ded_desc,
                    recorded_by=self.request.user,
                    voucher=voucher,
                    verification_status=FinancialVoucher.STATUS_PENDING
                )
                if not self.object:
                    self.object = ded_record

            # Fallback if no payment, tds, or deduction created an object
            if not self.object:
                self.object = form.save(commit=False)
                self.object.recorded_by = self.request.user
                self.object.voucher = voucher
                self.object.verification_status = FinancialVoucher.STATUS_PENDING
                self.object.save()

            voucher.update_totals()

        messages.success(self.request, f'Financial record recorded under Reference #{voucher.voucher_number}. (Pending Verification)')

        if '_save_same_party' in self.request.POST:
            return self._redirect_same_party(form)

        if self.object.party:
            return redirect('party-detail', pk=self.object.party.pk)
        return redirect('financialrecord-detail', pk=self.object.pk)

    def _redirect_same_party(self, form):
        party_id = (self.object.party_id if self.object and self.object.party_id else '') or self.request.POST.get('party', '')
        account_id = self.request.POST.get('account') or (self.object.account_id if self.object and self.object.account_id else '')
        date_val = self.request.POST.get('date') or (str(self.object.date) if self.object else '')
        category_id = self.request.POST.get('category') or (self.object.category_id if self.object and self.object.category_id else '')

        from django.urls import reverse
        redirect_url = reverse('financialrecord-create') + f"?party={party_id}&account={account_id}&date={date_val}&category={category_id}"
        return redirect(redirect_url)
    
    def get_success_url(self):
        # Redirect back to party detail if created from there
        if self.object.party:
            return reverse_lazy('party-detail', kwargs={'pk': self.object.party.pk})
        return reverse_lazy('financialrecord-detail', kwargs={'pk': self.object.pk})


class FinancialRecordUpdateView(LoginRequiredMixin, PermissionRequiredMixin, FinancialFormContextMixin, UpdateView):
    """
    Update view for existing financial records
    Permission: Only admin and manager can update financial records
    """
    model = FinancialRecord
    form_class = FinancialRecordForm
    template_name = 'ledger/financialrecord_form.html'
    permission_required = 'ledger.change_financialrecord'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated or not self.has_permission():
            return super().dispatch(request, *args, **kwargs)
        obj = self.get_object()
        if obj.associated_toll_recharge_id:
            messages.warning(
                request,
                'Toll recharge entries must be edited from the Toll Ledger / Reconciliation module so wallet and bank balances stay synchronized.'
            )
            return redirect('toll-recharge-update', pk=obj.associated_toll_recharge_id)
        return super().dispatch(request, *args, **kwargs)
    
    def get_initial(self):
        initial = super().get_initial()
        # Pre-populate distributions for editing
        is_tds = bool(self.object.category and self.object.category.name == 'TDS')
        is_ded = bool(self.object.category and self.object.category.name in ['Deductions', 'Shortage'])

        if self.object.allocations.exists():
            initial['payment_distribution'] = json.dumps([
                {
                    'trip_id': a.trip_id,
                    'payment': 0 if (is_tds or is_ded) else float(a.amount),
                    'amount': float(a.amount),
                    'tds': float(a.amount) if is_tds else 0,
                    'shortage': float(a.amount) if is_ded else 0,
                    'charges': 0
                }
                for a in self.object.allocations.all()
            ])
            if self.object.allocations.count() == 1:
                initial['associated_trip'] = self.object.allocations.first().trip_id
        elif self.object.associated_trip_id:
            amt = float(self.object.amount or 0)
            initial['payment_distribution'] = json.dumps([
                {
                    'trip_id': self.object.associated_trip_id,
                    'payment': 0 if (is_tds or is_ded) else amt,
                    'amount': amt,
                    'tds': amt if is_tds else 0,
                    'shortage': amt if is_ded else 0,
                    'charges': 0
                }
            ])
            initial['associated_trip'] = self.object.associated_trip_id
        elif is_tds and self.object.voucher:
            v_rec = self.object.voucher.financial_records.exclude(pk=self.object.pk).filter(
                Q(associated_trip__isnull=False) | Q(allocations__isnull=False)
            ).first()
            if v_rec:
                amt = float(self.object.amount or 0)
                if v_rec.associated_trip_id:
                    initial['associated_trip'] = v_rec.associated_trip_id
                    initial['payment_distribution'] = json.dumps([
                        {'trip_id': v_rec.associated_trip_id, 'payment': 0, 'amount': amt, 'tds': amt, 'shortage': 0, 'charges': 0}
                    ])
                elif v_rec.allocations.exists():
                    first_t = v_rec.allocations.first()
                    initial['associated_trip'] = first_t.trip_id
                    initial['payment_distribution'] = json.dumps([
                        {'trip_id': first_t.trip_id, 'payment': 0, 'amount': amt, 'tds': amt, 'shortage': 0, 'charges': 0}
                    ])
        
        if self.object.bill_allocations.exists():
            initial['bill_distribution'] = json.dumps([
                {
                    'bill_id': a.bill_id,
                    'payment': 0 if (is_tds or is_ded) else float(a.amount),
                    'amount': float(a.amount),
                    'tds': float(a.amount) if is_tds else 0,
                    'shortage': float(a.amount) if is_ded else 0,
                    'charges': 0
                }
                for a in self.object.bill_allocations.all()
            ])
            if self.object.bill_allocations.count() == 1:
                initial['associated_bill'] = self.object.bill_allocations.first().bill_id
        elif self.object.associated_bill_id:
            amt = float(self.object.amount or 0)
            initial['bill_distribution'] = json.dumps([
                {
                    'bill_id': self.object.associated_bill_id,
                    'payment': 0 if (is_tds or is_ded) else amt,
                    'amount': amt,
                    'tds': amt if is_tds else 0,
                    'shortage': amt if is_ded else 0,
                    'charges': 0
                }
            ])
            initial['associated_bill'] = self.object.associated_bill_id
        elif (is_tds or is_ded) and self.object.voucher:
            v_rec = self.object.voucher.financial_records.exclude(pk=self.object.pk).filter(
                Q(associated_bill__isnull=False) | Q(bill_allocations__isnull=False)
            ).first()
            if v_rec:
                amt = float(self.object.amount or 0)
                if v_rec.associated_bill_id:
                    initial['associated_bill'] = v_rec.associated_bill_id
                    initial['bill_distribution'] = json.dumps([
                        {
                            'bill_id': v_rec.associated_bill_id,
                            'payment': 0,
                            'amount': amt,
                            'tds': amt if is_tds else 0,
                            'shortage': amt if is_ded else 0,
                            'charges': 0
                        }
                    ])
                elif v_rec.bill_allocations.exists():
                    first_b = v_rec.bill_allocations.first()
                    initial['associated_bill'] = first_b.bill_id
                    initial['bill_distribution'] = json.dumps([
                        {
                            'bill_id': first_b.bill_id,
                            'payment': 0,
                            'amount': amt,
                            'tds': amt if is_tds else 0,
                            'shortage': amt if is_ded else 0,
                            'charges': 0
                        }
                    ])

        # If account is not directly on this record (e.g. TDS record), inherit from sibling in voucher
        if not self.object.account_id and self.object.voucher:
            sibling = self.object.voucher.financial_records.exclude(pk=self.object.pk).filter(account__isnull=False).first()
            if sibling and sibling.account_id:
                initial['account'] = sibling.account_id

        # If category is TDS or Deductions, prefill corresponding fields
        if is_tds:
            initial['tds_amount'] = self.object.amount
        if is_ded:
            initial['deduction_amount'] = self.object.amount

        return initial

    def form_valid(self, form):
        # Capture pre-update state for alteration auditing and cache refresh
        old_record = FinancialRecord.all_objects.filter(pk=self.object.pk).first()
        old_assoc_bill_id = old_record.associated_bill_id if old_record else None
        old_assoc_trip_id = old_record.associated_trip_id if old_record else None
        old_data = {
            'amount': old_record.amount if old_record else None,
            'date': str(old_record.date) if old_record else None,
            'party': str(old_record.party) if old_record and old_record.party else 'None',
            'account': str(old_record.account) if old_record and old_record.account else 'None',
            'category': str(old_record.category) if old_record and old_record.category else 'None',
            'description': old_record.description if old_record else '',
        }

        distribution_json = form.cleaned_data.get('payment_distribution')
        bill_distribution_json = form.cleaned_data.get('bill_distribution')
        dist_notes = []

        try:
            with transaction.atomic(), deferred_ledger_refresh():
                if distribution_json or bill_distribution_json:
                    # 1. Update the parent FinancialRecord
                    # When advance allocation is enabled, preserve header amount (full transaction)
                    self.object = form.save(commit=False)
                    if old_assoc_bill_id:
                        queue_bill_refresh(old_assoc_bill_id)
                    if old_assoc_trip_id:
                        queue_trip_refresh(old_assoc_trip_id)
                    self.object.associated_trip = None
                    self.object.associated_bill = None
                    if form.cleaned_data.get('allow_advance_allocation', False):
                        self.object.amount = form.cleaned_data.get('amount') or self.object.amount
                    self.object.verification_status = FinancialVoucher.STATUS_PENDING
                    self.object.verified_by = None
                    self.object.verified_at = None
                    self.object.save()

                    is_tds_rec = bool(self.object.category and self.object.category.name == 'TDS')
                    is_ded_rec = bool(self.object.category and self.object.category.name in ['Deductions', 'Shortage'])

                    def _item_alloc_val(item):
                        if is_tds_rec:
                            return item.get('tds', 0)
                        if is_ded_rec:
                            return item.get('deduction', item.get('shortage', 0))
                        return item.get('payment') if item.get('payment') is not None else item.get('amount')

                    # 2. Update Trip Allocations (Delete old ones first)
                    if distribution_json:
                        distribution_data = json.loads(distribution_json)
                        if self.object.associated_trip_id:
                            queue_trip_refresh(self.object.associated_trip_id)
                        self.object.allocations.all().delete()
                        self.object.bill_allocations.all().delete()

                        trip_ids = [item.get('trip_id') for item in distribution_data if item.get('trip_id')]
                        trips_by_id = Trip.objects.in_bulk(trip_ids)

                        trip_allocs = []
                        queued_trip_ids = set()
                        for item in distribution_data:
                            trip_id = item.get('trip_id')
                            raw_val = _item_alloc_val(item)
                            try:
                                amount = Decimal(str(raw_val or 0))
                            except (ValueError, InvalidOperation):
                                raise ValueError(f"Invalid amount format for trip {trip_id}")

                            if amount > 0 and trip_id in trips_by_id:
                                trip_allocs.append(TripAllocation(
                                    financial_record=self.object,
                                    trip=trips_by_id[trip_id],
                                    amount=amount
                                ))
                                queued_trip_ids.add(trip_id)

                        if trip_allocs:
                            TripAllocation.objects.bulk_create(trip_allocs)
                            for tid in queued_trip_ids:
                                queue_trip_refresh(tid)

                        allocated_trip_nums = [trips_by_id[tid].trip_number for tid in trip_ids if tid in trips_by_id]
                        if allocated_trip_nums:
                            dist_notes.append(f"Allocated across trips: {', '.join(allocated_trip_nums)}")
                        messages.success(self.request, f'Financial record updated and redistributed across trips!')

                    # 3. Update Bill Allocations (Delete old ones first)
                    if bill_distribution_json:
                        bill_data = json.loads(bill_distribution_json)
                        if self.object.associated_bill_id:
                            queue_bill_refresh(self.object.associated_bill_id)
                        self.object.bill_allocations.all().delete()
                        self.object.allocations.all().delete()

                        bill_ids = [item.get('bill_id') for item in bill_data if item.get('bill_id')]
                        bills_by_id = Bill.objects.in_bulk(bill_ids)

                        bill_allocs = []
                        queued_bill_ids = set()
                        for item in bill_data:
                            bill_id = item.get('bill_id')
                            raw_val = _item_alloc_val(item)
                            try:
                                amount = Decimal(str(raw_val or 0))
                            except (ValueError, InvalidOperation):
                                raise ValueError(f"Invalid amount format for bill {bill_id}")

                            if amount > 0 and bill_id in bills_by_id:
                                bill_allocs.append(BillAllocation(
                                    financial_record=self.object,
                                    bill=bills_by_id[bill_id],
                                    amount=amount
                                ))
                                queued_bill_ids.add(bill_id)

                        if bill_allocs:
                            BillAllocation.objects.bulk_create(bill_allocs)
                            for bid in queued_bill_ids:
                                queue_bill_refresh(bid)

                        allocated_bill_nums = [bills_by_id[bid].bill_number or f"Bill #{bid}" for bid in bill_ids if bid in bills_by_id]
                        if allocated_bill_nums:
                            dist_notes.append(f"Allocated across invoices: {', '.join(allocated_bill_nums)}")
                        messages.success(self.request, f'Financial record updated and redistributed across bills!')
                else:
                    # Clean up old allocations if switching to a non-distribution flow
                    if self.object.allocations.exists():
                        self.object.allocations.all().delete()
                        dist_notes.append("Cleared trip allocations")

                    if self.object.bill_allocations.exists():
                        self.object.bill_allocations.all().delete()
                        dist_notes.append("Cleared invoice allocations")

                    self.object = form.save(commit=False)
                    self.object.verification_status = FinancialVoucher.STATUS_PENDING
                    self.object.verified_by = None
                    self.object.verified_at = None
                    self.object.save()

                # Check for field diffs and log to voucher audit history
                new_data = {
                    'amount': self.object.amount,
                    'date': str(self.object.date),
                    'party': str(self.object.party) if self.object.party else 'None',
                    'account': str(self.object.account) if self.object.account else 'None',
                    'category': str(self.object.category) if self.object.category else 'None',
                    'description': self.object.description or '',
                }
                diffs = {}
                for k, old_val in old_data.items():
                    if old_val != new_data[k]:
                        diffs[k] = (old_val, new_data[k])

                if self.object.voucher:
                    from ledger.services import VoucherService
                    if distribution_json and self.object.voucher.voucher_type == FinancialVoucher.VOUCHER_TYPE_DIRECT:
                        self.object.voucher.voucher_type = FinancialVoucher.VOUCHER_TYPE_TRIP_PAYMENT
                    elif bill_distribution_json and self.object.voucher.voucher_type == FinancialVoucher.VOUCHER_TYPE_DIRECT:
                        self.object.voucher.voucher_type = FinancialVoucher.VOUCHER_TYPE_BILL_PAYMENT

                    alteration_note = "; ".join(dist_notes) if dist_notes else ''
                    VoucherService.record_alteration(self.object.voucher, self.request.user, diffs, notes=alteration_note)
                    self.object.voucher.update_totals()

        except Exception as e:
            form.add_error(None, f"Error processing distribution: {str(e)}")
            return self.form_invalid(form)

        messages.success(self.request, 'Financial record updated successfully! (Submitted for re-verification)')
        return redirect(self.get_success_url())
    
    def get_success_url(self):
        return reverse_lazy('financialrecord-detail', kwargs={'pk': self.object.pk})


class FinancialRecordDeleteView(LoginRequiredMixin, PermissionRequiredMixin, DeleteView):
    """
    Delete view for financial records
    Soft-deletes the record and archives it under its immutable voucher.
    Permission: Only admin can delete financial records
    """
    model = FinancialRecord
    template_name = 'ledger/financialrecord_confirm_delete.html'
    permission_required = 'ledger.delete_financialrecord'
    success_url = reverse_lazy('financialrecord-list')

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated or not self.has_permission():
            return super().dispatch(request, *args, **kwargs)
        obj = self.get_object()
        if obj.associated_toll_recharge_id:
            messages.warning(
                request,
                'Toll recharge entries cannot be deleted here. Delete or unlink them from the Toll Ledger so wallet and bank balances stay synchronized.'
            )
            return redirect('toll-ledger')
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        record = self.object
        impact = []
        if record.record_type == FinancialRecord.RECORD_TYPE_INVOICE and record.associated_bill:
            bill = record.associated_bill
            impact.append(f"The associated Bill/Invoice ({bill.bill_number or 'Draft'}) will be DELETED.")
            impact.append(f"{bill.trips.count()} trips will become UNBILLED.")
            payments = bill.amount_received
            if payments > 0:
                impact.append(f"₹{payments:,.2f} in payments made against this bill/trips will REMAIN in the system as unallocated Payments In/Deductions.")
        elif record.allocations.exists():
            impact.append(f"This record is allocated to {record.allocations.count()} trips. Deleting it will increase their outstanding balances.")
        else:
            if record.associated_trip:
                impact.append(f"Deleting this will remove the payment/expense from Trip {record.associated_trip.trip_number}.")
            else:
                impact.append("Deleting this will directly adjust the party and account balances.")
        
        impact.append("This entry will be soft-deleted and preserved in the Verification tab where it can be inspected or restored.")
        context['impact_statements'] = impact
        return context
    
    def delete(self, request, *args, **kwargs):
        self.object = self.get_object()
        reason = request.POST.get('deletion_reason', '').strip()
        v_num = self.object.voucher.voucher_number if self.object.voucher else f"#{self.object.entry_number}"
        self.object.soft_delete(user=self.request.user, reason=reason)
        messages.success(
            self.request,
            f'Financial record #{self.object.entry_number} has been soft-deleted and archived under Voucher {v_num}. You can review or restore it in Entry Verification.'
        )
        return redirect(self.get_success_url())


@login_required
@permission_required('ledger.can_view_financial_records', raise_exception=True)
def financial_summary(request):
    """
    Financial summary report view.
    Accounts for all real-world debits and credits in the system regardless of whether
    they are attached to a company firm account (e.g. unallocated toll top-ups),
    excluding accruals (invoices).
    """
    now = timezone.now()
    try:
        current_month = int(request.GET.get('month', now.month))
        if not (1 <= current_month <= 12):
            current_month = now.month
    except (ValueError, TypeError):
        current_month = now.month

    try:
        current_year = int(request.GET.get('year', now.year))
        if current_year < 2000 or current_year > 2100:
            current_year = now.year
    except (ValueError, TypeError):
        current_year = now.year

    # Ensure any toll recharges without a FinancialRecord are auto-synced
    unsynced_recharges = TollRecharge.objects.filter(financial_records__isnull=True)
    if unsynced_recharges.exists():
        for r in unsynced_recharges:
            r.sync_financial_record()

    # Single-pass conditional aggregation across the selected year & month
    is_curr_month = Q(date__month=current_month)
    is_tds = Q(category__name='TDS')
    is_income = Q(category__type=TransactionCategory.TYPE_INCOME)
    is_expense = Q(category__type=TransactionCategory.TYPE_EXPENSE)

    fr_totals = FinancialRecord.objects.filter(
        date__year=current_year
    ).exclude(record_type='Invoice').aggregate(
        monthly_tds=Sum('amount', filter=is_curr_month & is_tds),
        monthly_income_all=Sum('amount', filter=is_curr_month & is_income),
        monthly_expenses=Sum('amount', filter=is_curr_month & is_expense),
        yearly_tds=Sum('amount', filter=is_tds),
        yearly_income_all=Sum('amount', filter=is_income),
        yearly_expenses=Sum('amount', filter=is_expense),
        unallocated_monthly_expenses=Sum('amount', filter=is_curr_month & is_expense & Q(account__isnull=True)),
        unallocated_yearly_expenses=Sum('amount', filter=is_expense & Q(account__isnull=True)),
    )

    monthly_tds = fr_totals['monthly_tds'] or Decimal('0.00')
    monthly_income_all = fr_totals['monthly_income_all'] or Decimal('0.00')
    monthly_income = monthly_income_all - monthly_tds
    monthly_expenses = fr_totals['monthly_expenses'] or Decimal('0.00')

    yearly_tds = fr_totals['yearly_tds'] or Decimal('0.00')
    yearly_income_all = fr_totals['yearly_income_all'] or Decimal('0.00')
    yearly_income = yearly_income_all - yearly_tds
    yearly_expenses = fr_totals['yearly_expenses'] or Decimal('0.00')

    unallocated_monthly_expenses = fr_totals['unallocated_monthly_expenses'] or Decimal('0.00')
    unallocated_yearly_expenses = fr_totals['unallocated_yearly_expenses'] or Decimal('0.00')

    # Calculate GST portion from all Bills using database-level cached values (single query)
    gst_totals = Bill.objects.filter(date__year=current_year).aggregate(
        monthly_gst=Sum('gst_amount_cached', filter=is_curr_month),
        yearly_gst=Sum('gst_amount_cached'),
    )
    monthly_gst = gst_totals['monthly_gst'] or Decimal('0.00')
    yearly_gst = gst_totals['yearly_gst'] or Decimal('0.00')

    # Category breakdown for selected month (single SQL GROUP BY query)
    cat_totals = FinancialRecord.objects.filter(
        date__month=current_month,
        date__year=current_year
    ).exclude(
        record_type='Invoice'
    ).values(
        'category__name', 'category__type'
    ).annotate(
        total=Sum('amount')
    ).filter(total__gt=0).order_by('-total')

    category_breakdown = [
        {'name': row['category__name'], 'type': row['category__type'], 'amount': row['total']}
        for row in cat_totals
    ]

    # Available months and years for filter selector
    import calendar
    months_list = [(i, calendar.month_name[i]) for i in range(1, 13)]
    min_year = FinancialRecord.objects.order_by('date').values_list('date__year', flat=True).first() or now.year
    years_list = list(range(min(min_year, now.year - 1), max(now.year + 1, current_year + 1) + 1))

    # Calculate start and end date for unified ledger link
    import calendar as cal
    last_day = cal.monthrange(current_year, current_month)[1]
    month_start_str = f"{current_year:04d}-{current_month:02d}-01"
    month_end_str = f"{current_year:04d}-{current_month:02d}-{last_day:02d}"

    context = {
        'monthly_income': monthly_income,
        'monthly_expenses': monthly_expenses,
        'monthly_net_incl_gst': monthly_income_all - monthly_expenses,
        'monthly_net_excl_gst': (monthly_income_all - monthly_gst) - monthly_expenses,
        'yearly_income': yearly_income,
        'yearly_expenses': yearly_expenses,
        'yearly_net_incl_gst': yearly_income_all - yearly_expenses,
        'yearly_net_excl_gst': (yearly_income_all - yearly_gst) - yearly_expenses,
        'unallocated_monthly_expenses': unallocated_monthly_expenses,
        'unallocated_yearly_expenses': unallocated_yearly_expenses,
        'category_breakdown': category_breakdown,
        'current_month': datetime(current_year, current_month, 1).strftime('%B %Y'),
        'current_month_num': current_month,
        'current_year': current_year,
        'months': months_list,
        'years': years_list,
        'month_start_date': month_start_str,
        'month_end_date': month_end_str,
    }

    return render(request, 'ledger/financial_summary.html', context)

