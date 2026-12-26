"""
Views for Toll and FASTag Ledger application.
Handles Toll Accounts, Recharges, Toll Entries, Bulk Entries, Statement generation,
XLSX Statement Import, Receipt Proxy downloads, and Recharge Reconciliation.
"""
from decimal import Decimal
import datetime as dt_module
import mimetypes
import os

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.db import transaction
from django.db.models import Q, Sum
from django.http import FileResponse, HttpResponseRedirect
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse_lazy, reverse
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_POST
from django.views.generic import ListView, CreateView, UpdateView, DeleteView, View

from ledger.models import TollAccount, TollRecharge, TollEntry, CompanyAccount
from ledger.forms import (
    TollAccountForm, TollRechargeForm, TollEntryForm,
    TollStatementImportForm, TollRechargeReconcileForm,
)
from ledger.services.toll_import import import_fasttag_statement
from fleet.models import Vehicle


def _user_is_driver(user):
    """Return True if the authenticated user is a driver profile."""
    return bool(
        user.is_authenticated and (
            hasattr(user, 'driver_profile') or user.groups.filter(name='driver').exists()
        )
    )


class BaseTollPermissionMixin:
    """Blocks driver accounts from accessing administrative Toll views."""

    def has_driver_profile(self):
        return _user_is_driver(self.request.user)

    def dispatch(self, request, *args, **kwargs):
        if _user_is_driver(request.user):
            messages.error(request, 'Access restricted.')
            return redirect('trip-list')
        return super().dispatch(request, *args, **kwargs)


