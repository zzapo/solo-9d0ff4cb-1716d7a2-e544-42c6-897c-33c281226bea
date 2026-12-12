"""联调（记录机/副屏）端到端测试。直接运行：python3 -m tests.test_joint -v"""
from __future__ import annotations

import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from app.joint import (JointSession, JointValidationError, SessionStore,
                       parse_batch_payload)
from app.server import BIN_DIR, LIB_DIR, TrialHandler

BASE_DIR = Path(__file__).resolve().parent.parent
BUILD_A = "a" * 32
BUILD_B = "b" * 32
ELF_MAGIC = b"\x7fELF"

RECORDER_BIN = BIN_DIR / "recorder"
DISPLAY_BIN = BIN_DIR / "display"


def make_session(mode: str, probe: str = "A", tare_raw: int = 4) -> JointSession:
    return JointSession(mode, probe, tare_raw, BIN_DIR, LIB_DIR)


class JointArtifactsTest(unittest.TestCase):
    def test_joint_samples_are_linux_elf(self):
        for path in (RECORDER_BIN, DISPLAY_BIN):
            self.assertTrue(path.is_file(), f"缺少联调样例 {path}")
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(4), ELF_MAGIC, f"{path} 不是 ELF")

    def test_healthz_reports_joint_samples(self):
        with _http_server() as (port, _httpd):
            status, data = _http_get(port, "/healthz")
        self.assertEqual(status, 200)
        self.assertTrue(data["joint_samples"]["recorder_exists"])
        self.assertTrue(data["joint_samples"]["display_exists"])


class SharedModeTest(unittest.TestCase):
    """共读：两端从同一条管道取数，试验员指定每点由谁读。"""

    def test_spec_example_display_reads_only_point2(self):
        # 题目场景：A 用原码 4 去皮后送入 7、19、10，副屏只读第 2 点
        session = make_session("shared", "A", 4)
        try:
            result = session.submit_batch([7, 19, 10], ["recorder", "display", "recorder"])
            snap = result["snapshot"]

            # 点号从 1 起
            self.assertEqual([p["point"] for p in result["points"]], [1, 2, 3])
            # 力值由原插件（A，倍率 2）换算：(7-4)*2=6, (19-4)*2=30, (10-4)*2=12
            self.assertEqual([p["force"] for p in result["points"]], [6, 30, 12])
            for p in result["points"]:
                self.assertEqual(p["function_build_id"], BUILD_A)

            # 副屏只读第 2 点，力值为 30
            self.assertEqual(snap["display"]["read_points"], [{"point": 2, "force": 30}])
            self.assertEqual(snap["display"]["shown_points"], [2])
            # 记录机读到 1、3 两点，峰值为 12
            self.assertEqual(snap["recorder"]["read_points"],
                             [{"point": 1, "force": 6}, {"point": 3, "force": 12}])
            self.assertEqual(snap["recorder"]["peak"], {"point": 3, "force": 12})

            # 两端各自独立进程；共读同一条管道（实测 inode 相同）
            self.assertNotEqual(snap["recorder"]["pid"], snap["display"]["pid"])
            self.assertTrue(snap["pipe"]["same"])
            self.assertEqual(snap["pipe"]["recorder_inode"], snap["pipe"]["display_inode"])
            self.assertGreater(snap["pipe"]["recorder_inode"], 0)
        finally:
            session.close()

    def test_point_numbers_continue_across_batches(self):
        session = make_session("shared", "B", 1)
        try:
            r1 = session.submit_batch([5, 6], None)          # 默认全由记录机读
            r2 = session.submit_batch([7, 8, 9], ["display", "recorder", "display"])
            self.assertEqual([p["point"] for p in r1["points"]], [1, 2])
            self.assertEqual([p["point"] for p in r2["points"]], [3, 4, 5])
            snap = r2["snapshot"]
            self.assertEqual(snap["next_point"], 6)
            # B 倍率 3，去皮 1：记录机读 1、2、4 → (5-1)*3=12, (6-1)*3=15, (8-1)*3=21
            self.assertEqual(snap["recorder"]["peak"], {"point": 4, "force": 21})
            self.assertEqual(snap["display"]["shown_points"], [3, 5])
            for p in r1["points"] + r2["points"]:
                self.assertEqual(p["function_build_id"], BUILD_B)
        finally:
            session.close()

    def test_shared_rejects_split_controls(self):
        session = make_session("shared", "A", 4)
        try:
            for action in ("pause_display", "resume_display",
                           "kill_display_after_read", "restart_display"):
                with self.assertRaises(JointValidationError):
                    session.control(action, 1)
        finally:
            session.close()


