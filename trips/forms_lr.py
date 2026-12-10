"""
Forms for Lorry Receipt (LR Slip) creation and editing.
"""
from django import forms
from django.core.exceptions import ValidationError
from trips.models import LorryReceipt
from ledger.models import CompanyAccount, Party


TAILWIND_INPUT_CLASS = (
    "block w-full px-3 py-2 border border-slate-300 rounded-md text-sm shadow-sm "
    "focus:ring-emerald-500 focus:border-emerald-500 bg-white"
)


class _BaseLorryReceiptFormMixin:
    """Shared field definitions and Consignor/Consignee validation for LR forms."""

    def _apply_tailwind_classes(self):
        for name, field in self.fields.items():
            if isinstance(field.widget, (forms.CheckboxInput, forms.RadioSelect)):
                continue
            extra = " bg-slate-100 text-slate-600 cursor-not-allowed" if field.disabled else ""
            field.widget.attrs.update({'class': TAILWIND_INPUT_CLASS + extra})

    def _validate_consignor_consignee(self, cleaned_data):
        billed_to = cleaned_data.get('billed_to') or LorryReceipt.BILLED_CONSIGNOR
        consignor_party = cleaned_data.get('consignor_party')
        consignor_is_manual = bool(cleaned_data.get('consignor_is_manual'))
        consignor_name = (cleaned_data.get('consignor_name') or '').strip()

        consignee_party = cleaned_data.get('consignee_party')
        consignee_is_manual = bool(cleaned_data.get('consignee_is_manual'))
        consignee_name = (cleaned_data.get('consignee_name') or '').strip()

        if billed_to == LorryReceipt.BILLED_CONSIGNOR:
            if consignor_is_manual:
                self.add_error('consignor_is_manual', 'Consignor cannot be manual when billing the Consignor.')
            if not consignor_party:
                self.add_error('consignor_party', 'Please select the Consignor from the Party list.')
            if consignee_is_manual:
                cleaned_data['consignee_party'] = None
                if not consignee_name:
                    self.add_error('consignee_name', 'Please enter the manual Consignee name.')
            elif not consignee_party:
                self.add_error('consignee_party', 'Select a Consignee from the Party list or check manual entry.')
        elif billed_to == LorryReceipt.BILLED_CONSIGNEE:
            if consignee_is_manual:
                self.add_error('consignee_is_manual', 'Consignee cannot be manual when billing the Consignee.')
            if not consignee_party:
                self.add_error('consignee_party', 'Please select the Consignee from the Party list.')
            if consignor_is_manual:
                cleaned_data['consignor_party'] = None
                if not consignor_name:
                    self.add_error('consignor_name', 'Please enter the manual Consignor name.')
            elif not consignor_party:
                self.add_error('consignor_party', 'Select a Consignor from the Party list or check manual entry.')

        return cleaned_data


