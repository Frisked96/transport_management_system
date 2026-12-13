from datetime import timedelta
from django.db.models import Count, F, Q
from transport_mgmt.utils import get_local_date

from fleet.models import MaintenanceRecord, Vehicle
from .models import Document


def document_alerts(request):
    """
    Returns counts and querysets for expiring/expired documents and maintenance alerts.
    Uses optimized database-level logic to avoid N+1 and memory issues.
    Excludes retired vehicles from alert notifications.
    """
    if not request.user.is_authenticated:
        return {}

    # Manager check - cached on request if possible
    is_manager = getattr(request, '_is_manager', None)
    if is_manager is None:
        is_manager = request.user.is_superuser or request.user.has_perm('trips.can_view_manager_dashboard')
        request._is_manager = is_manager

    today = get_local_date()
    warning_date = today + timedelta(days=30)

    alert_docs_base = Document.objects.exclude(
        vehicle__status=Vehicle.STATUS_RETIRED
    ).filter(
        never_expires=False,
        expiry_date__isnull=False,
        expiry_date__lte=warning_date,
    )

    doc_counts = alert_docs_base.aggregate(
        expiring=Count('id', filter=Q(expiry_date__gte=today)),
        expired=Count('id', filter=Q(expiry_date__lt=today)),
    )
    expiring_count = doc_counts['expiring'] or 0
    expired_count = doc_counts['expired'] or 0

    due_maintenance_qs = MaintenanceRecord.objects.filter(
        is_completed=False
    ).exclude(
        vehicle__status=Vehicle.STATUS_RETIRED
    ).filter(
        Q(expiry_date__lte=today) |
        Q(expiry_km__lte=F('vehicle__current_odometer'))
    )
    due_maint_count = due_maintenance_qs.count()
    total_alerts = expiring_count + expired_count + due_maint_count

    expiring_docs = (
        alert_docs_base.filter(expiry_date__gte=today)
        .select_related('vehicle', 'driver', 'driver__user')
        .order_by('expiry_date')[:10]
        if expiring_count > 0
        else Document.objects.none()
    )
    expired_docs = (
        alert_docs_base.filter(expiry_date__lt=today)
        .select_related('vehicle', 'driver', 'driver__user')
        .order_by('expiry_date')[:10]
        if expired_count > 0
        else Document.objects.none()
    )
    due_maintenance = (
        due_maintenance_qs.select_related('vehicle')[:10]
        if due_maint_count > 0
        else MaintenanceRecord.objects.none()
    )

    return {
        'expiring_docs': expiring_docs,
        'expired_docs': expired_docs,
        'due_maintenance': due_maintenance,
        'total_alerts': total_alerts,
        'is_manager': is_manager,
    }
