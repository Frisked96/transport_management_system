"""
Forms for FinancialRecord creation, editing, and payment distributions.
"""
import json
from decimal import Decimal
from django import forms
from django.contrib.auth.models import User
from django.db import models

from ledger.models import FinancialRecord, Party, Bill, TransactionCategory
from trips.models import Trip


class TripChoiceField(forms.ModelChoiceField):
    def __init__(self, *args, **kwargs):
        self.record_contributions = kwargs.pop('record_contributions', {})
        super().__init__(*args, **kwargs)

    def label_from_instance(self, obj):
        outstanding = Decimal(str(getattr(obj, 'annotated_outstanding', 0)))
        if hasattr(self, 'record_contributions') and obj.pk in self.record_contributions:
            outstanding += self.record_contributions[obj.pk]
        return f"{obj} | Pending: ₹{outstanding:,.2f}"


class BillChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        outstanding = getattr(obj, 'annotated_outstanding', 0)
        return f"{obj} | Pending: ₹{outstanding:,.2f}"


class FinancialRecordForm(forms.ModelForm):
    """
    Form for creating and editing financial records
    """
    # Hidden field to store JSON data for multi-trip payment distribution
    payment_distribution = forms.CharField(widget=forms.HiddenInput(), required=False)
    # Hidden field to store JSON data for multi-bill payment distribution
    bill_distribution = forms.CharField(widget=forms.HiddenInput(), required=False)
    # Hidden field to allow partial advance allocation (allocated < total_payment)
    allow_advance_allocation = forms.BooleanField(required=False, initial=False, widget=forms.HiddenInput())
    
    associated_trip = TripChoiceField(
        queryset=Trip.objects.none(),
        required=False,
        label="Associated Trip"
    )
    associated_bill = BillChoiceField(
        queryset=Bill.objects.none(),
        required=False,
        label="Associated Bill"
    )

    tds_amount = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        required=False,
        label='TDS Amount',
        help_text='If TDS was deducted, enter the exact TDS amount here to automatically create a TDS entry.',
        widget=forms.NumberInput(attrs={
            'step': '0.01',
            'min': '0',
            'placeholder': 'TDS Amount',
            'class': 'block w-full px-3 py-2 border border-slate-300 rounded-md text-sm shadow-sm focus:ring-emerald-500 focus:border-emerald-500 bg-white'
        })
    )

    deduction_amount = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        required=False,
        label='Deduction Amount',
        help_text='If deductions (shortage, charges, etc.) were made, enter the amount here.',
        widget=forms.NumberInput(attrs={
            'step': '0.01',
            'min': '0',
            'placeholder': 'Deductions (e.g. shortage, charges)',
            'class': 'block w-full px-3 py-2 border border-slate-300 rounded-md text-sm shadow-sm focus:ring-emerald-500 focus:border-emerald-500 bg-white'
        })
    )

    deduction_notes = forms.CharField(
        max_length=255,
        required=False,
        label='Deduction Reason',
        widget=forms.TextInput(attrs={
            'placeholder': 'Reason (e.g. shortage, charges, round-off)',
            'class': 'block w-full px-3 py-2 border border-slate-300 rounded-md text-sm shadow-sm focus:ring-emerald-500 focus:border-emerald-500 bg-white'
        })
    )

    paid_by_party = forms.ModelChoiceField(
        queryset=Party.objects.all().order_by('name'),
        required=False,
        label="Paid By / Remitter (Optional)",
        help_text="Specify if payment was made by a third party (e.g. Party B paying for Party A)."
    )

    is_inter_party_adjustment = forms.BooleanField(
        required=False,
        label="Inter-Party Contra Set-off",
        help_text="Check if this is a mutual adjustment/set-off between two parties without bank movement."
    )

    adjustment_target_party = forms.ModelChoiceField(
        queryset=Party.objects.all().order_by('name'),
        required=False,
        label="Offset Against Party",
        help_text="Select the party whose balance or bill is being offset."
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        
        # Determine context (Party or Driver entry)
        party = None
        driver_user = None
        
        # Check initial data (from URL params)
        if 'initial' in kwargs:
            party = kwargs['initial'].get('party')
            driver_user = kwargs['initial'].get('driver')
        
        # Check instance data (if editing)
        if self.instance and self.instance.pk:
            party = self.instance.party
            driver_user = self.instance.driver

        # Check POST data (if bound)
        target_party = None
        if 'initial' in kwargs:
            target_party = kwargs['initial'].get('adjustment_target_party')
        if self.instance and self.instance.pk and self.instance.adjustment_target_party:
            target_party = self.instance.adjustment_target_party

        if self.data:
            if self.data.get('party'):
                try:
                    party = Party.objects.get(pk=self.data.get('party'))
                except (ValueError, Party.DoesNotExist):
                    pass
            if self.data.get('adjustment_target_party'):
                try:
                    target_party = Party.objects.get(pk=self.data.get('adjustment_target_party'))
                except (ValueError, Party.DoesNotExist):
                    pass
            if self.data.get('driver'):
                try:
                    from drivers.models import Driver
                    from django.db.models import Q
                    d_pk = self.data.get('driver')
                    driver_user = Driver.objects.filter(Q(pk=d_pk) | Q(user_id=d_pk)).first()
                except Exception:
                    pass

        # 1. If Party context: Remove Driver field
        if party:
            if 'driver' in self.fields:
                del self.fields['driver']

            parties_for_bills = [party]
            if target_party:
                parties_for_bills.append(target_party)

            def _build_bill_queryset():
                include_bill_ids = set()
                if self.instance and self.instance.pk:
                    if self.instance.associated_bill_id:
                        include_bill_ids.add(self.instance.associated_bill_id)
                    if hasattr(self.instance, 'bill_allocations'):
                        include_bill_ids.update(
                            self.instance.bill_allocations.values_list('bill_id', flat=True)
                        )
                initial_bill = kwargs.get('initial', {}).get('associated_bill')
                if initial_bill:
                    initial_bill_pk = initial_bill.pk if hasattr(initial_bill, 'pk') else initial_bill
                    try:
                        include_bill_ids.add(int(initial_bill_pk))
                    except (ValueError, TypeError):
                        pass
                if self.data and self.data.get('associated_bill'):
                    try:
                        include_bill_ids.add(int(self.data.get('associated_bill')))
                    except (ValueError, TypeError):
                        pass

                base_bill_q = models.Q(party__in=parties_for_bills) & (
                    models.Q(category__isnull=True) | ~models.Q(category__name__in=['Credit Note', 'Debit Note'])
                )
                unpaid_q = base_bill_q & ~models.Q(payment_status_cached=Bill.PAYMENT_STATUS_PAID)
                if include_bill_ids:
                    bill_q = unpaid_q | models.Q(id__in=include_bill_ids)
                else:
                    bill_q = unpaid_q
                return (
                    Bill.objects.with_payment_info()
                    .select_related('party', 'category')
                    .filter(bill_q)
                    .order_by('-date')
                )

            def _configure_trip_field(include_vendor=False, include_customer=True):
                record_trip_ids = set()
                record_contributions = {}
                if self.instance and self.instance.pk:
                    alloc_trips = {}
                    if hasattr(self.instance, 'allocations'):
                        for alloc in self.instance.allocations.all():
                            record_trip_ids.add(alloc.trip_id)
                            alloc_trips[alloc.trip_id] = alloc_trips.get(alloc.trip_id, Decimal('0')) + (alloc.amount or Decimal('0'))
                    record_contributions.update(alloc_trips)
                    if self.instance.associated_trip_id:
                        record_trip_ids.add(self.instance.associated_trip_id)
                        if self.instance.associated_trip_id not in alloc_trips:
                            record_contributions[self.instance.associated_trip_id] = self.instance.amount or Decimal('0')

                initial_trip = kwargs.get('initial', {}).get('associated_trip')
                if initial_trip:
                    initial_trip_pk = initial_trip.pk if hasattr(initial_trip, 'pk') else initial_trip
                    try:
                        record_trip_ids.add(int(initial_trip_pk))
                    except (ValueError, TypeError):
                        pass

                trip_party_q = models.Q()
                if include_customer and include_vendor:
                    trip_party_q = models.Q(party__in=parties_for_bills) | models.Q(vehicle__vendor__in=parties_for_bills)
                elif include_vendor:
                    trip_party_q = models.Q(vehicle__vendor__in=parties_for_bills)
                else:
                    trip_party_q = models.Q(party__in=parties_for_bills)

                trips_qs = Trip.objects.with_payment_info().select_related('party', 'vehicle').filter(trip_party_q)
                if include_vendor and not include_customer:
                    if record_trip_ids:
                        trips_qs = trips_qs.filter(models.Q(id__in=record_trip_ids) | models.Q(vendor_hire_amount__gt=0))
                    else:
                        trips_qs = trips_qs.filter(vendor_hire_amount__gt=0)
                else:
                    if record_trip_ids:
                        trips_qs = trips_qs.filter(
                            models.Q(id__in=record_trip_ids) | ~models.Q(annotated_status=Trip.PAYMENT_STATUS_PAID)
                        )
                    else:
                        trips_qs = trips_qs.exclude(annotated_status=Trip.PAYMENT_STATUS_PAID)

                self.fields['associated_trip'].record_contributions = record_contributions
                self.fields['associated_trip'].queryset = trips_qs.distinct().order_by('-date')

            if party.party_type == Party.TYPE_CREDITOR and not target_party:
                # Creditors: Support both bill settlements and vendor trip-level allocations
                _configure_trip_field(include_vendor=True, include_customer=False)

                self.fields['associated_bill'].queryset = _build_bill_queryset()

                # Filter categories for Creditor
                self.fields['category'].queryset = TransactionCategory.objects.filter(
                    models.Q(name__in=['Payment Out', 'Expense', 'Deductions', 'TDS', 'Debit Note', 'Credit Note', 'Standard'])
                ).order_by('name')

                # Default to Payment Out if not set
                if not self.initial.get('category'):
                    p_out = TransactionCategory.objects.filter(name='Payment Out').first()
                    if p_out:
                        self.fields['category'].initial = p_out.id
            elif party.party_type == Party.TYPE_BOTH or target_party:
                # Dual-role or Contra Adjustment: Can settle trips (client or vendor), vendor bills, or customer invoices
                _configure_trip_field(include_vendor=True, include_customer=True)
                self.fields['associated_bill'].queryset = _build_bill_queryset()
                self.fields['category'].queryset = TransactionCategory.objects.filter(
                    models.Q(name__in=['Trip Payment', 'Invoice Payment', 'Payment In', 'Payment Out', 'Standard', 'TDS', 'Deductions', 'Expense'])
                ).order_by('name')
            else:
                # Setup trips for debtor party using dynamic payment info
                _configure_trip_field()
                self.fields['associated_bill'].queryset = _build_bill_queryset()

                # Filter categories for Debtor
                self.fields['category'].queryset = TransactionCategory.objects.filter(
                    models.Q(name__in=['Trip Payment', 'Invoice Payment', 'Payment In', 'Standard', 'TDS', 'Deductions'])
                ).order_by('name')
        
        # 2. If Driver context: Remove Party, Trip, and Bill fields
        elif driver_user:
            if 'party' in self.fields:
                del self.fields['party']
            if 'associated_trip' in self.fields:
                del self.fields['associated_trip']
            if 'associated_bill' in self.fields:
                del self.fields['associated_bill']
            if 'bill_distribution' in self.fields:
                del self.fields['bill_distribution']
        
        # 3. General Ledger context
        else:
            self.fields['associated_trip'].queryset = Trip.objects.none()
            self.fields['associated_bill'].queryset = Bill.objects.none()

        # Filter drivers if field still exists
        if 'driver' in self.fields:
            from drivers.models import Driver
            self.fields['driver'].queryset = Driver.objects.select_related('user').all().order_by('user__username')
            self.fields['driver'].required = False
        
        # Make amount not strictly required at field level to allow multi-trip or deduction-only settlements
        if 'amount' in self.fields:
            self.fields['amount'].required = False

        if 'paid_by_party' in self.fields:
            self.fields['paid_by_party'].empty_label = "Same as Party (Direct Payment)"
            self.fields['paid_by_party'].queryset = Party.objects.all().order_by('name')

        if 'adjustment_target_party' in self.fields:
            self.fields['adjustment_target_party'].empty_label = "Select Offset Party..."
            if party:
                self.fields['adjustment_target_party'].queryset = Party.objects.exclude(pk=party.pk).order_by('name')
            else:
                self.fields['adjustment_target_party'].queryset = Party.objects.all().order_by('name')

        # Add basic styling for clarity
        for field_name, field in self.fields.items():
            if field_name not in ['payment_distribution', 'bill_distribution', 'is_inter_party_adjustment', 'allow_advance_allocation']:
                field.widget.attrs.update({'class': 'block w-full px-3 py-2 border border-slate-300 rounded-md text-sm shadow-sm focus:ring-emerald-500 focus:border-emerald-500 bg-white'})

    def clean(self):
        cleaned_data = super().clean()
        driver = cleaned_data.get('driver')
        if driver and isinstance(driver, User):
            from drivers.models import Driver
            cleaned_data['driver'] = getattr(driver, 'driver_profile', None)
        category = cleaned_data.get('category')
        party = cleaned_data.get('party')
        if category and category.name in ['Deductions', 'TDS', 'Shortage']:
            cleaned_data['account'] = None

        is_inter_party = cleaned_data.get('is_inter_party_adjustment')
        if is_inter_party:
            cleaned_data['account'] = None
            if not cleaned_data.get('adjustment_target_party'):
                self.add_error('adjustment_target_party', 'Please select the target party to offset against.')
            elif party and cleaned_data.get('adjustment_target_party') and party.pk == cleaned_data.get('adjustment_target_party').pk:
                self.add_error('adjustment_target_party', 'Offset party cannot be the same as the primary party.')

        # Mutual exclusivity: Transaction can attach to trips OR invoices, not both simultaneously
        has_trips = bool(cleaned_data.get('associated_trip') or cleaned_data.get('payment_distribution'))
        has_bills = bool(cleaned_data.get('associated_bill') or cleaned_data.get('bill_distribution'))
        if has_trips and has_bills:
            self.add_error(None, 'A single financial transaction can be attached to multiple trips OR multiple invoices, not both simultaneously.')

        # Allocation validation against header amount
        distribution_json = cleaned_data.get('payment_distribution')
        allow_advance = cleaned_data.get('allow_advance_allocation', False)
        if distribution_json:
            try:
                dist_data = json.loads(distribution_json)
                if dist_data:
                    total_p = sum(Decimal(str(item.get('payment', item.get('amount', 0)) or 0)) for item in dist_data)
                    total_tds = sum(Decimal(str(item.get('tds', 0) or 0)) for item in dist_data)
                    total_ded = sum(Decimal(str(item.get('deduction', 0) or 0)) for item in dist_data)
                    
                    header_amount = cleaned_data.get('amount')
                    is_tds = bool(category and category.name == 'TDS')
                    is_ded = bool(category and category.name in ['Deductions', 'Shortage'])

                    check_p = total_p
                    if is_tds:
                        check_p = total_tds
                    elif is_ded:
                        check_p = total_ded
                    elif total_p == 0 and total_tds > 0 and header_amount and abs(total_tds - header_amount) < Decimal('0.01'):
                        check_p = total_tds
                    elif total_p == 0 and total_ded > 0 and header_amount and abs(total_ded - header_amount) < Decimal('0.01'):
                        check_p = total_ded

                    if header_amount is not None and header_amount > 0:
                        if check_p > header_amount + Decimal('0.01'):
                            # Over-allocation: always blocked regardless of advance mode
                            self.add_error('amount', f'Total allocated across trips (₹{check_p:,.2f}) cannot exceed Total Payment (₹{header_amount:,.2f}). Over by ₹{(check_p - header_amount):,.2f}.')
                        elif abs(check_p - header_amount) > Decimal('0.01') and not allow_advance:
                            # Under-allocation without advance mode: exact match required
                            self.add_error('amount', f'Total allocated across trips (₹{check_p:,.2f}) must exactly match total payment (₹{header_amount:,.2f}). Difference: ₹{abs(header_amount - check_p):,.2f}.')
                        # If allow_advance and check_p <= header_amount: valid partial allocation
                        # Keep cleaned_data['amount'] = header_amount (full bank transaction amount)
                    else:
                        cleaned_data['amount'] = check_p

                    if total_tds > 0 and (not cleaned_data.get('tds_amount') or cleaned_data.get('tds_amount') == 0):
                        cleaned_data['tds_amount'] = total_tds
                    if total_ded > 0 and (not cleaned_data.get('deduction_amount') or cleaned_data.get('deduction_amount') == 0):
                        cleaned_data['deduction_amount'] = total_ded
            except Exception:
                pass

        bill_distribution_json = cleaned_data.get('bill_distribution')
        if bill_distribution_json:
            try:
                b_dist_data = json.loads(bill_distribution_json)
                if b_dist_data:
                    total_b = sum(Decimal(str(item.get('payment', item.get('amount', 0)) or 0)) for item in b_dist_data)
                    total_b_tds = sum(Decimal(str(item.get('tds', 0) or 0)) for item in b_dist_data)
                    total_b_ded = sum(Decimal(str(item.get('deduction', 0) or 0)) for item in b_dist_data)
                    header_amount = cleaned_data.get('amount')
                    is_tds = bool(category and category.name == 'TDS')
                    is_ded = bool(category and category.name in ['Deductions', 'Shortage'])

                    check_b = total_b
                    if is_tds:
                        check_b = total_b_tds
                    elif is_ded:
                        check_b = total_b_ded
                    elif total_b == 0 and total_b_tds > 0 and header_amount and abs(total_b_tds - header_amount) < Decimal('0.01'):
                        check_b = total_b_tds
                    elif total_b == 0 and total_b_ded > 0 and header_amount and abs(total_b_ded - header_amount) < Decimal('0.01'):
                        check_b = total_b_ded

                    if header_amount is not None and header_amount > 0:
                        if check_b > header_amount + Decimal('0.01'):
                            self.add_error('amount', f'Total allocated across invoices (₹{check_b:,.2f}) cannot exceed Total Payment (₹{header_amount:,.2f}). Over by ₹{(check_b - header_amount):,.2f}.')
                        elif abs(check_b - header_amount) > Decimal('0.01') and not allow_advance:
                            self.add_error('amount', f'Total allocated across invoices (₹{check_b:,.2f}) must exactly match total payment (₹{header_amount:,.2f}). Difference: ₹{abs(header_amount - check_b):,.2f}.')
                    else:
                        cleaned_data['amount'] = check_b

                    if total_b_tds > 0 and (not cleaned_data.get('tds_amount') or cleaned_data.get('tds_amount') == 0):
                        cleaned_data['tds_amount'] = total_b_tds
                    if total_b_ded > 0 and (not cleaned_data.get('deduction_amount') or cleaned_data.get('deduction_amount') == 0):
                        cleaned_data['deduction_amount'] = total_b_ded
            except Exception:
                pass

        # Distribution JSON supersedes direct FK fields so records never carry duplicate links
        if cleaned_data.get('payment_distribution'):
            cleaned_data['associated_trip'] = None
            cleaned_data['associated_bill'] = None
        elif cleaned_data.get('bill_distribution'):
            cleaned_data['associated_bill'] = None
            cleaned_data['associated_trip'] = None

        amt = cleaned_data.get('amount')
        tds = cleaned_data.get('tds_amount')
        ded = cleaned_data.get('deduction_amount')
        dist = cleaned_data.get('payment_distribution') or cleaned_data.get('bill_distribution')

        if (amt is None or amt == 0) and not dist:
            if (tds and tds > 0) or (ded and ded > 0):
                cleaned_data['amount'] = Decimal('0.00')
            else:
                self.add_error('amount', 'Please specify an amount, TDS, or deduction.')

        return cleaned_data
    
    class Meta:
        model = FinancialRecord
        fields = [
            'date',
            'record_type',
            'account',
            'party',
            'paid_by_party',
            'is_inter_party_adjustment',
            'adjustment_target_party',
            'driver',
            'associated_trip',
            'associated_bill',
            'payment_distribution',
            'bill_distribution',
            'category',
            'amount',
            'tds_amount',
            'tds_percentage',
            'description',
            'document_ref'
        ]
        
        widgets = {
            'date': forms.DateInput(
                attrs={
                    'type': 'date'
                }
            ),
            'amount': forms.NumberInput(
                attrs={
                    'step': '0.01',
                    'min': '0',
                    'placeholder': '0.00',
                    'class': 'block w-full px-3 py-2 border border-slate-300 rounded-md text-sm font-bold text-slate-900 bg-white focus:ring-emerald-500 focus:border-emerald-500 shadow-sm'
                }
            ),
            'tds_percentage': forms.NumberInput(
                attrs={
                    'step': '0.01',
                    'min': '0',
                    'max': '100',
                    'placeholder': 'TDS %'
                }
            ),
            'description': forms.Textarea(
                attrs={
                    'rows': 4
                }
            ),
        }