class SplitModeTest(unittest.TestCase):
    """分送：记录机不漏不重；副屏可暂停/强停，恢复/重启后补显。"""

    def test_normal_flow_both_ends_get_every_point(self):
        session = make_session("split", "A", 4)
        try:
            r1 = session.submit_batch([7, 19], None)
            r2 = session.submit_batch([10], None)
            snap = r2["snapshot"]
            # 点号跨批连续，两端各收一份（分送管道各自独立，inode 不同）
            self.assertEqual([p["point"] for p in r1["points"] + r2["points"]], [1, 2, 3])
            self.assertFalse(snap["pipe"]["same"])
            # 记录机按序收齐 1..3，不漏不重
            self.assertEqual([p["point"] for p in snap["recorder"]["read_points"]], [1, 2, 3])
            self.assertEqual(snap["recorder"]["peak"], {"point": 2, "force": 30})
            # 副屏正常逐点显示
            self.assertEqual(snap["display"]["shown_points"], [1, 2, 3])
            self.assertEqual(snap["backlog"]["count"], 0)
        finally:
            session.close()

    def test_pause_resume_backfills_first_max_and_last(self):
        session = make_session("split", "A", 4)
        try:
            session.submit_batch([7, 19, 10], None)      # 点 1..3 → 6, 30, 12
            pause = session.control("pause_display", None)
            self.assertTrue(pause["result"]["paused"])
            snap = pause["snapshot"]
            self.assertEqual(snap["display"]["state"], "paused")
            self.assertEqual(snap["display"]["proc_state"], "stopped")

            # 暂停期间送入 3 点：记录机照收，副屏全部积压
            r = session.submit_batch([8, 25, 9], None)   # 点 4..6 → 8, 42, 10
            snap = r["snapshot"]
            self.assertEqual([p["point"] for p in snap["recorder"]["read_points"]],
                             [1, 2, 3, 4, 5, 6])
            self.assertEqual(snap["backlog"]["count"], 3)
            self.assertEqual([p["point"] for p in snap["backlog"]["points"]], [4, 5, 6])
            self.assertEqual(snap["display"]["shown_points"], [1, 2, 3])

            # 恢复：无须新输入，补显首次达最大力值的点(5→42)和末点(6)，其余略过
            resume = session.control("resume_display", None)
            self.assertEqual(resume["result"]["backfilled"], [5, 6])
            snap = resume["snapshot"]
            self.assertEqual(snap["display"]["shown_points"], [1, 2, 3, 5, 6])
            self.assertEqual(snap["backlog"]["count"], 0)

            # 恢复后新点照常逐点显示；显示点号全程严格递增
            r = session.submit_batch([20], None)         # 点 7 → 32
            snap = r["snapshot"]
            shown = snap["display"]["shown_points"]
            self.assertEqual(shown, [1, 2, 3, 5, 6, 7])
            self.assertEqual(shown, sorted(shown))
            self.assertEqual(len(shown), len(set(shown)))
            # 记录机全程不等副屏，峰值来自全部 7 点
            self.assertEqual(snap["recorder"]["peak"], {"point": 5, "force": 42})
        finally:
            session.close()

    def test_kill_at_read_not_shown_then_restart(self):
        session = make_session("split", "A", 4)
        try:
            session.submit_batch([7, 19], None)          # 点 1,2 正常显示
            arm = session.control("kill_display_after_read", 3)
            self.assertEqual(arm["result"]["armed"], 3)
            self.assertEqual(arm["snapshot"]["armed_kill_point"], 3)

            # 点 3 被副屏读到但未显示即被强停；点 4、5 进入积压
            r = session.submit_batch([10, 25, 9], None)  # 点 3..5 → 12, 42, 10
            pts = {p["point"]: p for p in r["points"]}
            self.assertTrue(pts[3]["display"]["read"])
            self.assertTrue(pts[3]["display"]["killed"])
            self.assertFalse(pts[3]["display"]["shown"])
            self.assertTrue(pts[4]["display"]["backlogged"])
            self.assertTrue(pts[5]["display"]["backlogged"])
            snap = r["snapshot"]
            self.assertEqual(snap["display"]["state"], "dead")
            self.assertEqual(snap["display"]["proc_state"], "dead")
            # 已读未显示的点 3 也算积压
            self.assertEqual([p["point"] for p in snap["backlog"]["points"]], [3, 4, 5])
            self.assertEqual(snap["display"]["shown_points"], [1, 2])
            # 记录机不受影响，按序收齐
            self.assertEqual([p["point"] for p in snap["recorder"]["read_points"]],
                             [1, 2, 3, 4, 5])

            # 重启：全新进程（新 PID），补显首次最大力值点(4→42)与末点(5)
            old_pid = snap["display"]["pid"]
            restart = session.control("restart_display", None)
            self.assertTrue(restart["result"]["restarted"])
            self.assertEqual(restart["result"]["backfilled"], [4, 5])
            snap = restart["snapshot"]
            self.assertNotEqual(snap["display"]["pid"], old_pid)
            self.assertEqual(snap["display"]["generation"], 2)
            self.assertEqual(snap["display"]["state"], "running")
            self.assertEqual(snap["display"]["shown_points"], [1, 2, 4, 5])
            self.assertEqual(snap["backlog"]["count"], 0)

            # 重启后继续正常逐点显示
            r = session.submit_batch([6], None)          # 点 6 → 4
            self.assertEqual(r["snapshot"]["display"]["shown_points"], [1, 2, 4, 5, 6])
        finally:
            session.close()

    def test_arm_then_pause_disarms_on_resume(self):
        # 布防点若在暂停期间被扣进积压，恢复时自动解除布防：
        # 补显重投该点不再触发强停（强停只对“实时读到”生效）
        session = make_session("split", "A", 4)
        try:
            session.submit_batch([7], None)                  # 点 1 → 6
            session.control("kill_display_after_read", 3)    # 布防点 3
            session.control("pause_display", None)
            session.submit_batch([19, 10], None)             # 点 2,3 全积压
            resume = session.control("resume_display", None)
            self.assertEqual(resume["result"]["disarmed"], 3)
            # 积压 {2:30, 3:12}：首达最大力值点 2，末点 3 → 都补显，副屏存活
            self.assertEqual(resume["result"]["backfilled"], [2, 3])
            snap = resume["snapshot"]
            self.assertEqual(snap["display"]["state"], "running")
            self.assertEqual(snap["display"]["shown_points"], [1, 2, 3])
            self.assertIsNone(snap["armed_kill_point"])
            # 后续点照常显示
            r = session.submit_batch([8], None)
            self.assertEqual(r["snapshot"]["display"]["shown_points"], [1, 2, 3, 4])
        finally:
            session.close()

    def test_backfill_single_point_when_last_is_max(self):
        session = make_session("split", "A", 4)
        try:
            session.submit_batch([7], None)              # 点 1 → 6
            session.control("pause_display", None)
            session.submit_batch([8, 30], None)          # 点 2 → 8，点 3 → 52（末点即最大）
            resume = session.control("resume_display", None)
            self.assertEqual(resume["result"]["backfilled"], [3])   # 只补一点
            self.assertEqual(resume["snapshot"]["display"]["shown_points"], [1, 3])
        finally:
            session.close()


