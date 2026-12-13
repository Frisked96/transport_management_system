"""
Forms for Trips application
"""
from decimal import Decimal, ROUND_HALF_UP
from django import forms
from django.forms import BaseModelFormSet
from .models import Trip, Route
from fleet.models import Vehicle
from drivers.models import Driver
from ledger.models import CompanyAccount, Party

class RouteForm(forms.ModelForm):
    """
    Form for creating and editing routes
    """
    class Meta:
        model = Route
        fields = ['pickup_location', 'delivery_location', 'route_type', 'default_rate']
        labels = {
            'route_type': 'Default GST Type',
        }
        help_texts = {
            'route_type': 'Default GST rate for trips on this route (can be changed per trip).',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        tailwind_classes = "block w-full px-3 py-2 border border-slate-300 rounded-md text-sm shadow-sm focus:ring-emerald-500 focus:border-emerald-500 bg-white"
        # Special styling for default_rate to accommodate the '₹' icon
        self.fields['default_rate'].widget.attrs.update({'class': tailwind_classes + " pl-7"})
        for field_name, field in self.fields.items():
            if field_name != 'default_rate':
                field.widget.attrs.update({'class': tailwind_classes})


class TripForm(forms.ModelForm):
    """
    Form for creating and editing trips
    """
    GST_CHOICES = [
        ('GST', 'Local GST (18%)'),
        ('IGST', 'Interstate IGST (18%)'),
        ('NONE', 'Non-GST (0%)'),
    ]
    gst_type_snapshot = forms.ChoiceField(
        choices=GST_CHOICES,
        initial='GST',
        required=False,
        label='GST Type',
        widget=forms.HiddenInput()
    )
    lr_source = forms.ChoiceField(
        choices=Trip.LR_SOURCE_CHOICES,
        initial=Trip.LR_SOURCE_OWN,
        required=False,
        label='LR Source'
    )
    vendor_hire_rate = forms.DecimalField(
        max_digits=10,
        decimal_places=2,
        required=False,
        min_value=Decimal('0'),
        label='Vendor Rate / MT (₹)',
        widget=forms.NumberInput(attrs={'step': '0.01', 'inputmode': 'decimal', 'placeholder': '0.00'})
    )
    
    class Meta:
        model = Trip
        fields = [
            'date',
            'company_account',
            'lr_source',
            'lr_no',
            'vehicle',
            'driver',
            'party',
            'route',
            'gst_type_snapshot',
            'revenue_type',
            'pickup_location',
            'delivery_location',
            'weight',
            'rate_per_ton',
            'vendor_hire_amount',
            'notes'
        ]
        
        labels = {
            'rate_per_ton': 'Rate',
            'lr_no': 'LR Number',
            'company_account': 'Company Account (Optional)',
            'lr_source': 'LR Source',
            'vendor_hire_amount': 'Vendor Hire (₹)',
            'gst_type_snapshot': 'GST Type',
        }
        
        widgets = {
            'notes': forms.Textarea(
                attrs={
                    'rows': 3,
                }
            ),
            'date': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
            'weight': forms.NumberInput(attrs={'step': '0.01', 'inputmode': 'decimal'}),
            'rate_per_ton': forms.NumberInput(attrs={'step': '0.01', 'inputmode': 'decimal'}),
            'vendor_hire_amount': forms.NumberInput(attrs={'step': '0.01', 'inputmode': 'decimal'}),
            'pickup_location': forms.HiddenInput(),
            'delivery_location': forms.HiddenInput(),
        }

    def __init__(self, *args, **kwargs):
        shared_lookup = kwargs.pop('_shared_lookup', None)
        self._shared_lookup_fields = set(shared_lookup.keys()) if shared_lookup else set()
        super().__init__(*args, **kwargs)
        
        # Route and Party are now mandatory
        self.fields['route'].required = True
        self.fields['party'].required = True
        self.fields['date'].required = True
        self.fields['company_account'].required = False
        self.fields['company_account'].empty_label = "Optional / Auto from Vehicle"
        self.fields['company_account'].queryset = CompanyAccount.objects.all().order_by('name')
        
        # Filter vehicles to only show active ones
        self.fields['vehicle'].queryset = Vehicle.objects.filter(
            status=Vehicle.STATUS_ACTIVE
        ).order_by('registration_plate')

        if shared_lookup:
            for fname, lookup_map in shared_lookup.items():
                field = self.fields.get(fname)
                if field and lookup_map:
                    orig_to_python = field.to_python

                    def _cached_to_python(value, _map=lookup_map, _orig=orig_to_python, _empty=field.empty_values):
                        if value not in _empty:
                            obj = _map.get(str(value))
                            if obj is not None:
                                return obj
                        return _orig(value)

                    field.to_python = _cached_to_python
        
        # Disable fields if trip is billed or has an active LR Slip
        if self.instance and self.instance.pk:
            current_gst = self.instance.gst_type_snapshot or self.instance.gst_type
            if current_gst:
                self.fields['gst_type_snapshot'].initial = current_gst

            if (
                self.instance.weight
                and self.instance.weight > 0
                and self.instance.vendor_hire_amount
                and self.instance.vendor_hire_amount > 0
            ):
                initial_v_rate = (
                    Decimal(str(self.instance.vendor_hire_amount)) / Decimal(str(self.instance.weight))
                ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                self.initial.setdefault('vendor_hire_rate', initial_v_rate)
                self.fields['vendor_hire_rate'].initial = initial_v_rate

            if self.instance.is_billed:
                for field_name, field in self.fields.items():
                    if field_name in ('vendor_hire_amount', 'vendor_hire_rate') and not self.instance.is_creditor_billed:
                        continue
                    field.disabled = True
                    if field_name in ['party', 'rate_per_ton', 'gst_type_snapshot']:
                        field.help_text = f"{field.label} cannot be changed because this trip is already billed. Delete the associated bill first."
                if self.instance.is_creditor_billed:
                    for v_field in ('vendor_hire_amount', 'vendor_hire_rate'):
                        if v_field in self.fields:
                            self.fields[v_field].disabled = True
                            self.fields[v_field].help_text = (
                                "Vendor Hire cannot be changed because this trip is included in a vendor bill."
                            )
            elif self.instance.is_creditor_billed:
                for v_field in ('vendor_hire_amount', 'vendor_hire_rate'):
                    if v_field in self.fields:
                        self.fields[v_field].disabled = True
                        self.fields[v_field].help_text = (
                            "Vendor Hire cannot be changed because this trip is included in a vendor bill."
                        )
            elif self.instance.active_lorry_receipt:
                lr_num = self.instance.active_lorry_receipt.lr_number
                for field_name in ('lr_source', 'lr_no', 'company_account'):
                    if field_name in self.fields:
                        self.fields[field_name].disabled = True
                        self.fields[field_name].help_text = (
                            f"Locked because active LR Slip {lr_num} is issued for this trip."
                        )
        
        # Add basic Tailwind styling for clarity
        tailwind_classes = "block w-full px-3 py-2 border border-slate-300 rounded-md text-sm shadow-sm focus:ring-emerald-500 focus:border-emerald-500 bg-white"
        for field_name, field in self.fields.items():
            if isinstance(field.widget, (forms.TextInput, forms.Select, forms.Textarea, forms.DateTimeInput, forms.DateInput, forms.NumberInput)):
                field.widget.attrs.update({'class': tailwind_classes})

    def _get_validation_exclusions(self):
        exclude = super()._get_validation_exclusions()
        for fname in self._shared_lookup_fields:
            if fname not in self._errors and self.cleaned_data.get(fname) is not None:
                exclude.add(fname)
        return exclude

    def clean_gst_type_snapshot(self):
        val = self.cleaned_data.get('gst_type_snapshot')
        if not val:
            route = self.cleaned_data.get('route')
            if route:
                if route.route_type == Route.ROUTE_TYPE_INTRA:
                    return 'IGST'
                elif route.route_type == Route.ROUTE_TYPE_NONE:
                    return 'NONE'
                return 'GST'
            return 'GST'
        return val

    def clean_lr_source(self):
        val = self.cleaned_data.get('lr_source')
        return val or Trip.LR_SOURCE_OWN

    def clean(self):
        cleaned_data = super().clean()
        if self.instance and self.instance.pk and self.instance.is_billed:
            raise forms.ValidationError(
                f"Trip {self.instance.trip_number} is already billed and cannot be edited. Delete the associated bill first."
            )
        vendor_hire_rate = cleaned_data.get('vendor_hire_rate')
        vendor_hire_amount = cleaned_data.get('vendor_hire_amount')
        revenue_type = cleaned_data.get('revenue_type') or Trip.REVENUE_PER_TON
        weight = cleaned_data.get('weight')
        rate_changed_only = (
            'vendor_hire_rate' in self.changed_data
            and 'vendor_hire_amount' not in self.changed_data
        )
        if (
            revenue_type == Trip.REVENUE_PER_TON
            and vendor_hire_rate is not None
            and vendor_hire_rate > 0
            and weight
            and weight > 0
            and (vendor_hire_amount is None or vendor_hire_amount == 0 or rate_changed_only)
        ):
            cleaned_data['vendor_hire_amount'] = (
                Decimal(str(weight)) * Decimal(str(vendor_hire_rate))
            ).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
        return cleaned_data


class BaseTripFormSet(BaseModelFormSet):
    """
    Formset that preloads distinct submitted foreign-key objects once per batch
    so 100-row validation avoids N+1 ModelChoiceField queries.
    """
    def __init__(self, *args, **kwargs):
        self._shared_lookup = None
        super().__init__(*args, **kwargs)

    def _ensure_shared_lookup(self):
        if self._shared_lookup is not None or not self.is_bound:
            return
        try:
            total = self.management_form.cleaned_data.get('TOTAL_FORMS') or 0
        except forms.ValidationError:
            self._shared_lookup = {}
            return
        if total <= 1:
            self._shared_lookup = {}
            return

        field_specs = {
            'company_account': CompanyAccount.objects.all(),
            'vehicle': Vehicle.objects.filter(status=Vehicle.STATUS_ACTIVE).select_related('company_account', 'vendor'),
            'driver': Driver.objects.select_related('user'),
            'party': Party.objects.all(),
            'route': Route.objects.all(),
        }
        pks_by_field = {fname: set() for fname in field_specs}
        for idx in range(total):
            row_prefix = f"{self.prefix}-{idx}-"
            for fname in field_specs:
                raw = self.data.get(row_prefix + fname)
                if raw and str(raw).isdigit():
                    pks_by_field[fname].add(int(raw))

        lookup = {}
        for fname, qs in field_specs.items():
            ids = pks_by_field[fname]
            if ids:
                lookup[fname] = {str(obj.pk): obj for obj in qs.filter(pk__in=ids)}
        self._shared_lookup = lookup

    def get_form_kwargs(self, index):
        kwargs = super().get_form_kwargs(index)
        self._ensure_shared_lookup()
        if self._shared_lookup:
            kwargs['_shared_lookup'] = self._shared_lookup
        return kwargs

    def add_fields(self, form, index):
        super().add_fields(form, index)
        if not self.is_bound:
            if not hasattr(self, '_shared_unbound_choices'):
                self._shared_unbound_choices = {}
            for fname in ('company_account', 'vehicle', 'driver', 'party', 'route'):
                field = form.fields.get(fname)
                if field is None:
                    continue
                if fname not in self._shared_unbound_choices:
                    self._shared_unbound_choices[fname] = list(field.choices)
                field.choices = self._shared_unbound_choices[fname]
