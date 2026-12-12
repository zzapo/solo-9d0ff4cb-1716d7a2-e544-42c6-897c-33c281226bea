"""试跑/联调 HTTP 服务（仅依赖 Python 标准库）。

路由：
  GET    /healthz                          健康检查 + 插件库 Build ID 清单
  POST   /api/runs                         提交一轮试跑
  POST   /api/joint/sessions               开启一轮联调（共读 shared / 分送 split）
  GET    /api/joint/sessions               联调会话列表
  GET    /api/joint/sessions/<id>          查询两端 PID、实读点号/力值、记录机峰值、
                                           副屏已显示点号、管道 inode、积压
  POST   /api/joint/sessions/<id>/batches  分批送入原码（点号跨批连续）
  POST   /api/joint/sessions/<id>/control  分送控制：暂停/恢复/强停/重启副屏
  DELETE /api/joint/sessions/<id>          结束联调（回收两个进程）
  GET    /                                 服务说明
"""
from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .build_id import ElfError, read_build_id
from .joint import (JointProcessError, JointValidationError, SessionStore,
                    parse_batch_payload, parse_control_payload)
from .runner import ValidationError, WorkerError, execute_run

BASE_DIR = Path(__file__).resolve().parent.parent
WORKER_BIN = Path(os.environ.get("PROBE_WORKER_BIN", BASE_DIR / "bin" / "probe_worker"))
BIN_DIR = Path(os.environ.get("PROBE_BIN_DIR", BASE_DIR / "bin"))
LIB_DIR = Path(os.environ.get("PROBE_LIB_DIR", BASE_DIR / "lib"))
MAX_BODY = 64 * 1024

# 题目规定的两路插件换算倍率，仅用于 /healthz 自描述
PROBE_FACTORS = {"A": 2, "B": 3}

# 联调会话登记表（进程级，线程安全）
JOINT_SESSIONS = SessionStore(BIN_DIR, LIB_DIR)


