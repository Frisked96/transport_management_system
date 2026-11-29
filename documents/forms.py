from django import forms
from django.forms import inlineformset_factory
from ledger.models import CompanyAccount
from .models import Document, DocumentFile, DocumentRenewal


class DocumentForm(forms.ModelForm):
    payment_date = forms.DateField(
        required=False,
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
        label='Payment Date',
        help_text='Defaults to Valid From date if left blank.'
    )
    company_account = forms.ModelChoiceField(
        queryset=CompanyAccount.objects.all().order_by('name'),
        required=False,
        empty_label='-- Select Account (Optional) --',
        label='Paid From Account'
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        tailwind_classes = "block w-full px-3 py-2 border border-slate-300 rounded-md text-sm shadow-sm focus:ring-emerald-500 focus:border-emerald-500 bg-white"
        
        for field_name, field in self.fields.items():
            if field_name == 'never_expires':
                field.widget.attrs.update({
                    'class': 'h-4 w-4 text-emerald-600 focus:ring-emerald-500 border-slate-300 rounded'
                })
            else:
                field.widget.attrs.update({'class': tailwind_classes})

        if self.instance and self.instance.pk and self.instance.is_base_document:
            self.fields['document_name'].disabled = True
            self.fields['document_name'].help_text = 'Base compliance document name cannot be changed.'

        desired_order = [
            'document_name', 'document_number', 'valid_from', 'expiry_date',
            'payment_date', 'company_account', 'cost', 'never_expires', 'notes'
        ]
        self.order_fields(desired_order)

    def clean(self):
        cleaned_data = super().clean()
        if not cleaned_data.get('payment_date') and cleaned_data.get('valid_from'):
            cleaned_data['payment_date'] = cleaned_data['valid_from']
        return cleaned_data

    class Meta:
        model = Document
        fields = ['document_name', 'document_number', 'valid_from', 'expiry_date', 'cost', 'never_expires', 'notes']
        widgets = {
            'valid_from': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
            'expiry_date': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
            'cost': forms.NumberInput(attrs={'step': '0.01', 'min': '0'}),
            'notes': forms.Textarea(attrs={'rows': 3}),
        }
        labels = {
            'document_name': 'Document Name',
            'document_number': 'Document Number',
            'valid_from': 'Valid From',
            'expiry_date': 'Expiry Date / Valid To',
            'cost': 'Renewal Cost / Expense (₹)',
            'never_expires': 'Never Expires',
            'notes': 'Notes',
        }


class DocumentRenewalForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        tailwind_classes = "block w-full px-3 py-2 border border-slate-300 rounded-md text-sm shadow-sm focus:ring-emerald-500 focus:border-emerald-500 bg-white"
        
        self.fields['company_account'].queryset = CompanyAccount.objects.all().order_by('name')
        self.fields['company_account'].required = False
        self.fields['company_account'].empty_label = '-- Select Account (Optional) --'
        self.fields['payment_date'].required = False
        self.fields['payment_date'].help_text = 'Defaults to Validity From date if left blank.'

        for field_name, field in self.fields.items():
            if field_name == 'receipt_file':
                field.widget.attrs.update({
                    'class': 'block w-full text-sm text-slate-500 file:mr-4 file:py-2 file:px-4 file:rounded-md file:border-0 file:text-sm file:font-semibold file:bg-emerald-50 file:text-emerald-700 hover:file:bg-emerald-100'
                })
            else:
                field.widget.attrs.update({'class': tailwind_classes})

    def clean(self):
        cleaned_data = super().clean()
        if not cleaned_data.get('payment_date') and cleaned_data.get('valid_from'):
            cleaned_data['payment_date'] = cleaned_data['valid_from']
        return cleaned_data

    class Meta:
        model = DocumentRenewal
        fields = ['valid_from', 'valid_to', 'payment_date', 'company_account', 'cost', 'document_number', 'notes', 'receipt_file']
        widgets = {
            'valid_from': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
            'valid_to': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
            'payment_date': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
            'cost': forms.NumberInput(attrs={'step': '0.01', 'min': '0'}),
            'notes': forms.Textarea(attrs={'rows': 3}),
        }
        labels = {
            'valid_from': 'Validity From',
            'valid_to': 'Validity To / Expiry Date',
            'payment_date': 'Payment Date',
            'company_account': 'Paid From Account',
            'cost': 'Cost of Renewal (₹)',
            'document_number': 'Document Number',
            'notes': 'Notes / Remarks',
            'receipt_file': 'Receipt / Scanned Copy (Optional)',
        }


class DocumentFileForm(forms.ModelForm):
    class Meta:
        model = DocumentFile
        fields = ['file']
        widgets = {
            'file': forms.FileInput(attrs={
                'class': 'block w-full text-sm text-slate-500 file:mr-4 file:py-2 file:px-4 file:rounded-md file:border-0 file:text-sm file:font-semibold file:bg-emerald-50 file:text-emerald-700 hover:file:bg-emerald-100'
            })
        }


DocumentFileFormSet = inlineformset_factory(
    Document, 
    DocumentFile, 
    form=DocumentFileForm,
    extra=1, 
    can_delete=True
)
