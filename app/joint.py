"""联调（记录机 / 副屏）会话编排。

每轮联调一个会话：试验员选定模式（共读 shared / 分送 split）、探头（A/B）
与去皮原码；服务启动记录机、副屏两个 ELF 样例进程（各自 dlopen 同一款原
插件并去皮），随后分批送入原码，点号从 1 起跨批连续，力值全部由进程内的
原插件换算。

共读 shared：两端从同一条管道取数（各自 fstat 实测管道 inode 回报），
            试验员按点指定由谁读。
分送 split：服务把每点分别送达两端。记录机不等副屏，按序收齐每批力值
            （不漏不重，记录机自校验点号连续）；副屏可暂停（SIGSTOP），
            也可在“读到指定点但尚未显示”时被强停（SIGKILL）。副屏恢复
            （SIGCONT）或重启（新进程）后，服务从积压中补显“首次达到
            最大力值的点”和“末点”，其余略过；已读未显示的点也算积压；
            显示点号全程严格递增。
"""
from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path

MODE_SHARED = "shared"   # 共读
MODE_SPLIT = "split"     # 分送
VALID_MODES = (MODE_SHARED, MODE_SPLIT)
VALID_PROBES = ("A", "B")
ROLES = ("recorder", "display")
VALID_ACTIONS = ("pause_display", "resume_display",
                 "kill_display_after_read", "restart_display")
INT32_MIN, INT32_MAX = -(2 ** 31), 2 ** 31 - 1
IO_TIMEOUT = 10.0


class JointValidationError(ValueError):
    """联调请求参数不合法（映射为 HTTP 400）。"""


class JointProcessError(RuntimeError):
    """记录机/副屏进程故障或协议错误（映射为 HTTP 500）。"""


def _check_int32(value, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise JointValidationError(f"{what} 必须是整数")
    if not (INT32_MIN <= value <= INT32_MAX):
        raise JointValidationError(f"{what} 超出 int32 范围: {value}")
    return value


def _proc_state(pid: int | None) -> str:
    """从 /proc/<pid>/stat 实测进程状态。"""
    if pid is None:
        return "dead"
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="ascii") as fh:
            data = fh.read()
        state = data.rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return "dead"
    return {"R": "running", "S": "sleeping", "D": "disk-sleep",
            "T": "stopped", "t": "stopped", "Z": "zombie"}.get(state, state)