class JointValidationTest(unittest.TestCase):
    def test_create_validation(self):
        store = SessionStore(BIN_DIR, LIB_DIR)
        for bad in ({}, {"mode": "shared"}, {"mode": "x", "probe": "A", "tare_raw": 1},
                    {"mode": "shared", "probe": "C", "tare_raw": 1},
                    {"mode": "shared", "probe": "A"},
                    {"mode": "shared", "probe": "A", "tare_raw": "4"},
                    {"mode": "shared", "probe": "A", "tare_raw": True},
                    {"mode": "shared", "probe": "A", "tare_raw": 2 ** 40}):
            with self.assertRaises(JointValidationError, msg=bad):
                store.create(bad)

    def test_batch_validation(self):
        with self.assertRaises(JointValidationError):
            parse_batch_payload({"raw_codes": []})
        with self.assertRaises(JointValidationError):
            parse_batch_payload({"raw_codes": [1, "2"]})
        with self.assertRaises(JointValidationError):
            parse_batch_payload({"raw_codes": [1, 2], "readers": ["recorder"]})
        with self.assertRaises(JointValidationError):
            parse_batch_payload({"raw_codes": [1], "readers": ["nobody"]})

    def test_split_rejects_readers(self):
        session = make_session("split", "A", 4)
        try:
            with self.assertRaises(JointValidationError):
                session.submit_batch([7], ["recorder"])
        finally:
            session.close()

    def test_control_state_machine(self):
        session = make_session("split", "A", 4)
        try:
            session.submit_batch([7, 19], None)
            # 重复暂停 / 恢复未暂停 / 重启未强停的副屏 → 400
            session.control("pause_display", None)
            with self.assertRaises(JointValidationError):
                session.control("pause_display", None)
            with self.assertRaises(JointValidationError):
                session.control("restart_display", None)
            session.control("resume_display", None)
            with self.assertRaises(JointValidationError):
                session.control("resume_display", None)
            # 强停布防点必须尚未到达
            with self.assertRaises(JointValidationError):
                session.control("kill_display_after_read", 2)
            with self.assertRaises(JointValidationError):
                session.control("kill_display_after_read", None)
        finally:
            session.close()

    def test_closed_session_rejects_operations(self):
        session = make_session("shared", "A", 4)
        session.close()
        with self.assertRaises(JointValidationError):
            session.submit_batch([7], None)