class LorryReceiptCreateForm(_BaseLorryReceiptFormMixin, forms.Form):
    """
    Form for generating a new LorryReceipt from a Trip.
    """
    NUMBER_MODE_AUTO = 'auto'
    NUMBER_MODE_MANUAL = 'manual'
    NUMBER_MODE_CHOICES = [
        (NUMBER_MODE_AUTO, 'Auto-generate (Continuous)'),
        (NUMBER_MODE_MANUAL, 'Manual LR Number'),
    ]

    company_account = forms.ModelChoiceField(
        queryset=CompanyAccount.objects.none(),
        required=True,
        label='Company Account (Firm)',
        empty_label='Select Company Account...'
    )
    number_mode = forms.ChoiceField(
        choices=NUMBER_MODE_CHOICES,
        initial=NUMBER_MODE_AUTO,
        widget=forms.RadioSelect,
        label='LR Numbering Mode'
    )
    manual_lr_number = forms.CharField(
        max_length=100,
        required=False,
        label='Manual LR Number',
        widget=forms.TextInput(attrs={'placeholder': 'e.g. LR/2026/0050 or 50'})
    )

    trip_date = forms.DateField(
        required=True,
        label='LR Date',
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'})
    )
    vehicle_number = forms.CharField(
        max_length=30,
        required=True,
        label='Vehicle Number',
        widget=forms.TextInput(attrs={'placeholder': 'e.g. RJ14GA1234'})
    )

    billed_to = forms.ChoiceField(
        choices=LorryReceipt.BILLED_TO_CHOICES,
        initial=LorryReceipt.BILLED_CONSIGNOR,
        widget=forms.RadioSelect,
        label='Who to Bill'
    )

    consignor_party = forms.ModelChoiceField(
        queryset=Party.objects.none(),
        required=False,
        label='Consignor (From Party List)',
        empty_label='Select Consignor Party...'
    )
    consignor_is_manual = forms.BooleanField(
        required=False,
        label='Enter Consignor Manually'
    )
    consignor_name = forms.CharField(max_length=200, required=False, label='Consignor Name')
    consignor_address = forms.CharField(
        required=False,
        label='Consignor Address',
        widget=forms.Textarea(attrs={'rows': 2})
    )
    consignor_gstin = forms.CharField(max_length=20, required=False, label='Consignor GSTIN')

    consignee_party = forms.ModelChoiceField(
        queryset=Party.objects.none(),
        required=False,
        label='Consignee (From Party List)',
        empty_label='Select Consignee Party...'
    )
    consignee_is_manual = forms.BooleanField(
        required=False,
        label='Enter Consignee Manually'
    )
    consignee_name = forms.CharField(max_length=200, required=False, label='Consignee Name')
    consignee_address = forms.CharField(
        required=False,
        label='Consignee Address',
        widget=forms.Textarea(attrs={'rows': 2})
    )
    consignee_gstin = forms.CharField(max_length=20, required=False, label='Consignee GSTIN')

    from_location = forms.CharField(max_length=300, required=False, label='From Location')
    to_location = forms.CharField(max_length=300, required=False, label='To Location')
    driver_name = forms.CharField(max_length=200, required=False, label='Driver Name')
    driver_phone = forms.CharField(max_length=30, required=False, label='Driver Phone')
    material_description = forms.CharField(max_length=300, required=False, label='Material / Goods Description')
    packages_count = forms.CharField(max_length=100, required=False, label='Packages / Units')
    weight = forms.DecimalField(
        max_digits=10,
        decimal_places=2,
        required=False,
        label='Weight (MT)',
        widget=forms.NumberInput(attrs={'step': '0.01'})
    )
    rate = forms.DecimalField(
        max_digits=10,
        decimal_places=2,
        required=False,
        label='Rate (₹)',
        widget=forms.NumberInput(attrs={'step': '0.01'})
    )
    gst_type = forms.ChoiceField(
        choices=LorryReceipt.GST_TYPE_CHOICES,
        initial=LorryReceipt.GST_TYPE_NONE,
        required=False,
        label='GST Applicable'
    )
    freight_basis = forms.ChoiceField(
        choices=LorryReceipt.FREIGHT_BASIS_CHOICES,
        initial=LorryReceipt.FREIGHT_TBB,
        required=False,
        label='Freight Mode'
    )
    freight_amount = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        required=False,
        label='Freight Amount (₹)',
        widget=forms.NumberInput(attrs={'step': '0.01'})
    )
    show_freight_on_slip = forms.BooleanField(
        required=False,
        initial=False,
        label='Display Freight Amount on Printed LR Slip'
    )
    eway_bill_no = forms.CharField(max_length=100, required=False, label='E-Way Bill No')
    remarks = forms.CharField(
        required=False,
        label='Remarks / Notes',
        widget=forms.Textarea(attrs={'rows': 2})
    )

    def __init__(self, *args, trip=None, **kwargs):
        self.trip = trip
        super().__init__(*args, **kwargs)

        accounts_qs = CompanyAccount.objects.all().order_by('name')
        parties_qs = Party.objects.all().order_by('name')
        self.fields['company_account'].queryset = accounts_qs
        self.fields['consignor_party'].queryset = parties_qs
        self.fields['consignee_party'].queryset = parties_qs

        if trip:
            self.fields['trip_date'].initial = trip.date
            self.fields['vehicle_number'].initial = trip.vehicle.registration_plate if trip.vehicle_id else ''

            if not self.is_bound:
                effective_acc = trip.effective_company_account
                if effective_acc:
                    self.fields['company_account'].initial = effective_acc.pk
                elif accounts_qs.count() == 1:
                    self.fields['company_account'].initial = accounts_qs.first().pk

                self.fields['billed_to'].initial = LorryReceipt.BILLED_CONSIGNOR
                if trip.party_id:
                    self.fields['consignor_party'].initial = trip.party_id
                self.fields['from_location'].initial = trip.pickup_location
                self.fields['to_location'].initial = trip.delivery_location
                if trip.driver_id:
                    self.fields['driver_name'].initial = str(trip.driver)
                    self.fields['driver_phone'].initial = trip.driver.phone_number or ''
                self.fields['weight'].initial = trip.weight
                self.fields['rate'].initial = trip.rate_per_ton
                self.fields['gst_type'].initial = trip.gst_type or LorryReceipt.GST_TYPE_NONE
                self.fields['freight_amount'].initial = trip.revenue
                self.fields['remarks'].initial = trip.notes

        # Attached to trip: LR Date and Vehicle Number cannot be edited on the LR form
        self.fields['trip_date'].disabled = True
        self.fields['vehicle_number'].disabled = True

        self._apply_tailwind_classes()

    def clean_vehicle_number(self):
        val = (self.cleaned_data.get('vehicle_number') or '').strip()
        if not val:
            raise ValidationError('Vehicle number is mandatory.')
        return val

    def clean(self):
        cleaned_data = super().clean()
        number_mode = cleaned_data.get('number_mode') or self.NUMBER_MODE_AUTO
        manual_lr = (cleaned_data.get('manual_lr_number') or '').strip()
        if number_mode == self.NUMBER_MODE_MANUAL and not manual_lr:
            self.add_error('manual_lr_number', 'Please enter a manual LR number or select Auto-generate.')
        elif number_mode == self.NUMBER_MODE_AUTO:
            cleaned_data['manual_lr_number'] = ''

        return self._validate_consignor_consignee(cleaned_data)


