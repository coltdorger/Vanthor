"""Fixtures that run each contract test once per provider driver."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.contract.drivers import DRIVERS, Failure, Malformation, ProviderDriver, StreamFault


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
    # The streaming contract only applies to drivers that declare streaming.
    # A separate test checks that the declaration matches the provider.
    streaming_only = metafunc.module.__name__.endswith("test_streaming_contract")
    drivers = [cls for cls in DRIVERS if cls.streams or not streaming_only]
    if "classified_failure" in metafunc.fixturenames:
        # Only drivers that turn a real transport failure into a ProviderError
        # can show that the classification is right.
        drivers = [cls for cls in drivers if not cls.failures_are_scripted]
    cases: dict[str, tuple[type[Failure] | type[Malformation] | type[StreamFault], str]] = {
        "failure": (Failure, "failures"),
        "classified_failure": (Failure, "failures"),
        "malformation": (Malformation, "malformations"),
        "stream_fault": (StreamFault, "stream_faults"),
    }
    for argument, (enum, supported) in cases.items():
        if argument in metafunc.fixturenames:
            pairs = [
                pytest.param(cls, case, id=f"{cls.id}-{case.value}")
                for cls in drivers
                for case in enum
                if case in getattr(cls, supported)
            ]
            metafunc.parametrize(("driver", argument), pairs, indirect=["driver"])
            return
    metafunc.parametrize("driver", [pytest.param(cls, id=cls.id) for cls in drivers], indirect=True)
