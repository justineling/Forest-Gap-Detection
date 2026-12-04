# -*- coding: utf-8 -*-
"""执行单 13.2 · P0-2：本机影像服务加固的验收测试。

起一个真的 HTTP 服务（随机端口、合成小影像），按执行单逐条模拟"浏览器里任意网页"
能发出的请求，确认五层防线都在：

  1. 令牌：无 / 错 → 401；对 → 正常
  2. Host：evil.example → 403（DNS 重绑定）
  3. CORS：外来来源拿不到 Allow-Origin；桌面端来源能；text/plain 的 POST → 415
  4. /gaps 指向非 JSON 文件 → 422，响应里**不含**文件字节；gaps 非 .json/.geojson → 400
  5. /export 的 outdir 在允许根之外（含 .. 绕行）→ 403；/switch-source、/allow-root 只认外壳管理令牌

纯本机、秒级，进 check_all --fast。
"""
from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8")

import tile_server as T  # noqa: E402
from test_tile_hotswitch import _make_mini_tif  # noqa: E402

ok_n = fail_n = 0
TOKEN = "t" * 32
ADMIN = "a" * 32
SECRET = b"TOP-SECRET-BYTES-0123456789"


def chk(cond: bool, msg: str, detail: str = "") -> None:
    global ok_n, fail_n
    if cond:
        ok_n += 1
    else:
        fail_n += 1
    print(f"  [{'OK  ' if cond else 'FAIL'}] {msg}" + (f"  ({detail})" if detail else ""))