def _build_toll_ledger_data(request, reverse_order=True):
    """
    Shared query/aggregation builder for TollLedgerView and toll_statement_print.
    Ensures identical filter handling, opening-balance math, and running-balance gating.
    """
    accounts = TollAccount.objects.all().order_by('-is_default', 'name')

    account_id = request.GET.get('account', '').strip()
    is_combined = not account_id or account_id.lower() == 'all'
    toll_account = None if is_combined else get_object_or_404(TollAccount, pk=account_id)

    vehicle_id = request.GET.get('vehicle', '').strip()
    start_date_str = request.GET.get('start_date', '').strip()
    end_date_str = request.GET.get('end_date', '').strip()
    entry_type = request.GET.get('type', 'all').strip()
    if entry_type not in ('all', 'recharges', 'entries'):
        entry_type = 'all'
    search_query = request.GET.get('search', '').strip()

    start_date = None
    end_date = None
    if start_date_str:
        try:
            start_date = timezone.datetime.strptime(start_date_str, '%Y-%m-%d').date()
        except ValueError:
            pass
    if end_date_str:
        try:
            end_date = timezone.datetime.strptime(end_date_str, '%Y-%m-%d').date()
        except ValueError:
            pass

    if is_combined:
        recharges_qs = TollRecharge.objects.select_related('toll_account', 'company_account', 'created_by').all()
        entries_qs = TollEntry.objects.select_related('toll_account', 'vehicle', 'associated_trip', 'created_by').all()
    else:
        recharges_qs = toll_account.recharges.select_related('toll_account', 'company_account', 'created_by')
        entries_qs = toll_account.entries.select_related('toll_account', 'vehicle', 'associated_trip', 'created_by')

    selected_vehicle = None
    if vehicle_id:
        try:
            selected_vehicle = Vehicle.objects.get(pk=vehicle_id)
            entries_qs = entries_qs.filter(vehicle=selected_vehicle)
            if entry_type != 'recharges':
                recharges_qs = recharges_qs.none()
        except (Vehicle.DoesNotExist, ValueError):
            pass

    total_opening_balance = accounts.aggregate(total=Sum('opening_balance'))['total'] or Decimal('0.00')
    total_current_balance = accounts.aggregate(total=Sum('current_balance_cached'))['total'] or Decimal('0.00')
    earliest_opening_date = min(
        (a.opening_balance_date for a in accounts if a.opening_balance_date),
        default=timezone.now().date()
    )

    # Running balance is only mathematically valid when all credits and debits
    # (unfiltered by search or single-side entry type) are included.
    show_running_balance = (entry_type == 'all' and not search_query)

    if not show_running_balance:
        period_opening_balance = Decimal('0.00')
    elif is_combined:
        if start_date:
            if selected_vehicle:
                prior_entries = TollEntry.objects.filter(vehicle=selected_vehicle, date__lt=start_date).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
                period_opening_balance = -prior_entries
            else:
                prior_recharges = TollRecharge.objects.filter(date__lt=start_date).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
                prior_entries = TollEntry.objects.filter(date__lt=start_date).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
                period_opening_balance = total_opening_balance + prior_recharges - prior_entries
        else:
            period_opening_balance = Decimal('0.00') if selected_vehicle else total_opening_balance
    else:
        if start_date:
            if selected_vehicle:
                prior_entries = toll_account.entries.filter(vehicle=selected_vehicle, date__lt=start_date).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
                period_opening_balance = -prior_entries
            else:
                prior_recharges = toll_account.recharges.filter(date__lt=start_date).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
                prior_entries = toll_account.entries.filter(date__lt=start_date).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
                period_opening_balance = toll_account.opening_balance + prior_recharges - prior_entries
        else:
            period_opening_balance = Decimal('0.00') if selected_vehicle else toll_account.opening_balance

    if start_date:
        recharges_qs = recharges_qs.filter(date__gte=start_date)
        entries_qs = entries_qs.filter(date__gte=start_date)
    if end_date:
        recharges_qs = recharges_qs.filter(date__lte=end_date)
        entries_qs = entries_qs.filter(date__lte=end_date)

    if search_query:
        recharges_qs = recharges_qs.filter(
            Q(reference_number__icontains=search_query) |
            Q(description__icontains=search_query) |
            Q(company_account__name__icontains=search_query) |
            Q(toll_account__name__icontains=search_query)
        )
        entries_qs = entries_qs.filter(
            Q(toll_plaza__icontains=search_query) |
            Q(transaction_reference__icontains=search_query) |
            Q(description__icontains=search_query) |
            Q(vehicle__registration_plate__icontains=search_query) |
            Q(vehicle__chassis_number__icontains=search_query) |
            Q(toll_account__name__icontains=search_query)
        )

    include_recharges = entry_type in ('all', 'recharges') and not selected_vehicle
    include_entries = entry_type in ('all', 'entries')

    transactions = []
    if include_recharges:
        for r in recharges_qs:
            transactions.append({
                'id': f"recharge_{r.pk}",
                'raw_id': r.pk,
                'date': r.date,
                'time': r.time,
                'created_at': r.created_at,
                'type': 'Recharge',
                'print_type': 'Top-up',
                'entry_type': 'Recharge',
                'toll_account': r.toll_account,
                'vehicle': None,
                'party_or_plaza': r.company_account.name if r.company_account else 'Unallocated',
                'print_description': f"Top-up from {r.company_account.name if r.company_account else 'Unallocated'} (Ref: {r.reference_number or '-'})",
                'reference': r.reference_number or '-',
                'payment_mode': r.payment_mode,
                'credit': r.amount,
                'debit': None,
                'has_document': bool(r.receipt_document),
                'document_url': reverse('toll-recharge-receipt', kwargs={'pk': r.pk}) if r.receipt_document else '',
                'notes': r.description,
                'edit_url': reverse('toll-recharge-update', kwargs={'pk': r.pk}),
                'delete_url': reverse('toll-recharge-delete', kwargs={'pk': r.pk}),
                'is_unallocated': r.company_account is None,
                'created_by': r.created_by,
            })

    if include_entries:
        for e in entries_qs:
            transactions.append({
                'id': f"entry_{e.pk}",
                'raw_id': e.pk,
                'date': e.date,
                'time': e.time,
                'created_at': e.created_at,
                'type': 'Toll',
                'print_type': 'Fee' if e.entry_type == TollEntry.ENTRY_TYPE_PLATFORM_FEE else 'Toll',
                'entry_type': e.entry_type,
                'toll_account': e.toll_account,
                'vehicle': e.vehicle,
                'party_or_plaza': e.toll_plaza or '-',
                'print_description': f"{e.toll_plaza or 'Toll Plaza'} (Slip: {e.transaction_reference or '-'})",
                'reference': e.transaction_reference or '-',
                'payment_mode': 'FASTag / Toll Balance',
                'credit': None,
                'debit': e.amount,
                'has_document': bool(e.receipt_document),
                'document_url': reverse('toll-entry-receipt', kwargs={'pk': e.pk}) if e.receipt_document else '',
                'notes': e.description,
                'edit_url': reverse('toll-entry-update', kwargs={'pk': e.pk}),
                'delete_url': reverse('toll-entry-delete', kwargs={'pk': e.pk}),
                'created_by': e.created_by,
            })

    transactions.sort(key=lambda x: (x['date'], x.get('time') or dt_module.time.min, x['created_at']))

    running = period_opening_balance
    for item in transactions:
        if show_running_balance:
            if item['credit']:
                running += item['credit']
            if item['debit']:
                running -= item['debit']
            item['running_balance'] = running
        else:
            item['running_balance'] = None

    total_period_recharges = sum((t['credit'] for t in transactions if t['credit']), Decimal('0.00'))
    total_period_spent = sum((t['debit'] for t in transactions if t['debit']), Decimal('0.00'))
    closing_balance = running if show_running_balance else (total_period_recharges - total_period_spent)

    # Check for entries dated prior to account's opening_balance_date (diagnostic warning)
    pre_opening_count = 0
    if not is_combined and toll_account and toll_account.opening_balance_date:
        pre_opening_count = (
            toll_account.entries.filter(date__lt=toll_account.opening_balance_date).count() +
            toll_account.recharges.filter(date__lt=toll_account.opening_balance_date).count()
        )

    ordered_transactions = list(reversed(transactions)) if reverse_order else transactions

    return {
        'accounts': accounts,
        'toll_account': toll_account,
        'is_combined': is_combined,
        'selected_vehicle': selected_vehicle,
        'start_date': start_date,
        'end_date': end_date,
        'start_date_str': start_date_str,
        'end_date_str': end_date_str,
        'entry_type': entry_type,
        'search_query': search_query,
        'show_running_balance': show_running_balance,
        'period_opening_balance': period_opening_balance,
        'closing_balance': closing_balance,
        'total_current_balance': total_current_balance,
        'total_opening_balance': total_opening_balance,
        'earliest_opening_date': earliest_opening_date,
        'total_period_recharges': total_period_recharges,
        'total_period_spent': total_period_spent,
        'total_transactions_count': len(transactions),
        'transactions': ordered_transactions,
        'pre_opening_count': pre_opening_count,
    }


