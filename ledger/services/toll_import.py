"""
FASTag XLSX Statement Import Service.

Parses bank-specific FASTag statement files (AXIS, IDFC, LIVQUIK) for toll debits,
and the Boss Account Summary for wallet recharge credits.
Handles vehicle plate normalization, duplicate detection, and optional trip auto-linking.
"""
import re
from decimal import Decimal, InvalidOperation
from datetime import datetime, date as date_type
from dataclasses import dataclass, field

import openpyxl
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from ledger.models import TollAccount, TollRecharge, TollEntry


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class ImportSummary:
    """Result summary returned after importing a statement."""
    toll_entries_created: int = 0
    recharges_created: int = 0
    platform_fees_created: int = 0
    duplicate_entries_skipped: int = 0
    duplicate_recharges_skipped: int = 0
    skipped_invalid_rows: int = 0
    skipped_blank_vehicle_rows: int = 0
    unmatched_vehicles: list = field(default_factory=list)
    total_debit_amount: Decimal = Decimal('0.00')
    total_credit_amount: Decimal = Decimal('0.00')
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    file_type: str = ''  # 'bank_statement' or 'boss_summary'
    detected_vendor: str = ''


# ---------------------------------------------------------------------------
# Constants & header signatures
# ---------------------------------------------------------------------------

# Bank statement header (AXIS, IDFC, LIVQUIK)
BANK_HEADER_SIGNATURE = {
    'Transaction Time', 'Nature (C/D)', 'Amount', 'Description',
    'Truck Number', 'Transaction ID', 'Vendor'
}

# Boss summary header
BOSS_HEADER_SIGNATURE = {
    'Transaction Time', 'Nature (C/D)', 'Amount', 'From/To',
    'Description', 'TransactionId'
}