def req(port: int, method: str, path: str, *, token: str | None = TOKEN, admin: str | None = None,
        host: str | None = None, origin: str | None = None, body: object = None,
        ctype: str = "application/json") -> tuple[int, dict, bytes]:
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    h: dict[str, str] = {"Host": host or f"127.0.0.1:{port}"}
    if token is not None:
        h[T.TOKEN_HEADER] = token
    if admin is not None:
        h[T.ADMIN_HEADER] = admin
    if origin:
        h["Origin"] = origin
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        h["Content-Type"] = ctype
    c.request(method, path, body=data, headers=h)
    r = c.getresponse()
    out = r.read()
    hdrs = {k.lower(): v for k, v in r.getheaders()}
    c.close()
    return r.status, hdrs, out


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="fgd-sec-root-") as rt, \
            tempfile.TemporaryDirectory(prefix="fgd-sec-outside-") as ot:
        root, outside = Path(rt), Path(ot)
        tif = root / "block-a.tif"
        _make_mini_tif(tif, (120, 160, 90), 111.20, 1.19)
        secret = root / "secret.json"          # 后缀合法、内容不是 JSON
        secret.write_bytes(SECRET)
        good = root / "good-gaps.geojson"
        good.write_text(json.dumps({"type": "FeatureCollection", "features": []}), encoding="utf-8")

        T.configure_auth(TOKEN, ADMIN, roots=[root])
        T.Handler.tile_server = T.TileServer(tif, good, cache_size=16, gaps_locked=True)
        T.Handler.log_message = lambda *a, **k: None      # 测试输出别被访问日志淹没
        srv = ThreadingHTTPServer(("127.0.0.1", 0), T.Handler)
        srv.daemon_threads = True
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            print("\n1. 会话令牌")
            chk(req(port, "GET", "/meta", token=None)[0] == 401, "无令牌 → 401")
            chk(req(port, "GET", "/meta", token="x" * 32)[0] == 401, "错令牌 → 401")
            st, _, b = req(port, "GET", "/meta")
            chk(st == 200 and json.loads(b).get("app") == "fgd-tile-server", "正确令牌 → /meta 正常")
            chk(req(port, "GET", "/tiles/0/0/0.png")[0] == 200, "正确令牌 → 瓦片正常")
            chk(req(port, "GET", "/tiles/0/0/0.png", token=None)[0] == 401, "瓦片无令牌 → 401")
            chk(req(port, "GET", "/gaps")[0] == 200, "正确令牌 → /gaps 正常")

            print("\n2. Host 头（DNS 重绑定）")
            chk(req(port, "GET", "/meta", host=f"evil.example:{port}")[0] == 403, "Host: evil.example → 403")
            chk(req(port, "GET", "/meta", host="localhost")[0] == 200, "Host: localhost → 200")

            print("\n3. CORS 与 Content-Type")
            st, h, _ = req(port, "OPTIONS", "/switch-source", token=None, origin="https://evil.example")
            chk("access-control-allow-origin" not in h, "外来来源的预检：没有 Allow-Origin", f"{st}")
            st, h, _ = req(port, "GET", "/meta", origin="https://evil.example")
            chk("access-control-allow-origin" not in h, "外来来源的请求：没有 Allow-Origin")
            st, h, _ = req(port, "OPTIONS", "/meta", token=None, origin="http://tauri.localhost")
            chk(h.get("access-control-allow-origin") == "http://tauri.localhost"
                and "x-fgd-token" in h.get("access-control-allow-headers", "").lower(),
                "桌面端来源的预检：回显 Allow-Origin、允许 X-FGD-Token")
            # 2026-12-05 事故：5173 被占时启动脚本把开发前端换到 5174，白名单没跟上，
            # 预检拿不到 Allow-Origin，第 ① 步卡在"正在加载影像"
            for o in ("http://localhost:5173", "http://localhost:5174", "http://localhost:5199"):
                st, h, _ = req(port, "OPTIONS", "/meta", token=None, origin=o)
                chk(h.get("access-control-allow-origin") == o,
                    f"开发前端换端口后的预检：{o} 放行")
            for o in ("http://localhost:5200", "http://localhost:8080", "http://localhost:05174",
                      "http://localhost:5174.evil.example", "http://localhost.evil.example:5174",
                      "http://127.0.0.1:5174", "https://localhost:5174"):
                st, h, _ = req(port, "OPTIONS", "/meta", token=None, origin=o)
                chk("access-control-allow-origin" not in h, f"开发端口范围外 / 变形来源不放行：{o}")
            st, _, _ = req(port, "POST", "/export", body=b'{"outdir": ""}', ctype="text/plain")
            chk(st == 415, "text/plain 的 POST → 415", str(st))

            print("\n4. /switch-source 与 /gaps")
            st, _, _ = req(port, "POST", "/switch-source", body={"source": str(tif), "gaps": str(secret)})
            chk(st == 403, "没有外壳管理令牌 → /switch-source 403", str(st))
            st, _, _ = req(port, "POST", "/switch-source", admin=ADMIN,
                           body={"source": str(tif), "gaps": str(root / "x.txt"), "gaps_locked": True})
            chk(st == 400, "gaps 不是 .json/.geojson → 400", str(st))
            st, _, _ = req(port, "POST", "/switch-source", admin=ADMIN,
                           body={"source": str(tif), "gaps": str(secret), "gaps_locked": True})
            chk(st == 200, "外壳（管理令牌）热切换 → 200", str(st))
            st, _, b = req(port, "GET", "/gaps")
            chk(st == 422, "gaps 指向非 JSON 文件 → 422", str(st))
            chk(SECRET not in b and b"TOP-SECRET" not in b, "422 响应里不含文件内容")

            print("\n5. 导出目录限制")
            st, _, b = req(port, "POST", "/export", body={"outdir": str(outside)})
            chk(st == 403, "outdir 在允许根之外 → 403", str(st))
            sneaky = str(root / ".." / outside.name)
            st, _, _ = req(port, "POST", "/export", body={"outdir": sneaky})
            chk(st == 403, "outdir 用 .. 绕出允许根 → 403", sneaky)
            st, _, _ = req(port, "POST", "/export", body={"outdir": str(root / "deliver")})
            chk(st != 403, "outdir 在允许根之内 → 不被拦", str(st))
            st, _, _ = req(port, "POST", "/allow-root", body={"path": str(outside)})
            chk(st == 403, "没有外壳管理令牌 → /allow-root 403", str(st))
            st, _, _ = req(port, "POST", "/allow-root", admin=ADMIN, body={"path": str(outside)})
            chk(st == 200, "外壳登记对话框选的目录 → 200", str(st))
            st, _, _ = req(port, "POST", "/export", body={"outdir": str(outside)})
            chk(st != 403, "登记之后同一目录可以导出", str(st))
        finally:
            srv.shutdown()
            srv.server_close()

        print("\n6. N6 数据根隔离（FGD_DATA_ROOT 生效，默认导出与 .tile-cache 不落进程序目录）")
        data_tmp = root / "portable-data"
        data_tmp.mkdir(parents=True, exist_ok=True)
        old_data_root = os.environ.get("FGD_DATA_ROOT")
        os.environ["FGD_DATA_ROOT"] = str(data_tmp)
        try:
            chk(T.data_root().resolve() == data_tmp.resolve(), "FGD_DATA_ROOT 正确覆盖 data_root()")
            got_out = T.export_outdir(None, "wgr17-002").resolve()
            want_out = (data_tmp / "output" / "wgr17-002" / "export").resolve()
            chk(got_out == want_out, "N6 默认导出目录落到数据根而非程序目录", str(got_out))
            plan_cp = T.overview_plan(tif, "copy")
            want_tc = (data_tmp / "output" / ".tile-cache").resolve()
            chk(Path(plan_cp["target_dir"]).resolve() == want_tc,
                "N6 .tile-cache copy 目标落到数据根", str(plan_cp["target_dir"]))
            T.configure_auth(TOKEN, ADMIN)
            chk(T.path_allowed(got_out), "N6 数据根默认导出目录被 path_allowed() 放行")
        finally:
            if old_data_root is None:
                os.environ.pop("FGD_DATA_ROOT", None)
            else:
                os.environ["FGD_DATA_ROOT"] = old_data_root

    print(f"\n{'✅' if fail_n == 0 else '❌'} 通过 {ok_n}，失败 {fail_n}")
    return 0 if fail_n == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