class TollLedgerView(LoginRequiredMixin, PermissionRequiredMixin, BaseTollPermissionMixin, View):
    """
    Central Toll Ledger Dashboard and Statement View.
    Displays running balance, metric cards, chronological entries, and filters.
    Supports a combined view across all Toll Accounts or filtered to an individual account.
    """
    permission_required = 'ledger.view_tollaccount'
    template_name = 'ledger/toll_ledger.html'

    def get(self, request, *args, **kwargs):
        data = _build_toll_ledger_data(request, reverse_order=True)
        accounts = data['accounts']
        toll_account = data['toll_account']
        is_combined = data['is_combined']

        per_page_param = request.GET.get('per_page', '50').strip()
        try:
            per_page = int(per_page_param)
            if per_page not in (25, 50, 100, 200):
                per_page = 50
        except ValueError:
            per_page = 50

        paginator = Paginator(data['transactions'], per_page)
        page_number = request.GET.get('page', 1)
        try:
            page_obj = paginator.page(page_number)
        except (PageNotAnInteger, ValueError):
            page_obj = paginator.page(1)
        except EmptyPage:
            page_obj = paginator.page(paginator.num_pages)

        context = {
            'toll_accounts': accounts,
            'current_account': toll_account,
            'is_combined': is_combined,
            'selected_vehicle': data['selected_vehicle'],
            'vehicles': Vehicle.objects.all().order_by('registration_plate'),
            'transactions': page_obj,
            'page_obj': page_obj,
            'paginator': paginator,
            'per_page': per_page,
            'show_running_balance': data['show_running_balance'],
            'period_opening_balance': data['period_opening_balance'],
            'closing_balance': data['closing_balance'],
            'current_balance': data['total_current_balance'] if is_combined else toll_account.current_balance_cached,
            'initial_starting_balance': data['total_opening_balance'] if is_combined else toll_account.opening_balance,
            'earliest_opening_date': data['earliest_opening_date'],
            'total_period_recharges': data['total_period_recharges'],
            'total_period_spent': data['total_period_spent'],
            'total_transactions_count': data['total_transactions_count'],
            'start_date': data['start_date_str'],
            'end_date': data['end_date_str'],
            'current_type': data['entry_type'],
            'search_query': data['search_query'],
            'pre_opening_count': data['pre_opening_count'],
            'unallocated_recharge_count': TollRecharge.objects.filter(company_account__isnull=True).count(),
        }
        return render(request, self.template_name, context)


# ==========================================
# TOLL ACCOUNT CRUD VIEWS
# ==========================================

class TollAccountListView(LoginRequiredMixin, PermissionRequiredMixin, BaseTollPermissionMixin, ListView):
    model = TollAccount
    template_name = 'ledger/toll_account_list.html'
    context_object_name = 'accounts'
    permission_required = 'ledger.view_tollaccount'

    def get_queryset(self):
        return TollAccount.objects.all().order_by('-is_default', 'name')


class TollAccountCreateView(LoginRequiredMixin, PermissionRequiredMixin, BaseTollPermissionMixin, CreateView):
    model = TollAccount
    form_class = TollAccountForm
    template_name = 'ledger/toll_account_form.html'
    permission_required = 'ledger.add_tollaccount'
    success_url = reverse_lazy('toll-ledger')

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs

    def form_valid(self, form):
        messages.success(self.request, f"Toll Account '{form.instance.name}' created successfully.")
        return super().form_valid(form)


class TollAccountUpdateView(LoginRequiredMixin, PermissionRequiredMixin, BaseTollPermissionMixin, UpdateView):
    model = TollAccount
    form_class = TollAccountForm
    template_name = 'ledger/toll_account_form.html'
    permission_required = 'ledger.change_tollaccount'
    success_url = reverse_lazy('toll-ledger')

    def form_valid(self, form):
        messages.success(self.request, f"Toll Account '{form.instance.name}' updated successfully.")
        return super().form_valid(form)


