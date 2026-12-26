"""
Forms for Toll Account, Recharge, and Toll Entry management.
"""
from decimal import Decimal
from django import forms
from django.db.models import Q
from ledger.models import TollAccount, TollRecharge, TollEntry, CompanyAccount
from fleet.models import Vehicle
from trips.models import Trip


class TollAccountForm(forms.ModelForm):
    """
    Form for creating and editing Toll/FASTag accounts.
    """
    deduct_from_company_account = forms.ModelChoiceField(
        queryset=CompanyAccount.objects.all().order_by('name'),
        required=False,
        label="Fund Initial Balance from Bank?",
        help_text="Optional: If selected, an initial top-up entry is recorded from this company bank account (starting wallet baseline stays ₹0.00)."
    )

    class Meta:
        model = TollAccount
        fields = [
            'name', 'provider', 'account_number', 'opening_balance',
            'opening_balance_date', 'is_default', 'notes'
        ]
        widgets = {
            'name': forms.TextInput(attrs={'placeholder': 'e.g. Primary FASTag Wallet'}),
            'provider': forms.TextInput(attrs={'placeholder': 'e.g. ICICI Bank, NHAI, IDFC First Bank'}),
            'account_number': forms.TextInput(attrs={'placeholder': 'e.g. Wallet ID or FASTag Account No.'}),
            'opening_balance': forms.NumberInput(attrs={'step': '0.01', 'min': '0'}),
            'opening_balance_date': forms.DateInput(attrs={'type': 'date'}),
            'notes': forms.Textarea(attrs={'rows': 2, 'placeholder': 'Optional account notes or instructions'}),
        }

    def __init__(self, *args, **kwargs):
        self._user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.fields.pop('deduct_from_company_account', None)

        for name, field in self.fields.items():
            if not isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.update({
                    'class': 'block w-full px-3 py-2 border border-slate-300 rounded-md text-sm shadow-sm focus:ring-emerald-500 focus:border-emerald-500 bg-white'
                })
            else:
                field.widget.attrs.update({
                    'class': 'h-4 w-4 text-emerald-600 focus:ring-emerald-500 border-slate-300 rounded'
                })

    def save(self, commit=True):
        is_new = self.instance.pk is None
        company_acc = self.cleaned_data.get('deduct_from_company_account')
        funded_amount = self.cleaned_data.get('opening_balance') or Decimal('0.00')

        if is_new and company_acc and funded_amount > Decimal('0.00'):
            # Option A: Keep opening_balance at 0.00 and record the initial funds solely as a TollRecharge
            self.instance.opening_balance = Decimal('0.00')
            self.instance.current_balance_cached = Decimal('0.00')

        instance = super().save(commit=commit)

        if commit and is_new and company_acc and funded_amount > Decimal('0.00'):
            recharge = TollRecharge.objects.create(
                toll_account=instance,
                company_account=company_acc,
                date=instance.opening_balance_date,
                amount=funded_amount,
                payment_mode=TollRecharge.MODE_BANK_TRANSFER,
                reference_number='SETUP-OPENING-BAL',
                description=f"Initial starting balance for {instance.name}",
                created_by=self._user,
            )
            recharge.refresh_from_db()
        return instance


