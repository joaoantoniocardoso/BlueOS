import pytest
from features.vehicle import VirtualNavigator


@pytest.mark.parametrize("bits", [64, 32])
def test_bus_ioctls_work_for_clients_of_each_width(simulator: VirtualNavigator, bits: int) -> None:
    try:
        lines = simulator.check_bus_ioctls(bits)
    except NotImplementedError as error:
        pytest.skip(str(error))
    assert lines and not [line for line in lines if line.startswith("FAIL")], lines