class TollAccountDeleteView(LoginRequiredMixin, PermissionRequiredMixin, BaseTollPermissionMixin, DeleteView):
    model = TollAccount
    template_name = 'ledger/toll_confirm_delete.html'
    permission_required = 'ledger.delete_tollaccount'
    success_url = reverse_lazy('toll-ledger')

    def form_valid(self, form):
        account = self.object
        if account.recharges.exists() or account.entries.exists():
            messages.error(
                self.request,
                f"Cannot delete '{account.name}' because it contains recharges or toll entries. Delete the entries first."
            )
            return redirect('toll-ledger')
        name = account.name
        response = super().form_valid(form)
        messages.success(self.request, f"Toll Account '{name}' deleted successfully.")
        return response


# ==========================================
# TOLL RECHARGE CRUD VIEWS
# ==========================================

class TollRechargeCreateView(LoginRequiredMixin, PermissionRequiredMixin, BaseTollPermissionMixin, CreateView):
    model = TollRecharge
    form_class = TollRechargeForm
    template_name = 'ledger/toll_recharge_form.html'
    permission_required = 'ledger.add_tollrecharge'
    success_url = reverse_lazy('toll-ledger')

    def get_initial(self):
        initial = super().get_initial()
        acc_id = self.request.GET.get('account')
        if acc_id:
            try:
                initial['toll_account'] = TollAccount.objects.get(pk=acc_id)
            except (TollAccount.DoesNotExist, ValueError):
                pass
        return initial

    def form_valid(self, form):
        form.instance.created_by = self.request.user
        form.instance._current_user = self.request.user
        response = super().form_valid(form)
        source_name = self.object.company_account.name if self.object.company_account else 'Unallocated'
        messages.success(self.request, f"Top-up of ₹{self.object.amount:,.2f} recorded successfully from {source_name}.")
        return response


class TollRechargeUpdateView(LoginRequiredMixin, PermissionRequiredMixin, BaseTollPermissionMixin, UpdateView):
    model = TollRecharge
    form_class = TollRechargeForm
    template_name = 'ledger/toll_recharge_form.html'
    permission_required = 'ledger.change_tollrecharge'
    success_url = reverse_lazy('toll-ledger')

    def form_valid(self, form):
        form.instance._current_user = self.request.user
        response = super().form_valid(form)
        messages.success(self.request, 'Top-up entry updated successfully.')
        return response


class TollRechargeDeleteView(LoginRequiredMixin, PermissionRequiredMixin, BaseTollPermissionMixin, DeleteView):
    model = TollRecharge
    template_name = 'ledger/toll_confirm_delete.html'
    permission_required = 'ledger.delete_tollrecharge'
    success_url = reverse_lazy('toll-ledger')

    def form_valid(self, form):
        recharge = self.object
        amt = recharge.amount
        acc_name = recharge.company_account.name if recharge.company_account else 'Unallocated'
        recharge._current_user = self.request.user
        response = super().form_valid(form)
        messages.success(self.request, f"Top-up of ₹{amt:,.2f} deleted. Company Account {acc_name} balance restored.")
        return response


# ==========================================
# TOLL ENTRY CRUD VIEWS
# ==========================================

class TollEntryCreateView(LoginRequiredMixin, PermissionRequiredMixin, BaseTollPermissionMixin, CreateView):
    model = TollEntry
    form_class = TollEntryForm
    template_name = 'ledger/toll_entry_form.html'
    permission_required = 'ledger.add_tollentry'
    success_url = reverse_lazy('toll-ledger')

    def get_initial(self):
        initial = super().get_initial()
        acc_id = self.request.GET.get('account')
        vehicle_id = self.request.GET.get('vehicle')
        if acc_id:
            try:
                initial['toll_account'] = TollAccount.objects.get(pk=acc_id)
            except (TollAccount.DoesNotExist, ValueError):
                pass
        if vehicle_id:
            try:
                initial['vehicle'] = Vehicle.objects.get(pk=vehicle_id)
            except (Vehicle.DoesNotExist, ValueError):
                pass
        return initial

    def form_valid(self, form):
        form.instance.created_by = self.request.user
        response = super().form_valid(form)
        target_label = (
            self.object.vehicle.registration_plate
            if self.object.vehicle
            else (self.object.toll_plaza or 'General / Fee')
        )
        messages.success(self.request, f"Toll entry of ₹{self.object.amount:,.2f} recorded for {target_label}.")
        return response


class TollEntryUpdateView(LoginRequiredMixin, PermissionRequiredMixin, BaseTollPermissionMixin, UpdateView):
    model = TollEntry
    form_class = TollEntryForm
    template_name = 'ledger/toll_entry_form.html'
    permission_required = 'ledger.change_tollentry'
    success_url = reverse_lazy('toll-ledger')

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, 'Toll entry updated successfully.')
        return response