class TrialHandler(BaseHTTPRequestHandler):
    server_version = "ProbeTrial/1.1"

    def _send_json(self, status: int, body: dict) -> None:
        data = json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args) -> None:  # 统一带时间戳的访问日志
        print(f"[{self.log_date_time_string()}] {self.address_string()} {fmt % args}", flush=True)

    def _read_json_body(self) -> dict | None:
        """读取并解析 JSON 请求体；失败时已直接回 400，返回 None。"""
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Content-Length 非法"})
            return None
        if length <= 0 or length > MAX_BODY:
            self._send_json(400, {"error": f"请求体长度需在 1..{MAX_BODY} 字节之间"})
            return None
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": f"请求体不是合法 JSON: {exc}"})
            return None

    # ------------------------------------------------------------- GET

    def do_GET(self) -> None:  # noqa: N802 (BaseHTTPRequestHandler 命名)
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            libs = {}
            for ch in ("A", "B"):
                so = LIB_DIR / f"libprobe_{ch.lower()}.so"
                try:
                    libs[ch] = {
                        "library": str(so),
                        "factor": PROBE_FACTORS[ch],
                        "build_id": read_build_id(so),
                    }
                except (OSError, ElfError) as exc:
                    libs[ch] = {"library": str(so), "error": str(exc)}
            self._send_json(200, {
                "status": "ok",
                "worker": str(WORKER_BIN),
                "worker_exists": WORKER_BIN.is_file(),
                "joint_samples": {
                    "recorder": str(BIN_DIR / "recorder"),
                    "display": str(BIN_DIR / "display"),
                    "recorder_exists": (BIN_DIR / "recorder").is_file(),
                    "display_exists": (BIN_DIR / "display").is_file(),
                },
                "libraries": libs,
            })
        elif path == "/":
            self._send_json(200, {
                "service": "拉压台测力探头试跑/联调服务",
                "api": {
                    "POST /api/runs": "提交试跑",
                    "POST /api/joint/sessions": "开启联调（共读 shared / 分送 split）",
                    "POST /api/joint/sessions/<id>/batches": "分批送入原码",
                    "POST /api/joint/sessions/<id>/control": "分送控制（暂停/恢复/强停/重启副屏）",
                    "GET /api/joint/sessions/<id>": "查询两端实测状态",
                    "DELETE /api/joint/sessions/<id>": "结束联调",
                    "GET /healthz": "健康检查",
                },
                "payload_example": {
                    "mode": "mixed",
                    "load_order": ["A", "B"],
                    "operations": [
                        {"channel": "A", "operation": "convert", "raw_code": 10},
                        {"channel": "B", "operation": "convert", "raw_code": 10},
                        {"channel": "A", "operation": "tare", "raw_code": 4},
                        {"channel": "A", "operation": "convert", "raw_code": 10},
                        {"channel": "B", "operation": "convert", "raw_code": 10},
                    ],
                },
                "joint_example": {
                    "create": {"mode": "shared", "probe": "A", "tare_raw": 4},
                    "batch": {"raw_codes": [7, 19, 10],
                              "readers": ["recorder", "display", "recorder"]},
                },
            })
        elif path == "/api/joint/sessions":
            self._send_json(200, {"sessions": JOINT_SESSIONS.list()})
        elif path.startswith("/api/joint/sessions/"):
            session = self._joint_session(path)
            if session is not None:
                self._send_json(200, session.snapshot())
        else:
            self._send_json(404, {"error": f"未知路径 {self.path}"})

    # ------------------------------------------------------------- POST

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/api/runs":
            payload = self._read_json_body()
            if payload is None:
                return
            try:
                report = execute_run(payload, WORKER_BIN, LIB_DIR)
            except ValidationError as exc:
                self._send_json(400, {"error": str(exc)})
            except WorkerError as exc:
                self._send_json(500, {"error": f"试跑执行失败: {exc}"})
            else:
                self._send_json(200, report)
            return

        if path == "/api/joint/sessions":
            payload = self._read_json_body()
            if payload is None:
                return
            try:
                session = JOINT_SESSIONS.create(payload)
            except JointValidationError as exc:
                self._send_json(400, {"error": str(exc)})
            except JointProcessError as exc:
                self._send_json(500, {"error": f"联调启动失败: {exc}"})
            else:
                self._send_json(200, session.snapshot())
            return

        segments = [s for s in path.split("/") if s]
        # /api/joint/sessions/<id>/batches|control
        if (len(segments) == 5 and segments[:3] == ["api", "joint", "sessions"]
                and segments[4] in ("batches", "control")):
            session = JOINT_SESSIONS.get(segments[3])
            if session is None:
                self._send_json(404, {"error": f"未知联调会话 {segments[3]}"})
                return
            payload = self._read_json_body()
            if payload is None:
                return
            try:
                if segments[4] == "batches":
                    raw_codes, readers = parse_batch_payload(payload)
                    result = session.submit_batch(raw_codes, readers)
                else:
                    action, point = parse_control_payload(payload)
                    result = session.control(action, point)
            except JointValidationError as exc:
                self._send_json(400, {"error": str(exc)})
            except JointProcessError as exc:
                self._send_json(500, {"error": f"联调执行失败: {exc}"})
            else:
                self._send_json(200, result)
            return

        self._send_json(404, {"error": f"未知路径 {self.path}"})

    # ------------------------------------------------------------- DELETE

    def do_DELETE(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        segments = [s for s in path.split("/") if s]
        if len(segments) == 4 and segments[:3] == ["api", "joint", "sessions"]:
            session = JOINT_SESSIONS.remove(segments[3])
            if session is None:
                self._send_json(404, {"error": f"未知联调会话 {segments[3]}"})
                return
            self._send_json(200, session.close())
            return
        self._send_json(404, {"error": f"未知路径 {self.path}"})

    # ------------------------------------------------------------- 辅助

    def _joint_session(self, path: str):
        """GET /api/joint/sessions/<id> 的会话查找，未找到时回 404。"""
        segments = [s for s in path.split("/") if s]
        if len(segments) != 4:
            self._send_json(404, {"error": f"未知路径 {self.path}"})
            return None
        session = JOINT_SESSIONS.get(segments[3])
        if session is None:
            self._send_json(404, {"error": f"未知联调会话 {segments[3]}"})
            return None
        return session


def main() -> None:
    host = os.environ.get("PROBE_HOST", "0.0.0.0")
    port = int(os.environ.get("PROBE_PORT", "8080"))
    if not WORKER_BIN.is_file():
        raise SystemExit(f"找不到 worker ELF: {WORKER_BIN}，请先执行 make")
    for sample in ("recorder", "display"):
        if not (BIN_DIR / sample).is_file():
            raise SystemExit(f"找不到联调样例 ELF: {BIN_DIR / sample}，请先执行 make")
    httpd = ThreadingHTTPServer((host, port), TrialHandler)
    httpd.daemon_threads = True
    print(f"试跑/联调服务监听 http://{host}:{port} "
          f"(worker={WORKER_BIN}, bin_dir={BIN_DIR}, lib_dir={LIB_DIR})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
