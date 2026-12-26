"""
TollRecharge model and upload path for Ledger application.
"""
import os
from decimal import Decimal
from django.db import models
from django.utils import timezone
from django.contrib.auth.models import User
from transport_mgmt.utils import get_local_time_str, get_local_iso_timestamp
from django.core.exceptions import ValidationError
from .toll_account import TollAccount


def toll_recharge_upload_path(instance, filename):
    """
    Upload path for toll recharge documents.
    Format: toll_records/recharges/<account_id>/<filename>
    """
    ext = os.path.splitext(filename)[1]
    name_root = os.path.splitext(filename)[0]
    safe_root = "".join([c for c in name_root if c.isalnum() or c in (' ', '_', '-')]).strip().replace(' ', '_')
    timestamp = get_local_time_str('%Y%m%d_%H%M%S')
    new_filename = f"{safe_root}_{timestamp}{ext}" if safe_root else f"recharge_{timestamp}{ext}"
    account_id = instance.toll_account_id or 'general'
    return os.path.join('toll_records', 'recharges', str(account_id), new_filename)


class TollRecharge(models.Model):
    """
    Lumpsum top-up / recharge into a Toll Account from a Company Account.
    Reduces the Company Account's bank balance and increases the Toll Account balance.
    """
    MODE_BANK_TRANSFER = 'Bank Transfer / NEFT / RTGS'
    MODE_NET_BANKING = 'Net Banking'
    MODE_UPI = 'UPI'
    MODE_DEBIT_CARD = 'Debit Card'
    MODE_CHEQUE = 'Cheque'
    MODE_OTHER = 'Other'

    PAYMENT_MODE_CHOICES = [
        (MODE_BANK_TRANSFER, 'Bank Transfer / NEFT / RTGS'),
        (MODE_NET_BANKING, 'Net Banking'),
        (MODE_UPI, 'UPI'),
        (MODE_DEBIT_CARD, 'Debit Card'),
        (MODE_CHEQUE, 'Cheque'),
        (MODE_OTHER, 'Other'),
    ]

    toll_account = models.ForeignKey(
        TollAccount,
        on_delete=models.CASCADE,
        related_name='recharges',
        verbose_name='Toll Account (Destination)'
    )
    company_account = models.ForeignKey(
        'ledger.CompanyAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='toll_recharges',
        verbose_name='Company Account (Source)',
        help_text='Leave blank for unallocated recharges imported from FASTag statements. Assign later via Reconciliation.'
    )
    date = models.DateField(default=timezone.now, verbose_name='Recharge Date')
    time = models.TimeField(null=True, blank=True, verbose_name='Recharge Time')
    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        verbose_name='Recharge Amount'
    )
    payment_mode = models.CharField(
        max_length=50,
        choices=PAYMENT_MODE_CHOICES,
        default=MODE_BANK_TRANSFER,
        verbose_name='Payment Mode'
    )
    reference_number = models.CharField(
        max_length=100,
        blank=True,
        verbose_name='UTR / Txn ID / Reference'
    )
    receipt_document = models.FileField(
        upload_to=toll_recharge_upload_path,
        blank=True,
        null=True,
        verbose_name='Recharge Receipt / Slip'
    )
    description = models.TextField(blank=True, verbose_name='Remarks / Description')
    
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_toll_recharges',
        verbose_name='Created By'
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Created At')

    class Meta:
        verbose_name = 'Toll Recharge'
        verbose_name_plural = 'Toll Recharges'
        ordering = ['-date', '-time', '-created_at']
        indexes = [
            models.Index(fields=['date', 'time']),
            models.Index(fields=['toll_account', 'date']),
            models.Index(fields=['company_account', 'date']),
        ]

    def __str__(self):
        source = self.company_account.name if self.company_account else 'Unallocated'
        return f"Top-up ₹{self.amount} to {self.toll_account.name} on {self.date} ({source})"

    def clean(self):
        if self.amount is not None and self.amount <= Decimal('0.00'):
            raise ValidationError({'amount': 'Recharge amount must be greater than zero.'})

    def sync_financial_record(self):
        """
        Creates or updates a FinancialRecord with category 'Toll Recharge' (Expense)
        and keeps its parent FinancialVoucher synchronized.
        If company_account is assigned, links to that CompanyAccount.
        If company_account is None (unallocated), links with account=None so that all
        real-world debits/credits are fully captured in the financial reports and general
        ledger even before a specific firm is allocated.
        """
        from ledger.models import FinancialRecord, TransactionCategory
        from ledger.services import VoucherService
        from .voucher import FinancialVoucher

        category, _ = TransactionCategory.objects.get_or_create(
            name='Toll Recharge',
            defaults={
                'type': TransactionCategory.TYPE_EXPENSE,
                'description': 'Lumpsum recharge for Toll / FASTag balance'
            }
        )

        # Check all_objects so soft-deleted records are never silently duplicated
        record = (
            FinancialRecord.all_objects
            .select_related('voucher', 'account', 'category')
            .filter(associated_toll_recharge=self)
            .order_by('is_deleted', '-id')
            .first()
        )
        desc = f"Toll top-up: {self.toll_account.name}"
        if self.reference_number:
            desc += f" (Ref: {self.reference_number})"
        if self.description:
            desc += f" - {self.description}"

        new_doc = self.receipt_document if self.receipt_document else None
        user = getattr(self, '_current_user', None) or self.created_by

        if record:
            if record.is_deleted:
                record.restore(user=user, reason=f"Restored via Toll Recharge #{self.pk} sync")

            field_diffs = {}
            old_acc_name = record.account.name if record.account else 'Unallocated'
            new_acc_name = self.company_account.name if self.company_account else 'Unallocated'
            if record.account_id != self.company_account_id:
                field_diffs['account'] = (old_acc_name, new_acc_name)
                record.account = self.company_account
            if record.amount != self.amount:
                field_diffs['amount'] = (record.amount, self.amount)
                record.amount = self.amount
            if record.date != self.date:
                field_diffs['date'] = (str(record.date), str(self.date))
                record.date = self.date
            if record.description != desc:
                field_diffs['description'] = (record.description, desc)
                record.description = desc
            if record.category_id != category.pk:
                record.category = category
            old_doc_name = record.document_ref.name if record.document_ref else None
            new_doc_name = new_doc.name if new_doc else None
            if old_doc_name != new_doc_name:
                record.document_ref = new_doc

            needs_voucher = not record.voucher_id
            if field_diffs or record.category_id != category.pk or old_doc_name != new_doc_name or needs_voucher:
                if field_diffs:
                    record.verification_status = FinancialVoucher.STATUS_PENDING
                    record.verified_by = None
                    record.verified_at = None
                record.save()

            if record.voucher:
                voucher = record.voucher
                v_updated = False
                if voucher.account_id != self.company_account_id:
                    voucher.account = self.company_account
                    v_updated = True
                if voucher.date != self.date:
                    voucher.date = self.date
                    v_updated = True
                if voucher.description != desc:
                    voucher.description = desc
                    v_updated = True
                v_doc_name = voucher.document_ref.name if voucher.document_ref else None
                if v_doc_name != new_doc_name:
                    voucher.document_ref = new_doc
                    v_updated = True

                if field_diffs:
                    VoucherService.record_alteration(
                        voucher,
                        user,
                        field_diffs,
                        notes=f"Synced from Toll Recharge #{self.pk}",
                    )
                elif v_updated:
                    voucher.update_totals(save=False)
                    voucher.save()
        else:
            v_num = FinancialVoucher.generate_voucher_number()
            v = FinancialVoucher.objects.create(
                voucher_number=v_num,
                date=self.date,
                voucher_type=FinancialVoucher.VOUCHER_TYPE_TOLL_RECHARGE,
                account=self.company_account,
                created_by=user,
                verification_status=FinancialVoucher.STATUS_PENDING,
                total_payment_amount=self.amount,
                total_settled_amount=self.amount,
                description=desc,
                document_ref=new_doc,
                audit_log=[{
                    'timestamp': get_local_iso_timestamp(),
                    'action': 'created',
                    'user': user.username if user else 'System',
                    'details': {
                        'voucher_type': FinancialVoucher.VOUCHER_TYPE_TOLL_RECHARGE,
                        'reference': v_num,
                    }
                }]
            )
            FinancialRecord.objects.create(
                account=self.company_account,
                category=category,
                record_type=FinancialRecord.RECORD_TYPE_TRANSACTION,
                amount=self.amount,
                date=self.date,
                associated_toll_recharge=self,
                recorded_by=user,
                voucher=v,
                verification_status=FinancialVoucher.STATUS_PENDING,
                description=desc,
                document_ref=new_doc,
            )