class TollEntryDeleteView(LoginRequiredMixin, PermissionRequiredMixin, BaseTollPermissionMixin, DeleteView):
    model = TollEntry
    template_name = 'ledger/toll_confirm_delete.html'
    permission_required = 'ledger.delete_tollentry'
    success_url = reverse_lazy('toll-ledger')

    def form_valid(self, form):
        entry = self.object
        amt = entry.amount
        target_label = (
            entry.vehicle.registration_plate
            if entry.vehicle
            else (entry.toll_plaza or 'General / Fee')
        )
        response = super().form_valid(form)
        messages.success(self.request, f"Toll entry of ₹{amt:,.2f} for {target_label} deleted. Toll balance restored.")
        return response


# ==========================================
# BULK TOLL ENTRY VIEW
# ==========================================

class TollEntryBulkCreateView(LoginRequiredMixin, PermissionRequiredMixin, BaseTollPermissionMixin, View):
    """
    Spreadsheet-style multi-row form for quick entry of multiple toll charges at once.
    Preserves submitted rows on validation failure instead of discarding input.
    """
    permission_required = 'ledger.add_tollentry'
    template_name = 'ledger/toll_entry_bulk_form.html'

    def _base_context(self, selected_account_id=None, rows_data=None):
        accounts = TollAccount.objects.all().order_by('-is_default', 'name')
        default_account = accounts.filter(is_default=True).first() or accounts.first()
        if selected_account_id and str(selected_account_id).isdigit():
            selected_account_id = int(selected_account_id)
        else:
            selected_account_id = default_account.pk if default_account else None

        return {
            'accounts': accounts,
            'default_account': default_account,
            'selected_account_id': selected_account_id,
            'vehicles': Vehicle.objects.all().order_by('registration_plate'),
            'today': timezone.now().date().isoformat(),
            'submitted_rows': rows_data,
        }

    def get(self, request, *args, **kwargs):
        account_param = request.GET.get('account')
        return render(request, self.template_name, self._base_context(selected_account_id=account_param))

    def post(self, request, *args, **kwargs):
        account_id = request.POST.get('toll_account')
        toll_account = get_object_or_404(TollAccount, pk=account_id)

        dates = request.POST.getlist('date[]')
        times = request.POST.getlist('time[]')
        vehicles = request.POST.getlist('vehicle[]')
        amounts = request.POST.getlist('amount[]')
        plazas = request.POST.getlist('toll_plaza[]')
        refs = request.POST.getlist('reference[]')
        descriptions = request.POST.getlist('description[]')

        row_count = max(len(amounts), len(vehicles), len(dates), len(plazas), len(refs), len(descriptions), 0)
        valid_veh_ids = [int(v.strip()) for v in vehicles if v and v.strip().isdigit()]
        vehicles_by_id = Vehicle.objects.in_bulk(valid_veh_ids)

        entries_to_create = []
        errors = []
        submitted_rows = []

        for i in range(row_count):
            amt_str = amounts[i].strip() if i < len(amounts) else ''
            veh_id = vehicles[i].strip() if i < len(vehicles) else ''
            date_str = dates[i].strip() if i < len(dates) else ''
            time_str = times[i].strip() if i < len(times) else ''
            plaza = plazas[i].strip() if i < len(plazas) else ''
            ref = refs[i].strip() if i < len(refs) else ''
            desc = descriptions[i].strip() if i < len(descriptions) else ''

            if not amt_str and not veh_id and not plaza and not ref and not desc:
                continue

            submitted_rows.append({
                'date': date_str,
                'time': time_str,
                'vehicle_id': veh_id,
                'amount': amt_str,
                'toll_plaza': plaza,
                'reference': ref,
                'description': desc,
            })

            # Validate amount
            try:
                amt = Decimal(amt_str)
                if amt <= 0:
                    errors.append(f"Row {i+1}: Amount must be positive.")
                    continue
            except Exception:
                errors.append(f"Row {i+1}: Invalid amount '{amt_str}'.")
                continue

            # Validate vehicle
            try:
                vehicle = vehicles_by_id.get(int(veh_id))
                if not vehicle:
                    raise ValueError
            except (ValueError, TypeError):
                errors.append(f"Row {i+1}: Please select a valid vehicle.")
                continue

            # Validate date strictly
            if not date_str:
                errors.append(f"Row {i+1}: Date is required.")
                continue
            try:
                entry_date = timezone.datetime.strptime(date_str, '%Y-%m-%d').date()
            except ValueError:
                errors.append(f"Row {i+1}: Invalid date '{date_str}'.")
                continue

            # Validate time if provided
            entry_time = None
            if time_str:
                parsed_time = None
                for t_fmt in ('%H:%M', '%H:%M:%S'):
                    try:
                        parsed_time = timezone.datetime.strptime(time_str, t_fmt).time()
                        break
                    except ValueError:
                        continue
                if parsed_time is None:
                    errors.append(f"Row {i+1}: Invalid time '{time_str}'.")
                    continue
                entry_time = parsed_time

            entries_to_create.append(
                TollEntry(
                    toll_account=toll_account,
                    vehicle=vehicle,
                    date=entry_date,
                    time=entry_time,
                    amount=amt,
                    toll_plaza=plaza,
                    entry_type=TollEntry.ENTRY_TYPE_TOLL,
                    transaction_reference=ref,
                    description=desc,
                    created_by=request.user,
                )
            )

        if errors:
            for err in errors:
                messages.error(request, err)
            return render(
                request,
                self.template_name,
                self._base_context(selected_account_id=toll_account.pk, rows_data=submitted_rows),
            )

        if not entries_to_create:
            messages.warning(request, "No rows entered.")
            return render(
                request,
                self.template_name,
                self._base_context(selected_account_id=toll_account.pk, rows_data=submitted_rows),
            )

        with transaction.atomic():
            TollEntry.objects.bulk_create(entries_to_create)
            toll_account.refresh_balance()

        total_sum = sum(e.amount for e in entries_to_create)
        messages.success(request, f"Successfully created {len(entries_to_create)} toll entries totaling ₹{total_sum:,.2f}.")
        return redirect('toll-ledger')


