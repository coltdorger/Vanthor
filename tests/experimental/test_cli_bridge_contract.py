"""The provider contract (ADR-0011), run against the experimental CLI bridge.

The contract's test functions are imported from ``tests/contract`` and run
here against the bridge drivers, with a fake CLI standing in for ``claude``
and ``codex``. Nothing under ``tests/contract`` is changed: the bridge is not
one of the providers VANTHOR ships, so it does not belong in ``DRIVERS``.

Every ``test_*`` function in the contract module is picked up, including ones
added later, so the bridge can't quietly fall behind the contract.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.contract import test_provider_contract as contract
from tests.contract.drivers import Failure, Malformation, ProviderDriver
from tests.experimental.drivers import BRIDGE_DRIVERS

_CONTRACT_TESTS = {name: obj for name, obj in vars(contract).items() if name.startswith("test_")}
globals().update(_CONTRACT_TESTS)


@pytest.fixture
def driver(request: pytest.FixtureRequest) -> Iterator[ProviderDriver]:
    driver_class: type[ProviderDriver] = request.param
    with driver_class() as started:
        yield started


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """The same parametrization as tests/contract/conftest.py, over the bridge drivers."""
    if "driver" not in metafunc.fixturenames:
        return
    # The bridge classifies what the (fake) CLI really did, so it takes part in
    # the classification test: its drivers leave failures_are_scripted False.
    cases = {
        "failure": (Failure, "failures"),
        "classified_failure": (Failure, "failures"),
        "malformation": (Malformation, "malformations"),
    }
    for argument, (enum, supported) in cases.items():
        if argument in metafunc.fixturenames:
            pairs = [
                pytest.param(cls, case, id=f"{cls.id}-{case.value}")
                for cls in BRIDGE_DRIVERS
                for case in enum
                if case in getattr(cls, supported)
            ]
            metafunc.parametrize(("driver", argument), pairs, indirect=["driver"])
            return
    metafunc.parametrize(
        "driver", [pytest.param(cls, id=cls.id) for cls in BRIDGE_DRIVERS], indirect=True
    )


def test_the_whole_contract_module_is_being_run():
    # Guards the import above: an empty or renamed contract module would make
    # this file pass by running nothing.
    assert len(_CONTRACT_TESTS) >= 10
    assert "test_the_same_workflow_runs_through_the_unmodified_runtime" in _CONTRACT_TESTS
