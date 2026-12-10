"""
Views for creating, listing, inspecting, editing, cancelling, printing,
and sharing Lorry Receipt (LR) slips.
"""
from datetime import datetime
import json
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core import signing
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy
from django.views import View
from django.views.generic import DetailView, ListView

from ledger.models import CompanyAccount, Party
from trips.forms_lr import LorryReceiptCreateForm, LorryReceiptUpdateForm
from trips.models import LorryReceipt, Trip
from trips.services import LorryReceiptService


def _scope_lr_queryset_for_user(qs, user):
    """Scope LR queryset for drivers while allowing authorized office users full access."""
    if user.is_superuser or user.has_perm('trips.can_view_all_trips'):
        return qs
    if hasattr(user, 'driver_profile'):
        return qs.filter(Q(driver=user.driver_profile) | Q(trip__driver=user.driver_profile))
    return qs


class _BaseLRPermissionMixin:
    """Scoping mixin aligned with Trip permissions."""

    def get_lr_queryset_for_user(self):
        qs = LorryReceipt.objects.select_related(
            'trip',
            'company_account',
            'vehicle',
            'driver',
            'consignor_party',
            'consignee_party',
            'billed_party',
            'created_by',
        )
        return _scope_lr_queryset_for_user(qs, self.request.user)


def _bind_validation_error_to_form(form, exc):
    """Attach Django ValidationError messages cleanly onto a form."""
    if hasattr(exc, 'message_dict'):
        for field, msgs in exc.message_dict.items():
            target_field = field if field in form.fields else None
            for msg in msgs:
                form.add_error(target_field, msg)
    else:
        for msg in exc.messages:
            form.add_error(None, msg)


def _parties_json_payload():
    """Minimal JSON payload of Party contact details for live form auto-fill."""
    parties = Party.objects.all().order_by('name').values('id', 'name', 'address', 'gstin')
    return json.dumps({
        str(p['id']): {
            'name': p['name'] or '',
            'address': p['address'] or '',
            'gstin': p['gstin'] or '',
        }
        for p in parties
    })


class LorryReceiptListView(LoginRequiredMixin, PermissionRequiredMixin, _BaseLRPermissionMixin, ListView):
    model = LorryReceipt
    template_name = 'trips/lorry_receipt_list.html'
    context_object_name = 'lorry_receipts'
    permission_required = 'trips.view_lorryreceipt'
    paginate_by = 25

    def get_queryset(self):
        queryset = self.get_lr_queryset_for_user().order_by('-trip_date', '-created_at')

        search = (self.request.GET.get('search') or '').strip()
        if search:
            queryset = queryset.filter(
                Q(lr_number__icontains=search) |
                Q(vehicle_number__icontains=search) |
                Q(consignor_name__icontains=search) |
                Q(consignee_name__icontains=search) |
                Q(trip__trip_number__icontains=search)
            )

        company_id = (self.request.GET.get('company_account') or '').strip()
        if company_id and company_id.isdigit():
            queryset = queryset.filter(company_account_id=int(company_id))

        status = self.request.GET.get('status')
        if status in (LorryReceipt.STATUS_ACTIVE, LorryReceipt.STATUS_CANCELLED):
            queryset = queryset.filter(status=status)

        start_date = (self.request.GET.get('start_date') or '').strip()
        end_date = (self.request.GET.get('end_date') or '').strip()
        if start_date:
            try:
                parsed_start = datetime.strptime(start_date, '%Y-%m-%d').date()
                queryset = queryset.filter(trip_date__gte=parsed_start)
            except ValueError:
                pass
        if end_date:
            try:
                parsed_end = datetime.strptime(end_date, '%Y-%m-%d').date()
                queryset = queryset.filter(trip_date__lte=parsed_end)
            except ValueError:
                pass

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['company_accounts'] = CompanyAccount.objects.all().order_by('name')
        context['search_term'] = self.request.GET.get('search', '')
        context['current_company'] = self.request.GET.get('company_account', '')
        context['current_status'] = self.request.GET.get('status', '')
        context['start_date'] = self.request.GET.get('start_date', '')
        context['end_date'] = self.request.GET.get('end_date', '')
        return context


