#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
extract_sa_key.py — 从运行中的 ais 进程提取 super-agent 本地签名密钥
（TeleAgent 3.0.0+ 适配版，组合方案）

背景：
  新版架构 Electron → ais → super-agent(4397)。签名密钥由 ais 持有（跨 ais 重启稳定，
  但 TeleAgent/super-agent 重启后换新），不出现在环境变量或磁盘文件中。
  旧版 8088 代理通过 pgrep scheduler 读环境变量的方案完全失效。

提取原理（全部本机完成，无外部传输）：
  1. 找 ais PID（官方 process.json 优先；沙箱中 pgrep 失效，须用 ps 兜底）
  2. sudo tcpdump 抓 4397-4399 入向流量 ~22 秒，提取 ais 发出的真实签名请求
     （X-Sa-* 头、真实字节流，优先无 query 的 GET——干净样本）
  3. sudo lldb attach + save-core 转储 ais 堆内存（带超时自恢复，防止冻结 ais）
  4. 堆内 43 位 base64url 样式串作候选（密钥被多处引用，出现≥2次者优先）
  5. 以 "local-v1\\n{method}\\n{path}\\n{ts}\\n{nonce}" 的 HMAC-SHA256(base64url)
     对样本验签，命中后交叉验证其余样本
  6. 对 super-agent 实机验证（GET /plugin），通过后原子写入 session.key（600）
  7. 立即删除核心转储与 pcap（含敏感数据，不留痕）

用法：
  python3 extract_sa_key.py          # 提取并写入 session.key
  python3 extract_sa_key.py --check  # 只验证 session.key 当前密钥是否有效

依赖：sudo NOPASSWD（lldb/tcpdump 以 root 运行）、lldb、tcpdump。
退出码：0=成功 1=前置条件失败 2=无key文件 3=端口不可达 4=key失效
        5=转储失败 6=无样本 7=爆破未命中 8=实机验证失败