@dataclass
class Endpoint:
    """一个联调进程（记录机或副屏）及其行协议通道。

    注意：副屏会连续吐出 READ+SHOWN 两行，不能依赖
    ``proc.stdout.readline()``（其内部缓冲会让 select 误判无数据），
    这里用 os.read + 自带行缓冲。
    """

    role: str
    proc: subprocess.Popen
    ready: dict
    generation: int = 1
    _buf: bytes = field(default_factory=bytes, repr=False)

    @property
    def pid(self) -> int:
        return self.proc.pid

    def send_line(self, line: str) -> None:
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.write((line + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except (BrokenPipeError, ValueError) as exc:
            raise JointProcessError(f"{self.role}（pid {self.pid}）控制通道已断开") from exc

    def _readline(self, timeout: float) -> str:
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        while b"\n" not in self._buf:
            ready, _, _ = select.select([fd], [], [], timeout)
            if not ready:
                raise JointProcessError(f"{self.role}（pid {self.pid}）响应超时")
            try:
                chunk = os.read(fd, 4096)
            except OSError as exc:
                raise JointProcessError(f"{self.role}（pid {self.pid}）读取失败: {exc}") from exc
            if not chunk:
                raise JointProcessError(f"{self.role}（pid {self.pid}）提前退出")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return line.decode("utf-8", "replace")

    def read_event(self, timeout: float = IO_TIMEOUT) -> tuple[str, dict]:
        line = self._readline(timeout)
        kind, _, payload = line.partition("\t")
        try:
            msg = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise JointProcessError(f"{self.role} 返回了无法解析的行: {line!r}") from exc
        if kind == "ERROR":
            raise JointProcessError(
                f"{self.role} 错误[{msg.get('stage')}]: {msg.get('message')}")
        return kind, msg

    def expect(self, kind: str, timeout: float = IO_TIMEOUT) -> dict:
        got, msg = self.read_event(timeout)
        if got != kind:
            raise JointProcessError(f"{self.role} 应返回 {kind}，实际返回 {got}: {msg}")
        return msg

    def stop(self) -> None:
        if self.proc.poll() is not None:
            return
        try:
            # 若进程处于暂停（SIGSTOP），先唤醒，保证它能读到 QUIT
            os.kill(self.proc.pid, signal.SIGCONT)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            self.send_line("QUIT")
            self.proc.wait(timeout=5)
        except (JointProcessError, subprocess.TimeoutExpired):
            self.proc.kill()
            self.proc.wait()


def _start_endpoint(binary: Path, role: str, lib: Path, tare_raw: int,
                    extra_argv: list[str], pass_fds: tuple[int, ...] = ()) -> Endpoint:
    argv = [str(binary), "--lib", str(lib), "--tare", str(tare_raw), *extra_argv]
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=pass_fds,
        )
    except OSError as exc:
        raise JointProcessError(f"无法启动 {role} {binary}: {exc}") from exc

    ep = Endpoint(role=role, proc=proc, ready={})
    try:
        line = ep._readline(IO_TIMEOUT)
    except JointProcessError:
        err = b""
        if proc.stderr is not None:
            try:
                err = proc.stderr.read() or b""
            except OSError:
                pass
        proc.kill()
        proc.wait()
        suffix = f"：{err.decode('utf-8', 'replace').strip()}" if err.strip() else ""
        raise JointProcessError(f"{role} 启动失败{suffix}") from None
    kind, _, payload = line.partition("\t")
    try:
        msg = json.loads(payload)
    except json.JSONDecodeError:
        proc.kill()
        proc.wait()
        raise JointProcessError(f"{role} READY 行无法解析: {line!r}") from None
    if kind == "ERROR":
        proc.wait()
        raise JointProcessError(f"{role} 初始化错误[{msg.get('stage')}]: {msg.get('message')}")
    if kind != "READY":
        proc.kill()
        proc.wait()
        raise JointProcessError(f"{role} 未返回 READY，实际返回: {line!r}")
    ep.ready = msg
    return ep


class JointSession:
    """一轮联调：记录机 + 副屏两个进程，以及跨批连续的点号状态。"""

    def __init__(self, mode: str, probe: str, tare_raw: int,
                 bin_dir: Path, lib_dir: Path):
        self.id = uuid.uuid4().hex[:12]
        self.mode = mode
        self.probe = probe
        self.tare_raw = tare_raw
        self._bin_dir = Path(bin_dir)
        self._lib_dir = Path(lib_dir)
        self._lock = threading.RLock()
        self._closed = False

        self.next_point = 1                     # 点号从 1 起，跨批连续
        self.recorder_read: dict[int, int] = {} # 点号 -> 力值（记录机实测）
        self.display_read: dict[int, int] = {}  # 点号 -> 力值（副屏实测，跨重启合并）
        self.display_shown: list[int] = []      # 副屏已显示点号（严格递增）
        self.backlog: list[dict] = []           # 分送积压：[{point, raw, force}]
        self.display_state = "running"          # running | paused | dead
        self.armed_kill: int | None = None      # 已布防的强停点号
        self.display_generations = 1            # 副屏代数（重启 +1）
        self._shared_w: int | None = None       # 共读：共享管道写端

        lib = self._lib_dir / f"libprobe_{probe.lower()}.so"
        if not lib.is_file():
            raise JointProcessError(f"探头插件不存在: {lib}")
        self._lib = lib
        rec_bin = self._bin_dir / "recorder"
        disp_bin = self._bin_dir / "display"
        for b in (rec_bin, disp_bin):
            if not b.is_file():
                raise JointProcessError(f"联调样例不存在: {b}，请先执行 make")
        self._rec_bin, self._disp_bin = rec_bin, disp_bin

        self.recorder: Endpoint | None = None
        self.display: Endpoint | None = None
        try:
            if mode == MODE_SHARED:
                self._spawn_shared()
            else:
                self._spawn_split()
        except Exception:
            self._kill_all()
            raise

    # ------------------------------------------------------------------ 启动

    def _spawn_shared(self) -> None:
        """共读：两端共享同一条管道（读端 fd 同时交给两个进程）。"""
        r, w = os.pipe()
        try:
            self.recorder = _start_endpoint(
                self._rec_bin, "recorder", self._lib, self.tare_raw,
                ["--data-fd", str(r)], pass_fds=(r,))
            try:
                self.display = _start_endpoint(
                    self._disp_bin, "display", self._lib, self.tare_raw,
                    ["--data-fd", str(r)], pass_fds=(r,))
            except Exception:
                self.recorder.stop()
                raise
        finally:
            os.close(r)
        self._shared_w = w
        ino_r = self.recorder.ready.get("pipe_inode")
        ino_d = self.display.ready.get("pipe_inode")
        if ino_r is None or ino_r != ino_d:
            self._kill_all()
            raise JointProcessError(
                f"共读两端实测管道 inode 不一致：记录机 {ino_r} / 副屏 {ino_d}")

    def _spawn_split(self) -> None:
        """分送：两端各自的 stdin 管道，服务逐点分别投递。"""
        self.recorder = _start_endpoint(self._rec_bin, "recorder", self._lib, self.tare_raw, [])
        try:
            self.display = _start_endpoint(self._disp_bin, "display", self._lib, self.tare_raw, [])
        except Exception:
            self.recorder.stop()
            raise

    def _respawn_display(self) -> None:
        """分送重启副屏：全新进程（新 PID），重新装插件、重新去皮。"""
        self.display = _start_endpoint(self._disp_bin, "display", self._lib, self.tare_raw, [])
        self.display.generation = self.display_generations

    # ------------------------------------------------------------------ 批次

    def submit_batch(self, raw_codes: list[int], readers: list[str] | None) -> dict:
        with self._lock:
            self._ensure_open()
            if self.mode == MODE_SHARED:
                points = self._batch_shared(raw_codes, readers)
            else:
                if readers is not None:
                    raise JointValidationError("分送模式每点两端各收一份，不接受 readers")
                points = self._batch_split(raw_codes)
            return {"session": self.id, "mode": self.mode,
                    "points": points, "snapshot": self.snapshot()}

    def _batch_shared(self, raw_codes: list[int], readers: list[str] | None) -> list[dict]:
        if readers is None:
            readers = ["recorder"] * len(raw_codes)   # 默认全部由记录机读
        if len(readers) != len(raw_codes):
            raise JointValidationError("readers 与 raw_codes 长度必须一致")
        for r in readers:
            if r not in ROLES:
                raise JointValidationError(f"readers 取值必须是 {ROLES} 之一")

        points = []
        assert self._shared_w is not None
        for raw, reader in zip(raw_codes, readers):
            n = self.next_point
            try:
                os.write(self._shared_w, f"{n}\t{raw}\n".encode("ascii"))
            except OSError as exc:
                raise JointProcessError(f"写入共享管道失败: {exc}") from exc
            ep = self.recorder if reader == "recorder" else self.display
            ep.send_line("READ")
            ev = ep.expect("READ")
            if ev.get("point") != n:
                raise JointProcessError(
                    f"{reader} 实读点号 {ev.get('point')} 与投递点号 {n} 不符")
            force = ev["force"]
            if reader == "recorder":
                self.recorder_read[n] = force
            else:
                self.display_read[n] = force
                shown = ep.expect("SHOWN")   # 共读：副屏读到即显示
                if shown.get("point") != n:
                    raise JointProcessError(f"副屏显示点号 {shown.get('point')} 与 {n} 不符")
                self.display_shown.append(n)
            points.append({"point": n, "raw": raw, "reader": reader, "force": force,
                           "function_build_id": ev.get("function_build_id")})
            self.next_point += 1
        return points

    def _batch_split(self, raw_codes: list[int]) -> list[dict]:
        points = []
        for raw in raw_codes:
            n = self.next_point
            # 记录机：不等副屏，每点必达、按序收齐
            self.recorder.send_line(f"POINT\t{n}\t{raw}")
            ev = self.recorder.expect("READ")
            if ev.get("point") != n:
                raise JointProcessError(
                    f"记录机实读点号 {ev.get('point')} 与投递点号 {n} 不符")
            force = ev["force"]
            self.recorder_read[n] = force

            disp = {"delivered": False, "read": False, "shown": False}
            if self.display_state == "running":
                self.display.send_line(f"POINT\t{n}\t{raw}")
                evd = self.display.expect("READ")
                if evd.get("point") != n:
                    raise JointProcessError(
                        f"副屏实读点号 {evd.get('point')} 与投递点号 {n} 不符")
                if evd.get("force") != force:
                    raise JointProcessError(
                        f"点 {n} 两端力值不一致：记录机 {force} / 副屏 {evd.get('force')}")
                self.display_read[n] = force
                disp.update(delivered=True, read=True)
                if self.armed_kill == n:
                    # 已读未显示：副屏已自停，强停（SIGKILL）该进程
                    self.armed_kill = None
                    os.kill(self.display.pid, signal.SIGKILL)
                    self.display.proc.wait()
                    self.display_state = "dead"
                    self.backlog.append({"point": n, "raw": raw, "force": force})
                    disp["killed"] = True
                else:
                    shown = self.display.expect("SHOWN")
                    if shown.get("point") != n:
                        raise JointProcessError(
                            f"副屏显示点号 {shown.get('point')} 与 {n} 不符")
                    self.display_shown.append(n)
                    disp["shown"] = True
            else:
                # 副屏暂停/已强停：服务暂存积压，恢复或重启后补显
                self.backlog.append({"point": n, "raw": raw, "force": force})
                disp["backlogged"] = True
            points.append({"point": n, "raw": raw, "force": force,
                           "recorder": {"read": True}, "display": disp})
            self.next_point += 1
        return points

    # ------------------------------------------------------------------ 控制

    def control(self, action: str, point: int | None) -> dict:
        with self._lock:
            self._ensure_open()
            if self.mode != MODE_SPLIT:
                raise JointValidationError("暂停/强停/恢复/重启是分送模式的联调动作")
            if action == "pause_display":
                result = self._pause_display()
            elif action == "resume_display":
                result = self._resume_display()
            elif action == "kill_display_after_read":
                result = self._arm_kill(point)
            elif action == "restart_display":
                result = self._restart_display()
            else:
                raise JointValidationError(f"action 必须是 {VALID_ACTIONS} 之一")
            return {"session": self.id, "action": action, "result": result,
                    "snapshot": self.snapshot()}

    def _pause_display(self) -> dict:
        if self.display_state != "running":
            raise JointValidationError(f"副屏当前为 {self.display_state}，不能暂停")
        # 批次是同步执行的，此刻副屏没有未完成的点；直接暂停其读取
        os.kill(self.display.pid, signal.SIGSTOP)
        self.display_state = "paused"
        return {"paused": True, "pid": self.display.pid}

    def _resume_display(self) -> dict:
        if self.display_state != "paused":
            raise JointValidationError(f"副屏当前为 {self.display_state}，不能恢复")
        os.kill(self.display.pid, signal.SIGCONT)
        self.display_state = "running"
        disarmed = None
        if self.armed_kill is not None and self.armed_kill < self.next_point:
            # 布防点在暂停期间被扣进积压，“实时读到”的强停条件已不成立；
            # 先解除布防，避免补显重投该点时副屏自停
            disarmed = self.armed_kill
            self.display.send_line("ARM\t-1")
            self.display.expect("ARMED")
            self.armed_kill = None
        return {"resumed": True, "pid": self.display.pid, "disarmed": disarmed,
                "backfilled": self._backfill()}

    def _arm_kill(self, point: int | None) -> dict:
        if self.display_state != "running":
            raise JointValidationError(f"副屏当前为 {self.display_state}，不能布防强停")
        if point is None:
            raise JointValidationError("kill_display_after_read 需要 point 参数")
        _check_int32(point, "point")
        if point < self.next_point:
            raise JointValidationError(
                f"点 {point} 副屏已读过，只能在未到达的点布防（下一点为 {self.next_point}）")
        if self.armed_kill is not None:
            raise JointValidationError(f"已布防点 {self.armed_kill}，请先等其触发或重启会话")
        self.display.send_line(f"ARM\t{point}")
        self.display.expect("ARMED")
        self.armed_kill = point
        return {"armed": point}

    def _restart_display(self) -> dict:
        if self.display_state != "dead":
            raise JointValidationError(f"副屏当前为 {self.display_state}，只能重启被强停的副屏")
        self.display_generations += 1
        self._respawn_display()
        self.display_state = "running"
        return {"restarted": True, "pid": self.display.pid,
                "generation": self.display_generations,
                "backfilled": self._backfill()}

    def _backfill(self) -> list[int]:
        """补显积压：首次达到最大力值的点 + 末点，其余略过（无须新输入）。"""
        if not self.backlog:
            return []
        pts = self.backlog
        fmax = max(p["force"] for p in pts)
        first_max = next(p for p in pts if p["force"] == fmax)
        last = pts[-1]
        targets = [first_max] if first_max["point"] == last["point"] else [first_max, last]
        shown_now = []
        for t in targets:  # 点号升序，且均大于全部已显示点号 → 严格递增
            self.display.send_line(f"POINT\t{t['point']}\t{t['raw']}")
            ev = self.display.expect("READ")
            if ev.get("point") != t["point"] or ev.get("force") != t["force"]:
                raise JointProcessError(f"补显点 {t['point']} 与积压记录不符: {ev}")
            self.display_read[t["point"]] = ev["force"]
            shown = self.display.expect("SHOWN")
            if shown.get("point") != t["point"]:
                raise JointProcessError(f"副屏补显点号 {shown.get('point')} 与 {t['point']} 不符")
            self.display_shown.append(t["point"])
            shown_now.append(t["point"])
        self.backlog = []
        return shown_now

    # ------------------------------------------------------------------ 查询

    def snapshot(self) -> dict:
        with self._lock:
            peak = None
            if self.recorder_read:
                fmax = max(self.recorder_read.values())
                pfirst = min(p for p, f in self.recorder_read.items() if f == fmax)
                peak = {"point": pfirst, "force": fmax}
            disp = self.display
            ino_r = self.recorder.ready.get("pipe_inode") if self.recorder else None
            ino_d = disp.ready.get("pipe_inode") if disp else None
            return {
                "id": self.id,
                "mode": self.mode,
                "probe": self.probe,
                "tare_raw": self.tare_raw,
                "points_sent": self.next_point - 1,
                "next_point": self.next_point,
                "recorder": {
                    "pid": self.recorder.pid if self.recorder else None,
                    "proc_state": _proc_state(self.recorder.pid) if self.recorder else "dead",
                    "read_points": [{"point": p, "force": f}
                                    for p, f in sorted(self.recorder_read.items())],
                    "read_count": len(self.recorder_read),
                    "peak": peak,
                },
                "display": {
                    "pid": disp.pid if disp else None,
                    "state": self.display_state,
                    "proc_state": _proc_state(disp.pid) if disp else "dead",
                    "generation": self.display_generations,
                    "read_points": [{"point": p, "force": f}
                                    for p, f in sorted(self.display_read.items())],
                    "shown_points": list(self.display_shown),
                    "shown_count": len(self.display_shown),
                },
                "pipe": {
                    "recorder_inode": ino_r,
                    "display_inode": ino_d,
                    "same": ino_r is not None and ino_r == ino_d,
                },
                "backlog": {"count": len(self.backlog), "points": list(self.backlog)},
                "armed_kill_point": self.armed_kill,
                "closed": self._closed,
            }

    # ------------------------------------------------------------------ 收尾

    def close(self) -> dict:
        with self._lock:
            if not self._closed:
                self._kill_all()
                self._closed = True
            return self.snapshot()

    def _kill_all(self) -> None:
        for ep in {id(self.recorder): self.recorder,
                   id(self.display): self.display}.values():
            if ep is not None:
                ep.stop()
        if self._shared_w is not None:
            try:
                os.close(self._shared_w)
            except OSError:
                pass
            self._shared_w = None

    def _ensure_open(self) -> None:
        if self._closed:
            raise JointValidationError("会话已关闭")


class SessionStore:
    """联调会话登记表（HTTP 层多线程共享）。"""

    def __init__(self, bin_dir: Path, lib_dir: Path):
        self._bin_dir = Path(bin_dir)
        self._lib_dir = Path(lib_dir)
        self._sessions: dict[str, JointSession] = {}
        self._lock = threading.Lock()

    def create(self, payload: dict) -> JointSession:
        if not isinstance(payload, dict):
            raise JointValidationError("请求体必须是 JSON 对象")
        mode = payload.get("mode")
        if mode not in VALID_MODES:
            raise JointValidationError(f"mode 必须是 {VALID_MODES} 之一（shared=共读, split=分送）")
        probe = payload.get("probe")
        if probe not in VALID_PROBES:
            raise JointValidationError(f"probe 必须是 {VALID_PROBES} 之一")
        if "tare_raw" not in payload:
            raise JointValidationError("缺少去皮原码 tare_raw")
        tare_raw = _check_int32(payload.get("tare_raw"), "tare_raw")

        session = JointSession(mode, probe, tare_raw, self._bin_dir, self._lib_dir)
        with self._lock:
            self._sessions[session.id] = session
        return session

    def get(self, sid: str) -> JointSession | None:
        with self._lock:
            return self._sessions.get(sid)

    def remove(self, sid: str) -> JointSession | None:
        with self._lock:
            return self._sessions.pop(sid, None)

    def list(self) -> list[dict]:
        with self._lock:
            sessions = list(self._sessions.values())
        return [{"id": s.id, "mode": s.mode, "probe": s.probe,
                 "tare_raw": s.tare_raw, "points_sent": s.next_point - 1,
                 "display_state": s.display_state, "closed": s._closed}
                for s in sessions]


def parse_batch_payload(payload: dict) -> tuple[list[int], list[str] | None]:
    """校验分批送码请求：raw_codes 非空整数数组，readers 可选。"""
    if not isinstance(payload, dict):
        raise JointValidationError("请求体必须是 JSON 对象")
    raw_codes = payload.get("raw_codes")
    if not isinstance(raw_codes, list) or not raw_codes:
        raise JointValidationError("raw_codes 必须是非空数组")
    for i, raw in enumerate(raw_codes):
        _check_int32(raw, f"raw_codes[{i}]")
    readers = payload.get("readers")
    if readers is not None:
        if not isinstance(readers, list):
            raise JointValidationError("readers 必须是数组")
        if len(readers) != len(raw_codes):
            raise JointValidationError("readers 与 raw_codes 长度必须一致")
        for r in readers:
            if r not in ROLES:
                raise JointValidationError(f"readers 取值必须是 {ROLES} 之一")
    return raw_codes, readers


def parse_control_payload(payload: dict) -> tuple[str, int | None]:
    if not isinstance(payload, dict):
        raise JointValidationError("请求体必须是 JSON 对象")
    action = payload.get("action")
    if action not in VALID_ACTIONS:
        raise JointValidationError(f"action 必须是 {VALID_ACTIONS} 之一")
    point = payload.get("point")
    if point is not None:
        _check_int32(point, "point")
    return action, point
