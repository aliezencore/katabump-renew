#!/usr/bin/env python3
"""
KataBump 双代理共存常驻启动器: Hysteria2 (UDP) + VLESS+REALITY (TCP) + MyBox 面板
单公网端口 (SERVER_PORT) 三件套, 两个代理节点客户端自动切换:

  UDP 公网端口 ────────────────→ app_hysteria2.py 里的 hysteria2 (节点链接不变)
  TCP 公网端口 ─→ 本脚本分诊器 (读连接第一个字节)
                  ├── 0x16 (TLS) → 127.0.0.1:45454 rust-reality (REALITY)
                  │                非 REALITY 流量由 rust-reality 回落伪装站点
                  └── 其他 (HTTP) → 127.0.0.1:45455 MyBox 面板

客户端: 两个节点 (hy2 + vless) 放进 v2rayN leastPing 负载均衡组自动切换,
哪个协议的路通就用哪个 (如 UDP 被封/限速时自动走 REALITY, 反之亦然)。
日志: 全部输出同时打控制台并写 logs/debug.log, 单文件 100MB, 最多 3 个轮换。
子进程崩溃自动退避重启。节点身份持久化, 重启链接不变。

部署 (KataBump 容器):
  1. app_hysteria2.py 放到容器根目录并改名为 app.py (或用 DUAL_APP_PY 指定路径),
     仓库版已包含两处关键修复 (旧版需手动补, 见 scripts/README.md「双代理部署」):
       a. hysteria 配置 listen 改为 0.0.0.0:{port}
          (原版 :{port} 是 Go 双栈 [::], KataBump 的 NAT 转发 IPv4 UDP 收不到)
       b. start_web_server 支持 HY_WEB_PORT 环境变量把面板绑到 127.0.0.1 内部端口
          (不设该变量时行为与原版一致, 面板绑公网端口)
  2. 本文件放到容器根目录 (如 dual.py), Startup 的 PY FILE 指向它。
  3. 回滚: PY FILE 改回 app.py 即回到纯 Hy2+面板。

环境变量:
  SERVER_PORT / RR_PORT / PORT     公网端口 (必需)
  SERVER_IP / RR_SERVER_ADDRESS    公网地址 (生成 REALITY 链接用, 缺省自动探测)
  DUAL_APP_PY                      Hy2 脚本路径 (默认 ~/app.py, 其次同目录 app_hysteria2.py)
  RR_INTERNAL_PORT                 rust-reality 内部端口 (默认 45454)
  RR_WEB_PORT / HY_WEB_PORT        面板内部端口 (默认 45455, 传给 Hy2 脚本)
  RR_SNI                           强制 REALITY 伪装 SNI (默认自动探测选最快)
  RR_REGENERATE=1                  重建 REALITY 节点身份 (旧链接失效)
  RR_NODE_NAME                     REALITY 节点显示名 (默认 KataBump-reality)
  HY_LOG_DIR                       日志目录 (默认 ~/logs)
参考: 同目录 app.py (REALITY+面板分诊版) 的分诊与节点引导逻辑
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from logging.handlers import RotatingFileHandler
from pathlib import Path

# ---------------------------------------------------------------------------
# 常量与路径
# ---------------------------------------------------------------------------

HOME = Path(os.environ.get("HOME", "/home/container"))


def _resolve_app_py() -> Path:
    override = os.environ.get("DUAL_APP_PY", "").strip()
    if override:
        return Path(override)
    if (HOME / "app.py").is_file():
        return HOME / "app.py"
    sibling = Path(__file__).resolve().parent / "app_hysteria2.py"
    if sibling.is_file():
        return sibling
    return HOME / "app.py"


APP_PY = _resolve_app_py()
HY2_LINK = HOME / ".hysteria2-node" / "client-link.txt"

RR_VERSION = "v1.6.1"
RR_TAG = RR_VERSION
RR_REPO = "jacek4yang/rust-reality"
RR_ASSET = f"rust-reality-{RR_VERSION}-linux-x86_64-musl.tar.gz"
RR_BASE = f"https://github.com/{RR_REPO}/releases/download/{RR_TAG}"
RR_STATE = HOME / ".rust-reality-node" / RR_TAG
RR_BINARY = RR_STATE / "rust-reality"
RR_CONFIG = RR_STATE / "config.json"
RR_META = RR_STATE / "client.json"
RR_LINK = RR_STATE / "client-link.txt"
SNI_CANDIDATES = (
    "www.microsoft.com",
    "www.apple.com",
    "dl.google.com",
    "www.amazon.com",
    "www.cloudflare.com",
    "gateway.icloud.com",
)
PUBLIC_KEY_RE = re.compile(r"REALITY public key for the client:\s*([A-Za-z0-9_-]{40,64})")


def _env_port(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


PUBLIC_PORT = _env_port("RR_PORT", 0) or _env_port("SERVER_PORT", 0) or _env_port("PORT", 0)
RR_PORT_INTERNAL = _env_port("RR_INTERNAL_PORT", 45454)
WEB_PORT = _env_port("RR_WEB_PORT", 0) or _env_port("HY_WEB_PORT", 45455)

# ---------------------------------------------------------------------------
# 日志: 控制台 + 本地轮转文件 (100MB x 3)
# ---------------------------------------------------------------------------

LOG_DIR = Path(os.environ.get("HY_LOG_DIR", str(HOME / "logs")))
LOG_DIR.mkdir(parents=True, exist_ok=True)
_handler = RotatingFileHandler(
    LOG_DIR / "debug.log",
    maxBytes=100 * 1024 * 1024,
    backupCount=2,  # debug.log + .1 + .2 共 3 个
    encoding="utf-8",
)
_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
_logger = logging.getLogger("dual")
_logger.setLevel(logging.INFO)
_logger.propagate = False
_logger.addHandler(_handler)
_log_lock = threading.Lock()


def log(message: str) -> None:
    with _log_lock:
        print(message, flush=True)
        _logger.info(message)


# ---------------------------------------------------------------------------
# rust-reality 安装 (下载 + SHA256 校验, 与参考脚本一致)
# ---------------------------------------------------------------------------

def _run(args: list[str], timeout: float = 15.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, timeout=timeout, check=False,
    )


def _fetch(url: str, timeout: float = 30.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "katabump-dual"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(128 * 1024 * 1024 + 1)


def rr_usable() -> bool:
    if not RR_BINARY.is_file():
        return False
    try:
        os.chmod(RR_BINARY, 0o755)
        out = _run([str(RR_BINARY), "--version"], timeout=5).stdout.strip()
        return out in (f"rust-reality {RR_VERSION}", f"rust-reality {RR_VERSION.lstrip(chr(118))}")
    except Exception:
        return False


def install_rr() -> None:
    if rr_usable():
        log(f"[dual] rust-reality ready: {RR_BINARY}")
        return
    RR_STATE.mkdir(parents=True, exist_ok=True)
    log(f"[dual] installing rust-reality {RR_VERSION} from {RR_BASE}/{RR_ASSET}")
    sums = _fetch(f"{RR_BASE}/SHA256SUMS").decode("utf-8", "replace")
    expected = None
    for line in sums.splitlines():
        fields = line.strip().split()
        if len(fields) >= 2 and fields[-1].lstrip("*") == RR_ASSET:
            expected = fields[0].lower()
    if not expected or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise RuntimeError(f"{RR_ASSET} not listed in SHA256SUMS")
    archive = RR_STATE / RR_ASSET
    data = _fetch(f"{RR_BASE}/{RR_ASSET}", timeout=120)
    if hashlib.sha256(data).hexdigest() != expected:
        raise RuntimeError("rust-reality archive SHA256 mismatch")
    archive.write_bytes(data)
    try:
        with tarfile.open(archive, "r:gz") as tar:
            members = [m for m in tar.getmembers()
                       if m.isfile() and Path(m.name).name == "rust-reality"]
            if len(members) != 1:
                raise RuntimeError("archive must contain exactly one rust-reality binary")
            src = tar.extractfile(members[0])
            if src is None:
                raise RuntimeError("cannot read rust-reality from archive")
            fd, tmp = tempfile.mkstemp(prefix=".rr.", dir=RR_STATE)
            try:
                with os.fdopen(fd, "wb") as out:
                    shutil.copyfileobj(src, out, length=1024 * 1024)
                os.chmod(tmp, 0o755)
                os.replace(tmp, RR_BINARY)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp)
    finally:
        with contextlib.suppress(FileNotFoundError):
            archive.unlink()
    if not rr_usable():
        raise RuntimeError("rust-reality binary cannot execute in this container")
    log(f"[dual] rust-reality ready: {RR_BINARY}")


# ---------------------------------------------------------------------------
# REALITY 节点身份 (持久化, 重启不变)
# ---------------------------------------------------------------------------

def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def _probe_sni(sni: str) -> int | None:
    try:
        result = _run(
            [str(RR_BINARY), "probe-dest", "--target", f"{sni}:443",
             "--server-name", sni, "--timeout-ms", "4000"],
            timeout=6,
        )
        report = json.loads(result.stdout)
        if report.get("compatible") is not True:
            return None
        return int(report["totalMillis"])
    except Exception:
        return None


def _select_sni() -> str:
    forced = os.environ.get("RR_SNI", "").strip()
    if forced:
        latency = _probe_sni(forced)
        if latency is None:
            raise RuntimeError(f"RR_SNI={forced!r} failed probe-dest")
        log(f"[dual] using forced REALITY SNI: {forced} ({latency} ms)")
        return forced
    log(f"[dual] probing REALITY SNI candidates: {', '.join(SNI_CANDIDATES)}")
    results: list[tuple[int, str]] = []
    for sni in SNI_CANDIDATES:
        samples = [v for v in (_probe_sni(sni), _probe_sni(sni)) if v is not None]
        if samples:
            results.append((min(samples), sni))
            log(f"[dual]   {sni}: {min(samples)} ms")
        else:
            log(f"[dual]   {sni}: incompatible/unreachable")
    if not results:
        raise RuntimeError("no compatible REALITY cover found; set RR_SNI")
    latency, sni = min(results)
    log(f"[dual] selected REALITY SNI: {sni} ({latency} ms)")
    return sni


def _apply_profile(config: dict, internal_port: int) -> dict:
    config["log"] = {"level": "error", "output": "stderr"}
    config.setdefault("network", {}).setdefault("dial", {})["mode"] = "ipv4Only"
    runtime = config.setdefault("runtime", {})
    runtime["profile"] = "dedicated"
    runtime["tuning"] = {"mode": "startup", "objective": "throughput"}
    inbound = config["inbounds"][0]
    inbound["port"] = internal_port
    inbound["listen"] = {"mode": "ipv4Only"}
    return config


def _validate_config(path: Path, self_test: bool) -> None:
    result = _run([str(RR_BINARY), "check", "--config", str(path)], timeout=10)
    if result.returncode != 0:
        raise RuntimeError(f"rust-reality check failed: {(result.stderr or result.stdout)[-500:]}")
    if self_test:
        result = _run([str(RR_BINARY), "self-test", "--config", str(path)], timeout=25)
        if result.returncode != 0:
            raise RuntimeError(f"rust-reality self-test failed: {(result.stderr or result.stdout)[-500:]}")


def load_or_create_rr_node() -> dict:
    if os.environ.get("RR_REGENERATE") == "1":
        log("[dual] RR_REGENERATE=1: rebuilding REALITY identity (old links die)")
        for path in (RR_CONFIG, RR_META, RR_LINK):
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
    if RR_CONFIG.exists() and RR_META.exists():
        config = json.loads(RR_CONFIG.read_text("utf-8"))
        meta = json.loads(RR_META.read_text("utf-8"))
        config = _apply_profile(config, RR_PORT_INTERNAL)
        _atomic_write(RR_CONFIG, (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode())
        _validate_config(RR_CONFIG, self_test=False)
        if {"uuid", "shortId", "publicKey", "sni"} <= set(meta):
            return meta
        raise RuntimeError("persisted REALITY meta incomplete; set RR_REGENERATE=1 once")
    sni = _select_sni()
    generated = _run(
        [str(RR_BINARY), "config", "generate", "standalone",
         "--listen", "0.0.0.0", "--port", str(RR_PORT_INTERNAL),
         "--target", f"{sni}:443", "--server-name", sni],
        timeout=10,
    )
    if generated.returncode != 0:
        raise RuntimeError(f"config generate failed: {(generated.stderr or generated.stdout)[-500:]}")
    config = _apply_profile(json.loads(generated.stdout), RR_PORT_INTERNAL)
    user = config["inbounds"][0]["settings"]["clients"][0]
    match = PUBLIC_KEY_RE.search(generated.stderr)
    if match is None:
        raise RuntimeError("rust-reality did not return the REALITY public key")
    meta = {
        "version": RR_VERSION,
        "uuid": str(user["id"]),
        "shortId": str(user["shortIds"][0]),
        "publicKey": match.group(1),
        "sni": sni,
    }
    config_data = (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode()
    fd, tmp = tempfile.mkstemp(prefix=".config.", suffix=".json", dir=RR_STATE)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(config_data)
        _validate_config(Path(tmp), self_test=True)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
    _atomic_write(RR_META, (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode())
    _atomic_write(RR_CONFIG, config_data)
    return meta


def vless_link(meta: dict, host: str, port: int) -> str:
    query = urllib.parse.urlencode(
        {
            "encryption": "none",
            "flow": "xtls-rprx-vision",
            "security": "reality",
            "sni": meta["sni"],
            "fp": "chrome",
            "pbk": meta["publicKey"],
            "sid": meta["shortId"],
            "type": "tcp",
            "headerType": "none",
        },
        safe="",
    )
    name = urllib.parse.quote(os.environ.get("RR_NODE_NAME", "KataBump-reality"), safe="")
    return f"vless://{meta['uuid']}@{host}:{port}?{query}#{name}"


# ---------------------------------------------------------------------------
# 子进程管理 (输出汇入日志, 崩溃自动拉起)
# ---------------------------------------------------------------------------

class Child:
    def __init__(self, name: str, argv: list[str], env: dict):
        self.name = name
        self.argv = argv
        self.env = env
        self.proc: subprocess.Popen | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._supervise, name=self.name, daemon=True)
        self._thread.start()

    def _supervise(self) -> None:
        backoff = 2.0
        while not self._stop.is_set():
            started = time.monotonic()
            log(f"[dual] starting {self.name}: {' '.join(self.argv)}")
            try:
                self.proc = subprocess.Popen(
                    self.argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, errors="replace", bufsize=1, env=self.env,
                )
            except OSError as exc:
                log(f"[dual] {self.name} spawn failed: {exc}")
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 30.0)
                continue
            assert self.proc.stdout is not None
            for line in self.proc.stdout:
                log(f"[{self.name}] {line.rstrip()}")
            code = self.proc.wait()
            if self._stop.is_set():
                break
            if time.monotonic() - started > 60:
                backoff = 2.0
            log(f"[dual] {self.name} exited code={code}, restarting in {backoff:.0f}s")
            self._stop.wait(backoff)
            backoff = min(backoff * 2, 30.0)

    def stop(self) -> None:
        self._stop.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


# ---------------------------------------------------------------------------
# TCP 分诊器: 首字节 0x16 (TLS) → REALITY, 其他 → 面板
# ---------------------------------------------------------------------------

async def _splice(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        with contextlib.suppress(Exception):
            writer.close()


async def _handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    peer = writer.get_extra_info("peername")
    try:
        first = await asyncio.wait_for(reader.read(1), timeout=10)
        if not first:
            writer.close()
            return
        target_port = RR_PORT_INTERNAL if first[0] == 0x16 else WEB_PORT
        up_reader, up_writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", target_port), timeout=5
        )
        up_writer.write(first)
        await up_writer.drain()
        await asyncio.gather(
            _splice(reader, up_writer),
            _splice(up_reader, writer),
        )
    except Exception as exc:
        log(f"[dual] demux {peer}: {type(exc).__name__}: {exc}")
        with contextlib.suppress(Exception):
            writer.close()


async def _demux_server() -> None:
    server = await asyncio.start_server(_handle_client, "0.0.0.0", PUBLIC_PORT)
    log(f"[dual] tcp demux listening on 0.0.0.0:{PUBLIC_PORT} "
        f"(TLS->{RR_PORT_INTERNAL} reality, HTTP->{WEB_PORT} panel)")
    async with server:
        await server.serve_forever()


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def detect_public_ip() -> str:
    value = (os.environ.get("RR_SERVER_ADDRESS") or os.environ.get("SERVER_IP") or "").strip("[] ")
    if value:
        return value
    try:
        req = urllib.request.Request("https://api.ipify.org", headers={"User-Agent": "katabump-dual"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.read(64).decode("utf-8", "replace").strip()
    except Exception:
        return ""


def app_python() -> str:
    venv = HOME / ".venv" / "bin" / "python"
    return str(venv) if venv.is_file() else sys.executable


def main() -> int:
    if not PUBLIC_PORT:
        log("[dual] SERVER_PORT missing, cannot start")
        return 1
    public_ip = detect_public_ip()
    log("=" * 60)
    log(f"[dual] dual-proxy launcher: public {public_ip or '?'}:{PUBLIC_PORT} "
        f"(TCP demux + UDP HY2)")

    install_rr()
    meta = load_or_create_rr_node()
    if public_ip:
        link = vless_link(meta, public_ip, PUBLIC_PORT)
        _atomic_write(RR_LINK, (link + "\n").encode())
        log(f"[dual] REALITY node: {link}")
    if HY2_LINK.is_file():
        log(f"[dual] HY2 node: {HY2_LINK.read_text('utf-8', 'replace').strip()}")
    log("[dual] client: put both nodes in a v2rayN leastPing balancer group")

    base_env = os.environ.copy()
    base_env["PYTHONUNBUFFERED"] = "1"
    base_env["HYSTERIA_LOG_LEVEL"] = "debug"
    # 面板挪到内部端口, 公网 TCP 交给分诊器 (两种变量名都给, app.py 认哪个用哪个)
    base_env["RR_WEB_PORT"] = str(WEB_PORT)
    base_env["HY_WEB_PORT"] = str(WEB_PORT)
    app_env = dict(base_env)

    children = [
        Child("app", [app_python(), str(APP_PY)], app_env),
        Child("rr", [str(RR_BINARY), "serve", "--config", str(RR_CONFIG)], base_env),
    ]
    for child in children:
        child.start()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    stop_event = threading.Event()

    def _shutdown(signum, _frame):
        log(f"[dual] signal {signum}, shutting down")
        stop_event.set()
        loop.call_soon_threadsafe(loop.stop)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    try:
        loop.run_until_complete(_demux_server())
    except (KeyboardInterrupt, RuntimeError):
        pass
    finally:
        for child in children:
            child.stop()
        loop.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