# ==========================================
# STATEMENT PRINT VIEW
# ==========================================

@login_required
@permission_required('ledger.view_tollaccount', raise_exception=True)
def toll_statement_print(request):
    """
    Clean, print-ready HTML view for toll ledger statements.
    Supports individual account statements as well as combined statements for all accounts.
    """
    if _user_is_driver(request.user):
        messages.error(request, 'Access restricted.')
        return redirect('trip-list')

    data = _build_toll_ledger_data(request, reverse_order=False)
    toll_account = data['toll_account']
    is_combined = data['is_combined']

    items = []
    for t in data['transactions']:
        items.append({
            'date': t['date'],
            'time': t['time'],
            'created_at': t['created_at'],
            'type': t['print_type'],
            'toll_account': t['toll_account'],
            'description': t['print_description'],
            'vehicle': t['vehicle'].registration_plate if t['vehicle'] else '-',
            'credit': t['credit'] or Decimal('0.00'),
            'debit': t['debit'] or Decimal('0.00'),
            'balance': t['running_balance'],
        })

    context = {
        'account': toll_account,
        'is_combined': is_combined,
        'toll_accounts': data['accounts'],
        'selected_vehicle': data['selected_vehicle'],
        'start_date': data['start_date'],
        'end_date': data['end_date'],
        'current_type': data['entry_type'],
        'search_query': data['search_query'],
        'show_running_balance': data['show_running_balance'],
        'earliest_opening_date': data['earliest_opening_date'],
        'opening_balance': data['period_opening_balance'],
        'closing_balance': data['closing_balance'],
        'current_balance': data['total_current_balance'] if is_combined else toll_account.current_balance_cached,
        'total_period_recharges': data['total_period_recharges'],
        'total_period_spent': data['total_period_spent'],
        'items': items,
        'now': timezone.now(),
    }
    return render(request, 'ledger/toll_statement_print.html', context)


# ==========================================
# RECEIPT DOCUMENT PROXY VIEWS
# ==========================================

def _serve_toll_receipt(request, file_field, redirect_view_name='toll-ledger'):
    """Shared authenticated proxy helper for TollEntry and TollRecharge receipts."""
    if _user_is_driver(request.user):
        messages.error(request, 'Access restricted.')
        return redirect('trip-list')

    if not file_field or not file_field.name:
        messages.error(request, 'Receipt document not found.')
        return redirect(redirect_view_name)

    filename = os.path.basename(file_field.name)
    if request.GET.get('download'):
        storage = file_field.storage
        if hasattr(storage, 'bucket_name') and hasattr(storage, 'connection'):
            try:
                client = storage.connection.meta.client
                url = client.generate_presigned_url(
                    'get_object',
                    Params={
                        'Bucket': storage.bucket_name,
                        'Key': file_field.name,
                        'ResponseContentDisposition': f'attachment; filename="{filename}"',
                    },
                    ExpiresIn=getattr(settings, 'CLOUDFLARE_R2_EXPIRATION_SECS', 3600),
                )
                return HttpResponseRedirect(str(url))
            except Exception:
                pass
        try:
            content_type, _ = mimetypes.guess_type(filename)
            return FileResponse(file_field.open('rb'), as_attachment=True, filename=filename, content_type=content_type)
        except Exception as e:
            messages.error(request, f"Error downloading receipt: {str(e)}")
            return redirect(redirect_view_name)

    try:
        url = file_field.url
        if url:
            return HttpResponseRedirect(str(url))
        messages.error(request, 'Storage returned an empty URL.')
    except Exception as e:
        messages.error(request, f"Error accessing receipt storage: {str(e)}")

    return redirect(redirect_view_name)


@login_required
@permission_required('ledger.view_tollaccount', raise_exception=True)
@xframe_options_sameorigin
def toll_entry_receipt_view(request, pk):
    """On-demand authenticated proxy view for TollEntry receipt documents."""
    entry = get_object_or_404(TollEntry, pk=pk)
    return _serve_toll_receipt(request, entry.receipt_document)


