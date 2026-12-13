"""Pair two clean devices via loopback. No ROS, robot controller or LAN required."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import ssl
from urllib.error import HTTPError
from urllib.request import build_opener, HTTPSHandler, ProxyHandler, Request

import pytest

from fireclaw_core.infra import pairing_setup as setup
from fireclaw_core.infra.observer_console import _page
from fireclaw_core.infra.pairing import (
    CODE_TTL, MAX_ATTEMPTS, PairingWindow, VehicleIdentity, authenticate, prepare_identity,
)
from fireclaw_core.infra.station_setup import load_station_connection
from fireclaw_core.infra.vehicle_link import (
    Offer, VehicleLink, _parse_offer, discover, redeem,
)

LOCAL = "127.0.0.1"


def report():
    return {
        "readings": {"battery": {"percent": 71}},
        "pending": {"imu": "unconfirmed"},
        "bindings": {"battery": {"topic": "/restricted/battery"}},
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "private_field": "DO_NOT_EXPOSE",
    }


def offer_for(link):
    offer, = discover(address=LOCAL, port=link.discovery_port, timeout=0.15)
    assert offer.identity == link.identity
    return offer


def vehicle(path):
    path.mkdir(exist_ok=True)
    return VehicleLink(path, report(), bind=LOCAL, port=0, discovery_port=0)


def different(code):
    return str((int(code) + 1) % 1000000).zfill(6)


def emulate_pairing(window, code, *, identity=None, traffic=None):
    def post(endpoint, data):
        if endpoint == "/pair/start":
            response = window.start(data["message"])
        else:
            window.confirm(data["ticket"], data["proof"])
            response = {"status": "paired"}
        if traffic is not None:
            traffic.append((data, response))
        return response
    return authenticate(identity or window.identity, code, post)


def test_pairing_proves_both_roles_once_and_binds_exact_identity(tmp_path):
    window = PairingWindow(tmp_path, VehicleIdentity(b"authority"))
    code = window.renew()
    assert len(code) == 6
    with pytest.raises(ValueError):
        emulate_pairing(window, code, identity=VehicleIdentity(b"wrong"))
    with pytest.raises(ValueError):
        emulate_pairing(window, different(code))
    assert not window.paired
    exchanges = []
    token = emulate_pairing(window, code, traffic=exchanges)
    assert window.accepts("Bearer " + token)
    assert not window.accepts("Bearer " + code)
    assert not window.available
    assert all(code not in row.values() and token not in row.values()
               for pair in exchanges for row in pair)
    with pytest.raises(ValueError):
        window.confirm(**exchanges[-1][0])
    with pytest.raises(ValueError):
        emulate_pairing(window, code)
    assert token not in (tmp_path / "station.json").read_text()
    assert (tmp_path / "station.json").stat().st_mode & 0o777 == 0o600


def test_expiry_replay_attempt_limit_and_replacing_one_station(tmp_path):
    tick = [1.0]
    window = PairingWindow(tmp_path, VehicleIdentity(b"authority"), clock=lambda: tick[0])
    first = emulate_pairing(window, window.renew())
    wrong = different(window.renew())
    for _ in range(MAX_ATTEMPTS):
        with pytest.raises(ValueError):
            emulate_pairing(window, wrong)
    assert not window.available
    assert window.accepts("Bearer " + first)
    new = window.renew()
    tick[0] += CODE_TTL
    with pytest.raises(ValueError):
        emulate_pairing(window, new)
    assert window.accepts("Bearer " + first)
    second = emulate_pairing(window, window.renew())
    assert not window.accepts("Bearer " + first)
    assert window.accepts("Bearer " + second)


def test_confirmation_after_expiry_or_reissue_is_denied(tmp_path):
    tick = [1]
    w = PairingWindow(tmp_path, VehicleIdentity(b"authority"), clock=lambda: tick[0])

    def delayed(path, body):
        if path.endswith("start"):
            return w.start(body["message"])
        tick[0] += CODE_TTL
        w.confirm(**body)
        pytest.fail("late confirmation accepted")
    with pytest.raises(ValueError):
        authenticate(w.identity, w.renew(), delayed)
    assert not w.paired


def test_malformed_or_unrelated_discovery_is_ignored():
    payload = {"protocol": "fireclaw-observer-v1", "available": True, "port": 4000,
               "nonce": "test", "ca": base64.b64encode(b"z"*300).decode(), "address": "not-trusted"}
    def parse(**overrides):
        return _parse_offer(json.dumps({**payload, **overrides}).encode(), LOCAL, "test")
    assert parse().address == LOCAL
    for item in ({"protocol": "other"}, {"nonce": "wrong"}, {"ca": "bad"}, {"port": 22},
                 {"available": "yes"}, {"port": True}, {"ca": []}):
        assert parse(**item) is None
    assert _parse_offer(b"invalid data", LOCAL, "test") is None


def test_full_first_use_retry_and_reconnect_after_new_address(tmp_path, monkeypatch):
    root = tmp_path / "vehicle"
    station = tmp_path / "station"
    first = vehicle(root)
    code = first.window.renew()
    with first.serving():
        offer = offer_for(first)
        assert offer.available
        monkeypatch.setattr(setup, "discover", lambda **kwargs: [offer])
        entered = iter([different(code), code])
        monkeypatch.setattr(setup, "_code", lambda out: next(entered))
        text = io.StringIO()
        connection = setup.pair_station(station, input_fn=lambda _: "1", out=text)
        assert "配对未通过" in text.getvalue() and "配对成功" in text.getvalue()
        assert "配置文件路径" not in text.getvalue()
        assert not offer_for(first).available
        assert connection.observer
        with pytest.raises(ValueError):
            connection.serve_arguments(port=8766)
        state = connection.verify()
        assert state["motion_authorized"] is False and state["read_only"] is True
        assert "/restricted" not in str(state) and "DO_NOT_EXPOSE" not in str(state)
        html = _page(connection).decode()
        assert "车端在线" in html and "电量 71%" in html
        assert connection.token not in html
        assert not (station / "state/active-profile.json").exists()
        assert all(p.stat().st_mode & 0o777 == 0o600 for p in tmp_path.rglob("*") if p.is_file())
        assert connection.token not in connection.profile_path.read_text()
        assert load_station_connection(station).robot.robot_id == first.identity.name
    assert "连接中断" in _page(connection).decode()
    second = vehicle(root)
    assert second.window.paired and not second.window.available
    assert second.identity == first.identity
    with second.serving():
        # New kernel-selected port models endpoint relocation on the same vehicle.
        offered = offer_for(second)
        monkeypatch.setattr(setup, "discover", lambda **kwargs: [offered])
        loaded = load_station_connection(station)
        assert loaded.robot.base_url == offered.url
        assert loaded.token == connection.token and loaded.observer
        assert loaded.verify()["robot_id"] == first.identity.name
        ca = Path(loaded.tls.ca_file)
        ca.write_text(ssl.DER_cert_to_PEM_cert(vehicle(tmp_path / "other").identity.ca))
        with pytest.raises(ValueError, match="身份不匹配"):
            load_station_connection(station)


def test_unpaired_cannot_read_and_paired_cannot_control(tmp_path):
    link = vehicle(tmp_path / "vehicle")
    with link.serving():
        code = link.window.renew()
        offer = offer_for(link)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations(cadata=offer.identity.ca)
        client = build_opener(ProxyHandler({}), HTTPSHandler(context=ctx))
        with pytest.raises(HTTPError) as caught:
            client.open(offer.url + "/state", timeout=3)
        assert caught.value.code == 401
        token = redeem(offer, code)
        for route in ("/dispatch", "/tasks", "/state", "/cmd_vel", "/stop"):
            req = Request(offer.url + route, data=b"{}", headers={"Authorization": "Bearer " + token})
            with pytest.raises(HTTPError) as caught:
                client.open(req, timeout=3)
            assert caught.value.code == 404
        with pytest.raises(ValueError):
            redeem(offer, code)
        assert link.window.accepts("Bearer " + token)


def test_failed_pairing_preserves_station_and_declines_unknown_cert(tmp_path, monkeypatch):
    link = vehicle(tmp_path / "vehicle")
    station = tmp_path / "station"
    with link.serving():
        code = link.window.renew()
        offer = offer_for(link)
        connection = setup._save(station, offer, redeem(offer, code))
        state = connection.home / "connection.json"
        original = state.read_bytes()
        bad = Offer(vehicle(tmp_path / "wrong").identity, offer.address, offer.port, True)
        with pytest.raises(ValueError):
            redeem(bad, link.window.renew())
        monkeypatch.setattr(setup, "discover", lambda **kwargs: [bad])
        choices = iter(["1", "q"])
        monkeypatch.setattr(setup, "_code", lambda out: "123456")
        assert setup.pair_station(tmp_path, input_fn=lambda _: next(choices), out=io.StringIO()) is None
        assert original == state.read_bytes()
        assert connection.verify()["read_only"] is True


def test_vehicle_identity_symlink_rejected(tmp_path):
    target = tmp_path / "protected"
    target.write_text("unchanged")
    (tmp_path / "identity.json").symlink_to(target)
    with pytest.raises(ValueError):
        prepare_identity(tmp_path, [LOCAL])
    assert target.read_text() == "unchanged"


def test_multiple_vehicles_choose_by_number_and_hide_pin(monkeypatch, tmp_path):
    one = vehicle(tmp_path / "vehicle-1")
    two = vehicle(tmp_path / "vehicle-2")
    with one.serving(), two.serving():
        one.window.renew()
        code = two.window.renew()
        offers = [offer_for(one), offer_for(two)]
        monkeypatch.setattr(setup, "discover", lambda **kwargs: offers)
        monkeypatch.setattr(setup, "_code", lambda out: code)
        output = io.StringIO()
        inputs = iter(["9", "2"])
        selected = setup.pair_station(tmp_path / "station", input_fn=lambda _: next(inputs), out=output)
        assert selected.robot.robot_id == two.identity.name and not one.window.paired
        assert one.identity.name in output.getvalue() and two.identity.name in output.getvalue()
        assert "配置文件路径" not in output.getvalue()


def test_ordinary_station_menu_never_asks_for_a_path(monkeypatch, tmp_path):
    from fireclaw_core.infra.user_setup import handle_setup
    from fireclaw_core.mission.mission_cli import build_parser

    prompts = []
    choices = iter(["3", "", "q"])

    def answer(prompt):
        prompts.append(prompt)
        return next(choices)

    monkeypatch.setattr(setup, "discover", lambda **kwargs: [])
    out = io.StringIO()
    args = build_parser().parse_args(["setup", "--runtime-root", str(tmp_path)])
    assert handle_setup(args, stdin_is_tty=True, input_fn=answer, out=out) == 0
    assert "未发现车辆" in out.getvalue() and "已取消配对" in out.getvalue()
    assert "配置文件路径" not in "".join(prompts)
    assert not (tmp_path / "station").exists()


@pytest.mark.parametrize("flags", [["--json"], ["--no-start"], ["--hardware-only"], ["--auto-vehicle"]])
def test_vehicle_link_never_emits_codes_to_reports_or_ambiguous_modes(tmp_path, flags):
    from fireclaw_core.infra.user_setup import handle_setup
    from fireclaw_core.mission.mission_cli import build_parser

    args = build_parser().parse_args(["setup", "--vehicle-link", "--runtime-root", str(tmp_path), *flags])
    output = io.StringIO()
    assert handle_setup(args, out=output, stdin_is_tty=True) == 2
    assert "配对码  " not in output.getvalue() and not (tmp_path / "vehicle-link").exists()
