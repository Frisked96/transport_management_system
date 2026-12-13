"""
Document renewal and history views for Documents app.
"""
from datetime import timedelta
from dateutil.relativedelta import relativedelta
from django.views.generic import DetailView, CreateView, UpdateView, DeleteView
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse_lazy
from django.contrib import messages
from transport_mgmt.utils import get_local_date

from documents.models import Document, DocumentRenewal
from documents.forms import DocumentRenewalForm


def calculate_next_renewal_period(prev_from, prev_to, fallback_today=None):
    """
    Calculates the next renewal's (valid_from, valid_to, duration_meta) from the previous period.
    For inclusive periods like 1 Dec 2026 -> 30 Nov 2027, returns 1 Dec 2027 -> 30 Nov 2028.
    """
    today = fallback_today or get_local_date()
    new_valid_from = (prev_to + timedelta(days=1)) if prev_to else today
    new_valid_to = None
    duration_meta = {'mode': '', 'years': 0, 'months': 0, 'days': 0}

    if prev_from and prev_to and prev_to > prev_from:
        rd_inclusive = relativedelta(prev_to + timedelta(days=1), prev_from)
        if rd_inclusive.days == 0 and (rd_inclusive.years > 0 or rd_inclusive.months > 0):
            new_valid_to = new_valid_from + relativedelta(
                years=rd_inclusive.years, months=rd_inclusive.months
            ) - timedelta(days=1)
            duration_meta = {
                'mode': 'inclusive',
                'years': rd_inclusive.years,
                'months': rd_inclusive.months,
                'days': 0,
            }
        else:
            rd_exact = relativedelta(prev_to, prev_from)
            if rd_exact.days == 0 and (rd_exact.years > 0 or rd_exact.months > 0):
                new_valid_to = new_valid_from + relativedelta(
                    years=rd_exact.years, months=rd_exact.months
                )
                duration_meta = {
                    'mode': 'exact',
                    'years': rd_exact.years,
                    'months': rd_exact.months,
                    'days': 0,
                }
            else:
                days = (prev_to - prev_from).days
                new_valid_to = new_valid_from + timedelta(days=days)
                duration_meta = {
                    'mode': 'days',
                    'years': 0,
                    'months': 0,
                    'days': days,
                }

    return new_valid_from, new_valid_to, duration_meta


class DocumentRenewView(LoginRequiredMixin, PermissionRequiredMixin, CreateView):
    """
    View to record a renewal for a document with valid_from, valid_to, and renewal cost.
    """
    model = DocumentRenewal
    form_class = DocumentRenewalForm
    template_name = 'documents/document_renew_form.html'
    permission_required = 'documents.change_document'

    def dispatch(self, request, *args, **kwargs):
        self.document = get_object_or_404(Document, pk=kwargs.get('pk'))
        return super().dispatch(request, *args, **kwargs)

    def _get_previous_period(self):
        latest = self.document.latest_renewal
        prev_from = self.document.valid_from or (latest.valid_from if latest else None)
        prev_to = self.document.expiry_date or (latest.valid_to if latest else None)
        return prev_from, prev_to

    def get_initial(self):
        initial = super().get_initial()
        prev_from, prev_to = self._get_previous_period()
        new_valid_from, new_valid_to, _ = calculate_next_renewal_period(prev_from, prev_to)
        initial['valid_from'] = new_valid_from
        if new_valid_to:
            initial['valid_to'] = new_valid_to
        if self.document.vehicle and self.document.vehicle.company_account:
            initial['company_account'] = self.document.vehicle.company_account
        if self.document.document_number:
            initial['document_number'] = self.document.document_number
        if self.document.cost:
            initial['cost'] = self.document.cost
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        prev_from, prev_to = self._get_previous_period()
        _, _, duration_meta = calculate_next_renewal_period(prev_from, prev_to)
        context['document'] = self.document
        context['vehicle'] = self.document.vehicle
        context['driver'] = self.document.driver
        context['duration_meta'] = duration_meta
        return context

    def form_valid(self, form):
        form.instance.document = self.document
        form.instance.renewed_by = self.request.user
        self.object = form.save()
        messages.success(self.request, f"Renewal for '{self.document.document_name}' recorded successfully.")
        return redirect('document-history', pk=self.document.pk)


class DocumentHistoryView(LoginRequiredMixin, PermissionRequiredMixin, DetailView):
    """
    Detail view showing full renewal history, validity periods, and expenses for a document.
    """
    model = Document
    template_name = 'documents/document_history.html'
    context_object_name = 'document'
    permission_required = 'documents.view_document'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['renewals'] = self.object.renewals.all().order_by('-valid_to', '-created_at')
        context['total_cost'] = self.object.total_expenses
        context['vehicle'] = self.object.vehicle
        context['driver'] = self.object.driver
        return context


class DocumentRenewalUpdateView(LoginRequiredMixin, PermissionRequiredMixin, UpdateView):
    """
    View to edit a historical renewal entry.
    """
    model = DocumentRenewal
    form_class = DocumentRenewalForm
    template_name = 'documents/document_renewal_form.html'
    permission_required = 'documents.change_document'

    def get_initial(self):
        initial = super().get_initial()
        if not self.object.company_account and self.object.document.vehicle and self.object.document.vehicle.company_account:
            initial['company_account'] = self.object.document.vehicle.company_account
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['document'] = self.object.document
        context['vehicle'] = self.object.document.vehicle
        return context

    def form_valid(self, form):
        self.object = form.save()
        messages.success(self.request, 'Renewal entry updated successfully.')
        return redirect('document-history', pk=self.object.document.pk)


class DocumentRenewalDeleteView(LoginRequiredMixin, PermissionRequiredMixin, DeleteView):
    """
    View to delete an accidental historical renewal entry.
    """
    model = DocumentRenewal
    template_name = 'documents/document_renewal_confirm_delete.html'
    permission_required = 'documents.change_document'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['document'] = self.object.document
        context['vehicle'] = self.object.document.vehicle
        return context

    def get_success_url(self):
        return reverse_lazy('document-history', kwargs={'pk': self.object.document.pk})

    def form_valid(self, form):
        messages.success(self.request, 'Renewal history entry deleted.')
        return super().form_valid(form)
