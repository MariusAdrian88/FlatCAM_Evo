import pytest

from appPlugins.Common.ecut.ecut_controller import EcutAPI
from appPlugins.ToolGcodeSender.SenderVirtual import MemoryEcutBoard


@pytest.fixture(autouse=True)
def board_without_run_time(monkeypatch):
    """The fake boards of these tests run a record at once; the clocked RAM board keeps the time of a real one."""
    real = EcutAPI.MIN_RECORD_S
    monkeypatch.setattr(EcutAPI, 'MIN_RECORD_S',
                        property(lambda api: real if isinstance(api._usb, MemoryEcutBoard) else 0.0))
