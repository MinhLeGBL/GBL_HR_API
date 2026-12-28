"""Commission test defaults."""
from unittest.mock import patch

import pytest

from app.modules.tracking_system.service import TrackingSystemService


@pytest.fixture(autouse=True)
def no_converted_rtv_sales(request):
    """tracking 1.2.0: `get_all_sales_data` adds converted RTV sales read from
    Postgres. Tests see none unless they opt out with the `rtv_sales` marker
    (test_rtv_sales_in_commission.py does, and patches the feed itself)."""
    if request.node.get_closest_marker('rtv_sales'):
        yield None
        return
    with patch.object(TrackingSystemService, 'rtv_sales', return_value=[]) as m:
        yield m
