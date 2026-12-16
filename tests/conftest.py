"""Fixtures for the tests that start a real server."""

import signal

import pytest
from server_helpers import Server


@pytest.fixture
def start(tmp_path, module):
    """Call it with settings to get a running server.

    The test file defines the fixture "module": the name of the server to start.
    """
    servers = []

    def run(**options):
        servers.append(Server(module, tmp_path, **options))
        return servers[-1]

    yield run
    for server in servers:
        server.stop(signal.SIGKILL)
