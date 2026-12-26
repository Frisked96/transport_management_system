"""
Bill and BillTrip models and thread-local helpers for Ledger application
"""
import threading
from decimal import Decimal, ROUND_HALF_UP
from django.db import models, transaction
from django.core.exceptions import ObjectDoesNotExist
from django.contrib.auth.models import User
from django.db.models import F
from trips.models import Trip
from .company import CompanyAccount
from .party import Party
from .category import TransactionCategory
from .financial_record import FinancialRecord

_bill_thread_local = threading.local()

def is_bill_deleting(bill_id):
    if not bill_id:
        return False
    deleting = getattr(_bill_thread_local, 'deleting_pks', None)
    return deleting is not None and bill_id in deleting

def mark_bill_deleting(bill_id):
    if not hasattr(_bill_thread_local, 'deleting_pks'):
        _bill_thread_local.deleting_pks = set()
    _bill_thread_local.deleting_pks.add(bill_id)

def unmark_bill_deleting(bill_id):
    if hasattr(_bill_thread_local, 'deleting_pks'):
        _bill_thread_local.deleting_pks.discard(bill_id)


from .managers import BillQuerySet, BillManager


class Bill(models.Model):
    """
    Bill/Invoice Document aggregating multiple trips or standard items.
    """
    objects = BillManager()
    TYPE_TRIP = 'Trip'
    TYPE_STANDARD = 'Standard'
    TYPE_CHOICES = [
        (TYPE_TRIP, 'Trip-based Invoice'),
        (TYPE_STANDARD, 'Standard Invoice'),
    ]

    PAYMENT_STATUS_UNPAID = 'Unpaid'
    PAYMENT_STATUS_PARTIAL = 'Partially Paid'
    PAYMENT_STATUS_PAID = 'Paid'
    PAYMENT_STATUS_CHOICES = [
        (PAYMENT_STATUS_UNPAID, 'Unpaid'),
        (PAYMENT_STATUS_PARTIAL, 'Partially Paid'),
        (PAYMENT_STATUS_PAID, 'Paid'),
    ]

    GST_RATE_0 = 0
    GST_RATE_5 = 5
    GST_RATE_18 = 18
    GST_CHOICES = [
        (GST_RATE_0, '0% GST'),
        (GST_RATE_5, '5% GST'),
        (GST_RATE_18, '18% GST'),
    ]

    GST_TYPE_GST = 'GST'
    GST_TYPE_IGST = 'IGST'
    GST_TYPE_NONE = 'NONE'
    GST_TYPE_CHOICES = [
        (GST_TYPE_GST, 'GST'),
        (GST_TYPE_IGST, 'IGST'),
        (GST_TYPE_NONE, 'Non-GST'),
    ]

    bill_number = models.CharField(max_length=50, unique=True, blank=True, null=True, verbose_name="Full Invoice Number")
    bill_no = models.PositiveIntegerField(null=True, blank=True, verbose_name="Invoice No")
    bill_type = models.CharField(max_length=10, choices=TYPE_CHOICES, default=TYPE_TRIP, verbose_name="Bill Type")
    issuer = models.ForeignKey(CompanyAccount, on_delete=models.PROTECT, related_name='bills', verbose_name="Issued From", null=True)
    party = models.ForeignKey(Party, on_delete=models.PROTECT, related_name='bills', verbose_name="Bill To")
    date = models.DateField(verbose_name="Invoice Date", db_index=True)
    
    # Trip-based bills
    trips = models.ManyToManyField(Trip, through='BillTrip', related_name='bills', verbose_name="Included Trips", blank=True)
    
    # Standard bills
    item_type = models.CharField(max_length=200, blank=True, null=True, verbose_name="Item Type/Description")
    standard_weight = models.DecimalField(max_digits=12, decimal_places=3, null=True, blank=True, verbose_name="Standard Weight")
    standard_rate = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, verbose_name="Standard Rate")
    amount_override = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, verbose_name="Subtotal Amount (Manual)")
    
    gst_rate = models.PositiveIntegerField(choices=GST_CHOICES, default=GST_RATE_0, verbose_name="GST Rate (%)")
    gst_type = models.CharField(max_length=10, choices=GST_TYPE_CHOICES, default=GST_TYPE_GST, verbose_name="GST Type")
    
    # Snapshot fields for Company Details at time of invoice
    invoice_company_name = models.CharField(max_length=200, blank=True, verbose_name="Company Name (Snapshot)")
    invoice_company_address = models.TextField(blank=True, verbose_name="Company Address (Snapshot)")
    invoice_company_mobile = models.CharField(max_length=20, blank=True, verbose_name="Company Mobile (Snapshot)")
    invoice_company_gstin = models.CharField(max_length=20, blank=True, verbose_name="Company GSTIN (Snapshot)")
    invoice_company_authorized_signatory = models.CharField(max_length=200, blank=True, verbose_name="Authorized Signatory (Snapshot)")
    
    # Bank Details Snapshot
    invoice_bank_name = models.CharField(max_length=200, blank=True, verbose_name="Bank Name (Snapshot)")
    invoice_bank_branch = models.CharField(max_length=200, blank=True, verbose_name="Bank Branch (Snapshot)")
    invoice_bank_account = models.CharField(max_length=50, blank=True, verbose_name="Bank Account (Snapshot)")
    invoice_bank_ifsc = models.CharField(max_length=20, blank=True, verbose_name="Bank IFSC (Snapshot)")
    
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_bills',
        verbose_name="Created By"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    category = models.ForeignKey(TransactionCategory, null=True, blank=True, on_delete=models.SET_NULL, related_name='bills', verbose_name="Bill Category")
    original_bill = models.ForeignKey('self', null=True, blank=True, on_delete=models.SET_NULL, related_name='adjustment_bills', verbose_name="Against Invoice")
    manual_original_bill_number = models.CharField(max_length=100, blank=True, null=True, verbose_name="Manual Against Invoice No")
    manual_original_bill_date = models.DateField(blank=True, null=True, verbose_name="Manual Against Invoice Date")
    creditor_invoice_number = models.CharField(max_length=100, blank=True, null=True, verbose_name="Creditor Invoice Number")
    creditor_invoice_date = models.DateField(blank=True, null=True, verbose_name="Creditor Invoice Date")
    customer_bill = models.ForeignKey('self', null=True, blank=True, on_delete=models.CASCADE, related_name='creditor_bills', verbose_name="Customer Bill Reference")
    discount = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name="Discount")
    discount_label = models.CharField(max_length=50, blank=True, default="Discount", verbose_name="Discount Label")
    use_roundoff = models.BooleanField(default=True, verbose_name="Use Round Off")
    auto_generate_creditor_bill = models.BooleanField(
        default=True,
        verbose_name="Auto-generate Vendor Bill",
        help_text="Automatically generate linked Creditor/Vendor Bills for attached vehicle trips."
    )

    # Cached Financial Fields
    subtotal_cached = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name='Subtotal (Cached)')
    gst_amount_cached = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name='GST (Cached)')
    total_amount_cached = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name='Total Amount (Cached)')
    amount_received_cached = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name='Amount Received (Cached)')
    outstanding_balance_cached = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name='Outstanding (Cached)')
    payment_status_cached = models.CharField(max_length=20, default='Unpaid', verbose_name='Payment Status (Cached)')

    @classmethod
    def get_next_available_no(cls, issuer, date=None, category=None):
        """Finds the next numeric invoice number for the specific prefix series."""
        from ledger.services import BillingService
        return BillingService.get_next_available_no(issuer, date, category)

    def get_prefix(self, date=None):
        """Returns the invoice prefix for this bill based on its issuer, date, and category."""
        if not self.issuer:
            return ""
        
        from django.utils import timezone
        dt = date or self.date or timezone.now()
        year = dt.year

        if self.category:
            if self.category.name == 'Credit Note':
                return self.issuer.cn_prefix.replace("{YYYY}", str(year))
            elif self.category.name == 'Debit Note':
                return self.issuer.dn_prefix.replace("{YYYY}", str(year))
        
        return self.issuer.invoice_prefix.replace("{YYYY}", str(year))

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        if self.pk and update_fields:
            cache_fields = {
                'amount_received_cached', 'outstanding_balance_cached', 'payment_status_cached',
                'subtotal_cached', 'gst_amount_cached', 'total_amount_cached'
            }
            if set(update_fields).issubset(cache_fields):
                super().save(*args, **kwargs)
                return

        # 1. Snapshot Company Details from Issuer
        if self.issuer and not self.invoice_company_name:
            self.invoice_company_name = self.issuer.name
            self.invoice_company_address = self.issuer.address
            self.invoice_company_mobile = self.issuer.phone_number
            self.invoice_company_gstin = self.issuer.gstin
            self.invoice_company_authorized_signatory = self.issuer.authorized_signatory
            self.invoice_bank_name = self.issuer.bank_name
            self.invoice_bank_branch = self.issuer.bank_branch
            self.invoice_bank_account = self.issuer.account_number
            self.invoice_bank_ifsc = self.issuer.ifsc_code
        
        # 2. Handle Invoice Numbering
        if self.customer_bill:
            cust_no = self.customer_bill.bill_number or f"DRAFT-{self.customer_bill.pk}"
            if not self.bill_number or self.bill_number.startswith("CR-DRAFT-"):
                candidate_no = f"CR-{cust_no}"
                if self.party_id and Bill.objects.filter(bill_number=candidate_no).exclude(pk=self.pk).exists():
                    self.bill_number = f"CR-{self.party_id}-{cust_no}"
                else:
                    self.bill_number = candidate_no
        elif self.party and self.party.party_type == Party.TYPE_CREDITOR:
            if not self.bill_number:
                from ledger.models import Sequence
                while True:
                    seq = Sequence.next_value(f"vendor_bill_{self.party_id}")
                    candidate_no = f"CR-{self.party_id}-{seq:04d}"
                    if not Bill.objects.filter(bill_number=candidate_no).exclude(pk=self.pk).exists():
                        self.bill_number = candidate_no
                        break
        elif self.issuer:
            if not self.bill_no:
                self.bill_no = self.get_next_available_no(self.issuer, self.date, self.category)
            
            # Update the full string representation
            prefix = self.get_prefix()
            padding = self.issuer.invoice_padding
            suffix = self.issuer.invoice_suffix
            self.bill_number = f"{prefix}{self.bill_no:0{padding}d}{suffix}"
        
        # Update revenue caches before save
        self._bypass_cache = True
        try:
            subtotal = self._calculate_subtotal()
            gst = (subtotal * (Decimal(self.gst_rate) / Decimal(100))).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP
            )
            total_raw = subtotal + gst
            total = (
                total_raw.quantize(Decimal('1'), rounding=ROUND_HALF_UP)
                if self.use_roundoff
                else total_raw
            )
            self.subtotal_cached = subtotal
            self.gst_amount_cached = gst
            self.total_amount_cached = total
            
            # Update payment caches as well
            if self.is_adjustment:
                self.amount_received_cached = Decimal('0.00')
                self.outstanding_balance_cached = Decimal('0.00')
                self.payment_status_cached = 'Applied'
            else:
                self.amount_received_cached = self.calculate_amount_received()
                self.outstanding_balance_cached = self.total_amount_cached - self.amount_received_cached
                
                total = self.total_amount_cached
                received = self.amount_received_cached
                if total <= 0:
                    self.payment_status_cached = self.PAYMENT_STATUS_UNPAID
                elif received >= total:
                    self.payment_status_cached = self.PAYMENT_STATUS_PAID
                elif received > 0:
                    self.payment_status_cached = self.PAYMENT_STATUS_PARTIAL
                else:
                    self.payment_status_cached = self.PAYMENT_STATUS_UNPAID
        finally:
            del self._bypass_cache
        
        is_new = self.pk is None
            
        super().save(*args, **kwargs)
        
        # Skip ledger sync if only updating financial caches
        update_fields = kwargs.get('update_fields')
        if update_fields:
            cache_fields = {
                'amount_received_cached', 'outstanding_balance_cached', 'payment_status_cached',
                'subtotal_cached', 'gst_amount_cached', 'total_amount_cached'
            }
            if all(field in cache_fields for field in update_fields):
                return
                
        # 3. Ensure ledger is in sync (handles date, amount, issuer changes)
        # Note: For trip-based bills, self.trips might be empty on FIRST save 
        # (before form.save_m2m), but subsequent saves or BillTrip signals will handle it.
        self.sync_to_ledger()

    def update_financial_caches(self):
        """Recalculate and update cached received and outstanding amounts for the bill"""
        from ledger.services import BillingService
        return BillingService.update_bill_financial_caches(self)

    def calculate_amount_received(self):
        """Helper to calculate amount received without using cached field"""
        from ledger.services import BillingService
        return BillingService.calculate_bill_received_amount(self)

    def delete(self, *args, **kwargs):
        """
        Custom delete for Bill.
        Ensure individual trip accruals are restored and the consolidated record is removed.
        """
        if not self.pk:
            return super().delete(*args, **kwargs)

        with transaction.atomic():
            self._is_being_deleted = True
            mark_bill_deleting(self.pk)

            try:
                orig_bill = self.original_bill
                party = self.party

                # If this is a customer bill, delete linked creditor bills first
                for cb in list(self.creditor_bills.all()):
                    cb.delete()

                affected_trips = list(self.trips.all())
                is_creditor = self.is_creditor_bill
                cust_bill_id = self.customer_bill_id

                # Unsupersede any handed-off trip accruals linked to this bill
                # and clear source_vouchers links on the deleted bill's voucher.
                from django.db.models import Q
                superseded_q = Q(superseded_by_bill=self)
                if is_creditor and affected_trips and party:
                    superseded_q |= Q(
                        associated_trip__in=affected_trips,
                        party=party,
                        category__name='Lorry Hire',
                        superseded_by_bill__isnull=False,
                    )
                superseded_records = list(
                    FinancialRecord.all_objects.filter(superseded_q).select_related('voucher')
                )
                if superseded_records:
                    FinancialRecord.all_objects.filter(
                        pk__in=[r.pk for r in superseded_records]
                    ).update(superseded_by_bill=None)
                    source_vouchers = {r.voucher for r in superseded_records if r.voucher_id}
                    bill_voucher_ids = list(
                        FinancialRecord.all_objects.filter(
                            associated_bill=self,
                            record_type=FinancialRecord.RECORD_TYPE_INVOICE,
                            voucher__isnull=False,
                        ).values_list('voucher_id', flat=True).distinct()
                    )
                    if bill_voucher_ids and source_vouchers and not cust_bill_id:
                        from ledger.models import FinancialVoucher
                        for bv in FinancialVoucher.objects.filter(pk__in=bill_voucher_ids):
                            bv.source_vouchers.remove(*source_vouchers)

                # Soft-delete the consolidated invoice record associated with this bill
                # Detach associated_bill reference so foreign key constraint is satisfied on bill deletion
                for r in list(FinancialRecord.all_objects.filter(
                    associated_bill=self,
                    record_type=FinancialRecord.RECORD_TYPE_INVOICE
                )):
                    r.associated_bill = None
                    r.save(update_fields=['associated_bill'])
                    r.soft_delete(reason=f"Associated Bill #{self.bill_number or self.pk} deleted")

                super().delete(*args, **kwargs)

                # Re-sync trips to restore their individual accruals now that they are unbilled
                for trip in affected_trips:
                    from ledger.services import TripFinancialService
                    TripFinancialService.sync_trip_accrual(trip)

                if orig_bill:
                    from ledger.services import BillingService
                    BillingService.update_bill_financial_caches(orig_bill)
                if party:
                    party.refresh_balance()
            finally:
                unmark_bill_deleting(self.pk)
                if hasattr(self, '_is_being_deleted'):
                    del self._is_being_deleted

    def sync_to_ledger(self):
        """
        Main entry point to synchronize this invoice to the ledger.
        """
        from ledger.services import BillingService
        return BillingService.sync_bill_to_ledger(self)

    @property
    def is_creditor_bill(self):
        """Returns True if the bill is for a creditor/vendor or linked to a customer bill."""
        if self.customer_bill_id:
            return True
        if self.category and self.category.name in ['Lorry Hire', 'Expense', 'Payment Out', 'Tyre Purchase']:
            return True
        if self.party and self.party.party_type == Party.TYPE_CREDITOR:
            return True
        return False

    @property
    def display_invoice_number(self):
        """Returns creditor invoice number if present, otherwise bill number or Draft."""
        if self.is_creditor_bill:
            return self.creditor_invoice_number or self.bill_number or "Draft"
        return self.bill_number or "Draft"

    @property
    def is_adjustment(self):
        """Returns True if the bill is a Credit Note or Debit Note adjustment."""
        return self.category and self.category.name in ['Credit Note', 'Debit Note']

    @property
    def subtotal(self):
        """Returns subtotal, prioritizing cached value unless requested otherwise"""
        if getattr(self, '_bypass_cache', False):
            return self._calculate_subtotal()
        if self.subtotal_cached:
            return self.subtotal_cached
        if hasattr(self, 'annotated_subtotal'):
            return self.annotated_subtotal
        return self._calculate_subtotal()

    def _calculate_subtotal(self):
        """Core logic for subtotal calculation"""
        if self.bill_type == self.TYPE_STANDARD:
            if self.pk:
                items = list(self.items.all())
                if items:
                    items_total = sum((item.amount or Decimal('0')) for item in items)
                    return max(Decimal('0'), items_total - (Decimal(str(self.discount or 0))))
            base = Decimal('0')
            if self.amount_override is not None:
                base = Decimal(str(self.amount_override))
            elif self.standard_weight and self.standard_rate:
                base = Decimal(str(self.standard_weight)) * Decimal(str(self.standard_rate))
            return max(Decimal('0'), base - (Decimal(str(self.discount or 0))))

        if not self.pk:
            return Decimal('0')

        is_creditor = self.is_creditor_bill

        trip_subtotal = Decimal('0')
        bill_trips_iter = (
            self.bill_trips.all()
            if hasattr(self, '_prefetched_objects_cache') and 'bill_trips' in self._prefetched_objects_cache
            else self.bill_trips.select_related('trip').all()
        )
        for bt in bill_trips_iter:
            if is_creditor:
                trip_subtotal += (Decimal(str(bt.trip.vendor_hire_amount or 0)) - Decimal(str(bt.discount or 0)))
            else:
                trip_rev = (
                    bt.trip._calculate_revenue()
                    if getattr(self, '_bypass_cache', False)
                    else bt.trip.revenue
                )
                trip_subtotal += (Decimal(str(trip_rev or 0)) - Decimal(str(bt.discount or 0)))
        return max(Decimal('0'), trip_subtotal - (Decimal(str(self.discount or 0))))

    @property
    def sorted_bill_trips(self):
        """
        Returns bill_trips sequenced by older LR no. on top and newer at bottom.
        Falls back to trip date if LR is not numeric.
        """
        from ledger.utils import sort_bill_trips
        return sort_bill_trips(self.bill_trips.select_related('trip', 'trip__vehicle'))

    @property
    def gst_amount(self):
        """Returns GST amount, prioritizing cached value"""
        if getattr(self, '_bypass_cache', False):
            return (self.subtotal * (Decimal(self.gst_rate) / Decimal(100))).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP
            )
        if self.gst_amount_cached:
            return self.gst_amount_cached
        if hasattr(self, 'annotated_gst_amount'):
            return self.annotated_gst_amount
        return (self.subtotal * (Decimal(self.gst_rate) / Decimal(100))).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )

    @property
    def total_amount(self):
        """Returns unrounded total amount (subtotal + gst_amount)."""
        return (self.subtotal or Decimal('0')) + (self.gst_amount or Decimal('0'))

    @property
    def rounded_total(self):
        """Returns rounded total, prioritizing cached value"""
        if getattr(self, '_bypass_cache', False):
            if not self.use_roundoff:
                return self.total_amount
            return self.total_amount.quantize(Decimal('1'), rounding=ROUND_HALF_UP)
        if self.total_amount_cached is not None:
            return self.total_amount_cached # rounded_total is stored in total_amount_cached
        if hasattr(self, 'annotated_total_amount'):
            return self.annotated_total_amount

        if not self.use_roundoff:
            return self.total_amount
        return self.total_amount.quantize(Decimal('1'), rounding=ROUND_HALF_UP)

    @property
    def amount_received(self):
        """Returns amount received, prioritizing cached value"""
        if self.amount_received_cached is not None:
            return self.amount_received_cached
        if hasattr(self, 'annotated_received'):
            return self.annotated_received
        return self.calculate_amount_received()

    @property
    def outstanding_balance(self):
        """Returns outstanding balance, prioritizing cached value"""
        if self.is_adjustment:
            return Decimal('0.00')
        if self.outstanding_balance_cached is not None:
            return self.outstanding_balance_cached
        if hasattr(self, 'annotated_outstanding'):
            return self.annotated_outstanding or Decimal('0.00')
        return (self.rounded_total or Decimal('0.00')) - (self.amount_received or Decimal('0.00'))

    @property
    def payment_status(self):
        """Returns payment status, prioritizing cached value"""
        if self.is_adjustment:
            return "Applied"
        if self.payment_status_cached:
            return self.payment_status_cached
            
        total = self.rounded_total
        received = self.amount_received
        if total <= 0: return self.PAYMENT_STATUS_UNPAID
        if received >= total: return self.PAYMENT_STATUS_PAID
        elif received > 0: return self.PAYMENT_STATUS_PARTIAL
        return self.PAYMENT_STATUS_UNPAID

    @property
    def is_paid(self):
        """Helper returning True if payment status is paid."""
        return self.payment_status == self.PAYMENT_STATUS_PAID

    @property
    def cgst_amount(self):
        if self.gst_rate > 0:
            return self.gst_amount / 2
        return 0

    @property
    def sgst_amount(self):
        if self.gst_rate > 0:
            return self.gst_amount / 2
        return 0

    @property
    def igst_amount(self):
        if self.gst_rate > 0:
            return self.gst_amount
        return 0

    @property
    def share_token(self):
        """Returns a cryptographically signed unguessable token for public sharing."""
        from django.core import signing
        return signing.dumps(self.pk, salt='bill-share')

    def get_trip_gst(self, trip):
        """Calculate GST amount for a specific trip in this bill context"""
        if not trip.revenue or self.gst_rate == 0:
            return 0
        return trip.revenue * (Decimal(self.gst_rate) / Decimal(100))

    def __str__(self):
        try:
            party_name = self.party.name if self.party else 'No Party'
        except ObjectDoesNotExist:
            party_name = 'Deleted Party'
        return f"{self.display_invoice_number} - {party_name}"
    
    description = models.TextField(blank=True, verbose_name="Item Description",
                                   help_text="Description shown on invoice (e.g., destination/material)")
    hsn_code = models.CharField(max_length=20, default="996511", verbose_name="HSN Code")
    reverse_charge = models.BooleanField(default=False, verbose_name="Reverse Charge")

    @property
    def trips_count(self):
        if not self.pk:
            return 0
        if hasattr(self, 'annotated_trips_count'):
            return self.annotated_trips_count or 0
        if hasattr(self, '_prefetched_objects_cache') and 'trips' in self._prefetched_objects_cache:
            return len(self.trips.all())
        return self.trips.count()

    @property
    def total_weight(self):
        if self.bill_type == self.TYPE_STANDARD:
            if self.pk:
                items = list(self.items.all())
                if items:
                    return sum((item.quantity or Decimal('0')) for item in items)
            return self.standard_weight or 0
        
        if not self.pk:
            return 0
        
        if hasattr(self, '_prefetched_objects_cache') and 'trips' in self._prefetched_objects_cache:
            return sum((t.weight or 0) for t in self.trips.all())
        return self.trips.aggregate(total=models.Sum('weight'))['total'] or 0

    @property
    def roundoff(self):
        if not self.use_roundoff:
            return Decimal('0')
        return self.rounded_total - self.total_amount


from .bill_trip import BillTrip
from .bill_item import BillItem
