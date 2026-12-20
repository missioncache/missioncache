"""Shared fixtures for missioncache-dashboard tests."""

import pytest

from missioncache_dashboard import statusline


@pytest.fixture(autouse=True)
def _isolate_statusline_from_this_machine(monkeypatch):
    """The statusline reads its toggles from the real dashboard config when it
    is imported, and its K8s cell from the real KUBECONFIG, so a toggle turned
    off or a kube context on this machine would change what tests render.
    Every test starts from the defaults and no kube context instead."""
    monkeypatch.setattr(statusline, "STATUSLINE_CONFIG", dict(statusline._DEFAULT_STATUSLINE_CONFIG))
    monkeypatch.delenv("KUBECONFIG", raising=False)
