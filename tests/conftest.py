import pytest
from helpers import make_env

from jmlguard.synth import SynthWorld, generate


@pytest.fixture(scope="session")
def world() -> SynthWorld:
    return generate(31)


@pytest.fixture
def env(world: SynthWorld):
    environment = make_env(world)
    yield environment
    environment.store.close()
