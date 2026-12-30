"""Commission test defaults."""
from unittest.mock import patch

import pytest

from app.modules.tracking_system.service import TrackingSystemService


@pytest.fixture(autouse=True)
def no_converted_sales(request):
    """tracking 1.2.0: `get_all_sales_data` adds converted sales read from
    Postgres. Tests see none unless they opt out with the `converted_sales` marker
    (test_converted_sales_in_commission.py does, and patches the feed itself)."""
    if request.node.get_closest_marker('converted_sales'):
        yield None
        return
    with patch.object(TrackingSystemService, 'converted_sales', return_value=[]) as m:
        yield m