"""
import re, os, sys, json, hmac, hashlib, base64, subprocess, tempfile, time, uuid
import urllib.request, urllib.error

PROXY_DIR = os.path.dirname(os.path.abspath(__file__))
KEY_FILE = os.path.join(PROXY_DIR, "session.key")
PORTS = (4397, 4398, 4399)
CAP_SECONDS = 22           # 抓包窗口
LOCK_FILE = "/tmp/extract_sa_key.lock"

def b64u(d):
    return base64.urlsafe_b64encode(d).decode().rstrip("=")

def log(msg):
    print(f"[extract_sa_key] {msg}", file=sys.stderr, flush=True)

def _sh(cmd, timeout=None):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)

# ------------------------------------------------------------ 进程定位
def find_ais_pid():
    """沙箱中 pgrep 被禁用，用官方 process.json + ps 解析。"""
    try:
        p = os.path.expanduser("~/.local/share/TeleAgent/ais/process.json")
        d = json.load(open(p))
        pid = int(d.get("pid", 0))
        if pid > 0:
            os.kill(pid, 0)
            return str(pid)
    except Exception:
        pass
    try:
        out = _sh(["ps", "aux"], timeout=10).stdout
        for line in out.split("\n"):
            if "runtimes/ais/bin/ais" in line and "grep" not in line and "ps aux" not in line:
                parts = line.split()
                if len(parts) > 1 and parts[1].isdigit():
                    return parts[1]
    except Exception:
        pass
    return None

def find_sa_port():
    for port in PORTS:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2)
            return port
        except urllib.error.HTTPError:
            return port
        except Exception:
            continue
    return None

# ------------------------------------------------------------ 调试器安全
def has_orphan_debugger(pid):
    orphans = []
    try:
        out = _sh(["ps", "aux"], timeout=10).stdout
        for line in out.split("\n"):
            if "grep" in line or "ps aux" in line:
                continue
            if (f"lldb -p " + str(pid)) in line or \
               ("debugserver" in line and "native-regs" in line):
                parts = line.split()
                if len(parts) > 1 and parts[1].isdigit():
                    orphans.append(parts[1])
    except Exception:
        pass
    return orphans

def _cleanup_debuggers(pid):
    """清理残留调试器并尽力恢复目标进程运行。"""
    for sig in ("-TERM", "-KILL"):
        orphans = has_orphan_debugger(pid)
        if not orphans:
            break
        for opid in orphans:
            try:
                _sh(["sudo", "-n", "kill", sig, opid], timeout=5)
            except Exception:
                pass
        time.sleep(2)
    try:
        _sh(["sudo", "-n", "kill", "-CONT", pid], timeout=5)
    except Exception:
        pass

def dump_core(pid, path):
    """lldb 附加转储；超时自恢复，绝不让 ais 停留在冻结状态。"""
    _cleanup_debuggers(pid)  # 先清残留（若有则放弃本次，防冻结）
    if has_orphan_debugger(pid):
        log("残留调试器清理失败，放弃本次转储")
        return False
    cmd = ["sudo", "-n", "/usr/bin/lldb", "-p", pid, "--batch",
           "-o", f"process save-core {path}", "-o", "detach"]
    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    try:
        p.wait(timeout=90)
    except subprocess.TimeoutExpired:
        log("lldb 转储超时(90s)，温和终止促使 detach...")
        for sig in ("-TERM", "-KILL"):
            try:
                _sh(["sudo", "-n", "kill", sig, str(p.pid)], timeout=5)
            except Exception:
                pass
            try:
                p.wait(timeout=10)
                break
            except subprocess.TimeoutExpired:
                continue
        _cleanup_debuggers(pid)
        log("已终止调试器并恢复 ais")
        return False
    _cleanup_debuggers(pid)  # 正常退出也作兜底清理
    ok = os.path.exists(path) and os.path.getsize(path) > 1_000_000
    if not ok:
        try:
            _sh(["sudo", "-n", "kill", "-CONT", pid], timeout=5)
        except Exception:
            pass
        return False
    try:
        _sh(["sudo", "-n", "chmod", "644", path], timeout=30)
    except Exception:
        pass
    return ok

# ------------------------------------------------------------ 抓包取样
def capture_samples(port):
    """抓包提取真实签名请求样本。返回样本列表（优先无 query 的 GET）。"""
    pcap = tempfile.mktemp(prefix="sa_cap_", suffix=".pcap", dir="/tmp")
    filter_ = " or ".join(f"tcp dst port {p}" for p in PORTS)
    p = subprocess.Popen(["sudo", "-n", "tcpdump", "-i", "lo0", filter_,
                          "-s", "0", "-w", pcap],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(CAP_SECONDS)
    try:
        _sh(["sudo", "-n", "kill", "-INT", str(p.pid)], timeout=5)
        p.wait(timeout=10)
    except Exception:
        p.kill()
    time.sleep(1)
    try:
        out = _sh(["sudo", "-n", "tcpdump", "-r", pcap, "-A", "-nn"], timeout=90).stdout
        data = out.encode("utf-8", "ignore")
    except Exception:
        data = b""
    finally:
        try:
            _sh(["sudo", "-n", "rm", "-f", pcap], timeout=15)
        except Exception:
            pass
    pat = re.compile(
        rb'(GET|POST|PUT|DELETE) (\S+?) HTTP/1\.1\r?\n[^\x00]{0,800}?'
        rb'X-Sa-Nonce: ([A-Za-z0-9]+)\r?\n[^\x00]{0,200}?'
        rb'X-Sa-Signature: ([A-Za-z0-9_\-]{43})\r?\n[^\x00]{0,150}?'
        rb'X-Sa-Timestamp: (\d+)')
    samples = [{'method': m.decode(), 'path': p.decode(), 'nonce': n.decode(),
                'sig': s.decode(), 'ts': t.decode()}
               for m, p, n, s, t in pat.findall(data)]
    simple = [s for s in samples if '?' not in s['path'] and s['method'] == 'GET']
    return (simple or samples)

# ------------------------------------------------------------ 验签工具
def sign_of(key: bytes, sample: dict) -> str:
    payload = f"local-v1\n{sample['method']}\n{sample['path']}\n{sample['ts']}\n{sample['nonce']}"
    return b64u(hmac.new(key, payload.encode(), hashlib.sha256).digest())

def verify_key_live(key, port):
    try:
        ts = str(int(time.time() * 1000))
        nonce = uuid.uuid4().hex[:24]
        sample = {'method': 'GET', 'path': '/plugin', 'ts': ts, 'nonce': nonce}
        req = urllib.request.Request(f"http://127.0.0.1:{port}/plugin")
        sig = sign_of(key.encode(), sample)
        for k, v in {"X-SA-Sign-Version": "local-v1", "X-SA-Timestamp": ts,
                     "X-SA-Nonce": nonce, "X-SA-Signature": sig}.items():
            req.add_header(k, v)
        return urllib.request.urlopen(req, timeout=5).status == 200
    except Exception:
        return False

# ------------------------------------------------------------ 主流程
def acquire_lock():
    """轻量文件锁，防并发调用。"""
    import fcntl
    try:
        lf = open(LOCK_FILE, "w")
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lf
    except Exception:
        log("另一提取进程正在运行，跳过")
        return None

def main():
    lock = acquire_lock()
    try:
        _main()
    finally:
        if lock:
            lock.close()
            try:
                os.unlink(LOCK_FILE)
            except OSError:
                pass

def _main():
    if "--check" in sys.argv:
        if not os.path.exists(KEY_FILE):
            log("session.key 不存在")
            sys.exit(2)
        key = open(KEY_FILE).read().strip()
        port = find_sa_port()
        if not port:
            log("super-agent 端口不可达(4397-4399)")
            sys.exit(3)
        ok = verify_key_live(key, port)
        log(f"当前密钥({key[:6]}...)验证: {'有效' if ok else '无效(需重新提取)'}")
        sys.exit(0 if ok else 4)

    pid = find_ais_pid()
    if not pid:
        log("未找到 ais 进程，请确保 TeleAgent 正在运行")
        sys.exit(1)
    port = find_sa_port()
    if not port:
        log("super-agent 端口不可达(4397-4399)")
        sys.exit(1)
    log(f"ais PID={pid}, super-agent 端口={port}")

    # 1) 抓真实样本
    log(f"抓包 {CAP_SECONDS}s 获取签名样本...")
    samples = capture_samples(port)
    if len(samples) < 1:
        log("抓包内无签名请求（ais 空闲？稍后重试或手动触发任意会话活动）")
        sys.exit(6)
    log(f"获得 {len(samples)} 条样本（首条 {samples[0]['method']} {samples[0]['path'][:50]}）")

    # 2) 堆转储
    core_path = tempfile.mktemp(prefix="sa_key_core_", suffix=".core", dir="/tmp")
    log(f"转储 ais(PID={pid}) 内存...")
    try:
        if not dump_core(pid, core_path):
            sys.exit(5)
        with open(core_path, "rb") as f:
            data = f.read()
    finally:
        try:
            _sh(["sudo", "-n", "rm", "-f", core_path], timeout=30)
        except Exception:
            pass
    log(f"转储 {len(data)/1e6:.1f}MB 已读取并删除")

    # 3) 候选提取与验签
    cands = {}
    for m in re.finditer(rb'[A-Za-z0-9_\-]{43}', data):
        cands[m.group()] = cands.get(m.group(), 0) + 1
    strong = [c for c, n in cands.items() if n >= 2 and re.search(rb'[A-Z]', c)
              and re.search(rb'[a-z]', c) and re.search(rb'[0-9]', c)]
    weak = [c for c in cands if c not in strong]
    log(f"候选：强 {len(strong)} / 弱 {len(weak)}")

    s0 = samples[0]
    target = s0['sig']
    found = None
    for pool in (strong, weak):
        for c in pool:
            if sign_of(c, s0) == target:
                found = c
                break
        if found:
            break
    if not found:
        log("验签未命中（格式可能变化，需更新本脚本）")
        sys.exit(7)

    # 4) 交叉验证
    if len(samples) > 1:
        ok = all(sign_of(found, s) == s['sig'] for s in samples[1:])
        if not ok:
            log("多样本交叉验证失败（样本可能混入异常流量）")
            sys.exit(8)

    # 5) 实机验证 + 写盘
    key = found.decode()
    if not verify_key_live(key, port):
        log("内存认证命中但实机验证失败（super-agent 恰在重启换key？稍后重试）")
        sys.exit(8)
    tmp = KEY_FILE + ".tmp"
    with open(tmp, "w") as f:
        f.write(key)
    os.chmod(tmp, 0o600)
    os.replace(tmp, KEY_FILE)
    log(f"密钥已写入 session.key（{key[:6]}...，端口{port}验证通过）")
    print(key)
    sys.exit(0)

if __name__ == "__main__":
    main()