# Known vendor mappings to TollAccount names/providers
VENDOR_TO_ACCOUNT = {
    'AXIS': ['AXIS', 'Axis'],
    'IDFC': ['IDFC', 'Idfc'],
    'LIVQ': ['LIVQUIK', 'LivQuik', 'Livquik', 'LIVQ'],
    'BLACKBUCK': ['BlackBuck', 'Blackbuck', 'BLACKBUCK'],
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def normalize_plate(raw_plate):
    """
    Strip all non-alphanumeric characters and uppercase.
    e.g. 'CG04PJ8276' or 'CG-04-PJ-8276' or 'CG 04 PJ 8276' -> 'CG04PJ8276'
    """
    if not raw_plate:
        return ''
    return re.sub(r'[^A-Za-z0-9]', '', str(raw_plate)).upper()


def parse_timestamp(raw_value):
    """
    Parse a transaction timestamp from the XLSX file.
    Handles both string formats ('21 Oct 26 07:09 AM', 'DD-MM-YYYY', etc.)
    and native datetime/date objects.
    Returns a (date, time) tuple. Time may be None for date-only formats.
    """
    if isinstance(raw_value, datetime):
        return (raw_value.date(), raw_value.time())
    if isinstance(raw_value, date_type):
        return (raw_value, None)
    if not raw_value or not str(raw_value).strip():
        return (None, None)
    raw_str = str(raw_value).strip()
    # Formats that include time
    for fmt in (
        '%d %b %y %I:%M %p',
        '%d %b %Y %I:%M %p',
        '%d-%b-%y %I:%M %p',
        '%d-%b-%Y %I:%M %p',
        '%d-%b-%Y %H:%M:%S',
        '%d-%b-%Y %H:%M',
        '%d/%m/%Y %H:%M:%S',
        '%d/%m/%Y %H:%M',
        '%d/%m/%Y %I:%M %p',
        '%d-%m-%Y %H:%M:%S',
        '%d-%m-%Y %H:%M',
        '%d-%m-%Y %I:%M %p',
        '%Y-%m-%d %H:%M:%S',
        '%Y-%m-%d %H:%M',
    ):
        try:
            dt = datetime.strptime(raw_str, fmt)
            return (dt.date(), dt.time())
        except ValueError:
            continue
    # Date-only formats
    for fmt in (
        '%Y-%m-%d',
        '%d/%m/%Y',
        '%d-%m-%Y',
        '%d %b %Y',
        '%d %b %y',
        '%d-%b-%Y',
        '%d-%b-%y',
    ):
        try:
            return (datetime.strptime(raw_str, fmt).date(), None)
        except ValueError:
            continue
    return (None, None)


def _get_cell(cells, col_map, col_name, default_idx=None):
    """Safely extract a cell value by header column name without IndexError."""
    idx = col_map.get(col_name, default_idx)
    if idx is None or idx < 0 or idx >= len(cells):
        return None
    return cells[idx]


def _parse_amount(raw_value):
    """Parse formatted currency/number strings (e.g. '₹1,250.00') into Decimal or None."""
    if raw_value is None:
        return None
    if isinstance(raw_value, Decimal):
        return raw_value
    cleaned = re.sub(r'[₹,\s]|\b(?:rs\.?|inr)', '', str(raw_value), flags=re.IGNORECASE).strip()
    if not cleaned:
        return None
    try:
        return Decimal(cleaned)
    except (InvalidOperation, TypeError, ValueError):
        return None


def _parse_nature(raw_nature):
    """Normalize Nature (C/D) values into 'debit', 'credit', or ''."""
    val = str(raw_nature or '').strip().lower()
    if val in ('debit', 'dr', 'd'):
        return 'debit'
    if val in ('credit', 'cr', 'c'):
        return 'credit'
    return ''


def extract_toll_plaza(description, vendor=''):
    """
    Extract toll plaza name from description text.
    Bank statements: 'FasTag Toll Payment at Mathni - Maharashtra' -> 'Mathni - Maharashtra'
    IDFC: 'Issuer Debit Transaction for toll fare - 540015 - ARAMBHA TOLL PLAZA' -> 'ARAMBHA TOLL PLAZA'
    """
    if not description:
        return ''
    desc = str(description)

    # Pattern: "FasTag Toll Payment at <plaza>"
    match = re.search(r'FasTag Toll Payment at\s+(.+)', desc, re.IGNORECASE)
    if match:
        return match.group(1).strip()

    # Pattern: "Issuer Debit Transaction for toll fare - <code> - <plaza>"
    match = re.search(r'toll fare\s*-\s*\d+\s*-\s*(.+)', desc, re.IGNORECASE)
    if match:
        return match.group(1).strip()

    return ''


def find_header_row(sheet, max_rows=25):
    """
    Scan the first max_rows rows to find the header row.
    Returns (row_index, header_cells, file_type) or (None, None, None).
    """
    for idx, row in enumerate(sheet.iter_rows(min_row=1, max_row=max_rows, values_only=True), start=1):
        cells = [str(c).strip() if c is not None else '' for c in row]
        cells_set = set(c for c in cells if c)

        if BANK_HEADER_SIGNATURE.issubset(cells_set):
            return idx, cells, 'bank_statement'
        if BOSS_HEADER_SIGNATURE.issubset(cells_set):
            return idx, cells, 'boss_summary'

    return None, None, None


def build_vehicle_lookup():
    """
    Build a dict mapping normalized identifiers (registration plate and chassis number)
    -> Vehicle instance for the entire fleet.
    Registration plates take precedence over chassis numbers in case of collision.
    """
    from fleet.models import Vehicle
    lookup = {}
    # First pass: map chassis numbers (for new/temporary vehicles before plate assignment)
    for v in Vehicle.objects.exclude(chassis_number__isnull=True).exclude(chassis_number=''):
        norm_chassis = normalize_plate(v.chassis_number)
        if norm_chassis:
            lookup[norm_chassis] = v

    # Second pass: map registration plates (takes precedence)
    for v in Vehicle.objects.exclude(registration_plate__isnull=True).exclude(registration_plate=''):
        norm_plate = normalize_plate(v.registration_plate)
        if norm_plate:
            lookup[norm_plate] = v

    return lookup


def resolve_toll_account(vendor_hint, fallback_account=None):
    """
    Try to find a TollAccount matching the vendor hint string.
    Priority:
      1. Explicit fallback_account selected by the user.
      2. Wallet matching vendor_hint (AXIS / IDFC / LIVQUIK / BlackBuck).
      3. Default master 'BlackBuck' wallet if present, then is_default=True, then first wallet.
    """
    if fallback_account:
        return fallback_account

    if vendor_hint:
        hint_upper = vendor_hint.strip().upper()
        for vendor_key, names in VENDOR_TO_ACCOUNT.items():
            upper_names = [n.upper() for n in names]
            if hint_upper in upper_names or hint_upper == vendor_key:
                q = Q()
                for candidate in set([vendor_key] + names):
                    q |= Q(name__iexact=candidate) | Q(provider__icontains=candidate)
                account = TollAccount.objects.filter(q).order_by('-is_default', 'id').first()
                if account:
                    return account

    # Fallback: master BlackBuck wallet if default, then system default, then first
    blackbuck = TollAccount.objects.filter(name__iexact='BlackBuck', is_default=True).first()
    if blackbuck:
        return blackbuck

    return TollAccount.objects.filter(is_default=True).first() or TollAccount.objects.first()


def _load_existing_entry_dedup(account):
    """Return (existing_refs, existing_fingerprints) for a TollAccount's TollEntry records."""
    rows = TollEntry.objects.filter(toll_account=account).values_list(
        'transaction_reference', 'date', 'time', 'amount', 'vehicle_id', 'toll_plaza'
    )
    refs = set()
    fps = set()
    for ref, dt, tm, amt, veh_id, plaza in rows:
        if ref:
            refs.add(ref)
        else:
            fps.add((dt, tm, amt, veh_id, plaza or ''))
    return refs, fps


def _load_existing_recharge_dedup(account):
    """Return (existing_refs, existing_fingerprints) for a TollAccount's TollRecharge records."""
    rows = TollRecharge.objects.filter(toll_account=account).values_list(
        'reference_number', 'date', 'time', 'amount', 'payment_mode', 'description'
    )
    refs = set()
    fps = set()
    for ref, dt, tm, amt, mode, desc in rows:
        if ref:
            refs.add(ref)
        else:
            fps.add((dt, tm, amt, mode or '', desc or ''))
    return refs, fps


# ---------------------------------------------------------------------------
# Internal sheet processors (single-pass workbook handling)
# ---------------------------------------------------------------------------

def _import_bank_sheet(sheet, header_row_idx, header_cells, toll_account=None, auto_link_trips=True, user=None):
    """Process an already-opened bank statement sheet into TollEntry records."""
    summary = ImportSummary(file_type='bank_statement')
    col_map = {name: idx for idx, name in enumerate(header_cells) if name}
    vehicle_lookup = build_vehicle_lookup()

    entries_to_create = []
    detected_vendor = ''
    account_dedup_cache = {}  # account_key -> (TollAccount, refs_set, fp_set)

    for row_num, row in enumerate(sheet.iter_rows(min_row=header_row_idx + 1, values_only=True), start=header_row_idx + 1):
        cells = list(row)
        if not cells or all(c is None or str(c).strip() == '' for c in cells):
            continue

        nature = _parse_nature(_get_cell(cells, col_map, 'Nature (C/D)', 1))
        if nature != 'debit':
            continue

        raw_amount = _get_cell(cells, col_map, 'Amount', 2)
        raw_date = _get_cell(cells, col_map, 'Transaction Time', 0)
        description = str(_get_cell(cells, col_map, 'Description', 3) or '')
        truck_number = str(_get_cell(cells, col_map, 'Truck Number', 4) or '').strip()
        txn_id = str(_get_cell(cells, col_map, 'Transaction ID', 5) or '').strip()
        vendor = str(_get_cell(cells, col_map, 'Vendor', 8) or '').strip()

        if not detected_vendor and vendor:
            detected_vendor = vendor
            summary.detected_vendor = vendor

        # Resolve toll account for this vendor
        cache_key = ('explicit', toll_account.pk) if toll_account else ('vendor', vendor.upper())
        if cache_key not in account_dedup_cache:
            resolved = resolve_toll_account(vendor, fallback_account=toll_account)
            if not resolved:
                summary.errors.append("No Toll Account found. Please create one first.")
                return summary
            refs, fps = _load_existing_entry_dedup(resolved)
            account_dedup_cache[cache_key] = (resolved, refs, fps)

        target_account, existing_entry_refs, existing_entry_fps = account_dedup_cache[cache_key]

        # Parse amount
        amount = _parse_amount(raw_amount)
        if amount is None or amount <= Decimal('0.00'):
            summary.skipped_invalid_rows += 1
            summary.warnings.append(f"Row {row_num}: skipped invalid or non-positive amount '{raw_amount}'.")
            continue

        # Parse date and time
        entry_date, entry_time = parse_timestamp(raw_date)
        if not entry_date:
            summary.skipped_invalid_rows += 1
            summary.warnings.append(f"Row {row_num}: skipped unparseable date '{raw_date}'.")
            continue

        # Vehicle lookup
        norm_plate = normalize_plate(truck_number)
        vehicle = vehicle_lookup.get(norm_plate) if norm_plate else None
        if not vehicle and norm_plate:
            summary.unmatched_vehicles.append(truck_number)
            continue
        if not vehicle:
            summary.skipped_blank_vehicle_rows += 1
            continue

        # Extract toll plaza
        toll_plaza = extract_toll_plaza(description, vendor)

        # Dedup check (by Transaction ID when present, else composite fingerprint)
        if txn_id:
            if txn_id in existing_entry_refs:
                summary.duplicate_entries_skipped += 1
                continue
        else:
            fp = (entry_date, entry_time, amount, vehicle.pk, toll_plaza or '')
            if fp in existing_entry_fps:
                summary.duplicate_entries_skipped += 1
                continue

        base_desc = f"Imported from {vendor} statement" if vendor else "Imported from FASTag statement"
        if norm_plate != normalize_plate(vehicle.registration_plate):
            entry_desc = f"{base_desc} (Tag Chassis: {truck_number})"
        else:
            entry_desc = base_desc

        entries_to_create.append(TollEntry(
            toll_account=target_account,
            vehicle=vehicle,
            date=entry_date,
            time=entry_time,
            amount=amount,
            toll_plaza=toll_plaza,
            entry_type=TollEntry.ENTRY_TYPE_TOLL,
            transaction_reference=txn_id,
            description=entry_desc,
            created_by=user,
        ))

        if txn_id:
            existing_entry_refs.add(txn_id)
        else:
            existing_entry_fps.add((entry_date, entry_time, amount, vehicle.pk, toll_plaza or ''))

        summary.total_debit_amount += amount

    # Batch create in atomic transaction
    if entries_to_create:
        with transaction.atomic():
            TollEntry.objects.bulk_create(entries_to_create)

            affected_accounts = set(e.toll_account_id for e in entries_to_create)
            for acc_id in affected_accounts:
                try:
                    TollAccount.objects.get(pk=acc_id).refresh_balance()
                except TollAccount.DoesNotExist:
                    pass

    summary.toll_entries_created = len(entries_to_create)
    summary.unmatched_vehicles = list(set(summary.unmatched_vehicles))
    return summary


def _import_boss_sheet(sheet, header_row_idx, header_cells, toll_account=None, user=None, allow_recharges=True):
    """Process an already-opened Boss Account Summary sheet into recharges and platform fees."""
    summary = ImportSummary(file_type='boss_summary')
    col_map = {name: idx for idx, name in enumerate(header_cells) if name}

    target_account = (
        toll_account
        or TollAccount.objects.filter(name__iexact='BlackBuck').first()
        or TollAccount.objects.filter(is_default=True).first()
        or TollAccount.objects.first()
    )
    if not target_account:
        summary.errors.append("No Toll Account found. Please create one first.")
        return summary

    existing_recharge_refs, existing_recharge_fps = _load_existing_recharge_dedup(target_account)
    existing_entry_refs, existing_entry_fps = _load_existing_entry_dedup(target_account)

    vehicle_lookup = build_vehicle_lookup()
    recharges_to_create = []
    platform_fees_to_create = []

    for row_num, row in enumerate(sheet.iter_rows(min_row=header_row_idx + 1, values_only=True), start=header_row_idx + 1):
        cells = list(row)
        if not cells or all(c is None or str(c).strip() == '' for c in cells):
            continue

        nature = _parse_nature(_get_cell(cells, col_map, 'Nature (C/D)', 1))
        if nature not in ('credit', 'debit'):
            continue

        raw_amount = _get_cell(cells, col_map, 'Amount', 2)
        raw_date = _get_cell(cells, col_map, 'Transaction Time', 0)
        from_to = str(_get_cell(cells, col_map, 'From/To', 3) or '').strip()
        description = str(_get_cell(cells, col_map, 'Description', 4) or '').strip()
        # Truck Number is optional in Boss Summary — never fall back to TransactionId column!
        truck_col = str(_get_cell(cells, col_map, 'Truck Number') or '').strip()
        txn_id = str(_get_cell(cells, col_map, 'TransactionId') or '').strip()

        # Parse amount
        amount = _parse_amount(raw_amount)
        if amount is None or amount <= Decimal('0.00'):
            summary.skipped_invalid_rows += 1
            summary.warnings.append(f"Row {row_num}: skipped invalid or non-positive amount '{raw_amount}'.")
            continue

        # Parse date and time
        entry_date, entry_time = parse_timestamp(raw_date)
        if not entry_date:
            summary.skipped_invalid_rows += 1
            summary.warnings.append(f"Row {row_num}: skipped unparseable date '{raw_date}'.")
            continue

        # --- 1. CREDITS (Top-ups) ---
        if nature == 'credit':
            if not allow_recharges:
                summary.errors.append(
                    "Permission denied: You need permission to add Toll Recharges to import a Boss Account Summary."
                )
                return summary

            # Map payment mode from From/To column
            payment_mode = TollRecharge.MODE_OTHER
            from_to_lower = from_to.lower()
            if 'net banking' in from_to_lower:
                payment_mode = TollRecharge.MODE_NET_BANKING
            elif 'upi' in from_to_lower:
                payment_mode = TollRecharge.MODE_UPI
            elif 'debit card' in from_to_lower or 'card' in from_to_lower:
                payment_mode = TollRecharge.MODE_DEBIT_CARD
            elif 'neft' in from_to_lower or 'rtgs' in from_to_lower or 'bank transfer' in from_to_lower:
                payment_mode = TollRecharge.MODE_BANK_TRANSFER

            recharge_desc = f"Imported from Boss Summary ({from_to}: {description})" if from_to else f"Imported: {description}"

            if txn_id:
                if txn_id in existing_recharge_refs:
                    summary.duplicate_recharges_skipped += 1
                    continue
            else:
                fp = (entry_date, entry_time, amount, payment_mode, recharge_desc)
                if fp in existing_recharge_fps:
                    summary.duplicate_recharges_skipped += 1
                    continue

            recharges_to_create.append(TollRecharge(
                toll_account=target_account,
                company_account=None,  # Unallocated - to be reconciled later
                date=entry_date,
                time=entry_time,
                amount=amount,
                payment_mode=payment_mode,
                reference_number=txn_id,
                description=recharge_desc,
                created_by=user,
            ))

            if txn_id:
                existing_recharge_refs.add(txn_id)
            else:
                existing_recharge_fps.add((entry_date, entry_time, amount, payment_mode, recharge_desc))

            summary.total_credit_amount += amount

        # --- 2. DEBITS (Platform & Service Fees) ---
        elif nature == 'debit':
            # Skip internal FasTag card sweeps (toll plaza crossings come from bank files)
            if description.strip().lower() == 'fastag recharge':
                continue

            # Check if a vehicle is mentioned in truck column or in description
            matched_vehicle = None
            if truck_col:
                matched_vehicle = vehicle_lookup.get(normalize_plate(truck_col))
            if not matched_vehicle and description:
                plate_match = re.search(r'([A-Z]{2}\s*\d{2}\s*[A-Z]{1,3}\s*\d{4})', description, re.IGNORECASE)
                if plate_match:
                    matched_vehicle = vehicle_lookup.get(normalize_plate(plate_match.group(1)))
                if not matched_vehicle:
                    for token in re.findall(r'[A-Za-z0-9]+', description):
                        norm_token = normalize_plate(token)
                        if norm_token and len(norm_token) >= 6 and norm_token in vehicle_lookup:
                            matched_vehicle = vehicle_lookup[norm_token]
                            break

            plaza_label = f"BlackBuck: {description}"[:200]
            veh_id = matched_vehicle.pk if matched_vehicle else None

            if txn_id:
                if txn_id in existing_entry_refs:
                    summary.duplicate_entries_skipped += 1
                    continue
            else:
                fp = (entry_date, entry_time, amount, veh_id, plaza_label)
                if fp in existing_entry_fps:
                    summary.duplicate_entries_skipped += 1
                    continue

            platform_fees_to_create.append(TollEntry(
                toll_account=target_account,
                vehicle=matched_vehicle,
                date=entry_date,
                time=entry_time,
                amount=amount,
                toll_plaza=plaza_label,
                entry_type=TollEntry.ENTRY_TYPE_PLATFORM_FEE,
                transaction_reference=txn_id,
                description=f"BlackBuck Fee: {description} ({from_to})" if from_to else f"BlackBuck Fee: {description}",
                created_by=user,
            ))

            if txn_id:
                existing_entry_refs.add(txn_id)
            else:
                existing_entry_fps.add((entry_date, entry_time, amount, veh_id, plaza_label))

            summary.total_debit_amount += amount

    # Batch create in atomic transaction and guarantee FinancialVoucher + entry_number invariants
    with transaction.atomic():
        if recharges_to_create:
            created_recharges = TollRecharge.objects.bulk_create(recharges_to_create)
            for recharge in created_recharges:
                recharge._current_user = user
                recharge.sync_financial_record()

        if platform_fees_to_create:
            TollEntry.objects.bulk_create(platform_fees_to_create)

        if recharges_to_create or platform_fees_to_create:
            target_account.refresh_balance()

    summary.recharges_created = len(recharges_to_create)
    summary.platform_fees_created = len(platform_fees_to_create)
    return summary


# ---------------------------------------------------------------------------
# Public import functions
# ---------------------------------------------------------------------------

def import_bank_statement(file_obj, toll_account=None, auto_link_trips=True, user=None):
    """
    Import a bank FASTag statement (AXIS / IDFC / LIVQUIK).
    Processes DEBIT rows as TollEntry records.
    Credit rows in bank statements are internal auto-sweeps and are SKIPPED
    (real credits come from the Boss summary).
    """
    summary = ImportSummary(file_type='bank_statement')
    wb = None
    try:
        wb = openpyxl.load_workbook(file_obj, data_only=True)
        sheet = wb.active
        header_row_idx, header_cells, file_type = find_header_row(sheet)

        if not header_row_idx or file_type != 'bank_statement':
            summary.errors.append(
                "Could not detect a valid bank statement header. "
                "Expected columns: Transaction Time, Nature (C/D), Amount, Description, "
                "Truck Number, Transaction ID, Vendor."
            )
            return summary

        return _import_bank_sheet(
            sheet, header_row_idx, header_cells,
            toll_account=toll_account,
            auto_link_trips=auto_link_trips,
            user=user,
        )
    except Exception as e:
        summary.errors.append(f"Failed to open file: {e}")
        return summary
    finally:
        if wb is not None:
            wb.close()


def import_boss_summary(file_obj, toll_account=None, user=None, allow_recharges=True):
    """
    Import the Boss Account Summary for recharge credits and BlackBuck platform fees.
    - CREDIT rows are imported as TollRecharge records with company_account=None (unallocated).
    - DEBIT rows with Description != 'FasTag Recharge' are imported as TollEntry platform fees.
    - DEBIT rows with Description == 'FasTag Recharge' are internal tag sweeps and are SKIPPED.
    """
    summary = ImportSummary(file_type='boss_summary')
    wb = None
    try:
        wb = openpyxl.load_workbook(file_obj, data_only=True)
        sheet = wb.active
        header_row_idx, header_cells, file_type = find_header_row(sheet)

        if not header_row_idx or file_type != 'boss_summary':
            summary.errors.append(
                "Could not detect a valid Boss Account Summary header. "
                "Expected columns: Transaction Time, Nature (C/D), Amount, From/To, "
                "Description, TransactionId."
            )
            return summary

        return _import_boss_sheet(
            sheet, header_row_idx, header_cells,
            toll_account=toll_account,
            user=user,
            allow_recharges=allow_recharges,
        )
    except Exception as e:
        summary.errors.append(f"Failed to open file: {e}")
        return summary
    finally:
        if wb is not None:
            wb.close()


def import_fasttag_statement(file_obj, toll_account=None, auto_link_trips=True, user=None, allow_recharges=True):
    """
    Smart import that opens the workbook once, detects the file type, and delegates accordingly.
    """
    wb = None
    try:
        wb = openpyxl.load_workbook(file_obj, data_only=True)
        sheet = wb.active
        header_row_idx, header_cells, file_type = find_header_row(sheet)

        if file_type == 'bank_statement':
            return _import_bank_sheet(
                sheet, header_row_idx, header_cells,
                toll_account=toll_account,
                auto_link_trips=auto_link_trips,
                user=user,
            )
        elif file_type == 'boss_summary':
            return _import_boss_sheet(
                sheet, header_row_idx, header_cells,
                toll_account=toll_account,
                user=user,
                allow_recharges=allow_recharges,
            )
        else:
            summary = ImportSummary()
            summary.errors.append(
                "Could not detect the file type. Please upload a valid FASTag bank statement "
                "(AXIS / IDFC / LIVQUIK) or a Boss Account Summary file."
            )
            return summary
    except Exception as e:
        summary = ImportSummary()
        summary.errors.append(f"Failed to open file: {e}")
        return summary
    finally:
        if wb is not None:
            wb.close()
