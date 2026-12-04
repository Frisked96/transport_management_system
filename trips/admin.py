"""
Admin configuration for Trips app
"""
from django.contrib import admin
from .models import Trip, Route, LorryReceipt, LRNumberRegistry

@admin.register(Route)
class RouteAdmin(admin.ModelAdmin):
    list_display = ('pickup_location', 'delivery_location', 'route_type')
    list_filter = ('route_type',)
    search_fields = ('pickup_location', 'delivery_location')

@admin.register(Trip)
class TripAdmin(admin.ModelAdmin):
    list_display = [
        'trip_number', 
        'date',
        'vehicle', 
        'party',
        'route',
        'weight',
        'rate_per_ton',
        'driver'
    ]
    
    list_filter = [
        'vehicle',
        'party',
        'route',
        'date',
        'created_at'
    ]
    
    search_fields = [
        'trip_number',
        'vehicle__registration_plate',
        'party__name'
    ]
    
    readonly_fields = [
        'created_at',
        'trip_number'
    ]
    
    fieldsets = (
        ('Trip Information', {
            'fields': ('trip_number', 'date', 'created_at')
        }),
        ('Details', {
            'fields': ('vehicle', 'party', 'route', 'revenue_type', 'weight', 'rate_per_ton')
        }),
        ('Driver Assignment', {
            'fields': ('driver',)
        }),
        ('Locations', {
            'fields': ('pickup_location', 'delivery_location')
        }),
        ('Additional Information', {
            'fields': ('notes',)
        }),
    )
    
    def save_model(self, request, obj, form, change):
        """Automatically set created_by field"""
        if not change:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)


@admin.register(LorryReceipt)
class LorryReceiptAdmin(admin.ModelAdmin):
    list_display = ['lr_number', 'company_account', 'trip_date', 'vehicle_number', 'billed_to', 'billed_party', 'status']
    list_filter = ['company_account', 'status', 'billed_to', 'trip_date']
    search_fields = ['lr_number', 'vehicle_number', 'consignor_name', 'consignee_name']
    readonly_fields = ['lr_number', 'lr_seq_no', 'created_at', 'updated_at']


@admin.register(LRNumberRegistry)
class LRNumberRegistryAdmin(admin.ModelAdmin):
    list_display = ['company_account', 'lr_number', 'lr_seq_no', 'is_manual', 'issued_at']
    list_filter = ['company_account', 'is_manual']
    search_fields = ['lr_number']
