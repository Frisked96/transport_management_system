"""
Vehicle model for Fleet application
"""
import re
from django.db import models
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.contrib.auth.models import User


def normalize_registration_plate(plate):
    """Return alphanumeric-only uppercase representation of a registration plate."""
    return re.sub(r'[^A-Z0-9]', '', (plate or '').strip().upper())


def format_registration_plate(plate):
    """Trim, collapse extra internal spaces, and uppercase a registration plate."""
    return ' '.join((plate or '').strip().upper().split())


class Vehicle(models.Model):
    """
    Vehicle model for fleet management
    """
    
    # Status choices
    STATUS_ACTIVE = 'Active'
    STATUS_MAINTENANCE = 'Maintenance'
    STATUS_RETIRED = 'Retired'
    
    STATUS_CHOICES = [
        (STATUS_ACTIVE, 'Active'),
        (STATUS_MAINTENANCE, 'Maintenance'),
        (STATUS_RETIRED, 'Retired'),
    ]

    # Ownership choices
    OWNERSHIP_OWNED = 'Owned'
    OWNERSHIP_ATTACHED = 'Attached'
    
    OWNERSHIP_CHOICES = [
        (OWNERSHIP_OWNED, 'Owned (Company Fleet)'),
        (OWNERSHIP_ATTACHED, 'Attached (Market Vehicle)'),
    ]
    
    # Vehicle registration plate (unique)
    registration_plate = models.CharField(
        max_length=20,
        unique=True,
        verbose_name='Registration Plate'
    )
    registration_plate_normalized = models.CharField(
        max_length=20,
        unique=True,
        editable=False,
        db_index=True,
        default='',
        verbose_name='Normalized Registration Plate'
    )
    
    # Make and model
    make_model = models.CharField(
        max_length=200,
        verbose_name='Make & Model'
    )
    
    # Chassis and Engine numbers
    chassis_number = models.CharField(
        max_length=50,
        blank=True,
        null=True,
        verbose_name='Chassis Number'
    )
    
    engine_number = models.CharField(
        max_length=50,
        blank=True,
        null=True,
        verbose_name='Engine Number'
    )
    
    # Purchase date
    purchase_date = models.DateField(
        null=True,
        blank=True,
        verbose_name='Purchase Date'
    )
    
    current_odometer = models.PositiveIntegerField(
        default=0,
        verbose_name='Current Odometer (km)'
    )

    # Status with choices
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_ACTIVE,
        verbose_name='Vehicle Status'
    )
    
    ownership = models.CharField(
        max_length=20,
        choices=OWNERSHIP_CHOICES,
        default=OWNERSHIP_OWNED,
        verbose_name='Ownership Type'
    )
    
    vendor = models.ForeignKey(
        'ledger.Party',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='attached_vehicles',
        verbose_name='Vendor / Owner',
        help_text='Required if Ownership Type is Attached'
    )

    company_account = models.ForeignKey(
        'ledger.CompanyAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='vehicles',
        verbose_name='Company Account',
        help_text='Company account / firm that owns this vehicle'
    )
    
    # Audit fields
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_vehicles',
        verbose_name='Created By'
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        null=True,
        blank=True,
        verbose_name='Created At'
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        null=True,
        blank=True,
        verbose_name='Updated At'
    )
    
    # Deletion flag to prevent signals from trying to update a deleted object
    _is_being_deleted = False

    class Meta:
        verbose_name = 'Vehicle'
        verbose_name_plural = 'Vehicles'
        ordering = ['-registration_plate'] # Or -id/created_at if you want newest added. Registration plate descending might put newer ones on top if they follow a pattern. Let's use -id.
    
    def clean(self):
        super().clean()
        self.registration_plate = format_registration_plate(self.registration_plate)
        norm = normalize_registration_plate(self.registration_plate)
        if not norm:
            raise ValidationError({'registration_plate': 'Please enter a valid vehicle registration number.'})
        self.registration_plate_normalized = norm
        existing = Vehicle.objects.filter(registration_plate_normalized=norm).exclude(pk=self.pk).first()
        if existing:
            raise ValidationError({
                'registration_plate': f"A vehicle with registration number '{existing.registration_plate}' already exists."
            })

    def save(self, *args, **kwargs):
        self.registration_plate = format_registration_plate(self.registration_plate)
        self.registration_plate_normalized = normalize_registration_plate(self.registration_plate)
        if not self.registration_plate_normalized:
            raise ValidationError({'registration_plate': 'Please enter a valid vehicle registration number.'})

        existing = Vehicle.objects.filter(
            registration_plate_normalized=self.registration_plate_normalized
        ).exclude(pk=self.pk).first()
        if existing:
            raise ValidationError({
                'registration_plate': f"A vehicle with registration number '{existing.registration_plate}' already exists."
            })

        if self.ownership == self.OWNERSHIP_ATTACHED:
            self.company_account = None
        elif self.ownership == self.OWNERSHIP_OWNED:
            self.vendor = None

        old_company_account_id = None
        if self.pk:
            old_inst = Vehicle.objects.filter(pk=self.pk).values('company_account_id').first()
            if old_inst:
                old_company_account_id = old_inst['company_account_id']

        super().save(*args, **kwargs)

        if old_company_account_id is not None and old_company_account_id != self.company_account_id:
            from django.db.models import Q
            from ledger.models import FinancialRecord, CompanyAccount
            from ledger.services import BalanceService
            records = FinancialRecord.objects.filter(
                associated_document_renewal__document__vehicle=self
            ).filter(
                Q(associated_document_renewal__company_account__isnull=True) |
                Q(associated_document_renewal__company_account_id=old_company_account_id)
            )
            if self.company_account:
                records.update(account=self.company_account)
                BalanceService.refresh_account_balance(self.company_account)
            else:
                records.delete()
            if old_company_account_id:
                old_account = CompanyAccount.objects.filter(pk=old_company_account_id).first()
                if old_account:
                    BalanceService.refresh_account_balance(old_account)

    def delete(self, *args, **kwargs):
        self._is_being_deleted = True
        self.documents.filter(is_base_document=True).update(is_base_document=False)
        super().delete(*args, **kwargs)

    def __str__(self):
        return f"{self.registration_plate} - {self.make_model}"
    
    @property
    def is_available(self):
        """Check if vehicle is available for assignment"""
        return self.status == self.STATUS_ACTIVE
    
    @property
    def is_attached(self):
        """Check if vehicle is an attached/market vehicle"""
        return self.ownership == self.OWNERSHIP_ATTACHED
    
    @property
    def owner_name(self):
        """Returns the name of the entity that owns this vehicle (vendor or company account)."""
        if self.vendor:
            return self.vendor.name
        if self.company_account:
            return self.company_account.name
        return self.ownership or "N/A"
    
    @property
    def chassie_number(self):
        """Alias for chassis_number"""
        return self.chassis_number
    
    @chassie_number.setter
    def chassie_number(self, value):
        self.chassis_number = value
    
    @property
    def last_maintenance(self):
        """Get the last completed maintenance record"""
        return self.maintenance_records.filter(is_completed=True).order_by('-completion_date', '-id').first()
    
    @property
    def next_due_maintenance(self):
        """Get the next due maintenance date from pending records"""
        next_record = self.maintenance_records.filter(
            is_completed=False
        ).order_by('expiry_date').first()
        if next_record:
            return next_record.expiry_date
        return None
    
    @property
    def total_maintenance_cost(self):
        """Calculate total maintenance cost from completed records"""
        return self.maintenance_records.filter(
            is_completed=True
        ).aggregate(
            total=models.Sum('cost')
        )['total'] or 0

    @property
    def base_documents(self):
        """Returns all 8 base compliance documents for this vehicle, creating them if missing"""
        from documents.models import Document
        Document.ensure_base_documents(self)
        return self.documents.filter(is_base_document=True).order_by('id')

    @property
    def custom_documents(self):
        """Returns all non-base (custom) documents for this vehicle"""
        return self.documents.filter(is_base_document=False).order_by('document_name')

    @property
    def total_compliance_expenses(self):
        """Calculate total cost of all document renewals and expenses for this vehicle"""
        from documents.models import DocumentRenewal
        total = DocumentRenewal.objects.filter(document__vehicle=self).aggregate(
            total=models.Sum('cost')
        )['total']
        return total or 0

    @property
    def tyre_layout(self):
        """Constructs and returns the 18+1 tyre layout mapping for this vehicle"""
        from fleet.services import get_vehicle_tyre_layout
        return get_vehicle_tyre_layout(self)


@receiver(post_save, sender=Vehicle)
def create_vehicle_base_documents(sender, instance, created, **kwargs):
    if created:
        from documents.models import Document
        Document.ensure_base_documents(instance)
