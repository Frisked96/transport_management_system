from .vehicle import Vehicle, normalize_registration_plate, format_registration_plate
from .maintenance import MaintenanceRecord
from .tyre_brand import TyreBrand
from .tyre import Tyre
from .tyre_log import TyreLog

__all__ = [
    'Vehicle',
    'normalize_registration_plate',
    'format_registration_plate',
    'MaintenanceRecord',
    'TyreBrand',
    'Tyre',
    'TyreLog',
]
