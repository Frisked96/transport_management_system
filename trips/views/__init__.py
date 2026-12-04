"""
Modularized views for Trips application.
Exports all views and mixins for backward compatibility.
"""
from .mixins import BaseTripPermissionMixin
from .trips import (
    TripListView,
    TripDetailView,
    TripBulkCreateView,
    TripCreateView,
    TripUpdateView,
    TripDeleteView,
)
from .dashboard import manager_dashboard
from .routes import (
    RouteListView,
    RoutesDashboardView,
    RouteDashboardView,
    RouteCreateView,
    RouteUpdateView,
    RouteDeleteView,
)
from .api import (
    reference_data,
    get_autocomplete_suggestions,
    trip_export_excel,
)
from .lorry_receipt import (
    LorryReceiptListView,
    LorryReceiptCreateFromTripView,
    LorryReceiptDetailView,
    LorryReceiptUpdateView,
    LorryReceiptCancelView,
    print_lorry_receipt,
    shared_lorry_receipt_view,
    get_next_lr_number,
)

__all__ = [
    'BaseTripPermissionMixin',
    'TripListView',
    'TripDetailView',
    'TripBulkCreateView',
    'TripCreateView',
    'TripUpdateView',
    'TripDeleteView',
    'manager_dashboard',
    'RouteListView',
    'RoutesDashboardView',
    'RouteDashboardView',
    'RouteCreateView',
    'RouteUpdateView',
    'RouteDeleteView',
    'reference_data',
    'get_autocomplete_suggestions',
    'trip_export_excel',
    'LorryReceiptListView',
    'LorryReceiptCreateFromTripView',
    'LorryReceiptDetailView',
    'LorryReceiptUpdateView',
    'LorryReceiptCancelView',
    'print_lorry_receipt',
    'shared_lorry_receipt_view',
    'get_next_lr_number',
]
