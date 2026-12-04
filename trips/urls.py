"""
URL configuration for Trips app
"""
from django.urls import path
from . import views

urlpatterns = [
    # Trip URLs
    path('', views.TripListView.as_view(), name='trip-list'),
    path('trip/<int:pk>/', views.TripDetailView.as_view(), name='trip-detail'),
    path('trip/create/', views.TripCreateView.as_view(), name='trip-create'),
    path('trip/bulk-create/', views.TripBulkCreateView.as_view(), name='trip-bulk-create'),
    path('trip/<int:pk>/update/', views.TripUpdateView.as_view(), name='trip-update'),
    path('trip/<int:pk>/delete/', views.TripDeleteView.as_view(), name='trip-delete'),
    
    # Route URLs
    path('routes/', views.RouteListView.as_view(), name='route-list'),
    path('routes/create/', views.RouteCreateView.as_view(), name='route-create'),
    path('routes/dashboard/', views.RoutesDashboardView.as_view(), name='routes-dashboard'),
    path('routes/<int:pk>/', views.RouteDashboardView.as_view(), name='route-detail'),
    path('routes/<int:pk>/dashboard/', views.RouteDashboardView.as_view(), name='route-dashboard'),
    path('routes/<int:pk>/update/', views.RouteUpdateView.as_view(), name='route-update'),
    path('routes/<int:pk>/delete/', views.RouteDeleteView.as_view(), name='route-delete'),
    
    # Autocomplete
    path('trip/export-excel/', views.trip_export_excel, name='trip-export-excel'),
    path('autocomplete/', views.get_autocomplete_suggestions, name='autocomplete-suggestions'),
    path('reference-data/', views.reference_data, name='reference-data'),

    # Lorry Receipt (LR Slip) URLs
    path('lr/', views.LorryReceiptListView.as_view(), name='lorry-receipt-list'),
    path('trip/<int:trip_pk>/lr/create/', views.LorryReceiptCreateFromTripView.as_view(), name='lorry-receipt-create-from-trip'),
    path('lr/<int:pk>/', views.LorryReceiptDetailView.as_view(), name='lorry-receipt-detail'),
    path('lr/<int:pk>/update/', views.LorryReceiptUpdateView.as_view(), name='lorry-receipt-update'),
    path('lr/<int:pk>/cancel/', views.LorryReceiptCancelView.as_view(), name='lorry-receipt-cancel'),
    path('lr/<int:pk>/print/', views.print_lorry_receipt, name='lorry-receipt-print'),
    path('lr/shared/<str:token>/', views.shared_lorry_receipt_view, name='lorry-receipt-shared'),
    path('ajax/get-next-lr-number/', views.get_next_lr_number, name='get-next-lr-number'),
]