@login_required
@permission_required('ledger.view_tollaccount', raise_exception=True)
@xframe_options_sameorigin
def toll_recharge_receipt_view(request, pk):
    """On-demand authenticated proxy view for TollRecharge receipt documents."""
    recharge = get_object_or_404(TollRecharge, pk=pk)
    return _serve_toll_receipt(request, recharge.receipt_document)


# ==========================================
# XLSX STATEMENT IMPORT VIEW
# ==========================================

class TollStatementImportView(LoginRequiredMixin, PermissionRequiredMixin, BaseTollPermissionMixin, View):
    """
    Upload interface for importing FASTag XLSX statement files.
    Auto-detects bank statements (AXIS/IDFC/LIVQUIK) vs Boss Account Summary.
    """
    permission_required = 'ledger.add_tollentry'
    template_name = 'ledger/toll_statement_import.html'

    def get(self, request, *args, **kwargs):
        form = TollStatementImportForm()
        context = {
            'form': form,
            'toll_accounts': TollAccount.objects.all().order_by('-is_default', 'name'),
        }
        return render(request, self.template_name, context)

    def post(self, request, *args, **kwargs):
        form = TollStatementImportForm(request.POST, request.FILES)
        if not form.is_valid():
            context = {
                'form': form,
                'toll_accounts': TollAccount.objects.all().order_by('-is_default', 'name'),
            }
            return render(request, self.template_name, context)

        uploaded_file = form.cleaned_data['file']
        toll_account = form.cleaned_data.get('toll_account')

        summary = import_fasttag_statement(
            file_obj=uploaded_file,
            toll_account=toll_account,
            auto_link_trips=True,
            user=request.user,
            allow_recharges=request.user.has_perm('ledger.add_tollrecharge'),
        )

        if summary.errors:
            for err in summary.errors:
                messages.error(request, err)
            context = {
                'form': form,
                'toll_accounts': TollAccount.objects.all().order_by('-is_default', 'name'),
            }
            return render(request, self.template_name, context)

        parts = []
        if summary.toll_entries_created:
            parts.append(f"{summary.toll_entries_created} toll entries (₹{summary.total_debit_amount:,.2f})")
        if summary.platform_fees_created:
            parts.append(f"{summary.platform_fees_created} BlackBuck platform fees (₹{summary.total_debit_amount:,.2f})")
        if summary.recharges_created:
            parts.append(f"{summary.recharges_created} recharges (₹{summary.total_credit_amount:,.2f})")
        if parts:
            messages.success(request, f"Import successful! Created: {', '.join(parts)}.")
        else:
            messages.info(request, "No new records to import. All transactions already exist.")

        if summary.duplicate_entries_skipped or summary.duplicate_recharges_skipped:
            skip_parts = []
            if summary.duplicate_entries_skipped:
                skip_parts.append(f"{summary.duplicate_entries_skipped} duplicate toll entries")
            if summary.duplicate_recharges_skipped:
                skip_parts.append(f"{summary.duplicate_recharges_skipped} duplicate recharges")
            messages.info(request, f"Skipped: {', '.join(skip_parts)} (already imported).")

        if summary.unmatched_vehicles:
            plates = ', '.join(summary.unmatched_vehicles[:10])
            extra = f" and {len(summary.unmatched_vehicles) - 10} more" if len(summary.unmatched_vehicles) > 10 else ""
            messages.warning(request, f"Unmatched vehicles skipped: {plates}{extra}. Add these vehicles to Fleet to include their toll entries.")

        if summary.skipped_blank_vehicle_rows:
            messages.warning(request, f"Skipped {summary.skipped_blank_vehicle_rows} debit row(s) with no vehicle/truck number.")

        if summary.skipped_invalid_rows:
            preview = '; '.join(summary.warnings[:3])
            extra = f" (+{summary.skipped_invalid_rows - 3} more)" if summary.skipped_invalid_rows > 3 else ""
            messages.warning(request, f"Skipped {summary.skipped_invalid_rows} invalid row(s): {preview}{extra}")

        if summary.detected_vendor:
            messages.info(request, f"Detected vendor: {summary.detected_vendor}")

        if summary.recharges_created:
            messages.info(request, f"{summary.recharges_created} recharges imported as Unallocated. Use the Reconciliation window to assign firm accounts.")

        return redirect('toll-ledger')


# ==========================================
# TOLL RECHARGE RECONCILIATION VIEWS
# ==========================================