class TollRechargeForm(forms.ModelForm):
    """
    Form for adding lumpsum money into a Toll Account from a Company Account.
    """
    class Meta:
        model = TollRecharge
        fields = [
            'toll_account', 'company_account', 'date', 'time', 'amount',
            'payment_mode', 'reference_number', 'receipt_document', 'description'
        ]
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date'}),
            'time': forms.TimeInput(attrs={'type': 'time'}),
            'amount': forms.NumberInput(attrs={'step': '0.01', 'min': '0.01', 'placeholder': 'Amount in ₹'}),
            'reference_number': forms.TextInput(attrs={'placeholder': 'UTR / Txn ID / Cheque No / Reference'}),
            'description': forms.Textarea(attrs={'rows': 2, 'placeholder': 'Optional recharge notes or bank narration'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['toll_account'].queryset = TollAccount.objects.all().order_by('-is_default', 'name')
        self.fields['company_account'].queryset = CompanyAccount.objects.all().order_by('name')
        self.fields['company_account'].required = False
        self.fields['company_account'].empty_label = '-- Unallocated / Reconcile Later --'

        if not self.initial.get('toll_account') and not self.data.get('toll_account'):
            default_acc = TollAccount.objects.filter(is_default=True).first() or TollAccount.objects.first()
            if default_acc:
                self.fields['toll_account'].initial = default_acc

        for name, field in self.fields.items():
            if field.widget.__class__.__name__ == 'ClearableFileInput':
                field.widget.attrs.update({
                    'class': 'block w-full text-xs text-slate-500 file:mr-4 file:py-2 file:px-4 file:rounded-md file:border-0 file:text-xs file:font-semibold file:bg-emerald-50 file:text-emerald-700 hover:file:bg-emerald-100'
                })
            else:
                field.widget.attrs.update({
                    'class': 'block w-full px-3 py-2 border border-slate-300 rounded-md text-sm shadow-sm focus:ring-emerald-500 focus:border-emerald-500 bg-white'
                })


class TollEntryForm(forms.ModelForm):
    """
    Form for recording an individual toll charge against a vehicle.
    Deducts strictly from the Toll balance.
    """
    class Meta:
        model = TollEntry
        fields = [
            'toll_account', 'vehicle', 'date', 'time', 'amount', 'toll_plaza',
            'associated_trip', 'transaction_reference', 'receipt_document', 'description'
        ]
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date'}),
            'time': forms.TimeInput(attrs={'type': 'time'}),
            'amount': forms.NumberInput(attrs={'step': '0.01', 'min': '0.01', 'placeholder': 'Toll Amount in ₹'}),
            'toll_plaza': forms.TextInput(attrs={'placeholder': 'e.g. Kherki Daula, Shahjahanpur, Barhi'}),
            'transaction_reference': forms.TextInput(attrs={'placeholder': 'Slip No / FASTag Txn ID'}),
            'description': forms.Textarea(attrs={'rows': 2, 'placeholder': 'Optional remarks or driver notes'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['toll_account'].queryset = TollAccount.objects.all().order_by('-is_default', 'name')
        self.fields['vehicle'].queryset = Vehicle.objects.all().order_by('registration_plate')
        self.fields['vehicle'].required = False
        self.fields['associated_trip'].required = False

        if not self.initial.get('toll_account') and not self.data.get('toll_account'):
            default_acc = TollAccount.objects.filter(is_default=True).first() or TollAccount.objects.first()
            if default_acc:
                self.fields['toll_account'].initial = default_acc

        # Determine active vehicle from POST data, existing instance, or initial kwargs
        active_vehicle_id = None
        if self.is_bound:
            raw_v = self.data.get('vehicle')
            if raw_v and str(raw_v).isdigit():
                active_vehicle_id = int(raw_v)
        elif self.instance and self.instance.pk and self.instance.vehicle_id:
            active_vehicle_id = self.instance.vehicle_id
        elif self.initial.get('vehicle'):
            init_v = self.initial.get('vehicle')
            active_vehicle_id = init_v.pk if hasattr(init_v, 'pk') else init_v

        trip_qs = Trip.objects.select_related('vehicle', 'party').order_by('-date', '-id')
        if active_vehicle_id:
            trip_q = Q(vehicle_id=active_vehicle_id)
            if self.instance and self.instance.pk and self.instance.associated_trip_id:
                trip_q |= Q(pk=self.instance.associated_trip_id)
            trip_qs = trip_qs.filter(trip_q)
        self.fields['associated_trip'].queryset = trip_qs

        for name, field in self.fields.items():
            if field.widget.__class__.__name__ == 'ClearableFileInput':
                field.widget.attrs.update({
                    'class': 'block w-full text-xs text-slate-500 file:mr-4 file:py-2 file:px-4 file:rounded-md file:border-0 file:text-xs file:font-semibold file:bg-emerald-50 file:text-emerald-700 hover:file:bg-emerald-100'
                })
            else:
                field.widget.attrs.update({
                    'class': 'block w-full px-3 py-2 border border-slate-300 rounded-md text-sm shadow-sm focus:ring-emerald-500 focus:border-emerald-500 bg-white'
                })


class TollEntryBulkRowForm(forms.ModelForm):
    """
    Sub-form for a single row in bulk toll entry.
    """
    class Meta:
        model = TollEntry
        fields = ['date', 'time', 'vehicle', 'amount', 'toll_plaza', 'transaction_reference', 'description']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date', 'class': 'w-full px-2 py-1.5 border border-slate-300 rounded text-xs'}),
            'time': forms.TimeInput(attrs={'type': 'time', 'class': 'w-full px-2 py-1.5 border border-slate-300 rounded text-xs'}),
            'vehicle': forms.Select(attrs={'class': 'w-full px-2 py-1.5 border border-slate-300 rounded text-xs'}),
            'amount': forms.NumberInput(attrs={'step': '0.01', 'min': '0.01', 'placeholder': '₹', 'class': 'w-full px-2 py-1.5 border border-slate-300 rounded text-xs'}),
            'toll_plaza': forms.TextInput(attrs={'placeholder': 'Plaza name', 'class': 'w-full px-2 py-1.5 border border-slate-300 rounded text-xs'}),
            'transaction_reference': forms.TextInput(attrs={'placeholder': 'Slip / Ref', 'class': 'w-full px-2 py-1.5 border border-slate-300 rounded text-xs'}),
            'description': forms.TextInput(attrs={'placeholder': 'Notes', 'class': 'w-full px-2 py-1.5 border border-slate-300 rounded text-xs'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['vehicle'].queryset = Vehicle.objects.all().order_by('registration_plate')
        self.fields['toll_plaza'].required = False
        self.fields['transaction_reference'].required = False
        self.fields['description'].required = False


class TollStatementImportForm(forms.Form):
    """
    Form for uploading FASTag XLSX statement files.
    Auto-detects whether the file is a bank statement (AXIS/IDFC/LIVQUIK)
    or a Boss Account Summary.
    """
    file = forms.FileField(
        label='FASTag Statement File (.xlsx)',
        help_text='Upload an AXIS, IDFC, LivQuik bank statement or Boss Account Summary.',
        widget=forms.ClearableFileInput(attrs={
            'accept': '.xlsx',
            'class': 'block w-full text-sm text-slate-500 file:mr-4 file:py-2.5 file:px-5 file:rounded-lg file:border-0 file:text-sm file:font-bold file:bg-emerald-50 file:text-emerald-700 hover:file:bg-emerald-100 cursor-pointer'
        })
    )
    toll_account = forms.ModelChoiceField(
        queryset=TollAccount.objects.all().order_by('-is_default', 'name'),
        required=False,
        label='Toll Account (Optional)',
        empty_label='-- Auto-detect from file --',
        help_text='Leave blank to auto-detect the toll account from the file vendor column.',
        widget=forms.Select(attrs={
            'class': 'block w-full px-3 py-2 border border-slate-300 rounded-md text-sm shadow-sm focus:ring-emerald-500 focus:border-emerald-500 bg-white'
        })
    )

    def clean_file(self):
        f = self.cleaned_data.get('file')
        if f:
            if not f.name.lower().endswith('.xlsx'):
                raise forms.ValidationError('Only .xlsx files are supported.')
            # 10 MB limit
            if f.size > 10 * 1024 * 1024:
                raise forms.ValidationError('File size must be under 10 MB.')
        return f


class TollRechargeReconcileForm(forms.Form):
    """
    Form for assigning a CompanyAccount to an unallocated TollRecharge.
    """
    company_account = forms.ModelChoiceField(
        queryset=CompanyAccount.objects.all().order_by('name'),
        label='Firm / Company Account',
        empty_label='-- Select Firm --',
        widget=forms.Select(attrs={
            'class': 'block w-full px-3 py-2 border border-slate-300 rounded-md text-sm shadow-sm focus:ring-emerald-500 focus:border-emerald-500 bg-white'
        })
    )