class _http_server:
    """起一个临时 HTTP 服务（随机端口）。"""

    def __enter__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), TrialHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self.port, self.httpd

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        return False


def _http_get(port: int, path: str):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    conn.request("GET", path)
    resp = conn.getresponse()
    data = json.loads(resp.read().decode("utf-8"))
    conn.close()
    return resp.status, data


def _http_post(port: int, path: str, body: dict):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    conn.request("POST", path, body=json.dumps(body).encode("utf-8"),
                 headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    data = json.loads(resp.read().decode("utf-8"))
    conn.close()
    return resp.status, data


def _http_delete(port: int, path: str):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    conn.request("DELETE", path)
    resp = conn.getresponse()
    data = json.loads(resp.read().decode("utf-8"))
    conn.close()
    return resp.status, data


class JointHttpApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), TrialHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_full_joint_flow_over_http(self):
        with _http_server() as (port, _):
            # 开启共读联调：A 探头，原码 4 去皮
            status, snap = _http_post(port, "/api/joint/sessions",
                                      {"mode": "shared", "probe": "A", "tare_raw": 4})
            self.assertEqual(status, 200)
            sid = snap["id"]
            try:
                self.assertEqual(snap["mode"], "shared")
                self.assertTrue(snap["pipe"]["same"])

                # 送入 7、19、10，副屏只读第 2 点
                status, batch = _http_post(port, f"/api/joint/sessions/{sid}/batches",
                                           {"raw_codes": [7, 19, 10],
                                            "readers": ["recorder", "display", "recorder"]})
                self.assertEqual(status, 200)
                self.assertEqual([p["force"] for p in batch["points"]], [6, 30, 12])

                # 查询：副屏力值 30，记录机峰值 12
                status, snap = _http_get(port, f"/api/joint/sessions/{sid}")
                self.assertEqual(status, 200)
                self.assertEqual(snap["display"]["read_points"], [{"point": 2, "force": 30}])
                self.assertEqual(snap["recorder"]["peak"], {"point": 3, "force": 12})

                # 会话列表可见
                status, listing = _http_get(port, "/api/joint/sessions")
                self.assertEqual(status, 200)
                self.assertIn(sid, [s["id"] for s in listing["sessions"]])
            finally:
                status, final = _http_delete(port, f"/api/joint/sessions/{sid}")
            self.assertEqual(status, 200)
            self.assertTrue(final["closed"])
            self.assertEqual(final["recorder"]["proc_state"], "dead")
            # 关闭后再访问 → 404
            status, _ = _http_get(port, f"/api/joint/sessions/{sid}")
            self.assertEqual(status, 404)

    def test_split_pause_resume_over_http(self):
        with _http_server() as (port, _):
            status, snap = _http_post(port, "/api/joint/sessions",
                                      {"mode": "split", "probe": "A", "tare_raw": 4})
            sid = snap["id"]
            try:
                _http_post(port, f"/api/joint/sessions/{sid}/batches",
                           {"raw_codes": [7, 19, 10]})
                status, r = _http_post(port, f"/api/joint/sessions/{sid}/control",
                                       {"action": "pause_display"})
                self.assertEqual(status, 200)
                _http_post(port, f"/api/joint/sessions/{sid}/batches",
                           {"raw_codes": [8, 25, 9]})
                status, r = _http_post(port, f"/api/joint/sessions/{sid}/control",
                                       {"action": "resume_display"})
                self.assertEqual(status, 200)
                self.assertEqual(r["result"]["backfilled"], [5, 6])
                self.assertEqual(r["snapshot"]["display"]["shown_points"], [1, 2, 3, 5, 6])
            finally:
                _http_delete(port, f"/api/joint/sessions/{sid}")

    def test_http_400_and_404(self):
        with _http_server() as (port, _):
            status, data = _http_post(port, "/api/joint/sessions",
                                      {"mode": "shared", "probe": "A"})
            self.assertEqual(status, 400)
            self.assertIn("error", data)
            status, _ = _http_post(port, "/api/joint/sessions/nope/batches",
                                   {"raw_codes": [1]})
            self.assertEqual(status, 404)
            status, _ = _http_delete(port, "/api/joint/sessions/nope")
            self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