class TollReconciliationView(LoginRequiredMixin, PermissionRequiredMixin, BaseTollPermissionMixin, View):
    """
    Dedicated reconciliation dashboard for assigning company accounts
    to unallocated toll recharges.
    Supports inline single reconciliation, bulk reconciliation,
    and paginated viewing/unlinking of previously reconciled recharges.
    """
    permission_required = 'ledger.change_tollrecharge'
    template_name = 'ledger/toll_reconciliation.html'

    def get(self, request, *args, **kwargs):
        tab = request.GET.get('tab', 'pending')

        pending_recharges = TollRecharge.objects.filter(
            company_account__isnull=True
        ).select_related('toll_account', 'created_by').order_by('-date', '-created_at')

        reconciled_qs = TollRecharge.objects.filter(
            company_account__isnull=False
        ).select_related('toll_account', 'company_account', 'created_by').order_by('-date', '-created_at')

        reconciled_paginator = Paginator(reconciled_qs, 50)
        page_number = request.GET.get('page', 1)
        try:
            reconciled_page_obj = reconciled_paginator.page(page_number)
        except (PageNotAnInteger, ValueError):
            reconciled_page_obj = reconciled_paginator.page(1)
        except EmptyPage:
            reconciled_page_obj = reconciled_paginator.page(reconciled_paginator.num_pages)

        company_accounts = CompanyAccount.objects.all().order_by('name')

        pending_count = pending_recharges.count()
        pending_total = pending_recharges.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        reconciled_count = reconciled_qs.count()

        form = TollRechargeReconcileForm()

        context = {
            'tab': tab,
            'pending_recharges': pending_recharges,
            'reconciled_recharges': reconciled_page_obj,
            'page_obj': reconciled_page_obj if tab == 'reconciled' else None,
            'paginator': reconciled_paginator if tab == 'reconciled' else None,
            'company_accounts': company_accounts,
            'pending_count': pending_count,
            'pending_total': pending_total,
            'reconciled_count': reconciled_count,
            'form': form,
        }
        return render(request, self.template_name, context)

    def post(self, request, *args, **kwargs):
        action = request.POST.get('action', '')

        if action == 'reconcile_single':
            return self._reconcile_single(request)
        elif action == 'reconcile_bulk':
            return self._reconcile_bulk(request)
        else:
            messages.error(request, 'Invalid action.')
            return redirect('toll-reconcile')

    def _reconcile_single(self, request):
        recharge_id = request.POST.get('recharge_id')
        company_account_id = request.POST.get('company_account')

        if not recharge_id or not company_account_id:
            messages.error(request, 'Please select both a recharge and a firm account.')
            return redirect('toll-reconcile')

        recharge = get_object_or_404(TollRecharge, pk=recharge_id, company_account__isnull=True)
        company_account = get_object_or_404(CompanyAccount, pk=company_account_id)

        with transaction.atomic():
            recharge._current_user = request.user
            recharge.company_account = company_account
            recharge.save()

        messages.success(
            request,
            f"₹{recharge.amount:,.2f} recharge on {recharge.date} assigned to {company_account.name}."
        )
        return redirect('toll-reconcile')

    def _reconcile_bulk(self, request):
        recharge_ids = request.POST.getlist('recharge_ids')
        company_account_id = request.POST.get('bulk_company_account')

        if not recharge_ids:
            messages.error(request, 'No recharges selected.')
            return redirect('toll-reconcile')

        if not company_account_id:
            messages.error(request, 'Please select a firm account for bulk reconciliation.')
            return redirect('toll-reconcile')

        company_account = get_object_or_404(CompanyAccount, pk=company_account_id)

        count = 0
        total = Decimal('0.00')
        with transaction.atomic():
            recharges = TollRecharge.objects.filter(
                pk__in=recharge_ids,
                company_account__isnull=True
            ).select_related('toll_account')

            for recharge in recharges:
                recharge._current_user = request.user
                recharge.company_account = company_account
                recharge.save()
                count += 1
                total += recharge.amount

        messages.success(
            request,
            f"Bulk reconciled {count} recharges totaling ₹{total:,.2f} to {company_account.name}."
        )
        return redirect('toll-reconcile')


@login_required
@require_POST
@permission_required('ledger.change_tollrecharge', raise_exception=True)
def toll_recharge_unlink_firm(request, pk):
    """
    Unlink a company account from a reconciled toll recharge (POST-only CSRF safe),
    reverting it to unallocated status and releasing the company account balance.
    The underlying FinancialRecord is retained with account=None so system-wide
    financial reports and cash outflow metrics continue to account for it.
    """
    if _user_is_driver(request.user):
        messages.error(request, 'Access restricted.')
        return redirect('trip-list')

    recharge = get_object_or_404(TollRecharge, pk=pk)

    if not recharge.company_account:
        messages.info(request, 'This recharge is already unallocated.')
        return redirect(f"{reverse('toll-reconcile')}?tab=reconciled")

    old_name = recharge.company_account.name

    with transaction.atomic():
        recharge._current_user = request.user
        recharge.company_account = None
        recharge.save()

    messages.success(
        request,
        f"₹{recharge.amount:,.2f} recharge on {recharge.date} unlinked from {old_name}. Now unallocated."
    )
    return redirect(f"{reverse('toll-reconcile')}?tab=reconciled")
