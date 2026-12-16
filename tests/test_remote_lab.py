"""Scoped station experiments. Only synthetic inputs and loopback sockets."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
import threading
import time

import httpx
import pytest

from fireclaw_core.infra import ai_setup, pairing_setup, remote_lab, vehicle_lab
from fireclaw_core.infra.vehicle_link import Offer, VehicleLink, redeem
from fireclaw_core.mission import lab_contract, station_lab
from fireclaw_core.mission.mission_cli import main


@pytest.fixture
def session(monkeypatch, tmp_path):
    vehicle = SimpleNamespace(robot=SimpleNamespace(robot_id="1"),
                              inputs={"speed": .12}, path=tmp_path / "test.toml", digest="a"*64)
    monkeypatch.setattr(remote_lab.lab_exploration, "_settings", lambda _: {"turn": .24})
    monkeypatch.setattr(vehicle_lab, "load_lab_vehicle", lambda _: vehicle)
    tick = [1.]
    return remote_lab.LabSession(vehicle, clock=lambda: tick[0]), tick


def join(service):
    grant = service.request({"action": "join"})
    def call(action, **fields):
        return service.request(dict(action=action, session=grant["session"], **fields))
    assert call("status")["phase"] == "pending"
    with pytest.raises(ValueError):
        call("propose", command="test")
    assert not service.approve("wrong")
    assert service.approve(grant["label"])
    return call


def _dispatch(service):
    task = service.task
    step = lab_contract.leg_task("1", task.mission_id, (), 1, task.label)
    return dict(ticket=task.ticket, leg="1", signature=lab_contract.dispatch_digest(step, (), ""))


def test_session_expiry_and_identity(session):
    service, tick = session
    call = join(service)
    with pytest.raises(ValueError):
        service.request(dict(action="status", session="other"))
    with pytest.raises(ValueError):
        service.request(dict(action="join"))
    assert call("status")["phase"] == "ready"
    tick[0] += remote_lab.SESSION_SECONDS
    with pytest.raises(ValueError):
        call("status")
    assert service.expired()


@pytest.mark.parametrize("cause", ["expired", "cancelled", "wrong_ticket", "extra", "closed"])
def test_no_command_on_invalid_start(session, cause):
    service, tick = session
    call = join(service)
    ticket = call("propose", command="请探索周围并建图")["ticket"]
    kwargs = _dispatch(service)
    if cause == "expired":
        tick[0] += remote_lab.PROPOSAL_SECONDS
    elif cause == "cancelled":
        call("stop", ticket=ticket)
    elif cause == "wrong_ticket":
        kwargs["ticket"] = "other"
    elif cause == "closed":
        service.close()
    else:
        kwargs["cmd_vel"] = "1"
    with pytest.raises(ValueError):
        call("dispatch", **kwargs)
    assert service.task.thread is None


def test_heartbeat_loss_latches_and_task_cannot_restart(session, monkeypatch):
    service, tick = session
    call = join(service)
    started, release = threading.Event(), threading.Event()
    def fake_run(vehicle, *, remote):
        assert remote.authorize(vehicle, "real-test")
        assert not remote.authorize(vehicle, "second")
        started.set()
        assert release.wait(3)
        assert not remote.permitted()
        return {"status": "cancelled"}

    monkeypatch.setattr(remote_lab.lab_exploration, "run_exploration", fake_run)
    ticket = call("propose", command="自主探索")["ticket"]
    call("dispatch", **_dispatch(service))
    assert not started.wait(.08)
    call("heartbeat", ticket=ticket, sequence="1")
    try:
        assert started.wait(2)
        task = service.task
        with pytest.raises(ValueError):
            call("dispatch", **_dispatch(service))
        with pytest.raises(ValueError):
            call("propose", command="自主探索")
        tick[0] += 1
        call("heartbeat", ticket=ticket, sequence="1")
        tick[0] += .25
        call("heartbeat", ticket=ticket, sequence="2")
        assert not task.permitted()
    finally:
        release.set()
        service.task.thread.join(3)
    assert call("status")["phase"] == "finished"


@pytest.mark.parametrize("args", [["--json"], ["--jog"], ["--explore"], ["--offline"]])
def test_remote_requires_dedicated_interactive_mode(args):
    with pytest.raises(SystemExit):
        main(["lab", "--remote", *args])


@pytest.mark.parametrize("text", ["不要探索", "假设你要建图", "怎么建图？", "停车", "/status", ""])
def test_stop_and_negation_do_not_call_model(monkeypatch, text):
    monkeypatch.setattr(ai_setup, "complete", lambda *a, **kw: pytest.fail("unexpected model request"))
    assert station_lab.choose_task(text, object()) != "frontier_exploration"


@pytest.mark.parametrize("reply", ['{"task":"frontier_exploration","speed":1}', 'YES',
                                   '{"task":"decline","task":"frontier_exploration"}', '确认执行'])
def test_model_never_authorizes_or_sets_speed(monkeypatch, session, reply, tmp_path):
    service, _ = session
    call = join(service)
    client = SimpleNamespace(call=call)
    settings = ai_setup.Settings("https://example.invalid/v1", "fixture-mission-v1", "fixture-token")
    message = dict(role="assistant", content=reply)
    monkeypatch.setattr(ai_setup.OpenAICompatProvider, "_post", lambda *a: httpx.Response(
        200, json=dict(model=settings.model, choices=[dict(message=message, finish_reason="stop")])))
    assert station_lab.lab_mission.plan_request("探索周围", settings, {}, client, lambda _: None) is None
    assert service.task is None


def test_tls_station_rejects_wrong_token_and_requires_separate_session(tmp_path, session):
    service, _ = session
    home = tmp_path / "vehicle"
    home.mkdir()
    for lab in (None, service.request):
        link = VehicleLink(home, {}, bind="127.0.0.1", port=0, discovery_port=0, lab_session=lab)
        with link.serving():
            offer = Offer(link.identity, "127.0.0.1", link.port, True)
            if lab is None:
                token = redeem(offer, link.window.renew())
            station = pairing_setup._save(tmp_path / "station", offer, token)
            assert station.verify()["read_only"]
            with pytest.raises(ValueError):
                station_lab.StationLabClient(replace(station, token="0"*64)).call("join")
            client = station_lab.StationLabClient(station)
            if lab is None:
                with pytest.raises(ValueError):
                    client.call("join")
            else:
                grant = client.call("join")
                assert service.approve(grant["label"])
                assert client.call("status")["phase"] == "ready"
                with pytest.raises(ValueError):
                    station_lab.StationLabClient(station).call("status")
                client.call("leave")
                assert service.closed


@pytest.mark.parametrize("confirmation", ["取消", "确认执行"])
def test_station_conversation_to_car_and_stop(session, monkeypatch, confirmation, tmp_path):
    service, _ = session
    started = threading.Event()
    def run(vehicle, *, remote):
        assert remote.authorize(vehicle, "task")
        started.set()
        assert remote.cancelled.wait(3)
        remote.record({"guard": {"stopped": True}, "goals_sent": 1})
        return {"status": "cancelled"}

    monkeypatch.setattr(remote_lab.lab_exploration, "run_exploration", run)
    class Client:
        def call(self, action, **kwargs):
            if action == "join":
                resp = service.request(dict(action=action))
                self.secret = resp["session"]
                assert service.approve(resp["label"])
                return resp
            return service.request(dict(action=action, session=self.secret, **kwargs))

    calls = []
    def model(text, settings, info, client, notice):
        calls.append(text)
        return ()

    monkeypatch.setattr(station_lab.lab_mission, "plan_request", model)
    messages = []
    def inputs():
        yield "扫描周围生成地图"
        assert not started.is_set()
        yield confirmation
        if confirmation == "确认执行":
            assert started.wait(2)
            yield "请马上停车"
        yield "/back"
    values = inputs()
    station_lab.StationLab(Client(), object(), messages.append, lambda _: next(values), root=tmp_path).run()
    assert calls == ["扫描周围生成地图"] and service.closed
    assert started.is_set() == (confirmation == "确认执行")
    if started.is_set():
        assert any("停稳" in message for message in messages)