class LorryReceiptCreateFromTripView(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = 'trips.add_lorryreceipt'
    template_name = 'trips/lorry_receipt_form.html'

    def _get_trip(self, request, trip_pk):
        qs = Trip.objects.select_related(
            'vehicle', 'vehicle__company_account', 'party', 'driver', 'route', 'company_account'
        )
        user = request.user
        if not (user.is_superuser or user.has_perm('trips.can_view_all_trips')) and hasattr(user, 'driver_profile'):
            qs = qs.filter(driver=user.driver_profile)
        return get_object_or_404(qs, pk=trip_pk)

    def _guard_trip(self, request, trip):
        if trip.lr_source == Trip.LR_SOURCE_OTHER:
            messages.error(
                request,
                "This trip is marked as Other Transporter's LR and cannot generate an internal LR slip."
            )
            return redirect('trip-detail', pk=trip.pk)
        if trip.active_lorry_receipt:
            messages.info(
                request,
                f"Trip {trip.trip_number} already has an active LR Slip ({trip.active_lorry_receipt.lr_number})."
            )
            return redirect('lorry-receipt-detail', pk=trip.active_lorry_receipt.pk)
        return None

    def get(self, request, trip_pk):
        trip = self._get_trip(request, trip_pk)
        guard_redirect = self._guard_trip(request, trip)
        if guard_redirect:
            return guard_redirect

        form = LorryReceiptCreateForm(trip=trip)
        initial_acc_id = form.fields['company_account'].initial
        initial_acc = CompanyAccount.objects.filter(pk=initial_acc_id).first() if initial_acc_id else None
        preview = LorryReceiptService.preview_next_lr_number(initial_acc, slip_date=trip.date)

        return render(request, self.template_name, {
            'form': form,
            'trip': trip,
            'is_edit': False,
            'next_lr_preview': preview.get('lr_number', ''),
            'parties_json': _parties_json_payload(),
        })

    def post(self, request, trip_pk):
        trip = self._get_trip(request, trip_pk)
        guard_redirect = self._guard_trip(request, trip)
        if guard_redirect:
            return guard_redirect

        form = LorryReceiptCreateForm(request.POST, trip=trip)
        if form.is_valid():
            cd = form.cleaned_data
            manual_lr = cd.get('manual_lr_number') if cd.get('number_mode') == LorryReceiptCreateForm.NUMBER_MODE_MANUAL else None
            try:
                lr = LorryReceiptService.create_from_trip(
                    trip=trip,
                    company_account=cd['company_account'],
                    user=request.user,
                    manual_lr_number=manual_lr,
                    slip_data=cd,
                )
            except ValidationError as exc:
                _bind_validation_error_to_form(form, exc)
            else:
                messages.success(request, f"LR Slip {lr.lr_number} generated successfully!")
                if 'save_print' in request.POST:
                    return redirect('lorry-receipt-print', pk=lr.pk)
                return redirect('lorry-receipt-detail', pk=lr.pk)

        acc = None
        acc_id = request.POST.get('company_account')
        if acc_id and str(acc_id).isdigit():
            acc = CompanyAccount.objects.filter(pk=int(acc_id)).first()
        preview = LorryReceiptService.preview_next_lr_number(acc, slip_date=trip.date)

        return render(request, self.template_name, {
            'form': form,
            'trip': trip,
            'is_edit': False,
            'next_lr_preview': preview.get('lr_number', ''),
            'parties_json': _parties_json_payload(),
        })


class LorryReceiptDetailView(LoginRequiredMixin, PermissionRequiredMixin, _BaseLRPermissionMixin, DetailView):
    model = LorryReceipt
    template_name = 'trips/lorry_receipt_detail.html'
    context_object_name = 'lr'
    permission_required = 'trips.view_lorryreceipt'

    def get_queryset(self):
        return self.get_lr_queryset_for_user()


class LorryReceiptUpdateView(LoginRequiredMixin, PermissionRequiredMixin, _BaseLRPermissionMixin, View):
    permission_required = 'trips.change_lorryreceipt'
    template_name = 'trips/lorry_receipt_form.html'

    def _get_lr(self, pk):
        return get_object_or_404(self.get_lr_queryset_for_user(), pk=pk)

    def _guard_lr_editable(self, request, lr):
        if lr.is_cancelled:
            messages.error(request, "Cancelled LR slips cannot be edited.")
            return redirect('lorry-receipt-detail', pk=lr.pk)
        if lr.trip_id and lr.trip.is_billed:
            messages.error(
                request,
                f"LR Slip {lr.lr_number} cannot be edited because Trip {lr.trip.trip_number} is already billed. Delete the associated bill first."
            )
            return redirect('lorry-receipt-detail', pk=lr.pk)
        return None

    def get(self, request, pk):
        lr = self._get_lr(pk)
        guard = self._guard_lr_editable(request, lr)
        if guard:
            return guard

        form = LorryReceiptUpdateForm(instance=lr)
        return render(request, self.template_name, {
            'form': form,
            'lr': lr,
            'trip': lr.trip,
            'is_edit': True,
            'parties_json': _parties_json_payload(),
        })

    def post(self, request, pk):
        lr = self._get_lr(pk)
        guard = self._guard_lr_editable(request, lr)
        if guard:
            return guard

        form = LorryReceiptUpdateForm(request.POST, instance=lr)
        if form.is_valid():
            try:
                updated_lr = LorryReceiptService.update_lorry_receipt(
                    lr,
                    slip_data=form.cleaned_data,
                    user=request.user,
                )
            except ValidationError as exc:
                _bind_validation_error_to_form(form, exc)
            else:
                messages.success(request, f"LR Slip {updated_lr.lr_number} updated successfully!")
                if 'save_print' in request.POST:
                    return redirect('lorry-receipt-print', pk=updated_lr.pk)
                return redirect('lorry-receipt-detail', pk=updated_lr.pk)

        return render(request, self.template_name, {
            'form': form,
            'lr': lr,
            'trip': lr.trip,
            'is_edit': True,
            'parties_json': _parties_json_payload(),
        })


class LorryReceiptCancelView(LoginRequiredMixin, PermissionRequiredMixin, _BaseLRPermissionMixin, View):
    permission_required = 'trips.delete_lorryreceipt'

    def post(self, request, pk):
        lr = get_object_or_404(self.get_lr_queryset_for_user(), pk=pk)
        reason = request.POST.get('cancellation_reason', '')
        try:
            LorryReceiptService.cancel_lorry_receipt(lr, user=request.user, reason=reason)
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
            return redirect('lorry-receipt-detail', pk=lr.pk)
        messages.warning(
            request,
            f"LR Slip {lr.lr_number} has been cancelled. Its LR number remains permanently retired and will not repeat."
        )
        return redirect('lorry-receipt-detail', pk=lr.pk)


@login_required
@permission_required('trips.view_lorryreceipt', raise_exception=True)
def print_lorry_receipt(request, pk):
    """Render on-demand A4 print / Save-to-PDF sheet for a Lorry Receipt."""
    base_qs = LorryReceipt.objects.select_related(
        'trip', 'company_account', 'consignor_party', 'consignee_party', 'billed_party'
    )
    lr = get_object_or_404(_scope_lr_queryset_for_user(base_qs, request.user), pk=pk)
    return render(request, 'trips/lorry_receipt_print.html', {'lr': lr})


def shared_lorry_receipt_view(request, token):
    """Public view for sharing an LR Slip using a cryptographically signed token."""
    try:
        lr_pk = signing.loads(token, salt='lr-share')
        lr = get_object_or_404(
            LorryReceipt.objects.select_related('trip', 'company_account', 'consignor_party', 'consignee_party', 'billed_party'),
            pk=lr_pk
        )
    except (signing.BadSignature, signing.SignatureExpired, ValueError, TypeError):
        raise Http404("Invalid or expired LR slip link.")
    return render(request, 'trips/lorry_receipt_print.html', {'lr': lr})


@login_required
def get_next_lr_number(request):
    """AJAX endpoint returning the next continuous LR number preview for a CompanyAccount."""
    account_id = request.GET.get('company_account_id')
    date_str = request.GET.get('date')

    if not account_id:
        return JsonResponse({'error': 'No company_account_id provided'}, status=400)
    if not str(account_id).isdigit():
        return JsonResponse({'error': 'Invalid company_account_id'}, status=400)

    account = CompanyAccount.objects.filter(pk=int(account_id)).first()
    if not account:
        return JsonResponse({'error': 'Company Account not found'}, status=404)

    slip_date = None
    if date_str:
        try:
            slip_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        except ValueError:
            pass

    preview = LorryReceiptService.preview_next_lr_number(account, slip_date=slip_date)
    return JsonResponse({
        'lr_number': preview['lr_number'],
        'seq_no': preview['seq_no'],
        'prefix': account.lr_prefix,
        'padding': account.lr_padding,
    })
