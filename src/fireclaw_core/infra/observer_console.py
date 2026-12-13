"""Loopback-only status view for a paired vehicle. No dispatch or control routes."""

from __future__ import annotations

from datetime import datetime, timezone
from html import escape
from http.server import BaseHTTPRequestHandler
import webbrowser

from fireclaw_core.gateway.transport import GatewayTlsServerConfig, create_gateway_http_server
from fireclaw_core.infra.station_setup import StationConnection
from fireclaw_core.infra.vehicle_adaptation import _HINTS, _LABELS, reading_detail


def sensor_summary(data: dict) -> tuple[str, str, list[tuple[str, str, bool]]]:
    """Share the same freshness check and labels between web and terminal."""
    readings = data["readings"] or {}
    pending = data["pending"] or {}
    hint = _HINTS.get(data.get("reason"), "")
    stamp = data.get("observed_at")
    when = "等待采样"
    if stamp:
        observed = datetime.fromisoformat(stamp)
        when = observed.astimezone().strftime("%H:%M:%S")
        if abs((datetime.now(timezone.utc) - observed).total_seconds()) > 45:
            readings, pending, hint = {}, {}, "数据时间异常或已过期，请检查两端时钟和车端窗口。"
    rows = [(k, reading_detail(v), True) for k, v in readings.items() if k in _LABELS]
    rows += [(k, _HINTS[v], False) for k, v in pending.items() if k in _LABELS and v in _HINTS]
    return when, hint, rows


def _page(connection: StationConnection) -> bytes:
    try:
        when, hint, rows = sensor_summary(connection.verify()["sensor_status"])
        status, color = "车端在线", "#0f7863"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        rows, when = [], "等待重连"
        hint = "未收到车端状态。请确认车端窗口仍在运行，网络恢复后此页会自动重试。"
        status, color = "连接中断", "#ac500c"
    cells = "".join(
        f'<tr><th>{escape(_LABELS[key])}</th><td class="{"ok" if ok else "pending"}">'
        f'{"已接入" if ok else "待确认"}</td><td>{escape(detail)}</td></tr>'
        for key, detail, ok in rows
    )
    return f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="10"><title>FireClaw · 车端状态</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;color:#132f35;background:#eef2f3;font:16px/1.6 system-ui,sans-serif}}
main{{width:min(880px,94%);margin:auto;padding:5vh 0}}header,section{{display:flex;align-items:center;
justify-content:space-between;gap:12px;flex-wrap:wrap}}b{{font-size:21px;letter-spacing:.02em}}
header span{{color:#47646b}}article{{background:white;border-radius:18px;overflow:hidden;
box-shadow:0 6px 30px #0d2e3510;margin:26px 0 18px}}section{{background:#10363b;color:white;padding:30px}}
h1{{font-size:clamp(20px,4vw,32px);margin:5px 0;font-weight:620}}small{{color:#b1cdd0}}
strong{{background:white;color:{color};border-radius:30px;padding:6px 16px}}
aside{{padding:18px 26px;border-bottom:1px solid #e5edef}}
table{{width:100%;border-collapse:collapse;text-align:left}}th,td{{padding:14px 4%;border-bottom:1px solid #edf1f2}}
th,td:nth-child(2){{white-space:nowrap}}th{{font-weight:600}}.ok{{color:#08725a}}.pending{{color:#ad5913}}
footer{{color:#57737a;font-size:14px}}p{{padding:12px 24px;color:#8a440c;background:#fff4e6;margin:0}}
@media(max-width:550px){{td,th{{padding:12px 6px;font-size:14px}}}}
</style><main><header><b>FireClaw</b><span>上位机　/　车端状态</span></header>
<article><section><div><small>已配对车辆</small><h1>{escape(connection.robot.robot_id)}</h1></div>
<strong>● {status}</strong></section><aside>本次接入 {sum(ok for _, _, ok in rows)} 项　 · 　最近检查 {when}</aside>
{f"<p>{escape(hint)}</p>" if hint else ""}<table>{cells}</table></article>
<footer>只读连接　·　页面每 10 秒刷新　·　未授权行驶或自主探索</footer></main></html>""".encode()


def serve_observer(connection: StationConnection, *, port: int, browser: bool) -> int:
    if not connection.observer:
        raise ValueError("需要只读车端配对。")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                return self.send_error(403)
            if self.path not in ("/", "/console"):
                return self.send_error(404)
            body = _page(connection)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    try:
        with create_gateway_http_server(("127.0.0.1", port), Handler, tls=GatewayTlsServerConfig()) as server:
            url = f"http://127.0.0.1:{server.server_port}/console"
            print(f"车端状态控制台  {url}\n按 Ctrl+C 关闭上位机窗口。", flush=True)
            if browser:
                webbrowser.open(url)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except OSError:
        print("控制台无法启动，请先关闭之前的上位机窗口。")
        return 2
    return 0
