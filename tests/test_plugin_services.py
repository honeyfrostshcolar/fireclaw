from types import SimpleNamespace

from fireclaw_core.plugin.services import GatewayPluginServices
from fireclaw_plugin_sdk import GatewayServiceSpec


def _host(*services):
    return SimpleNamespace(contributions=lambda _kind: [
        SimpleNamespace(contribution_id=str(index), value=service)
        for index, service in enumerate(services)
    ])


def test_services_only_start_explicitly_stop_in_reverse_and_do_not_start_data_services():
    events = []
    def service(name):
        return GatewayServiceSpec(
            start=lambda: events.append("start:" + name),
            stop=lambda: events.append("stop:" + name),
            on_robot_event=lambda e: events.append(name + ":" + e["type"]),
        )
    manager = GatewayPluginServices(_host(object(), service("A"), service("B")))
    manager.notify({"type": "before_start"})
    assert not events
    manager.start()
    manager.start()
    manager.notify({"type": "task"})
    manager.stop()
    manager.stop()
    manager.notify({"type": "after_stop"})
    assert events == ["start:A", "start:B", "A:task", "B:task", "stop:B", "stop:A"]


def test_failed_start_is_cleaned_and_does_not_disable_other_services():
    events = []
    def fail():
        raise RuntimeError("fixture")
    manager = GatewayPluginServices(_host(
        GatewayServiceSpec(start=fail, stop=lambda: events.append("cleanup")),
        GatewayServiceSpec(start=lambda: events.append("start"), stop=lambda: events.append("stop")),
    ))
    manager.start()
    manager.stop()
    assert events == ["cleanup", "start", "stop"]
