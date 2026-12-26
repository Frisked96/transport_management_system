"""
Trip model and managers for Trips application
"""
from decimal import Decimal, ROUND_HALF_UP
from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone
from django.core.exceptions import ValidationError, ObjectDoesNotExist
from django.db.models import Case, When, Value, F, DecimalField, OuterRef
from fleet.models import Vehicle
from .route import Route
from .managers import TripQuerySet, TripManager


_UNSET = object()


class Trip(models.Model):
    """
    Trip model to manage transport operations.
    Simplified: No operational expenses, fuel, odometer, or manual status.
    Status is derived from payment.
    """
    objects = TripManager()

    # Payment Status (for legacy reference/labels)
    PAYMENT_STATUS_UNPAID = 'Unpaid'
    PAYMENT_STATUS_PARTIAL = 'Partially Paid'
    PAYMENT_STATUS_PAID = 'Paid'
    
    PAYMENT_STATUS_CHOICES = [
        (PAYMENT_STATUS_UNPAID, 'Unpaid'),
        (PAYMENT_STATUS_PARTIAL, 'Partially Paid'),
        (PAYMENT_STATUS_PAID, 'Paid'),
    ]

    # Revenue type choices
    REVENUE_PER_TON = 'per_ton'
    REVENUE_FIXED = 'fixed'
    
    REVENUE_TYPE_CHOICES = [
        (REVENUE_PER_TON, 'Per Ton'),
        (REVENUE_FIXED, 'Fixed'),
    ]

    # LR Source choices
    LR_SOURCE_OWN = 'own'
    LR_SOURCE_OTHER = 'other'

    LR_SOURCE_CHOICES = [
        (LR_SOURCE_OWN, 'Own LR'),
        (LR_SOURCE_OTHER, "Other Transporter's LR"),
    ]

    # Unique trip identifier
    trip_number = models.CharField(
        max_length=100,
        unique=True,
        verbose_name='Trip Number',
        blank=True
    )

    # LR Number & Source
    lr_no = models.CharField(
        max_length=100,
        verbose_name='LR No',
        blank=True,
        null=True
    )
    lr_source = models.CharField(
        max_length=10,
        choices=LR_SOURCE_CHOICES,
        default=LR_SOURCE_OWN,
        verbose_name='LR Source',
        help_text="Select 'Own LR' if we issue the LR slip, or 'Other Transporter's LR' if operating on another transporter's LR."
    )

    # Optional Company Account (Firm) ownership of this trip
    company_account = models.ForeignKey(
        'ledger.CompanyAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='trips',
        verbose_name='Company Account',
        help_text='Optional firm/company account this trip belongs to'
    )
    
    # Revenue type
    revenue_type = models.CharField(
        max_length=10,
        choices=REVENUE_TYPE_CHOICES,
        default=REVENUE_PER_TON,
        verbose_name='Revenue Type'
    )
    
    # Driver assignment (ForeignKey to Driver)
    driver = models.ForeignKey(
        'drivers.Driver',
        on_delete=models.SET_NULL,
        related_name='assigned_trips',
        verbose_name='Assigned Driver',
        null=True,
        blank=True
    )
    
    # Vehicle assignment (ForeignKey to Vehicle)
    vehicle = models.ForeignKey(
        Vehicle,
        on_delete=models.CASCADE,
        related_name='trips',
        verbose_name='Assigned Vehicle'
    )
    
    # Date of the trip
    date = models.DateField(
        verbose_name='Trip Date',
        default=timezone.now
    )

    # Party details
    party = models.ForeignKey(
        'ledger.Party',
        on_delete=models.PROTECT,
        verbose_name='Party'
    )

    route = models.ForeignKey(
        Route,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name='Route'
    )

    # Snapshot Fields (Ensure historical integrity)
    gst_type_snapshot = models.CharField(
        max_length=10,
        blank=True,
        verbose_name='GST Type (Snapshot)',
        help_text='IGST or GST. Snapshotted from Route at creation.'
    )

    pickup_location = models.CharField(
        max_length=300,
        verbose_name='Pickup Location',
        blank=True
    )
    pickup_lat = models.DecimalField(max_digits=18, decimal_places=10, null=True, blank=True)
    pickup_lng = models.DecimalField(max_digits=18, decimal_places=10, null=True, blank=True)

    delivery_location = models.CharField(
        max_length=300,
        verbose_name='Delivery Location',
        blank=True
    )
    delivery_lat = models.DecimalField(max_digits=18, decimal_places=10, null=True, blank=True)
    delivery_lng = models.DecimalField(max_digits=18, decimal_places=10, null=True, blank=True)

    weight = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name='Weight (Tons)',
        help_text='Load weight in Metric Tons'
    )

    rate_per_ton = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        verbose_name='Rate per Ton',
        default=0
    )

    vendor_hire_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        verbose_name='Vendor Hire Amount',
        default=0,
        help_text='Amount payable to the vendor/owner for attached vehicles'
    )

    # Additional notes
    notes = models.TextField(
        blank=True,
        verbose_name='Trip Notes'
    )

    # Cached Financial Fields
    revenue_cached = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name='Revenue (Cached)')
    gst_amount_cached = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name='GST (Cached)')
    total_revenue_cached = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name='Total Revenue (Cached)')
    amount_received_cached = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name='Amount Received (Cached)')
    outstanding_balance_cached = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name='Outstanding (Cached)')
    payment_status_cached = models.CharField(max_length=20, default='Unpaid', verbose_name='Payment Status (Cached)')

    can_be_grouped = models.BooleanField(
        default=True,
        verbose_name='Can be Grouped',
        help_text='Whether this trip can be grouped with others in a bill'
    )
    
    # Audit fields
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name='created_trips',
        verbose_name='Created By'
    )
    
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name='Created At'
    )

    # Deletion flag to prevent signals from saving a deleted object
    _is_being_deleted = False
    
    class Meta:
        verbose_name = 'Trip'
        verbose_name_plural = 'Trips'
        ordering = ['-date', '-created_at']
        indexes = [
            models.Index(fields=['date', 'created_at']),
            models.Index(fields=['vehicle', 'date']),
            models.Index(fields=['party', 'date']),
            models.Index(fields=['driver', 'date']),
        ]
        permissions = [
            ('can_view_all_trips', 'Can view all trips'),
            ('can_view_driver_dashboard', 'Can access driver dashboard'),
            ('can_view_manager_dashboard', 'Can access manager dashboard'),
        ]
    
    def __str__(self):
        try:
            party_name = self.party.name if self.party else "Unknown"
        except ObjectDoesNotExist:
            party_name = "Deleted Party"
        try:
            plate = self.vehicle.registration_plate if self.vehicle else "No Vehicle"
        except ObjectDoesNotExist:
            plate = "Deleted Vehicle"
        return f"{self.trip_number} - {party_name} ({plate})"
    
    @property
    def local_date(self):
        """
        Returns the trip date (direct alias for backward compatibility).
        """
        return self.date

    @property
    def local_date_only(self):
        """
        Returns the trip date object (direct alias for backward compatibility).
        """
        return self.date

    def sync_ledger_invoice(self):
        """
        Manage accrual-based revenue for this trip.
        """
        from ledger.services import TripFinancialService
        return TripFinancialService.sync_trip_accrual(self)

    def _validate_billed_and_lr_locks(self, old_instance):
        """Enforce immutability on billed trips and active LR ownership/number fields."""
        if not old_instance:
            return

        if self.is_billed:
            locked_fields = [
                ('date', 'date'),
                ('company_account_id', 'company_account'),
                ('lr_source', 'lr_source'),
                ('lr_no', 'lr_no'),
                ('vehicle_id', 'vehicle'),
                ('driver_id', 'driver'),
                ('party_id', 'party'),
                ('route_id', 'route'),
                ('gst_type_snapshot', 'gst_type_snapshot'),
                ('revenue_type', 'revenue_type'),
                ('pickup_location', 'pickup_location'),
                ('delivery_location', 'delivery_location'),
                ('weight', 'weight'),
                ('rate_per_ton', 'rate_per_ton'),
                ('notes', 'notes'),
            ]
            changed_names = []
            for attr, field_name in locked_fields:
                if getattr(old_instance, attr) != getattr(self, attr):
                    try:
                        changed_names.append(str(self._meta.get_field(field_name).verbose_name))
                    except Exception:
                        changed_names.append(field_name)

            if changed_names:
                raise ValidationError(
                    f"Cannot edit {', '.join(changed_names)} for Trip {self.trip_number} as it is already billed. "
                    "Delete the associated bill first to make corrections."
                )

        if self.is_creditor_billed and not getattr(self, '_updating_from_vendor_bill', False):
            if old_instance.vendor_hire_amount != self.vendor_hire_amount:
                raise ValidationError(
                    f"Cannot edit Vendor Hire for Trip {self.trip_number} as it is already included in a vendor bill. "
                    "Edit or delete the vendor bill to make corrections."
                )

        if not self.is_billed and not getattr(self, '_syncing_from_lr', False):
            active_lr = self.active_lorry_receipt
            if active_lr:
                if self.lr_source == self.LR_SOURCE_OTHER:
                    raise ValidationError({
                        'lr_source': "Cannot switch LR Source to 'Other Transporter's LR' while an active LR Slip exists. Cancel the LR Slip first."
                    })
                if (self.lr_no or '') != (active_lr.lr_number or ''):
                    raise ValidationError({
                        'lr_no': f"LR Number is managed by active LR Slip ({active_lr.lr_number}) and cannot be modified here."
                    })

    def clean(self):
        """
        Custom validation to prevent changes to billed trips or active LR-owned fields.
        """
        super().clean()
        if self.pk:
            try:
                old_instance = getattr(self, '_old_instance', None)
                if old_instance is None:
                    old_instance = Trip.objects.get(pk=self.pk)
                    self._old_instance = old_instance
                self._validate_billed_and_lr_locks(old_instance)
            except Trip.DoesNotExist:
                pass

    def refresh_from_db(self, *args, **kwargs):
        super().refresh_from_db(*args, **kwargs)
        for attr in ('_is_billed_cache', '_associated_bill_cache', '_creditor_bill_cache', '_old_instance'):
            if hasattr(self, attr):
                delattr(self, attr)

    def delete(self, *args, **kwargs):
        """
        Override delete to enforce billing guards and set a flag that prevents
        signals from trying to save this object after it's gone from the database.
        """
        if self.pk and self.bills.exists():
            bill_refs = ", ".join(b.display_invoice_number for b in self.bills.all())
            raise ValidationError(
                f"Cannot delete Trip {self.trip_number} because it is linked to bill(s): {bill_refs}. "
                "Please delete the linked Customer and/or Vendor bill(s) first."
            )
        self._is_being_deleted = True
        super().delete(*args, **kwargs)

    def save(self, *args, **kwargs):
        """
        Override save to handle business logic
        """
        update_fields = kwargs.get('update_fields')
        if self.pk and update_fields:
            cache_fields = {
                'amount_received_cached', 'outstanding_balance_cached', 'payment_status_cached',
                'revenue_cached', 'gst_amount_cached', 'total_revenue_cached'
            }
            if set(update_fields).issubset(cache_fields):
                super().save(*args, **kwargs)
                return

        is_new = self._state.adding
        old_instance = getattr(self, '_old_instance', None)
        if not is_new and old_instance is None:
            try:
                old_instance = Trip.objects.get(pk=self.pk)
                self._old_instance = old_instance
            except Trip.DoesNotExist:
                # If the trip was deleted, we shouldn't be saving it
                return

        if not is_new:
            self._validate_billed_and_lr_locks(old_instance)

        # Sync locations and GST snapshot from route if provided
        if self.route:
            self.pickup_location = self.route.pickup_location
            self.delivery_location = self.route.delivery_location
            if not self.is_billed:
                from ledger.models import Bill
                route_gst = Bill.GST_TYPE_GST
                if self.route.route_type == Route.ROUTE_TYPE_INTRA:
                    route_gst = Bill.GST_TYPE_IGST
                elif self.route.route_type == Route.ROUTE_TYPE_NONE:
                    route_gst = Bill.GST_TYPE_NONE

                if is_new:
                    if not self.gst_type_snapshot:
                        self.gst_type_snapshot = route_gst
                else:
                    # If route changed and gst_type_snapshot was not explicitly modified, sync to new route
                    if old_instance and old_instance.route_id != self.route_id and self.gst_type_snapshot == old_instance.gst_type_snapshot:
                        self.gst_type_snapshot = route_gst
                    elif not self.gst_type_snapshot:
                        self.gst_type_snapshot = route_gst
            elif not self.gst_type_snapshot:
                from ledger.models import Bill
                if self.route.route_type == Route.ROUTE_TYPE_INTRA:
                    self.gst_type_snapshot = Bill.GST_TYPE_IGST
                elif self.route.route_type == Route.ROUTE_TYPE_NONE:
                    self.gst_type_snapshot = Bill.GST_TYPE_NONE
                else:
                    self.gst_type_snapshot = Bill.GST_TYPE_GST
        elif not self.is_billed and old_instance and old_instance.route_id and not self.gst_type_snapshot:
            self.gst_type_snapshot = ""

        # Handle Trip Number generation and regeneration
        reg_plate = self.vehicle.registration_plate
        
        # If trip exists, check if vehicle changed
        vehicle_changed = False
        if not is_new and old_instance:
            vehicle_changed = (old_instance.vehicle_id != self.vehicle_id)
            if vehicle_changed:
                self.trip_number = "" # Clear to trigger regeneration
            self._date_changed = (old_instance.date != self.date)
            self._vehicle_changed = vehicle_changed
        else:
            self._date_changed = False
            self._vehicle_changed = False

        # Generate Trip Number if not present or cleared
        if not self.trip_number:
            from ledger.models import Sequence
            
            # Using Sequences for robust atomic numbering
            total_count = Sequence.next_value(f"trip_total_{self.vehicle.pk}")
            
            self.trip_number = f"{reg_plate}-{total_count}"
        
        # If trip_number already exists but vehicle plate changed (manual correction)
        # ensure the prefix matches the current plate
        elif not self.trip_number.startswith(reg_plate):
            parts = self.trip_number.rsplit('-', 1)
            if len(parts) > 1:
                last_dash_idx = self.trip_number.rfind('-')
                if last_dash_idx != -1:
                    suffix = self.trip_number[last_dash_idx+1:]
                    self.trip_number = f"{reg_plate}-{suffix}"

        # Update revenue caches before save unless already updating them
        if not getattr(self, '_updating_financial_caches', False):
            self._bypass_cache = True
            try:
                rev = self.revenue
                gst = self.gst_amount
                total_rev = rev + gst
                received = self.calculate_amount_received() if self.pk else Decimal('0')
                outstanding = total_rev - received

                if total_rev <= 0:
                    status = self.PAYMENT_STATUS_UNPAID
                elif received >= total_rev:
                    status = self.PAYMENT_STATUS_PAID
                elif received > 0:
                    status = self.PAYMENT_STATUS_PARTIAL
                else:
                    status = self.PAYMENT_STATUS_UNPAID

                self.revenue_cached = rev
                self.gst_amount_cached = gst
                self.total_revenue_cached = total_rev
                self.amount_received_cached = received
                self.outstanding_balance_cached = outstanding
                self.payment_status_cached = status
            finally:
                del self._bypass_cache

        # Perform the actual save
        super().save(*args, **kwargs)

        # Skip ledger sync if only updating financial caches
        update_fields = kwargs.get('update_fields')
        if update_fields:
            cache_fields = {
                'amount_received_cached', 'outstanding_balance_cached', 'payment_status_cached',
                'revenue_cached', 'gst_amount_cached', 'total_revenue_cached'
            }
            if all(field in cache_fields for field in update_fields):
                return

        # If it's a new trip or financial fields changed, we might need to sync with ledger
        # but sync_ledger_invoice already handles 'is_billed' check.
        
        # If vehicle changed, recalculate for the OLD vehicle
        if vehicle_changed:
            Trip.recalculate_vehicle_trip_numbers(old_instance.vehicle)

        # Sync to Ledger
        if is_new:
            self._is_billed_cache = False
            self._creditor_bill_cache = None
            self._is_new_trip_accrual = True
        try:
            self.sync_ledger_invoice()
        finally:
            if hasattr(self, '_is_new_trip_accrual'):
                del self._is_new_trip_accrual

        # Sync changes from unbilled Trip to its active LR Slip
        if not is_new and not getattr(self, '_syncing_from_lr', False) and not self.is_billed:
            from trips.services import LorryReceiptService
            LorryReceiptService.sync_from_trip(self, old_instance=old_instance)

        # Clean up transient instance variables
        for attr in ('_is_billed_cache', '_associated_bill_cache', '_creditor_bill_cache', '_old_instance', '_date_changed', '_vehicle_changed'):
            if hasattr(self, attr):
                delattr(self, attr)

    def update_financial_caches(self):
        """
        Recalculate and update the cached received amount and outstanding balance.
        """
        from ledger.services import TripFinancialService
        return TripFinancialService.update_trip_financial_caches(self)

    def calculate_amount_received(self):
        """Helper to calculate amount received without using cached field"""
        from ledger.services import TripFinancialService
        return TripFinancialService.calculate_trip_received_amount(self)

    @classmethod
    def recalculate_vehicle_trip_numbers(cls, vehicle):
        """
        Recalculate and update all trip numbers for a specific vehicle.
        """
        from ledger.services import TripFinancialService
        return TripFinancialService.recalculate_vehicle_trip_numbers(vehicle)

    @property
    def gst_type(self):
        """Returns GST type based on Snapshot, falling back to Route"""
        if self.gst_type_snapshot:
            return self.gst_type_snapshot
            
        from ledger.models import Bill
        if self.route:
            if self.route.route_type == Route.ROUTE_TYPE_INTRA:
                return Bill.GST_TYPE_IGST
            elif self.route.route_type == Route.ROUTE_TYPE_NONE:
                return Bill.GST_TYPE_NONE
        return Bill.GST_TYPE_GST

    @property
    def start_date(self):
        """Alias for date, for backward compatibility"""
        return self.date

    @property
    def is_billed(self):
        """Check if this trip is associated with any customer bill"""
        if not self.pk:
            return False
            
        if hasattr(self, 'annotated_is_billed'):
            return self.annotated_is_billed
        
        if hasattr(self, '_prefetched_objects_cache') and 'bills' in self._prefetched_objects_cache:
            return any(
                b.customer_bill_id is None and 
                getattr(getattr(b, 'category', None), 'name', None) != 'Lorry Hire' and
                (b.party_id == self.party_id or getattr(getattr(b, 'party', None), 'party_type', None) != 'Creditor')
                for b in self.bills.all()
            )
            
        if not hasattr(self, '_is_billed_cache'):
            from django.db.models import Q
            self._is_billed_cache = self.bills.filter(
                customer_bill__isnull=True
            ).exclude(category__name='Lorry Hire').filter(
                Q(party=self.party) | ~Q(party__party_type='Creditor')
            ).exists()
        return self._is_billed_cache

    @property
    def is_creditor_billed(self):
        """Check if this trip is associated with a creditor bill"""
        if hasattr(self, 'annotated_is_creditor_billed'):
            return self.annotated_is_creditor_billed
        return bool(self.creditor_bill)

    @property
    def associated_bill(self):
        """Returns the customer bill associated with this trip"""
        if not self.pk or not self.is_billed:
            return None
            
        if hasattr(self, '_prefetched_objects_cache') and 'bills' in self._prefetched_objects_cache:
            for b in self.bills.all():
                if (b.customer_bill_id is None and 
                    getattr(getattr(b, 'category', None), 'name', None) != 'Lorry Hire' and
                    (b.party_id == self.party_id or getattr(getattr(b, 'party', None), 'party_type', None) != 'Creditor')):
                    return b
            return self.bills.all()[0] if self.bills.all() else None

        if not hasattr(self, '_associated_bill_cache'):
            from django.db.models import Q
            self._associated_bill_cache = self.bills.filter(
                customer_bill__isnull=True
            ).exclude(category__name='Lorry Hire').filter(
                Q(party=self.party) | ~Q(party__party_type='Creditor')
            ).first() or self.bills.first()
        return self._associated_bill_cache

    @property
    def creditor_bill(self):
        """Returns the creditor bill associated with this trip (if attached vehicle)"""
        if not self.pk:
            return None
            
        if hasattr(self, '_prefetched_objects_cache') and 'bills' in self._prefetched_objects_cache:
            for b in self.bills.all():
                if (b.customer_bill_id is not None or 
                    getattr(getattr(b, 'category', None), 'name', None) == 'Lorry Hire' or
                    getattr(getattr(b, 'party', None), 'party_type', None) == 'Creditor'):
                    return b
            return None

        if not hasattr(self, '_creditor_bill_cache'):
            from django.db.models import Q
            self._creditor_bill_cache = self.bills.filter(
                Q(customer_bill__isnull=False) | Q(category__name='Lorry Hire') | Q(party__party_type='Creditor')
            ).first()
        return self._creditor_bill_cache

    @property
    def revenue(self):
        """Returns revenue, prioritizing cached value unless requested otherwise"""
        if getattr(self, '_bypass_cache', False):
            return self._calculate_revenue()
        if self.revenue_cached:
            return self.revenue_cached
        if hasattr(self, 'annotated_revenue'):
            return self.annotated_revenue
        return self._calculate_revenue()

    def _calculate_revenue(self):
        """Core logic for revenue calculation"""
        if self.revenue_type == self.REVENUE_FIXED:
            return self.rate_per_ton or 0
        if self.weight and self.rate_per_ton:
            return (Decimal(str(self.weight)) * Decimal(str(self.rate_per_ton))).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP
            )
        return 0

    @property
    def vendor_rate(self):
        """Returns the rate per ton for vendor hire, calculated from vendor_hire_amount or rate_per_ton"""
        if self.weight and self.weight > 0 and self.vendor_hire_amount:
            return (Decimal(str(self.vendor_hire_amount)) / Decimal(str(self.weight))).quantize(Decimal('0.01'))
        return self.rate_per_ton or Decimal('0.00')

    @property
    def gst_amount(self):
        """Returns GST amount, prioritizing cached value"""
        if getattr(self, '_bypass_cache', False):
            return self._calculate_gst_amount()
        if self.gst_amount_cached:
            return self.gst_amount_cached
        if hasattr(self, 'annotated_gst_amount'):
            return self.annotated_gst_amount
        return self._calculate_gst_amount()

    def _calculate_gst_amount(self):
        """Core logic for GST calculation"""
        from decimal import Decimal, ROUND_HALF_UP
        rev = self.revenue # This will use _bypass_cache if set on self
        
        # 1. Use Bill Rate if available
        bill = self.associated_bill
        if bill:
            if bill.gst_rate:
                return rev * (Decimal(bill.gst_rate) / Decimal(100))
            return Decimal('0')
        
        # 2. If unbilled, check GST type
        if self.gst_type in ['GST', 'IGST']:
            return rev * (Decimal('18') / Decimal('100'))
            
        return Decimal('0')

    @property
    def total_revenue(self):
        """Returns total revenue, prioritizing cached value"""
        if getattr(self, '_bypass_cache', False):
            return self.revenue + self.gst_amount
        if self.total_revenue_cached is not None:
            return self.total_revenue_cached
        if hasattr(self, 'annotated_total_revenue'):
            return self.annotated_total_revenue
        return self.revenue + self.gst_amount

    @property
    def amount_received(self):
        """Returns amount received, prioritizing cached value"""
        if getattr(self, '_bypass_cache', False):
            return self.calculate_amount_received()
        if self.amount_received_cached is not None:
            return self.amount_received_cached
        if hasattr(self, 'annotated_received'):
            return self.annotated_received
        return self.calculate_amount_received()

    @property
    def payment_status(self):
        """Returns payment status, prioritizing cached value"""
        if getattr(self, '_bypass_cache', False):
            return self._calculate_payment_status()
        if self.payment_status_cached:
            return self.payment_status_cached
        if hasattr(self, 'annotated_status'):
            return self.annotated_status
        return self._calculate_payment_status()

    def _calculate_payment_status(self):
        """Core logic for payment status"""
        received = self.amount_received
        total_rev = self.total_revenue
        if total_rev <= 0: return self.PAYMENT_STATUS_UNPAID
        if received >= total_rev: return self.PAYMENT_STATUS_PAID
        elif received > 0: return self.PAYMENT_STATUS_PARTIAL
        return self.PAYMENT_STATUS_UNPAID

    @property
    def outstanding_balance(self):
        """Returns outstanding balance, prioritizing cached value"""
        if getattr(self, '_bypass_cache', False):
            return self.total_revenue - self.amount_received
        if self.outstanding_balance_cached is not None:
            return self.outstanding_balance_cached
        if hasattr(self, 'annotated_outstanding'):
            return self.annotated_outstanding
        return self.total_revenue - self.amount_received

    @property
    def voucher(self):
        """
        Returns the primary FinancialVoucher for this trip (accrual voucher,
        associated bill voucher, payment voucher, or allocation voucher).
        """
        if not self.pk:
            return None

        # Check in-memory prefetched records first
        if hasattr(self, '_prefetched_objects_cache') and 'financial_records' in self._prefetched_objects_cache:
            for rec in self.financial_records.all():
                if rec.record_type == 'Invoice' and getattr(rec, 'voucher', None):
                    return rec.voucher
            for rec in self.financial_records.all():
                if getattr(rec, 'voucher', None):
                    return rec.voucher

        if hasattr(self, '_prefetched_objects_cache') and 'payment_allocations' in self._prefetched_objects_cache:
            for alloc in self.payment_allocations.all():
                fr = getattr(alloc, 'financial_record', None)
                if fr and getattr(fr, 'voucher', None):
                    return fr.voucher

        from ledger.models import FinancialRecord
        # 1. Primary revenue accrual voucher (including soft-deleted if billed)
        accrual_rec = FinancialRecord.all_objects.filter(
            associated_trip=self,
            record_type=FinancialRecord.RECORD_TYPE_INVOICE
        ).select_related('voucher').first()
        if accrual_rec and accrual_rec.voucher:
            return accrual_rec.voucher

        # 2. Any direct financial record linked to this trip
        direct_rec = FinancialRecord.all_objects.filter(
            associated_trip=self,
            voucher__isnull=False
        ).select_related('voucher').first()
        if direct_rec and direct_rec.voucher:
            return direct_rec.voucher

        # 3. Any payment allocation linked to this trip
        alloc = self.payment_allocations.select_related('financial_record__voucher').first()
        if alloc and alloc.financial_record and alloc.financial_record.voucher:
            return alloc.financial_record.voucher

        # 4. Associated bill's voucher
        bill = self.associated_bill
        if bill:
            bill_rec = FinancialRecord.all_objects.filter(
                associated_bill=bill,
                voucher__isnull=False
            ).select_related('voucher').first()
            if bill_rec and bill_rec.voucher:
                return bill_rec.voucher

        return None

    @property
    def voucher_number(self):
        """Returns the voucher reference number for this trip, if available."""
        v = self.voucher
        return v.voucher_number if v else None

    @property
    def reference_number(self):
        """Alias for voucher_number."""
        return self.voucher_number

    def get_next_trip(self):
        """
        Returns the subsequent trip for the same vehicle (if any),
        ordered chronologically by trip date and ID.
        """
        if not self.vehicle_id:
            return None
        return Trip.objects.filter(
            vehicle_id=self.vehicle_id
        ).filter(
            models.Q(date__gt=self.date) | models.Q(date=self.date, id__gt=self.id)
        ).order_by('date', 'id').first()

    def get_toll_entries(self, next_trip=_UNSET, prev_trip=_UNSET):
        """
        Returns TollEntry records incurred during this trip's operational window.
        A trip begins on trip.date and runs until the next trip for this vehicle starts.
        - Only Owned fleet vehicles receive window-based toll attribution.
        - Same-day multiple trips partition unlinked tolls deterministically without double-counting
          (the first trip on a given date owns that date's unlinked tolls; subsequent same-day
          trips own strictly subsequent days up to the next trip date).
        - Platform / service fees are excluded from trip toll expenses.
        - Tolls explicitly associated with another trip are excluded from the window.
        """
        from fleet.models import Vehicle
        from ledger.models import TollEntry

        explicit_q = models.Q(associated_trip=self, entry_type=TollEntry.ENTRY_TYPE_TOLL)

        if not self.vehicle_id or getattr(self.vehicle, 'ownership', None) != Vehicle.OWNERSHIP_OWNED:
            return TollEntry.objects.filter(explicit_q).select_related('toll_account').order_by('date', 'time', 'created_at')

        if next_trip is _UNSET:
            next_trip = self.get_next_trip()

        if prev_trip is _UNSET:
            has_prev_same_day = Trip.objects.filter(
                vehicle_id=self.vehicle_id,
                date=self.date,
                id__lt=self.id,
            ).exists()
        else:
            has_prev_same_day = bool(prev_trip and prev_trip.date == self.date)

        base_window_q = models.Q(
            vehicle_id=self.vehicle_id,
            associated_trip__isnull=True,
            entry_type=TollEntry.ENTRY_TYPE_TOLL,
        )

        if has_prev_same_day:
            if next_trip and next_trip.date == self.date:
                # Middle trip in a same-day sequence: only explicit associated_trip tolls
                return TollEntry.objects.filter(explicit_q).select_related('toll_account').order_by('date', 'time', 'created_at')
            elif next_trip:
                window_q = base_window_q & models.Q(date__gt=self.date, date__lt=next_trip.date)
            else:
                window_q = base_window_q & models.Q(date__gt=self.date)
        else:
            if next_trip:
                if next_trip.date > self.date:
                    window_q = base_window_q & models.Q(date__gte=self.date, date__lt=next_trip.date)
                else:
                    window_q = base_window_q & models.Q(date=self.date)
            else:
                window_q = base_window_q & models.Q(date__gte=self.date)

        return TollEntry.objects.filter(
            window_q | explicit_q
        ).distinct().select_related('toll_account').order_by('date', 'time', 'created_at')

    @property
    def total_toll_expense(self):
        """
        Returns the total toll expense incurred during this trip's operational window.
        """
        from django.db.models import Sum
        val = self.get_toll_entries().aggregate(total=Sum('amount'))['total']
        return val or Decimal('0.00')

    @property
    def effective_company_account(self):
        """
        Resolves the firm/company account for this trip:
        explicitly assigned trip.company_account first, falling back to vehicle.company_account.
        """
        if self.company_account_id:
            return self.company_account
        if self.vehicle_id and getattr(self.vehicle, 'company_account_id', None):
            return self.vehicle.company_account
        return None

    @property
    def active_lorry_receipt(self):
        """Returns the active LorryReceipt slip generated for this trip, if any."""
        if not self.pk:
            return None
        if hasattr(self, '_prefetched_objects_cache') and 'lorry_receipts' in self._prefetched_objects_cache:
            active = [lr for lr in self.lorry_receipts.all() if lr.status == 'active']
            if active:
                active.sort(key=lambda x: x.created_at, reverse=True)
                return active[0]
            return None
        return self.lorry_receipts.filter(status='active').order_by('-created_at').first()

    @property
    def is_other_transporter_lr(self):
        """Returns True if this trip runs on another transporter's LR receipt."""
        return self.lr_source == self.LR_SOURCE_OTHER

    @property
    def net_trip_profit(self):
        """
        Net trip profit = Total Revenue - Toll Expense - (Vendor Hire Amount if attached)
        """
        hire = self.vendor_hire_amount or Decimal('0.00')
        return self.total_revenue - self.total_toll_expense - hire
