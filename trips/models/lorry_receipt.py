"""
Lorry Receipt (LR Slip) and permanent LRNumberRegistry models for Trips application.
"""
from django.db import models, transaction
from django.db.models import Q
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError


class LorryReceipt(models.Model):
    """
    Persistent snapshot document representing a Lorry Receipt (Consignment Note / LR Slip)
    generated from a Trip under a specific CompanyAccount.
    """
    STATUS_ACTIVE = 'active'
    STATUS_CANCELLED = 'cancelled'
    STATUS_CHOICES = [
        (STATUS_ACTIVE, 'Active'),
        (STATUS_CANCELLED, 'Cancelled'),
    ]

    BILLED_CONSIGNOR = 'consignor'
    BILLED_CONSIGNEE = 'consignee'
    BILLED_TO_CHOICES = [
        (BILLED_CONSIGNOR, 'Consignor'),
        (BILLED_CONSIGNEE, 'Consignee'),
    ]

    FREIGHT_TBB = 'to_be_billed'
    FREIGHT_TO_PAY = 'to_pay'
    FREIGHT_PAID = 'paid'
    FREIGHT_BASIS_CHOICES = [
        (FREIGHT_TBB, 'To Be Billed (TBB)'),
        (FREIGHT_TO_PAY, 'To Pay'),
        (FREIGHT_PAID, 'Paid'),
    ]

    GST_TYPE_GST = 'GST'
    GST_TYPE_IGST = 'IGST'
    GST_TYPE_NONE = 'NONE'
    GST_TYPE_CHOICES = [
        (GST_TYPE_GST, 'GST (18%)'),
        (GST_TYPE_IGST, 'IGST (18%)'),
        (GST_TYPE_NONE, 'Non-GST'),
    ]

    # Core Relationships
    trip = models.ForeignKey(
        'trips.Trip',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='lorry_receipts',
        verbose_name='Source Trip'
    )
    company_account = models.ForeignKey(
        'ledger.CompanyAccount',
        on_delete=models.PROTECT,
        related_name='lorry_receipts',
        verbose_name='Company Account (Issuer)'
    )
    vehicle = models.ForeignKey(
        'fleet.Vehicle',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='lorry_receipts',
        verbose_name='Vehicle'
    )
    driver = models.ForeignKey(
        'drivers.Driver',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='lorry_receipts',
        verbose_name='Driver'
    )

    # Numbering & Lifecycle
    lr_number = models.CharField(
        max_length=100,
        db_index=True,
        verbose_name='LR Number'
    )
    lr_number_normalized = models.CharField(
        max_length=100,
        editable=False,
        db_index=True
    )
    lr_seq_no = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name='LR Sequence Number'
    )
    is_manual_number = models.BooleanField(
        default=False,
        verbose_name='Manual LR Number'
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_ACTIVE,
        db_index=True,
        verbose_name='Status'
    )

    # Mandatory Operational Snapshot Fields
    trip_date = models.DateField(verbose_name='Trip Date', db_index=True)
    vehicle_number = models.CharField(max_length=30, verbose_name='Vehicle Number')

    # Issuer Firm Snapshot (historical integrity)
    issuer_name = models.CharField(max_length=200, blank=True, verbose_name='Firm Name (Snapshot)')
    issuer_address = models.TextField(blank=True, verbose_name='Firm Address (Snapshot)')
    issuer_phone = models.CharField(max_length=20, blank=True, verbose_name='Firm Phone (Snapshot)')
    issuer_gstin = models.CharField(max_length=20, blank=True, verbose_name='Firm GSTIN (Snapshot)')
    issuer_pan = models.CharField(max_length=20, blank=True, verbose_name='Firm PAN (Snapshot)')
    issuer_authorized_signatory = models.CharField(
        max_length=200,
        blank=True,
        verbose_name='Authorized Signatory (Snapshot)'
    )
    issuer_terms_and_conditions = models.TextField(
        blank=True,
        default='',
        verbose_name='LR Terms & Conditions (Snapshot)'
    )

    # Consignor, Consignee & Billed Party
    billed_to = models.CharField(
        max_length=15,
        choices=BILLED_TO_CHOICES,
        default=BILLED_CONSIGNOR,
        verbose_name='Bill To'
    )
    billed_party = models.ForeignKey(
        'ledger.Party',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='billed_lorry_receipts',
        verbose_name='Billed Party'
    )

    consignor_party = models.ForeignKey(
        'ledger.Party',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='consignor_lorry_receipts',
        verbose_name='Consignor (Party)'
    )
    consignor_is_manual = models.BooleanField(default=False, verbose_name='Manual Consignor')
    consignor_name = models.CharField(max_length=200, blank=True, verbose_name='Consignor Name')
    consignor_address = models.TextField(blank=True, verbose_name='Consignor Address')
    consignor_gstin = models.CharField(max_length=20, blank=True, verbose_name='Consignor GSTIN')

    consignee_party = models.ForeignKey(
        'ledger.Party',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='consignee_lorry_receipts',
        verbose_name='Consignee (Party)'
    )
    consignee_is_manual = models.BooleanField(default=False, verbose_name='Manual Consignee')
    consignee_name = models.CharField(max_length=200, blank=True, verbose_name='Consignee Name')
    consignee_address = models.TextField(blank=True, verbose_name='Consignee Address')
    consignee_gstin = models.CharField(max_length=20, blank=True, verbose_name='Consignee GSTIN')

    # Route & Transport Details
    from_location = models.CharField(max_length=300, blank=True, verbose_name='From')
    to_location = models.CharField(max_length=300, blank=True, verbose_name='To')
    driver_name = models.CharField(max_length=200, blank=True, verbose_name='Driver Name')
    driver_phone = models.CharField(max_length=30, blank=True, verbose_name='Driver Phone')

    # Cargo & Preliminary Freight Details
    material_description = models.CharField(max_length=300, blank=True, verbose_name='Material / Goods Description')
    packages_count = models.CharField(max_length=100, blank=True, verbose_name='Packages / Units')
    weight = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name='Weight (MT)'
    )
    rate = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name='Rate (₹)'
    )
    gst_type = models.CharField(
        max_length=10,
        choices=GST_TYPE_CHOICES,
        blank=True,
        default='',
        verbose_name='GST Applicable'
    )
    freight_basis = models.CharField(
        max_length=20,
        choices=FREIGHT_BASIS_CHOICES,
        default=FREIGHT_TBB,
        verbose_name='Freight Payment Mode'
    )
    freight_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name='Freight Amount (₹)'
    )
    show_freight_on_slip = models.BooleanField(
        default=False,
        verbose_name='Show Freight Amount on Print'
    )
    eway_bill_no = models.CharField(max_length=100, blank=True, verbose_name='E-Way Bill No')
    remarks = models.TextField(blank=True, verbose_name='Remarks')

    # Extensibility payload for future iterations
    extra_data = models.JSONField(default=dict, blank=True, verbose_name='Extra Data')

    # Audit & Cancellation
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_lorry_receipts',
        verbose_name='Created By'
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Created At')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Updated At')
    cancelled_at = models.DateTimeField(null=True, blank=True, verbose_name='Cancelled At')
    cancelled_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='cancelled_lorry_receipts',
        verbose_name='Cancelled By'
    )
    cancellation_reason = models.CharField(max_length=300, blank=True, verbose_name='Cancellation Reason')

    class Meta:
        verbose_name = 'Lorry Receipt'
        verbose_name_plural = 'Lorry Receipts'
        ordering = ['-trip_date', '-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['company_account', 'lr_number_normalized'],
                name='uniq_lr_account_number'
            ),
            models.UniqueConstraint(
                fields=['company_account', 'lr_seq_no'],
                condition=Q(lr_seq_no__isnull=False),
                name='uniq_lr_account_seq'
            ),
        ]
        indexes = [
            models.Index(fields=['company_account', 'trip_date']),
            models.Index(fields=['status', 'trip_date']),
        ]

    def __str__(self):
        return f"LR {self.lr_number} ({self.vehicle_number})"

    @property
    def is_cancelled(self):
        return self.status == self.STATUS_CANCELLED

    @property
    def share_token(self):
        """Cryptographically signed token for public on-demand sharing."""
        from django.core import signing
        return signing.dumps(self.pk, salt='lr-share')

    @property
    def effective_pan(self):
        """Return snapshotted issuer PAN, falling back to CompanyAccount PAN."""
        if self.issuer_pan:
            return self.issuer_pan
        if self.company_account_id:
            return self.company_account.pan or ''
        return ''

    @property
    def effective_terms_and_conditions(self):
        """Return snapshotted T&C, falling back to CompanyAccount T&C if empty."""
        if self.issuer_terms_and_conditions and self.issuer_terms_and_conditions.strip():
            return self.issuer_terms_and_conditions.strip()
        if self.company_account_id and self.company_account.lr_terms_and_conditions:
            return self.company_account.lr_terms_and_conditions.strip()
        return ''

    @property
    def effective_rate(self):
        """Return snapshotted rate, falling back to linked Trip rate_per_ton."""
        if self.rate is not None:
            return self.rate
        if self.trip_id:
            return self.trip.rate_per_ton
        return None

    @property
    def effective_gst_type(self):
        """Return snapshotted GST type, falling back to linked Trip gst_type."""
        if self.gst_type:
            return self.gst_type
        if self.trip_id:
            return self.trip.gst_type or self.GST_TYPE_NONE
        return self.GST_TYPE_NONE

    @property
    def has_gst(self):
        return self.effective_gst_type in (self.GST_TYPE_GST, self.GST_TYPE_IGST)

    @property
    def gst_display_label(self):
        gt = self.effective_gst_type
        if gt == self.GST_TYPE_GST:
            return 'Yes (GST 18%)'
        if gt == self.GST_TYPE_IGST:
            return 'Yes (IGST 18%)'
        return 'No (Non-GST)'

    def _populate_firm_snapshot(self):
        """Snapshot issuer details from company_account if not already populated."""
        if not self.company_account_id:
            return
        acc = self.company_account
        if not self.issuer_name:
            self.issuer_name = acc.name
        if not self.issuer_address:
            self.issuer_address = acc.address
        if not self.issuer_phone:
            self.issuer_phone = acc.phone_number
        if not self.issuer_gstin:
            self.issuer_gstin = acc.gstin
        if not self.issuer_pan:
            self.issuer_pan = acc.pan
        if not self.issuer_authorized_signatory:
            self.issuer_authorized_signatory = acc.authorized_signatory
        if not self.issuer_terms_and_conditions:
            self.issuer_terms_and_conditions = acc.lr_terms_and_conditions or ''

    def _sync_party_snapshots(self):
        """Resolve billed_party and fill party snapshot fields when Party objects are linked."""
        if self.consignor_party_id and not self.consignor_is_manual:
            if not self.consignor_name:
                self.consignor_name = self.consignor_party.name
            if not self.consignor_address:
                self.consignor_address = self.consignor_party.address
            if not self.consignor_gstin:
                self.consignor_gstin = self.consignor_party.gstin

        if self.consignee_party_id and not self.consignee_is_manual:
            if not self.consignee_name:
                self.consignee_name = self.consignee_party.name
            if not self.consignee_address:
                self.consignee_address = self.consignee_party.address
            if not self.consignee_gstin:
                self.consignee_gstin = self.consignee_party.gstin

        if self.billed_to == self.BILLED_CONSIGNOR:
            self.billed_party = self.consignor_party
        elif self.billed_to == self.BILLED_CONSIGNEE:
            self.billed_party = self.consignee_party
        else:
            self.billed_party = None

    def clean(self):
        super().clean()
        errors = {}

        if not self.company_account_id:
            errors['company_account'] = 'Company Account is required.'

        if not self.trip_date:
            errors['trip_date'] = 'Trip date is mandatory for generating an LR slip.'

        self.vehicle_number = (self.vehicle_number or '').strip()
        if not self.vehicle_number:
            errors['vehicle_number'] = 'Vehicle number is mandatory for generating an LR slip.'

        self.lr_number = (self.lr_number or '').strip()
        if not self.lr_number:
            errors['lr_number'] = 'LR number cannot be empty.'
        else:
            self.lr_number_normalized = self.lr_number.upper()

        if self.billed_to not in (self.BILLED_CONSIGNOR, self.BILLED_CONSIGNEE):
            errors['billed_to'] = 'Billed party must be either Consignor or Consignee.'
        elif self.billed_to == self.BILLED_CONSIGNOR:
            if self.consignor_is_manual or not self.consignor_party_id:
                errors['consignor_party'] = 'Consignor must be selected from the Party list when billing the Consignor.'
        elif self.billed_to == self.BILLED_CONSIGNEE:
            if self.consignee_is_manual or not self.consignee_party_id:
                errors['consignee_party'] = 'Consignee must be selected from the Party list when billing the Consignee.'

        if self.consignor_is_manual and not (self.consignor_name or '').strip():
            errors['consignor_name'] = 'Please enter the manual Consignor name.'
        if self.consignee_is_manual and not (self.consignee_name or '').strip():
            errors['consignee_name'] = 'Please enter the manual Consignee name.'

        if self.pk:
            old = LorryReceipt.objects.filter(pk=self.pk).values(
                'company_account_id', 'lr_number_normalized', 'lr_seq_no'
            ).first()
            if old:
                if old['company_account_id'] != self.company_account_id:
                    errors['company_account'] = 'Company Account cannot be changed after LR creation.'
                if old['lr_number_normalized'] != self.lr_number_normalized or old['lr_seq_no'] != self.lr_seq_no:
                    errors['lr_number'] = 'LR number is permanent and cannot be modified once issued.'

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        is_new = self._state.adding

        self.lr_number = (self.lr_number or '').strip()
        self.lr_number_normalized = self.lr_number.upper()
        self.vehicle_number = (self.vehicle_number or '').strip()
        self.consignor_name = (self.consignor_name or '').strip()
        self.consignee_name = (self.consignee_name or '').strip()

        if not self.company_account_id:
            raise ValidationError('Company Account is required for Lorry Receipt.')
        if not self.trip_date:
            raise ValidationError('Trip date is mandatory for Lorry Receipt.')
        if not self.vehicle_number:
            raise ValidationError('Vehicle number is mandatory for Lorry Receipt.')
        if not self.lr_number:
            raise ValidationError('LR number is required for Lorry Receipt.')

        self._populate_firm_snapshot()
        self._sync_party_snapshots()

        if self.billed_to == self.BILLED_CONSIGNOR and (self.consignor_is_manual or not self.consignor_party_id):
            raise ValidationError('Consignor must be selected from Party list when billing Consignor.')
        if self.billed_to == self.BILLED_CONSIGNEE and (self.consignee_is_manual or not self.consignee_party_id):
            raise ValidationError('Consignee must be selected from Party list when billing Consignee.')

        if not is_new:
            old = LorryReceipt.objects.filter(pk=self.pk).values(
                'company_account_id', 'lr_number_normalized', 'lr_seq_no'
            ).first()
            if old:
                if old['company_account_id'] != self.company_account_id:
                    raise ValidationError('Company Account cannot be changed after LR creation.')
                if old['lr_number_normalized'] != self.lr_number_normalized or old['lr_seq_no'] != self.lr_seq_no:
                    raise ValidationError('LR number cannot be modified once issued.')
            super().save(*args, **kwargs)
            return

        with transaction.atomic():
            super().save(*args, **kwargs)
            # Permanently claim this LR number & sequence in the append-only registry
            # so it can NEVER repeat even if this LorryReceipt is cancelled or deleted.
            LRNumberRegistry.objects.create(
                company_account=self.company_account,
                lorry_receipt=self,
                lr_number=self.lr_number,
                lr_number_normalized=self.lr_number_normalized,
                lr_seq_no=self.lr_seq_no,
                is_manual=self.is_manual_number,
            )


class LRNumberRegistry(models.Model):
    """
    Append-only registry of every LR number ever issued per CompanyAccount.
    Ensures non-repetition even after LorryReceipt cancellation/deletion or Trip deletion.
    """
    company_account = models.ForeignKey(
        'ledger.CompanyAccount',
        on_delete=models.CASCADE,
        related_name='lr_number_registry'
    )
    lorry_receipt = models.OneToOneField(
        'trips.LorryReceipt',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='registry_entry'
    )
    lr_number = models.CharField(max_length=100)
    lr_number_normalized = models.CharField(max_length=100)
    lr_seq_no = models.PositiveIntegerField(null=True, blank=True)
    is_manual = models.BooleanField(default=False)
    issued_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'LR Number Registry'
        verbose_name_plural = 'LR Number Registry'
        ordering = ['-issued_at']
        constraints = [
            models.UniqueConstraint(
                fields=['company_account', 'lr_number_normalized'],
                name='uniq_lr_reg_account_number'
            ),
            models.UniqueConstraint(
                fields=['company_account', 'lr_seq_no'],
                condition=Q(lr_seq_no__isnull=False),
                name='uniq_lr_reg_account_seq'
            ),
        ]

    def __str__(self):
        return f"{self.company_account} - {self.lr_number}"
