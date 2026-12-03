from django.core.management.base import BaseCommand
from django.db import transaction

from ledger.models import FinancialRecord, FinancialVoucher
from transport_mgmt.utils import get_local_iso_timestamp


class Command(BaseCommand):
    help = (
        "Repairs historical trip_accrual vouchers soft-deleted during billing handoff, "
        "links them bidirectionally to their bill_invoice vouchers, and clears bogus "
        "default CompanyAccount assignments on trip accruals."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Apply repairs to the database. Without --apply, runs in dry-run mode.',
        )

    def handle(self, *args, **options):
        apply_fixes = options['apply']
        mode_label = "APPLY" if apply_fixes else "DRY-RUN"
        self.stdout.write(self.style.NOTICE(f"=== Trip Accrual Voucher Repair ({mode_label}) ==="))

        # 1. Deleted trip_accrual vouchers whose trips are all billed
        deleted_vouchers = list(
            FinancialVoucher.objects.filter(
                voucher_type=FinancialVoucher.VOUCHER_TYPE_TRIP_ACCRUAL,
                verification_status=FinancialVoucher.STATUS_DELETED,
            ).order_by('id')
        )

        repairable_vouchers = []
        skipped_vouchers = []
        for v in deleted_vouchers:
            recs = list(
                FinancialRecord.all_objects.filter(
                    voucher=v,
                    record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                ).select_related('associated_trip__vehicle__company_account')
            )
            trips = [r.associated_trip for r in recs if r.associated_trip]
            if recs and trips and all(t.is_billed for t in trips):
                repairable_vouchers.append((v, recs))
            else:
                skipped_vouchers.append(v)

        self.stdout.write(
            f"1. Deleted trip_accrual vouchers: total={len(deleted_vouchers)}, "
            f"repairable (all trips billed)={len(repairable_vouchers)}, skipped={len(skipped_vouchers)}"
        )

        # 2. All trip_accrual vouchers with incorrect default account (e.g. GSR when vehicles use other/None accounts)
        all_ta_vouchers = list(
            FinancialVoucher.objects.filter(
                voucher_type=FinancialVoucher.VOUCHER_TYPE_TRIP_ACCRUAL
            ).select_related('account')
        )
        account_fixes = []
        for v in all_ta_vouchers:
            recs = list(
                FinancialRecord.all_objects.filter(
                    voucher=v,
                    record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                ).select_related('associated_trip__vehicle__company_account')
            )
            veh_accounts = {
                r.associated_trip.vehicle.company_account
                for r in recs
                if r.associated_trip and r.associated_trip.vehicle and r.associated_trip.vehicle.company_account_id
            }
            expected_v_account = next(iter(veh_accounts)) if len(veh_accounts) == 1 else None
            expected_v_account_id = expected_v_account.pk if expected_v_account else None

            rec_fixes = []
            for r in recs:
                exp_r_acc_id = (
                    r.associated_trip.vehicle.company_account_id
                    if (r.associated_trip and r.associated_trip.vehicle)
                    else None
                )
                if r.account_id != exp_r_acc_id:
                    rec_fixes.append((r, exp_r_acc_id))

            if v.account_id != expected_v_account_id or rec_fixes:
                account_fixes.append((v, expected_v_account_id, rec_fixes))

        self.stdout.write(f"2. trip_accrual vouchers needing CompanyAccount fix: {len(account_fixes)}")

        if not apply_fixes:
            self.stdout.write(self.style.WARNING("Dry-run complete. Re-run with --apply to commit repairs."))
            return

        with transaction.atomic():
            # Repair deleted trip_accrual vouchers & link to bill_invoice vouchers
            for v, recs in repairable_vouchers:
                linked_bill_vouchers = set()
                for r in recs:
                    bill = r.associated_trip.associated_bill
                    FinancialRecord.all_objects.filter(pk=r.pk).update(
                        is_deleted=False,
                        deleted_at=None,
                        deleted_by=None,
                        deletion_reason='',
                        superseded_by_bill=bill,
                    )
                    if bill:
                        bill_rec = FinancialRecord.all_objects.filter(
                            associated_bill=bill,
                            record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                            voucher__isnull=False,
                        ).select_related('voucher').first()
                        if bill_rec and bill_rec.voucher:
                            linked_bill_vouchers.add(bill_rec.voucher)

                for bv in linked_bill_vouchers:
                    bv.source_vouchers.add(v)

                restored_status = (
                    FinancialVoucher.STATUS_VERIFIED
                    if v.verified_at
                    else FinancialVoucher.STATUS_PENDING
                )
                v.verification_status = restored_status
                v.deleted_by = None
                v.deleted_at = None
                v.deletion_reason = ''
                v.verification_notes = (
                    f"Restored from system billing archival; linked to "
                    f"{', '.join(bv.voucher_number for bv in sorted(linked_bill_vouchers, key=lambda x: x.voucher_number)) or 'bill'}"
                )
                v.audit_log = list(v.audit_log or []) + [{
                    'timestamp': get_local_iso_timestamp(),
                    'action': 'handed_off_to_bill',
                    'user': 'System',
                    'summary': v.verification_notes,
                }]
                v.update_totals(save=False)
                v.save()

            # Repair account assignments
            for v, expected_v_account_id, rec_fixes in account_fixes:
                if v.account_id != expected_v_account_id:
                    FinancialVoucher.objects.filter(pk=v.pk).update(account_id=expected_v_account_id)
                for r, exp_r_acc_id in rec_fixes:
                    FinancialRecord.all_objects.filter(pk=r.pk).update(account_id=exp_r_acc_id)

        self.stdout.write(self.style.SUCCESS("Trip accrual voucher repairs applied successfully."))
