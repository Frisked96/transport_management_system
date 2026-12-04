"""
Business logic service for generating, numbering, updating, and cancelling
Lorry Receipt (LR) slips while strictly guaranteeing non-repeating numbers
per CompanyAccount and backward compatibility with Trip & Billing.
"""
import re
from django.db import IntegrityError, transaction
from django.core.exceptions import ValidationError
from django.utils import timezone


class LorryReceiptService:
    """
    Service layer for LorryReceipt lifecycle and concurrency-safe LR numbering.
    """

    @staticmethod
    def format_lr_number(company_account, seq_no, slip_date=None):
        """Format a numeric sequence into the firm's configured LR string."""
        dt = slip_date or timezone.localdate()
        year = dt.year
        prefix = (company_account.lr_prefix or "").replace("{YYYY}", str(year))
        suffix = (company_account.lr_suffix or "").replace("{YYYY}", str(year))
        padding = max(1, int(company_account.lr_padding or 1))
        return f"{prefix}{int(seq_no):0{padding}d}{suffix}"

    @staticmethod
    def parse_manual_lr_seq(company_account, raw_lr_number):
        """
        Extract integer sequence number if manual LR input is strictly numeric
        or matches the firm's configured prefix/suffix pattern.
        Returns positive int or None.
        """
        raw = (raw_lr_number or "").strip()
        if not raw:
            return None

        if raw.isdigit():
            val = int(raw)
            return val if val > 0 else None

        prefix_tpl = company_account.lr_prefix or ""
        suffix_tpl = company_account.lr_suffix or ""
        if prefix_tpl or suffix_tpl:
            year_token = "__YEAR_TOKEN__"
            prefix_re = re.escape(prefix_tpl.replace("{YYYY}", year_token)).replace(year_token, r"\d{4}")
            suffix_re = re.escape(suffix_tpl.replace("{YYYY}", year_token)).replace(year_token, r"\d{4}")
            pattern = rf"^{prefix_re}(\d+){suffix_re}$"
            match = re.match(pattern, raw, flags=re.IGNORECASE)
            if match:
                val = int(match.group(1))
                return val if val > 0 else None

        return None

    @classmethod
    def _find_next_available_sequence(cls, company_account, slip_date=None):
        """
        Find the next continuous unused sequence number and formatted string
        for the given CompanyAccount, skipping any numbers previously claimed manually.
        """
        from trips.models import LorryReceipt, LRNumberRegistry

        candidate = max(
            int(company_account.lr_last_number or 0) + 1,
            int(company_account.lr_sequence_start or 1),
        )

        used_seqs = set(
            LRNumberRegistry.objects.filter(
                company_account=company_account,
                lr_seq_no__gte=candidate,
            ).values_list('lr_seq_no', flat=True)
        ) | set(
            LorryReceipt.objects.filter(
                company_account=company_account,
                lr_seq_no__gte=candidate,
            ).values_list('lr_seq_no', flat=True)
        )

        used_nums = set(
            LRNumberRegistry.objects.filter(
                company_account=company_account
            ).values_list('lr_number_normalized', flat=True)
        ) | set(
            LorryReceipt.objects.filter(
                company_account=company_account
            ).values_list('lr_number_normalized', flat=True)
        )

        while True:
            formatted = cls.format_lr_number(company_account, candidate, slip_date=slip_date)
            if candidate not in used_seqs and formatted.strip().upper() not in used_nums:
                return candidate, formatted
            candidate += 1

    @classmethod
    def preview_next_lr_number(cls, company_account, slip_date=None):
        """Non-mutating preview of the next continuous LR number for UI/AJAX."""
        if not company_account:
            return {'seq_no': None, 'lr_number': ''}
        seq_no, formatted = cls._find_next_available_sequence(company_account, slip_date=slip_date)
        return {'seq_no': seq_no, 'lr_number': formatted}

    @staticmethod
    def _resolve_parties_and_snapshots(slip_data, fallback_party=None):
        """
        Validate Consignor / Consignee rules and compute snapshot fields + billed_party.
        Rules:
        - Only ONE of Consignor or Consignee can be billed (`billed_to`), defaulting to Consignor.
        - Whichever side is billed MUST be selected from the Party list (cannot be manual).
        - The non-billed side can be selected from Party list OR entered manually.
        """
        from trips.models import LorryReceipt

        billed_to = slip_data.get('billed_to') or LorryReceipt.BILLED_CONSIGNOR
        if billed_to not in (LorryReceipt.BILLED_CONSIGNOR, LorryReceipt.BILLED_CONSIGNEE):
            raise ValidationError({'billed_to': 'Billed party must be either Consignor or Consignee.'})

        consignor_party = slip_data.get('consignor_party')
        consignor_is_manual = bool(slip_data.get('consignor_is_manual', False))
        consignor_name = (slip_data.get('consignor_name') or '').strip()
        consignor_address = (slip_data.get('consignor_address') or '').strip()
        consignor_gstin = (slip_data.get('consignor_gstin') or '').strip()

        consignee_party = slip_data.get('consignee_party')
        consignee_is_manual = bool(slip_data.get('consignee_is_manual', False))
        consignee_name = (slip_data.get('consignee_name') or '').strip()
        consignee_address = (slip_data.get('consignee_address') or '').strip()
        consignee_gstin = (slip_data.get('consignee_gstin') or '').strip()

        # Default billed side to trip.party if neither party nor manual was explicitly provided
        if billed_to == LorryReceipt.BILLED_CONSIGNOR and not consignor_party and not consignor_is_manual and fallback_party:
            consignor_party = fallback_party
        elif billed_to == LorryReceipt.BILLED_CONSIGNEE and not consignee_party and not consignee_is_manual and fallback_party:
            consignee_party = fallback_party

        errors = {}
        if billed_to == LorryReceipt.BILLED_CONSIGNOR:
            if consignor_is_manual or not consignor_party:
                errors['consignor_party'] = 'Consignor must be selected from the Party list because Consignor is being billed.'
            if consignee_is_manual:
                consignee_party = None
                if not consignee_name:
                    errors['consignee_name'] = 'Please enter the manual Consignee name.'
            elif not consignee_party:
                errors['consignee_party'] = 'Select a Consignee from the Party list or choose manual entry.'
        else:
            if consignee_is_manual or not consignee_party:
                errors['consignee_party'] = 'Consignee must be selected from the Party list because Consignee is being billed.'
            if consignor_is_manual:
                consignor_party = None
                if not consignor_name:
                    errors['consignor_name'] = 'Please enter the manual Consignor name.'
            elif not consignor_party:
                errors['consignor_party'] = 'Select a Consignor from the Party list or choose manual entry.'

        if errors:
            raise ValidationError(errors)

        if consignor_party and not consignor_is_manual:
            consignor_name = consignor_party.name
            consignor_address = consignor_party.address
            consignor_gstin = consignor_party.gstin

        if consignee_party and not consignee_is_manual:
            consignee_name = consignee_party.name
            consignee_address = consignee_party.address
            consignee_gstin = consignee_party.gstin

        billed_party = consignor_party if billed_to == LorryReceipt.BILLED_CONSIGNOR else consignee_party

        return {
            'billed_to': billed_to,
            'billed_party': billed_party,
            'consignor_party': consignor_party,
            'consignor_is_manual': consignor_is_manual,
            'consignor_name': consignor_name,
            'consignor_address': consignor_address,
            'consignor_gstin': consignor_gstin,
            'consignee_party': consignee_party,
            'consignee_is_manual': consignee_is_manual,
            'consignee_name': consignee_name,
            'consignee_address': consignee_address,
            'consignee_gstin': consignee_gstin,
        }

    @staticmethod
    def _sync_trip_billed_party(trip, new_billed_party):
        """
        Sync Trip.party when the LR slip's billed party differs from Trip.party.
        Protects billed trips and trips with existing recorded payments.
        """
        if not trip or not new_billed_party or trip.party_id == new_billed_party.pk:
            return

        if trip.is_billed:
            raise ValidationError(
                f"Cannot change the billed party for Trip {trip.trip_number} because it is already included in an invoice. "
                "Delete the invoice first to reassign billing."
            )
        if (trip.amount_received or 0) > 0:
            raise ValidationError(
                f"Cannot change the billed party for Trip {trip.trip_number} because payments have already been recorded against it."
            )

        trip.party = new_billed_party
        trip.save()

    @staticmethod
    def _sync_trip_lr_no(trip, lr_number):
        """
        Sync Trip.lr_no and linked BillTrip.lr_no for backward compatibility
        without triggering unrelated financial/trip-number recalculations.
        """
        if not trip:
            return
        from trips.models import Trip
        from ledger.models import BillTrip

        Trip.objects.filter(pk=trip.pk).update(lr_no=lr_number)
        trip.lr_no = lr_number
        if lr_number:
            BillTrip.objects.filter(trip_id=trip.pk).update(lr_no=lr_number)

    @classmethod
    def create_from_trip(cls, trip, company_account, user=None, manual_lr_number=None, slip_data=None):
        """
        Generate and persist an LR Slip from a Trip inside an atomic lock on CompanyAccount.
        """
        from trips.models import Trip, LorryReceipt, LRNumberRegistry

        if not trip or not trip.pk:
            raise ValidationError("A saved Trip is required to generate an LR slip.")

        if not company_account or not company_account.pk:
            raise ValidationError({'company_account': 'Company Account is required to issue an LR slip.'})

        if trip.lr_source == Trip.LR_SOURCE_OTHER:
            raise ValidationError(
                "This trip is marked as Other Transporter's LR and cannot generate an internal LR slip. "
                "Switch the trip's LR Source to 'Own LR' if you want to issue your own LR slip."
            )

        if trip.active_lorry_receipt:
            raise ValidationError(
                f"Trip {trip.trip_number} already has an active LR Slip ({trip.active_lorry_receipt.lr_number})."
            )

        data = dict(slip_data or {})
        trip_date = trip.date
        if not trip_date:
            raise ValidationError({'trip_date': 'Trip date is mandatory for generating an LR slip.'})

        vehicle_number = (trip.vehicle.registration_plate if trip.vehicle_id else '').strip()
        if not vehicle_number:
            raise ValidationError({'vehicle_number': 'Vehicle number is mandatory for generating an LR slip.'})

        party_payload = cls._resolve_parties_and_snapshots(data, fallback_party=trip.party)

        driver_name = (data.get('driver_name') or '').strip()
        driver_phone = (data.get('driver_phone') or '').strip()
        if trip.driver_id:
            if not driver_name:
                driver_name = str(trip.driver)
            if not driver_phone:
                driver_phone = trip.driver.phone_number or ''

        from_location = (data.get('from_location') if data.get('from_location') is not None else trip.pickup_location) or ''
        to_location = (data.get('to_location') if data.get('to_location') is not None else trip.delivery_location) or ''
        weight = data['weight'] if 'weight' in data and data.get('weight') is not None else trip.weight
        rate = data['rate'] if 'rate' in data and data.get('rate') is not None else trip.rate_per_ton
        gst_type = data.get('gst_type') or trip.gst_type or LorryReceipt.GST_TYPE_NONE
        freight_amount = data.get('freight_amount')
        if freight_amount is None and data.get('use_trip_revenue', False):
            freight_amount = trip.revenue
        remarks = (data.get('remarks') if data.get('remarks') is not None else trip.notes) or ''

        with transaction.atomic():
            from ledger.models import CompanyAccount
            locked_account = CompanyAccount.objects.select_for_update().get(pk=company_account.pk)

            # Re-check active LR under lock
            if LorryReceipt.objects.filter(trip=trip, status=LorryReceipt.STATUS_ACTIVE).exists():
                raise ValidationError(f"Trip {trip.trip_number} already has an active LR Slip.")

            manual_raw = (manual_lr_number or '').strip()
            if manual_raw:
                is_manual = True
                lr_number = manual_raw
                lr_norm = manual_raw.upper()
                lr_seq_no = cls.parse_manual_lr_seq(locked_account, manual_raw)

                if (
                    LRNumberRegistry.objects.filter(company_account=locked_account, lr_number_normalized=lr_norm).exists()
                    or LorryReceipt.objects.filter(company_account=locked_account, lr_number_normalized=lr_norm).exists()
                ):
                    raise ValidationError({
                        'manual_lr_number': f"LR Number '{lr_number}' has already been used for {locked_account.name} and cannot be repeated."
                    })

                if lr_seq_no is not None and (
                    LRNumberRegistry.objects.filter(company_account=locked_account, lr_seq_no=lr_seq_no).exists()
                    or LorryReceipt.objects.filter(company_account=locked_account, lr_seq_no=lr_seq_no).exists()
                ):
                    raise ValidationError({
                        'manual_lr_number': f"LR sequence #{lr_seq_no} has already been used for {locked_account.name} and cannot be repeated."
                    })
            else:
                is_manual = False
                lr_seq_no, lr_number = cls._find_next_available_sequence(locked_account, slip_date=trip_date)
                locked_account.lr_last_number = lr_seq_no
                locked_account.save(update_fields=['lr_last_number'])

            lr = LorryReceipt(
                trip=trip,
                company_account=locked_account,
                vehicle=trip.vehicle if trip.vehicle_id else None,
                driver=trip.driver if trip.driver_id else None,
                lr_number=lr_number,
                lr_seq_no=lr_seq_no,
                is_manual_number=is_manual,
                status=LorryReceipt.STATUS_ACTIVE,
                trip_date=trip_date,
                vehicle_number=vehicle_number,
                from_location=from_location.strip(),
                to_location=to_location.strip(),
                driver_name=driver_name,
                driver_phone=driver_phone,
                material_description=(data.get('material_description') or '').strip(),
                packages_count=(data.get('packages_count') or '').strip(),
                weight=weight,
                rate=rate,
                gst_type=gst_type,
                freight_basis=data.get('freight_basis') or LorryReceipt.FREIGHT_TBB,
                freight_amount=freight_amount,
                show_freight_on_slip=bool(data.get('show_freight_on_slip', False)),
                eway_bill_no=(data.get('eway_bill_no') or '').strip(),
                remarks=remarks.strip(),
                extra_data=data.get('extra_data') or {},
                created_by=user,
                **party_payload,
            )
            lr.full_clean()
            try:
                lr.save()
            except IntegrityError as exc:
                raise ValidationError(
                    f"LR Number '{lr_number}' has already been issued for {locked_account.name}."
                ) from exc

            # Sync billed party & Trip.lr_no for backward compatibility
            cls._sync_trip_billed_party(trip, lr.billed_party)
            cls._sync_trip_lr_no(trip, lr.lr_number)

            return lr

    @classmethod
    def update_lorry_receipt(cls, lorry_receipt, slip_data, user=None):
        """
        Update editable details and/or switch billed party (Consignor <-> Consignee)
        on an active LorryReceipt while preserving immutable LR number & firm.
        """
        from trips.models import LorryReceipt

        if lorry_receipt.status == LorryReceipt.STATUS_CANCELLED:
            raise ValidationError("Cancelled LR slips cannot be edited.")

        data = dict(slip_data or {})
        if lorry_receipt.trip_id:
            trip_date = lorry_receipt.trip_date
            vehicle_number = lorry_receipt.vehicle_number
        else:
            trip_date = data.get('trip_date')
            if not trip_date:
                raise ValidationError({'trip_date': 'Trip date is mandatory for an LR slip.'})
            vehicle_number = (data.get('vehicle_number') or '').strip()
            if not vehicle_number:
                raise ValidationError({'vehicle_number': 'Vehicle number is mandatory for an LR slip.'})

        party_payload = cls._resolve_parties_and_snapshots(data)

        with transaction.atomic():
            lr = LorryReceipt.objects.select_for_update().get(pk=lorry_receipt.pk)
            if lr.status == LorryReceipt.STATUS_CANCELLED:
                raise ValidationError("Cancelled LR slips cannot be edited.")

            old_billed_party_id = lr.billed_party_id
            new_billed_party = party_payload['billed_party']

            if lr.trip_id and new_billed_party and old_billed_party_id != new_billed_party.pk:
                cls._sync_trip_billed_party(lr.trip, new_billed_party)

            for field, val in party_payload.items():
                setattr(lr, field, val)

            lr.trip_date = trip_date
            lr.vehicle_number = vehicle_number
            lr.from_location = (data.get('from_location') or '').strip()
            lr.to_location = (data.get('to_location') or '').strip()
            lr.driver_name = (data.get('driver_name') or '').strip()
            lr.driver_phone = (data.get('driver_phone') or '').strip()
            lr.material_description = (data.get('material_description') or '').strip()
            lr.packages_count = (data.get('packages_count') or '').strip()
            lr.weight = data.get('weight')
            if 'rate' in data:
                lr.rate = data.get('rate')
            if data.get('gst_type'):
                lr.gst_type = data.get('gst_type')
            lr.freight_basis = data.get('freight_basis') or lr.freight_basis
            lr.freight_amount = data.get('freight_amount')
            lr.show_freight_on_slip = bool(data.get('show_freight_on_slip', False))
            lr.eway_bill_no = (data.get('eway_bill_no') or '').strip()
            lr.remarks = (data.get('remarks') or '').strip()
            if 'extra_data' in data and isinstance(data['extra_data'], dict):
                lr.extra_data = data['extra_data']

            lr.full_clean()
            lr.save()
            return lr

    @classmethod
    def cancel_lorry_receipt(cls, lorry_receipt, user=None, reason=""):
        """
        Cancel an active LorryReceipt. Its LR number remains permanently retired in
        LRNumberRegistry and will never be reused.
        """
        from trips.models import LorryReceipt, Trip

        with transaction.atomic():
            lr = LorryReceipt.objects.select_for_update().get(pk=lorry_receipt.pk)
            if lr.status == LorryReceipt.STATUS_CANCELLED:
                return lr

            lr.status = LorryReceipt.STATUS_CANCELLED
            lr.cancelled_at = timezone.now()
            lr.cancelled_by = user
            lr.cancellation_reason = (reason or '').strip()[:300]
            lr.save(update_fields=['status', 'cancelled_at', 'cancelled_by', 'cancellation_reason', 'updated_at'])

            if lr.trip_id:
                trip = Trip.objects.filter(pk=lr.trip_id).first()
                if trip and trip.lr_no == lr.lr_number:
                    Trip.objects.filter(pk=trip.pk).update(lr_no=None)
                    if not trip.is_billed:
                        from ledger.models import BillTrip
                        BillTrip.objects.filter(trip_id=trip.pk, lr_no=lr.lr_number).update(lr_no=None)

            return lr
