"""Fixtures that run each contract test once per provider driver."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.contract.drivers import DRIVERS, Failure, Malformation, ProviderDriver


@pytest.fixture
def driver(request: pytest.FixtureRequest) -> Iterator[ProviderDriver]:
    """A started driver for the provider this test instance is about."""
    driver_class: type[ProviderDriver] = request.param
    with driver_class() as started:
        yield started


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """Parametrize by driver, and by the failure cases each driver supports.

    Generating only the supported (driver, case) pairs means an unsupported
    combination is simply absent, rather than a skipped test that hides whether
    anything was verified.
    """
    if "driver" not in metafunc.fixturenames:
        return
    cases: dict[str, type[Failure] | type[Malformation]] = {
        "failure": Failure,
        "malformation": Malformation,
    }
    for argument, enum in cases.items():
        if argument in metafunc.fixturenames:
            supported = "failures" if enum is Failure else "malformations"
            pairs = [
                pytest.param(cls, case, id=f"{cls.id}-{case.value}")
                for cls in DRIVERS
                for case in enum
                if case in getattr(cls, supported)
            ]
            metafunc.parametrize(("driver", argument), pairs, indirect=["driver"])
            return
    metafunc.parametrize("driver", [pytest.param(cls, id=cls.id) for cls in DRIVERS], indirect=True)
