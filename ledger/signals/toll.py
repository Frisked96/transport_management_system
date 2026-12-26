"""
Toll ledger signals for TollAccount, TollRecharge, and TollEntry.
"""
from decimal import Decimal
from django.db.models import Sum
from django.db.models.signals import post_save, post_delete, pre_save, pre_delete
from django.dispatch import receiver
from ledger.models import TollAccount, TollRecharge, TollEntry, FinancialRecord


@receiver(pre_save, sender=TollAccount)
def sync_toll_account_on_opening_change(sender, instance, **kwargs):
    """
    If opening_balance is changed on a TollAccount, recalculate cached balance.
    """
    if instance.pk:
        try:
            old_inst = TollAccount.objects.get(pk=instance.pk)
            if old_inst.opening_balance != instance.opening_balance:
                total_recharges = instance.recharges.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
                total_spent = instance.entries.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
                instance.current_balance_cached = instance.opening_balance + total_recharges - total_spent
        except TollAccount.DoesNotExist:
            pass
    else:
        instance.current_balance_cached = instance.opening_balance


@receiver(pre_save, sender=TollRecharge)
def track_toll_recharge_changes(sender, instance, **kwargs):
    """Track previous state of TollRecharge"""
    if instance.pk:
        try:
            old_inst = TollRecharge.objects.get(pk=instance.pk)
            instance._old_instance = old_inst
            if old_inst.receipt_document and old_inst.receipt_document != instance.receipt_document:
                instance._old_receipt_document = old_inst.receipt_document
        except TollRecharge.DoesNotExist:
            instance._old_instance = None
    else:
        instance._old_instance = None


@receiver(post_save, sender=TollRecharge)
def update_toll_recharge_on_save(sender, instance, **kwargs):
    """
    When a TollRecharge is saved:
    1. Synchronize the corresponding FinancialRecord & FinancialVoucher.
    2. Refresh the destination TollAccount balance.
    3. If the toll account changed, refresh the old toll account too.
    4. Clean up replaced receipt document if no longer referenced.
    """
    # 1. Sync financial record
    instance.sync_financial_record()

    # Clean up old receipt file if replaced and no longer referenced
    old_doc = getattr(instance, '_old_receipt_document', None)
    if old_doc:
        try:
            old_doc.delete(save=False)
        except Exception:
            pass
        delattr(instance, '_old_receipt_document')

    # 2. Refresh current toll account
    if instance.toll_account_id:
        try:
            instance.toll_account.refresh_balance()
        except TollAccount.DoesNotExist:
            pass

    # 3. Refresh old toll account if changed
    old_instance = getattr(instance, '_old_instance', None)
    if old_instance and old_instance.toll_account_id and old_instance.toll_account_id != instance.toll_account_id:
        try:
            old_inst = old_instance.toll_account
            if old_inst:
                old_inst.refresh_balance()
        except TollAccount.DoesNotExist:
            pass


@receiver(pre_delete, sender=TollRecharge)
def soft_delete_linked_financial_record_on_recharge_delete(sender, instance, **kwargs):
    """
    Before deleting a TollRecharge, soft-delete any active linked FinancialRecords
    and detach associated_toll_recharge so Django's CASCADE does not hard-delete
    audit records or leave orphaned active FinancialVouchers.
    """
    user = getattr(instance, '_current_user', None)
    reason = f"Toll Recharge #{instance.pk} deleted"
    for record in FinancialRecord.objects.filter(associated_toll_recharge_id=instance.pk).select_related('voucher', 'account'):
        record.soft_delete(user=user, reason=reason)
    FinancialRecord.all_objects.filter(associated_toll_recharge_id=instance.pk).update(associated_toll_recharge=None)


@receiver(post_delete, sender=TollRecharge)
def cleanup_toll_recharge_on_delete(sender, instance, **kwargs):
    """
    When a TollRecharge is deleted:
    1. Refresh the TollAccount balance.
    2. Delete receipt file only if no FinancialRecord/Voucher retains it for audit.
    """
    if instance.toll_account_id:
        try:
            acc = instance.toll_account
            if acc:
                acc.refresh_balance()
        except TollAccount.DoesNotExist:
            pass

    if instance.receipt_document:
        file_name = instance.receipt_document.name
        from ledger.models import FinancialVoucher
        in_use = (
            FinancialRecord.all_objects.filter(document_ref=file_name).exists() or
            FinancialVoucher.objects.filter(document_ref=file_name).exists()
        )
        if not in_use:
            try:
                instance.receipt_document.delete(save=False)
            except Exception:
                pass


@receiver(pre_save, sender=TollEntry)
def track_toll_entry_changes(sender, instance, **kwargs):
    """Track previous state of TollEntry and clean up replaced receipt documents"""
    if instance.pk:
        try:
            old_inst = TollEntry.objects.get(pk=instance.pk)
            instance._old_instance = old_inst
            if old_inst.receipt_document and old_inst.receipt_document != instance.receipt_document:
                old_inst.receipt_document.delete(save=False)
        except TollEntry.DoesNotExist:
            instance._old_instance = None
    else:
        instance._old_instance = None


@receiver(post_save, sender=TollEntry)
def update_toll_entry_on_save(sender, instance, **kwargs):
    """
    When a TollEntry is saved, refresh the TollAccount balance.
    Note: Does NOT modify CompanyAccount!
    """
    if instance.toll_account_id:
        try:
            instance.toll_account.refresh_balance()
        except TollAccount.DoesNotExist:
            pass

    old_instance = getattr(instance, '_old_instance', None)
    if old_instance and old_instance.toll_account_id and old_instance.toll_account_id != instance.toll_account_id:
        try:
            old_inst = old_instance.toll_account
            if old_inst:
                old_inst.refresh_balance()
        except TollAccount.DoesNotExist:
            pass


@receiver(post_delete, sender=TollEntry)
def update_toll_entry_on_delete(sender, instance, **kwargs):
    """
    When a TollEntry is deleted, refresh the TollAccount balance and clean up receipt file.
    """
    if instance.receipt_document:
        try:
            instance.receipt_document.delete(save=False)
        except Exception:
            pass

    if instance.toll_account_id:
        try:
            acc = instance.toll_account
            if acc:
                acc.refresh_balance()
        except TollAccount.DoesNotExist:
            pass
