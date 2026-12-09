"""Root pytest config. The no-network plugin (H7) runs for every test in this repo."""

pytest_plugins = ("harness.no_network",)