class LorryReceiptUpdateForm(_BaseLorryReceiptFormMixin, forms.ModelForm):
    """
    Form for editing an active LorryReceipt, including switching who is billed
    (Consignor vs Consignee) when the linked trip is not yet invoiced/paid.
    LR Number and Company Account remain immutable once issued.
    """

    class Meta:
        model = LorryReceipt
        fields = [
            'trip_date',
            'vehicle_number',
            'billed_to',
            'consignor_party',
            'consignor_is_manual',
            'consignor_name',
            'consignor_address',
            'consignor_gstin',
            'consignee_party',
            'consignee_is_manual',
            'consignee_name',
            'consignee_address',
            'consignee_gstin',
            'from_location',
            'to_location',
            'driver_name',
            'driver_phone',
            'material_description',
            'packages_count',
            'weight',
            'rate',
            'gst_type',
            'freight_basis',
            'freight_amount',
            'show_freight_on_slip',
            'eway_bill_no',
            'remarks',
        ]
        widgets = {
            'trip_date': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
            'billed_to': forms.RadioSelect,
            'consignor_address': forms.Textarea(attrs={'rows': 2}),
            'consignee_address': forms.Textarea(attrs={'rows': 2}),
            'remarks': forms.Textarea(attrs={'rows': 2}),
            'weight': forms.NumberInput(attrs={'step': '0.01'}),
            'rate': forms.NumberInput(attrs={'step': '0.01'}),
            'freight_amount': forms.NumberInput(attrs={'step': '0.01'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        parties_qs = Party.objects.all().order_by('name')
        self.fields['consignor_party'].queryset = parties_qs
        self.fields['consignee_party'].queryset = parties_qs
        self.fields['trip_date'].required = True
        self.fields['vehicle_number'].required = True
        if self.instance and self.instance.trip_id:
            self.fields['trip_date'].disabled = True
            self.fields['vehicle_number'].disabled = True
        self._apply_tailwind_classes()

    def clean_vehicle_number(self):
        val = (self.cleaned_data.get('vehicle_number') or '').strip()
        if not val:
            raise ValidationError('Vehicle number is mandatory.')
        return val

    def clean(self):
        cleaned_data = super().clean()
        if self.instance and self.instance.trip_id and self.instance.trip.is_billed:
            raise ValidationError(
                f"Cannot edit LR Slip {self.instance.lr_number} because Trip {self.instance.trip.trip_number} is already billed. "
                "Delete the associated bill first."
            )
        cleaned_data = self._validate_consignor_consignee(cleaned_data)

        if not self.errors and self.instance and self.instance.trip_id:
            billed_to = cleaned_data.get('billed_to')
            new_billed_party = (
                cleaned_data.get('consignor_party')
                if billed_to == LorryReceipt.BILLED_CONSIGNOR
                else cleaned_data.get('consignee_party')
            )
            trip = self.instance.trip
            if new_billed_party and trip.party_id != new_billed_party.pk:
                if trip.is_billed:
                    raise ValidationError(
                        f"Cannot change the billed party because Trip {trip.trip_number} is already billed. "
                        "Delete the invoice first."
                    )
                if (trip.amount_received or 0) > 0:
                    raise ValidationError(
                        f"Cannot change the billed party because payments are already recorded against Trip {trip.trip_number}."
                    )

        return cleaned_data
