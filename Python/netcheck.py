#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
netcheck.py - 本地网速体检 / 归因诊断 / 报告生成

一次运行完成：
  1. 采集本机网络环境（接口、网关、DNS、代理、Wi-Fi 信号、邻居 AP、网卡错误）
  2. 分层测试（网关 -> DNS -> 公网 ICMP -> 吞吐 -> 单流/多流 -> 负载下延迟）
  3. 交叉验证（Apple networkQuality / Ookla speedtest-cli / curl 直连与代理）
  4. 评分 + 归因诊断：网速不理想时给出「具体原因 + 数值证据 + 可执行建议」
  5. 生成 HTML / Markdown / JSON 报告，并保留全部原始输出便于复核

仅依赖 Python 3.8+ 标准库与系统自带命令；缺失的工具会自动跳过并降级。
用法：
  python3 netcheck.py                         # 标准体检（约 1-2 分钟）
  python3 netcheck.py --plan 1000/1000       # 按签约带宽判定达成率
  python3 netcheck.py --mode full            # 追加 traceroute / MTU / 多轮复测
  python3 netcheck.py --no-ookla --no-curl   # 只跑系统内置测速
  python3 netcheck.py --out ./myreport       # 指定输出目录
"""

import argparse
import concurrent.futures
import datetime
import html
import json
import math
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import time

VERSION = "1.0.0"
CF_DOWNLOAD = "https://speed.cloudflare.com/__down?bytes=20000000"
CF_DOWNLOAD_FALLBACK = "https://mensura.cdn-apple.com/api/v1/gm/large"

# ---------------------------------------------------------------------------
# 判定阈值：按需直接修改这里
# ---------------------------------------------------------------------------
TH = {
    "default_dl_mbps": 100.0,       # 未指定 --plan 时的通用"可用"基准
    "default_ul_mbps": 20.0,
    "plan_ratio_good": 0.80,        # 实测/签约 >= 80% 视为达标
    "plan_ratio_bad": 0.60,
    "rtt_good_ms": 40.0,
    "rtt_warn_ms": 80.0,
    "rtt_bad_ms": 150.0,
    "loss_warn_pct": 1.0,
    "loss_bad_pct": 3.0,
    "jitter_warn_ms": 20.0,
    "dns_warn_ms": 150.0,
    "dns_bad_ms": 400.0,
    "gw_warn_ms": 10.0,
    "rpm_high": 1000.0,             # 工程参考值：Apple 官方只给出 Low/Medium/High 语义
    "rpm_medium": 300.0,
    "inflation_warn": 2.5,          # 负载自身流 P50 / 空闲 P50
    "inflation_bad": 4.0,
    "rssi_warn_dbm": -67.0,
    "rssi_bad_dbm": -75.0,
    "snr_warn_db": 25.0,
    "snr_bad_db": 15.0,
    "proxy_diff_pct": 30.0,         # 直连 vs 代理吞吐差异阈值
    "score_bad": 70,                # 低于此分判定"不理想"
}

PING_TARGETS = [
    ("1.1.1.1", "Cloudflare DNS"),
    ("8.8.8.8", "Google DNS"),
    ("mensura.cdn-apple.com", "Apple 测速 CDN"),
]
DNS_TARGETS = ["www.apple.com", "www.cloudflare.com", "www.google.com"]


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def run(cmd, timeout=30, env=None):
    """执行外部命令，永不抛异常。返回 dict。"""
    t0 = time.time()
    base = {"rc": -1, "out": "", "err": "", "sec": 0.0, "cmd": " ".join(cmd)}
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout, env=env)
        base["rc"] = p.returncode
        base["out"] = p.stdout.decode("utf-8", "replace")
        base["err"] = p.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as e:
        base["rc"] = 124
        base["out"] = (e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        base["err"] = "TIMEOUT after %ss" % timeout
    except FileNotFoundError:
        base["rc"] = 127
        base["err"] = "command not found: %s" % cmd[0]
    except Exception as e:  # noqa: BLE001
        base["rc"] = -2
        base["err"] = "%s: %s" % (type(e).__name__, e)
    base["sec"] = round(time.time() - t0, 2)
    return base


def has(cmd):
    return shutil.which(cmd) is not None


def pct(values, q):
    if not values:
        return None
    s = sorted(values)
    idx = int(round(q * (len(s) - 1)))
    return round(s[max(0, min(len(s) - 1, idx))], 1)


def median(values):
    vals = [v for v in values if v is not None]
    return round(statistics.median(vals), 1) if vals else None


def fnum(v, digits=1, unit=""):
    if v is None:
        return "—"
    return ("%." + str(digits) + "f%s") % (v, unit)


def esc(s):
    return html.escape(str(s if s is not None else ""))


def step(ctx, text):
    ctx["step_no"] += 1
    sys.stderr.write("  [%d/%d] %s ...\n" % (ctx["step_no"], ctx["total_steps"], text))
    sys.stderr.flush()


def save_raw(ctx, name, res):
    try:
        with open(os.path.join(ctx["raw_dir"], name + ".txt"), "w", encoding="utf-8") as f:
            f.write("# cmd: %s\n# rc=%s elapsed=%ss\n# --- stdout ---\n%s\n# --- stderr ---\n%s\n"
                    % (res["cmd"], res["rc"], res["sec"], res["out"], res["err"]))
    except OSError:
        pass


def parse_ping(text):
    """兼容 macOS / Linux ping 统计输出。"""
    d = {"avg_ms": None, "min_ms": None, "max_ms": None, "jitter_ms": None, "loss_pct": None}
    m = re.search(r"([\d.]+)%\s*packet loss", text)
    if m:
        d["loss_pct"] = float(m.group(1))
    m = re.search(r"=\s*([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+)\s*ms", text)
    if m:
        d["min_ms"], d["avg_ms"], d["max_ms"], d["jitter_ms"] = [float(x) for x in m.groups()]
    else:
        m = re.search(r"=\s*([\d.]+)/([\d.]+)/([\d.]+)\s*ms", text)
        if m:
            d["min_ms"], d["avg_ms"], d["max_ms"] = [float(x) for x in m.groups()]
            d["jitter_ms"] = round(d["max_ms"] - d["min_ms"], 1)
    return d


def ping_host(host, count=5, timeout=12):
    res = run(["ping", "-c", str(count), "-q", host], timeout=timeout)
    d = parse_ping(res["out"] + res["err"])
    d["host"] = host
    d["ok"] = res["rc"] == 0 and d["avg_ms"] is not None
    d["raw"] = res
    return d


# ---------------------------------------------------------------------------
# 1. 环境采集
# ---------------------------------------------------------------------------
def collect_env(ctx):
    M = ctx["m"]
    E = ctx["env"]

    ver = run(["sw_vers", "-productVersion"], timeout=5)
    E["os"] = ("macOS " + ver["out"].strip()) if ver["rc"] == 0 else platform.platform()
    E["hostname"] = platform.node()

    # 默认路由 / 主接口 / 网关
    r = run(["route", "-n", "get", "default"], timeout=8)
    save_raw(ctx, "route_default", r)
    for line in r["out"].splitlines():
        if "gateway:" in line:
            E["gateway"] = line.split(":", 1)[1].strip()
        if "interface:" in line:
            E["iface"] = line.split(":", 1)[1].strip()
    if not E.get("iface"):
        r2 = run(["ip", "route", "get", "1.1.1.1"], timeout=8)
        m = re.search(r"dev\s+(\S+)", r2["out"])
        m2 = re.search(r"via\s+([\d.]+)", r2["out"])
        E["iface"] = m.group(1) if m else "unknown"
        E["gateway"] = m2.group(1) if m2 else None

    # 本机地址
    if E.get("iface"):
        r = run(["ipconfig", "getifaddr", E["iface"]], timeout=5)
        E["local_ip"] = r["out"].strip() or None
        if not E["local_ip"]:
            r = run(["ifconfig", E["iface"]], timeout=5)
            m = re.search(r"inet\s+([\d.]+)", r["out"])
            E["local_ip"] = m.group(1) if m else None

    # DNS 服务器
    r = run(["scutil", "--dns"], timeout=8)
    E["dns_servers"] = list(dict.fromkeys(re.findall(r"nameserver\[\d+\]\s*:\s*([\d.:a-fA-F]+)", r["out"])))[:4]
    if not E["dns_servers"]:
        try:
            with open("/etc/resolv.conf", "r", encoding="utf-8") as f:
                E["dns_servers"] = re.findall(r"^nameserver\s+(\S+)", f.read(), re.M)[:4]
        except OSError:
            E["dns_servers"] = []

    # 系统代理设置
    r = run(["scutil", "--proxy"], timeout=8)
    E["sys_proxy"] = bool(re.search(r"(HTTPEnable|SOCKSEnable|HTTPSEnable)\s*:\s*1", r["out"]))

    # 环境变量代理
    proxy_vars = {}
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        v = os.environ.get(k)
        if v:
            proxy_vars[k] = re.sub(r"://[^/@]*@", "://***@", v.split("?")[0])
    E["proxy_vars"] = proxy_vars
    E["proxy_env"] = bool(proxy_vars)
    M["proxy_env"] = E["proxy_env"]
    if proxy_vars:
        M["proxy_target"] = next(iter(proxy_vars.values()))

    # 隧道 / VPN 接口
    r = run(["ifconfig"], timeout=8)
    tun = re.findall(r"^(utun\d+|ppp\d+|ipsec\d+|tun\d+|tap\d+):", r["out"], re.M)
    E["tunnels"] = tun
    E["vpn_default"] = bool(E.get("iface", "").startswith(("utun", "ppp", "ipsec", "tun", "tap")))

    # Wi-Fi 详细信息
    if has("system_profiler"):
        r = run(["system_profiler", "SPAirPortDataType"], timeout=25)
        save_raw(ctx, "wifi_info", r)
        parse_wifi(r["out"], M, E)

    # 网卡错误计数
    r = run(["netstat", "-i", "-b"], timeout=8)
    if E.get("iface"):
        for line in r["out"].splitlines():
            parts = line.split()
            if len(parts) >= 9 and parts[0] == E["iface"] and "<Link" in line:
                try:
                    E["ierrs"], E["oerrs"], E["coll"] = int(parts[5]), int(parts[8]), int(parts[10])
                except (ValueError, IndexError):
                    pass
                break
    return E


def parse_wifi(text, M, E):
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if "Current Network Information" in line:
            start = i
            break
    if start is None:
        return
    seg = "\n".join(lines[start:start + 18])
    E["wifi_connected"] = True
    m = re.search(r"PHY Mode:\s*(.+)", seg)
    E["wifi_phy"] = m.group(1).strip() if m else None
    m = re.search(r"Channel:\s*(\d+)\s*\(([^)]*)\)", seg)
    if m:
        E["wifi_channel"] = m.group(1)
        E["wifi_band_detail"] = m.group(2).strip()
        E["wifi_band"] = ("2.4GHz" if "2GHz" in m.group(2) else
                          "6GHz" if "6GHz" in m.group(2) else "5GHz")
    m = re.search(r"Signal\s*/\s*Noise:\s*(-?\d+)\s*dBm\s*/\s*(-?\d+)\s*dBm", seg)
    if m:
        M["wifi_rssi"] = int(m.group(1))
        M["wifi_noise"] = int(m.group(2))
        M["wifi_snr"] = M["wifi_rssi"] - M["wifi_noise"]
    m = re.search(r"Transmit Rate:\s*([\d.]+)", seg)
    if m:
        M["wifi_txrate"] = float(m.group(1))
    m = re.search(r"MCS Index:\s*(\d+)", seg)
    E["wifi_mcs"] = m.group(1) if m else None
    m = re.search(r"Security:\s*(.+)", seg)
    E["wifi_security"] = m.group(1).strip() if m else None

    tail_start = None
    for i, line in enumerate(lines):
        if "Other Local Wi-Fi Networks" in line:
            tail_start = i
            break
    if tail_start is not None:
        tail = "\n".join(lines[tail_start:])
        chans = re.findall(r"Channel:\s*(\d+)\s*\(([^)]*)\)", tail)
        M["wifi_neighbors"] = len(chans)
        if E.get("wifi_channel"):
            M["wifi_same_ch"] = sum(1 for c, _ in chans if c == E["wifi_channel"])


# ---------------------------------------------------------------------------
# 2. 分层测试
# ---------------------------------------------------------------------------
def test_gateway(ctx):
    E, M = ctx["env"], ctx["m"]
    if not E.get("gateway"):
        return
    d = ping_host(E["gateway"], count=5)
    save_raw(ctx, "ping_gateway", d["raw"])
    M["gw_avg_ms"], M["gw_loss_pct"], M["gw_jitter_ms"] = d["avg_ms"], d["loss_pct"], d["jitter_ms"]
    ctx["raw"]["gateway_ping"] = d


def test_dns(ctx):
    M = ctx["m"]
    timings, details = [], []
    targets = DNS_TARGETS + ["netcheck-%d.example.com" % int(time.time())]
    for dom in targets:
        t0 = time.time()
        r = run(["dig", "+time=2", "+tries=1", "+short", dom, "A"], timeout=6)
        dt = (time.time() - t0) * 1000
        if r["rc"] == 0:
            timings.append(dt)
            details.append({"domain": dom, "ms": round(dt, 1), "answers": len(r["out"].strip().splitlines())})
        save_raw(ctx, "dns_" + re.sub(r"[^A-Za-z0-9_.-]", "_", dom), r)
    M["dns_ms"] = median(timings)
    M["dns_details"] = details


def test_public_ping(ctx):
    M = ctx["m"]
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        futs = {ex.submit(ping_host, h, 5): (h, name) for h, name in PING_TARGETS}
        for fut in concurrent.futures.as_completed(futs):
            h, name = futs[fut]
            try:
                d = fut.result()
            except Exception:
                continue
            d["label"] = name
            results.append(d)
            save_raw(ctx, "ping_public_" + re.sub(r"[^A-Za-z0-9_.-]", "_", h), d["raw"])
    ctx["raw"]["public_ping"] = results
    ok = [d for d in results if d["ok"]]
    M["pub_avg_ms"] = median([d["avg_ms"] for d in ok])
    M["pub_jitter_ms"] = median([d["jitter_ms"] for d in ok])
    M["pub_loss_pct"] = median([d["loss_pct"] for d in results if d["loss_pct"] is not None])
    M["pub_unreachable"] = [d["host"] for d in results if not d["ok"]]


def test_network_quality(ctx):
    """Apple networkQuality -c：主吞吐数据源 + 负载下延迟分布 + RPM。"""
    M, E = ctx["m"], ctx["env"]
    if not has("networkQuality"):
        ctx["notes"].append("缺少 networkQuality（需 macOS Monterey+），吞吐改由其他来源评估")
        return
    cmd = ["networkQuality", "-c", "-M", "45"]
    if ctx["args"].iface:
        cmd += ["-I", ctx["args"].iface]
    r = run(cmd, timeout=85)
    save_raw(ctx, "networkQuality", r)
    try:
        data = json.loads(r["out"])
    except (ValueError, TypeError):
        m = re.search(r"\{.*\}", r["out"], re.S)
        try:
            data = json.loads(m.group(0)) if m else {}
        except (ValueError, TypeError):
            data = {}
    if not data or "error_domain" in data:
        ctx["notes"].append("networkQuality 未返回有效结果（rc=%s）：%s" % (r["rc"], r["err"][:120]))
        return
    ctx["raw"]["nq"] = data

    M["nq_dl_mbps"] = round(data.get("dl_throughput", 0) / 1e6, 2) if data.get("dl_throughput") else None
    M["nq_ul_mbps"] = round(data.get("ul_throughput", 0) / 1e6, 2) if data.get("ul_throughput") else None
    M["dl_mbps"] = M["nq_dl_mbps"]
    M["ul_mbps"] = M["nq_ul_mbps"]
    M["rpm"] = round(data["responsiveness"], 1) if data.get("responsiveness") else None
    M["base_rtt_ms"] = round(data["base_rtt"], 1) if data.get("base_rtt") else None
    M["nq_endpoint"] = data.get("test_endpoint")
    M["nq_dl_flows"] = data.get("dl_flows")
    M["nq_ul_flows"] = data.get("ul_flows")
    M["nq_duration_s"] = round(data["dl_phase_duration"], 1) if data.get("dl_phase_duration") else None

    idle, self_load, foreign_load, all_load = [], [], [], []
    for k, v in data.items():
        if not isinstance(v, list):
            continue
        vals = [x for x in v if isinstance(x, (int, float))]
        if not vals:
            continue
        if k.startswith("il_") and "h2_req_resp" in k:
            idle += vals
        elif k.startswith(("lud_", "luu_")) and "h2_req_resp" in k:
            all_load += vals
            if "self" in k:
                self_load += vals
            else:
                foreign_load += vals
    # 负载下延迟以「自身流量」为准（反映真实使用体感），缺失时退化为全部负载样本
    load = self_load or all_load
    M["idle_p50_ms"] = pct(idle, 0.5)
    M["idle_p95_ms"] = pct(idle, 0.95)
    M["idle_max_ms"] = max(idle) if idle else None
    M["idle_samples"] = len(idle)
    M["load_p50_ms"] = pct(load, 0.5)
    M["load_p95_ms"] = pct(load, 0.95)
    M["load_max_ms"] = max(load) if load else None
    M["load_samples"] = len(load)
    M["load_foreign_p50_ms"] = pct(foreign_load, 0.5)
    # 口径一致：负载 P50 / 空闲 P50（中位数抗偶发尖峰）
    if M["idle_p50_ms"] and M["idle_p50_ms"] > 0 and M["load_p50_ms"]:
        M["rtt_inflation"] = round(M["load_p50_ms"] / M["idle_p50_ms"], 2)
    M["idle_rtt_ms"] = M["idle_p50_ms"] or M["base_rtt_ms"] or M.get("pub_avg_ms")
    M["idle_spike"] = bool(M["idle_max_ms"] and M["idle_p50_ms"] and
                           M["idle_max_ms"] > 500 and M["idle_max_ms"] > M["idle_p50_ms"] * 5)

    other = data.get("other")
    if isinstance(other, str):
        try:
            other = json.loads(other)
        except ValueError:
            other = {}
    if isinstance(other, dict):
        E["nq_other"] = other


def test_ookla(ctx):
    M = ctx["m"]
    if ctx["args"].no_ookla or not has("speedtest-cli"):
        ctx["notes"].append("跳过 Ookla 交叉验证（--no-ookla 或未安装 speedtest-cli）")
        return
    r = run(["speedtest-cli", "--json", "--secure", "--timeout", "10"], timeout=70)
    save_raw(ctx, "speedtest_cli", r)
    try:
        d = json.loads(r["out"])
    except (ValueError, TypeError):
        M["ookla_failed"] = True
        M["ookla_valid"] = False
        if r["rc"] == 124:
            M["ookla_error"] = "测速在 70 秒内未完成（常见于本地代理阻塞或测速节点不可达）"
        elif r["rc"] == 127:
            M["ookla_error"] = "未安装 speedtest-cli"
        else:
            M["ookla_error"] = "未返回可解析结果（rc=%s）" % r["rc"]
        ctx["notes"].append("speedtest-cli 交叉验证未完成：" + M["ookla_error"])
        return
    M["ookla_error"] = None
    ctx["raw"]["ookla"] = d
    M["ookla_dl_mbps"] = round(d.get("download", 0) / 1e6, 2) if d.get("download") else None
    M["ookla_ul_mbps"] = round(d.get("upload", 0) / 1e6, 2) if d.get("upload") else None
    M["ookla_ping_ms"] = d.get("ping")
    M["ookla_bytes_received"] = d.get("bytes_received")
    srv = d.get("server", {}) or {}
    cli = d.get("client", {}) or {}
    M["ookla_server"] = srv.get("name") or srv.get("host")
    M["ookla_distance_km"] = round(srv.get("d", 0), 0) if srv.get("d") else None
    M["ookla_isp"] = cli.get("isp")
    ip = cli.get("ip")
    M["ookla_client_ip_masked"] = (".".join(ip.split(".")[:2] + ["*", "*"]) if ip and ip.count(".") == 3 else None)
    # 可信度：下载阶段未完成 / 节点过远 / 延迟过高 => 结果不采信
    M["ookla_failed"] = (not d.get("download")) or (d.get("bytes_received") or 0) < 100_000
    reasons = []
    if M["ookla_failed"]:
        reasons.append("下载阶段未完成（仅收到 %s 字节）" % fnum(M["ookla_bytes_received"], 0))
    if (M["ookla_ping_ms"] or 0) > 150:
        reasons.append("节点 RTT %s ms 过高" % fnum(M["ookla_ping_ms"], 0))
    if (M["ookla_distance_km"] or 0) > 1000:
        reasons.append("节点距离 %s km 过远" % fnum(M["ookla_distance_km"], 0))
    M["ookla_valid"] = not reasons
    M["ookla_invalid_reasons"] = reasons


def _curl_once(url, noproxy, timeout, env=None):
    fmt = "%{speed_download}|%{size_download}|%{http_code}|%{remote_ip}|%{time_total}"
    cmd = ["curl", "-sS", "-o", "/dev/null", "-w", fmt, "--max-time", str(timeout)]
    if noproxy:
        cmd[2:2] = ["--noproxy", "*"]
    cmd.append(url)
    r = run(cmd, timeout=timeout + 5, env=env)
    if r["rc"] != 0:
        return None
    parts = r["out"].strip().split("|")
    if len(parts) < 5:
        return None
    try:
        bps = float(parts[0])
        size = float(parts[1])
    except ValueError:
        return None
    if size < 100_000:
        return None
    return {"mbps": round(bps * 8 / 1e6, 2), "bytes": int(size), "http": parts[2],
            "remote_ip": parts[3], "sec": round(float(parts[4]), 2)}


def test_curl_streams(ctx):
    M, E = ctx["m"], ctx["env"]
    if ctx["args"].no_curl or not has("curl"):
        return

    # 单流直连
    one = _curl_once(CF_DOWNLOAD, True, 12)
    if not one:
        one = _curl_once(CF_DOWNLOAD_FALLBACK, True, 12)
    if one:
        M["single_mbps"] = one["mbps"]
        M["single_remote_ip"] = one["remote_ip"]
        M["single_bytes"] = one["bytes"]
        ctx["raw"]["curl_single"] = one

    # 4 并发直连（同一时刻并行，取总吞吐）
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(_curl_once, CF_DOWNLOAD, True, 12) for _ in range(4)]
        vals = []
        for f in concurrent.futures.as_completed(futs):
            try:
                v = f.result()
            except Exception:
                v = None
            if v:
                vals.append(v["mbps"])
    if vals:
        M["multi_mbps"] = round(sum(vals), 2)
        M["multi_flows"] = len(vals)
        ctx["raw"]["curl_multi"] = vals

    # 走系统代理的单流（若环境存在代理）
    if E.get("proxy_env"):
        prox = _curl_once(CF_DOWNLOAD, False, 12)
        if prox:
            M["proxy_mbps"] = prox["mbps"]
            M["proxy_remote_ip"] = prox["remote_ip"]
            ctx["raw"]["curl_proxy"] = prox
        if prox and M.get("single_mbps"):
            M["proxy_diff_pct"] = round(abs(prox["mbps"] - M["single_mbps"]) / max(prox["mbps"], M["single_mbps"], 0.01) * 100, 1)

    # 无 networkQuality 时用多流结果兜底
    if M.get("dl_mbps") is None and M.get("multi_mbps"):
        M["dl_mbps"] = M["multi_mbps"]
        ctx["notes"].append("networkQuality 不可用，下载速率采用 4 并发 curl 结果")
    if M.get("dl_mbps") is None and M.get("single_mbps"):
        M["dl_mbps"] = M["single_mbps"]


def test_traceroute(ctx):
    if ctx["args"].mode != "full":
        return
    M = ctx["m"]
    if not has("traceroute"):
        return
    host = M.get("nq_endpoint") or "1.1.1.1"
    r = run(["traceroute", "-m", "12", "-w", "2", "-q", "1", host], timeout=45)
    save_raw(ctx, "traceroute", r)
    hops = []
    for line in r["out"].splitlines():
        m = re.match(r"\s*(\d+)\s+(.*?)\s+([\d.]+)\s+ms", line)
        if m:
            hops.append({"hop": int(m.group(1)), "host": m.group(2).strip(), "ms": float(m.group(3))})
    M["trace_hops"] = hops
    if not hops:
        if "Permission" in r["err"] or r["rc"] == -2:
            M["trace_error"] = "权限不足，traceroute 无法执行（沙箱/系统限制）"
        elif r["rc"] == 124:
            M["trace_error"] = "traceroute 超时，未取得完整路径"
        else:
            M["trace_error"] = "未取得有效路径（rc=%s，部分网络会过滤 UDP traceroute）" % r["rc"]
        ctx["notes"].append("traceroute 未完成：" + M["trace_error"])
    jumps = []
    for i in range(1, len(hops)):
        delta = hops[i]["ms"] - hops[i - 1]["ms"]
        if delta > 40 and hops[i]["ms"] > 60:
            jumps.append({"hop": hops[i]["hop"], "host": hops[i]["host"],
                          "from_ms": hops[i - 1]["ms"], "to_ms": hops[i]["ms"], "delta_ms": round(delta, 1)})
    M["trace_jumps"] = jumps


def test_mtu(ctx):
    if ctx["args"].mode != "full":
        return
    M = ctx["m"]
    r = run(["ping", "-D", "-c", "1", "-s", "1472", "1.1.1.1"], timeout=6)
    save_raw(ctx, "ping_mtu_1500", r)
    text = r["out"] + r["err"]
    m = re.search(r"frag needed and DF set\s*\(MTU\s*(\d+)\)", text, re.I)
    if m:
        M["path_mtu"] = int(m.group(1))
    small = run(["ping", "-c", "1", "-s", "56", "1.1.1.1"], timeout=4)
    M["mtu_small_ok"] = small["rc"] == 0 and "100.0% packet loss" not in small["out"]
    M["mtu_1500_ok"] = (r["rc"] == 0 and "packet loss" in r["out"]
                        and "100.0% packet loss" not in r["out"] and not M.get("path_mtu"))


# ---------------------------------------------------------------------------
# 3. 评分 + 归因诊断
# ---------------------------------------------------------------------------
def compute_score(M, cfg):
    s, parts = 100.0, []

    def deduct(name, amount, reason):
        nonlocal s
        s -= amount
        parts.append({"name": name, "deduct": round(amount, 1), "reason": reason})

    dl_target = cfg["dl"] or TH["default_dl_mbps"]
    if M.get("dl_mbps") is not None:
        ratio = M["dl_mbps"] / dl_target
        if ratio < 0.3:
            deduct("下行吞吐", 32, "仅为基准的 %.0f%%" % (ratio * 100))
        elif ratio < 0.6:
            deduct("下行吞吐", 22, "仅为基准的 %.0f%%" % (ratio * 100))
        elif ratio < 0.8:
            deduct("下行吞吐", 12, "仅为基准的 %.0f%%" % (ratio * 100))
        elif ratio < 1.0:
            deduct("下行吞吐", 4, "为基准的 %.0f%%" % (ratio * 100))
        if ratio > 1.0:
            parts.append({"name": "下行吞吐", "deduct": 0, "reason": "达到基准的 %.0f%%，不扣分" % (ratio * 100)})
    else:
        deduct("下行吞吐", 20, "未能取得有效吞吐读数")

    rtt = M.get("idle_rtt_ms") or M.get("pub_avg_ms") or M.get("base_rtt_ms")
    if rtt is not None:
        if rtt >= TH["rtt_bad_ms"]:
            deduct("往返延迟", 20, "空闲 RTT %s ms" % fnum(rtt, 0))
        elif rtt >= TH["rtt_warn_ms"]:
            deduct("往返延迟", 12, "空闲 RTT %s ms" % fnum(rtt, 0))
        elif rtt >= TH["rtt_good_ms"]:
            deduct("往返延迟", 5, "空闲 RTT %s ms" % fnum(rtt, 0))

    loss = M.get("pub_loss_pct")
    if loss is not None and loss > 0:
        if loss >= TH["loss_bad_pct"]:
            deduct("丢包", 20, "公网 ICMP 丢包 %s%%" % fnum(loss, 1))
        elif loss >= TH["loss_warn_pct"]:
            deduct("丢包", 10, "公网 ICMP 丢包 %s%%" % fnum(loss, 1))

    if M.get("idle_spike"):
        deduct("空闲延迟稳定性", 8, "无负载时出现 %s ms 尖峰（P50 仅 %s ms）" % (
            fnum(M.get("idle_max_ms"), 0), fnum(M.get("idle_p50_ms"), 0)))

    rpm = M.get("rpm")
    if rpm is not None:
        if rpm < 100:
            deduct("网络响应度", 22, "RPM %s，队列拥塞严重" % fnum(rpm, 0))
        elif rpm < TH["rpm_medium"]:
            deduct("网络响应度", 14, "RPM %s（低于 300 参考线）" % fnum(rpm, 0))
        elif rpm < TH["rpm_high"]:
            deduct("网络响应度", 5, "RPM %s（中等）" % fnum(rpm, 0))

    infl = M.get("rtt_inflation")
    if infl is not None:
        if infl >= TH["inflation_bad"]:
            deduct("负载下延迟", 16, "负载 P50 达空闲 P50 的 %.1f 倍" % infl)
        elif infl >= TH["inflation_warn"]:
            deduct("负载下延迟", 8, "负载 P50 达空闲 P50 的 %.1f 倍" % infl)

    if M.get("wifi_snr") is not None:
        snr = M["wifi_snr"]
        if snr < TH["snr_bad_db"]:
            deduct("无线链路", 15, "SNR %s dB" % fnum(snr, 0))
        elif snr < TH["snr_warn_db"]:
            deduct("无线链路", 7, "SNR %s dB" % fnum(snr, 0))
    if M.get("gw_avg_ms") is not None and M["gw_avg_ms"] > TH["gw_warn_ms"]:
        deduct("局域网段", 10, "到网关平均 %s ms" % fnum(M["gw_avg_ms"], 1))
    if M.get("gw_loss_pct") and M["gw_loss_pct"] > 0:
        deduct("局域网段", 10, "到网关丢包 %s%%" % fnum(M["gw_loss_pct"], 1))
    if M.get("dns_ms") and M["dns_ms"] > TH["dns_bad_ms"]:
        deduct("DNS", 8, "解析中位耗时 %s ms" % fnum(M["dns_ms"], 0))
    elif M.get("dns_ms") and M["dns_ms"] > TH["dns_warn_ms"]:
        deduct("DNS", 4, "解析中位耗时 %s ms" % fnum(M["dns_ms"], 0))

    return int(round(max(0.0, min(100.0, s)))), parts


def grade(score):
    if score >= 85:
        return "优秀", "good"
    if score >= 70:
        return "良好", "ok"
    if score >= 55:
        return "一般", "warn"
    return "不理想", "bad"


def diagnose(ctx):
    M, E, cfg = ctx["m"], ctx["env"], ctx["cfg"]
    F = []

    def add(level, tag, title, evidence, why, actions):
        F.append({"level": level, "tag": tag, "title": title, "evidence": evidence,
                  "why": why, "actions": actions})

    # --- 代理 / 测速口径 ---
    if E.get("proxy_env"):
        plist = ", ".join(sorted(E["proxy_vars"].keys()))
        diff = M.get("proxy_diff_pct")
        ev = "检测到环境变量 %s → %s；" % (plist, E["proxy_vars"].get("HTTPS_PROXY") or E["proxy_vars"].get("https_proxy") or "本地代理")
        if M.get("proxy_remote_ip"):
            ev += "curl 走代理时对端 IP 为 %s；" % M["proxy_remote_ip"]
        if M.get("single_remote_ip"):
            ev += "直连对端 IP 为 %s；" % M["single_remote_ip"]
        if M.get("proxy_mbps") and M.get("single_mbps"):
            ev += "代理 %s Mbps vs 直连 %s Mbps（差异 %s%%）。" % (
                fnum(M["proxy_mbps"]), fnum(M["single_mbps"]), fnum(diff, 0))
        if diff is not None and diff > TH["proxy_diff_pct"]:
            add("critical", "测速口径", "命令行测速被本地代理改写，读数不代表本机真实带宽",
                ev,
                "依赖 HTTP(S)_PROXY 的工具（curl、speedtest-cli、浏览器测速页）会先把流量交给本地代理，再由代理转发；"
                "测到的是「本机 → 代理 → 目标」整条链路，而不是「本机 → 互联网」的直连能力。"
                "代理的加解密、规则匹配、连接池与出口位置会显著改变吞吐、延迟和测速节点选择（可能变快也可能变慢），"
                "这正是不同测速工具结果互相矛盾、单次采样波动大的最常见原因。",
                ["复测时清空代理：unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy ALL_PROXY all_proxy",
                 "或对单条命令绕过代理：curl --noproxy '*' ...",
                 "确认测速结论以直连工具（networkQuality 的 proxy_state=not_proxied）为准",
                 "如代理是常开的，可将测速目标域名加入 NO_PROXY 例外"])
        else:
            add("info", "测速口径", "终端存在本地代理，已区分「直连」与「代理」两组读数",
                ev,
                "代理当前对吞吐影响不大，但它仍会改变测速节点选择（可能匹配到远端服务器），使第三方测速结果偏低。",
                ["排查网速问题时优先看直连结果", "需要复现他人环境时再开启代理对照"])

    # --- 第三方测速结果失真 ---
    if M.get("ookla_server") and not M.get("ookla_valid"):
        add("warning", "测速可信度",
            "第三方测速未能完成，结果不可用" if M.get("ookla_failed") else "第三方测速节点不可信，读数不能当作网速结论",
            "speedtest-cli 选中「%s」（节点 RTT %s ms、距离 %s km）；%s；"
            "其下行读数 %s，而 Apple CDN 直连实测 %s Mbps。" % (
                M["ookla_server"], fnum(M.get("ookla_ping_ms"), 0), fnum(M.get("ookla_distance_km"), 0),
                "；".join(M.get("ookla_invalid_reasons", [])) or "数据异常",
                "未完成（0 字节）" if M.get("ookla_failed") else fnum(M.get("ookla_dl_mbps")) + " Mbps",
                fnum(M.get("nq_dl_mbps"))),
            "测速本质是「本机 ↔ 某台服务器」的端到端能力。节点过远、跨境或链路被代理改写时，"
            "TCP 窗口受 RTT 限制、且更易遭遇拥塞，吞吐会大幅下降——这是测量方法问题，不是宽带缩水。",
            ["用 speedtest-cli --list 找同城节点，再用 --server <ID> 指定复测",
             "以 Apple networkQuality（就近 CDN）的结果作为主结论",
             "把本报告中的「直连 / 代理 / 多源」三组结果并列对照，不要只看一个数字"])

    if M.get("ookla_error"):
        add("info", "交叉验证", "第三方测速未能完成，本次以直连数据为唯一结论来源",
            "speedtest-cli：%s。Apple networkQuality 直连结果与 curl 直连/并发结果均已取得。" % M["ookla_error"],
            "交叉验证的作用是排除「单一测速节点或单一工具口径」造成的误判。它失败时不影响直连结论，"
            "但少了第二个独立信标；在代理环境下第三方测速尤其容易卡在节点发现阶段。",
            ["清空代理后单独运行 speedtest-cli --list 确认可用节点",
             "或运行本脚本时加 --no-ookla 明确跳过该项",
             "本次结论以 networkQuality（proxy_state=not_proxied）与 curl --noproxy 结果为准"])

    # --- Wi-Fi 链路 ---
    if M.get("wifi_rssi") is not None:
        rssi, snr = M["wifi_rssi"], M.get("wifi_snr")
        band = E.get("wifi_band", "未知频段")
        detail = "RSSI %s dBm、噪声 %s dBm、SNR %s dB；%s / 信道 %s（%s）；协商速率 %s Mbps；可见邻居 AP %s 个，同信道 %s 个。" % (
            rssi, M.get("wifi_noise"), fnum(snr, 0), E.get("wifi_phy") or "未知 PHY",
            E.get("wifi_channel") or "?", E.get("wifi_band_detail") or band,
            fnum(M.get("wifi_txrate"), 0), M.get("wifi_neighbors", "?"), M.get("wifi_same_ch", "?"))
        if rssi <= TH["rssi_bad_dbm"] or (snr is not None and snr < TH["snr_bad_db"]):
            add("critical", "无线链路", "Wi-Fi 信号过弱，无线侧就是第一瓶颈", detail,
                "RSSI 低于 -75 dBm 或 SNR 低于 15 dB 时，调制阶数被迫降低、重传率上升，"
                "空口速率会先于宽带速率触顶，表现为「离路由器近就快、走远就慢」。",
                ["靠近路由器 / 减少承重墙与金属遮挡，或改用 5GHz/6GHz 近距覆盖",
                 "在路由器后台把 2.4GHz 与 5GHz 分开 SSID，避免终端粘在弱信号频段",
                 "用一根网线直连光猫复测：若有线明显更快，即可确认瓶颈在 Wi-Fi",
                 "Mesh 组网时检查回程链路是否有线，避免无线回程二次衰减"])
        elif rssi <= TH["rssi_warn_dbm"] or (snr is not None and snr < TH["snr_warn_db"]):
            add("warning", "无线链路", "Wi-Fi 信号偏弱，会压低峰值速率与稳定性", detail,
                "信号余量不足时，突发干扰就会触发速率回退与重传，测速曲线抖动大、视频会议偶发卡顿。",
                ["调整路由器位置或终端朝向，尽量把 RSSI 提到 -60 dBm 以内", "避开同信道拥挤的 2.4GHz"])
        else:
            add("good", "无线链路", "Wi-Fi 链路健康，可排除「信号差」这一原因", detail,
                "信号强度、信噪比与协商速率均处于良好区间，空口能力足以承载当前实测带宽。",
                ["排查重点应放在路由器队列、代理链路与运营商/跨境路径，而不是换天线"])

        if band == "2.4GHz" and (M.get("wifi_neighbors") or 0) >= 3:
            add("warning", "无线干扰", "2.4GHz 频段拥挤，同频竞争会吃掉实际吞吐",
                "当前工作在 2.4GHz 信道 %s，扫描到 %s 个邻居 AP，其中 %s 个同信道。" % (
                    E.get("wifi_channel"), M.get("wifi_neighbors"), M.get("wifi_same_ch")),
                "2.4GHz 只有 3 个互不重叠信道且穿墙强，邻居 AP、蓝牙、微波炉共享同一介质，"
                "采用 CSMA/CA 竞争退避，设备越多有效吞吐越低、延迟越抖。",
                ["切换到 5GHz/6GHz（优先 80MHz 以上频宽）", "2.4GHz 固定使用 1/6/11 中最空闲的信道", "关闭路由器的「双频合一」以便手动选频段"])

        if M.get("wifi_txrate") and cfg["dl"] and M["wifi_txrate"] < cfg["dl"] * 1.2:
            add("warning", "链路瓶颈", "Wi-Fi 协商速率接近/低于签约带宽，空口先于宽带触顶",
                "协商速率 %s Mbps，签约/基准下行 %s Mbps，实测 %s Mbps。" % (
                    fnum(M["wifi_txrate"], 0), fnum(cfg["dl"], 0), fnum(M.get("dl_mbps"))),
                "协商速率是物理层理论上限，实际 TCP 吞吐通常还要打 50%~70% 折扣。"
                "当它不高于宽带标称值时，无论套餐多大都跑不满。",
                ["升级到 Wi-Fi 6/6E 路由器与终端，或使用有线连接", "确认频宽为 80/160MHz 而非 20/40MHz"])

    # --- 局域网段 ---
    if M.get("gw_avg_ms") is not None or M.get("gw_loss_pct") is not None:
        ev = "网关 %s：平均 %s ms、抖动 %s ms、丢包 %s%%（5 个 ICMP 包）。" % (
            E.get("gateway") or "?", fnum(M.get("gw_avg_ms")), fnum(M.get("gw_jitter_ms")),
            fnum(M.get("gw_loss_pct"), 1))
        if (M.get("gw_loss_pct") or 0) > 0 or (M.get("gw_avg_ms") or 0) > TH["gw_warn_ms"]:
            add("critical", "局域网段", "问题出在本机到路由器这一段，与运营商带宽无关", ev,
                "局域网正常应在 1~5 ms 且零丢包。这一段一旦延迟高或丢包，说明无线/网线/Mesh 回程已经不稳，"
                "后续所有公网测速都会被它拖累，换套餐也不会改善。",
                ["重启路由器与光猫，检查网线水晶头/接口松动", "用有线直连光猫复测对比", "关闭同网段的大流量设备（NAS 备份、4K 推流）后再测", "检查 Mesh 节点回程信号"])
        else:
            add("good", "局域网段", "本机到路由器正常，可排除局域网故障", ev,
                "网关段低延迟零丢包，说明本机网卡、网线/无线接入与路由器转发均无异常。",
                ["若仍感觉慢，问题在路由器之后（队列、代理或外网路径）"])

    # --- DNS ---
    if M.get("dns_ms") is not None:
        ev = "DNS 服务器 %s；%s；解析中位耗时 %s ms。" % (
            ", ".join(E.get("dns_servers") or []) or "未知",
            "、".join("%s %sms" % (d["domain"], d["ms"]) for d in M.get("dns_details", [])[:3]),
            fnum(M["dns_ms"], 0))
        if M["dns_ms"] > TH["dns_bad_ms"]:
            add("critical", "DNS", "DNS 解析过慢，网页「打开慢」与带宽无关", ev,
                "每个新域名都要先完成解析才能建连。解析耗时数百毫秒时，一个页面几十个域名会串行叠加，"
                "主观感受是「网很慢」，但下载大文件速度可能完全正常。",
                ["把 DNS 改为 1.1.1.1 / 8.8.8.8 / 223.5.5.5 后复测", "检查路由器 DNS 转发是否异常或劫持", "启用 DoH/DoT 或本地 DNS 缓存（如 dnsmasq）"])
        elif M["dns_ms"] > TH["dns_warn_ms"]:
            add("warning", "DNS", "DNS 解析偏慢，影响首屏加载体感", ev,
                "解析延迟会放大到每个新连接上，尤其影响多域名网页与 App 冷启动。",
                ["更换为公共 DNS 并对比", "确认没有跨境 DNS 查询"])
        else:
            add("good", "DNS", "DNS 解析正常，可排除「解析拖慢网页」", ev, "解析耗时在合理范围，不会成为首屏瓶颈。", [])

    # --- 负载下延迟 / Bufferbloat / RPM ---
    if M.get("rpm") is not None or M.get("rtt_inflation") is not None:
        ev = ("空闲 RTT P50=%s ms（%s 个样本，P95 %s ms、峰值 %s ms）；"
              "负载下自身流量 RTT P50=%s ms、P95 %s ms、峰值 %s ms（%s 个样本）；"
              "P50 膨胀 %s 倍；旁路探测流 P50 %s ms；"
              "networkQuality 响应度 %s RPM，工具 base_rtt %s ms。" % (
                  fnum(M.get("idle_p50_ms"), 0), M.get("idle_samples", "—"),
                  fnum(M.get("idle_p95_ms"), 0), fnum(M.get("idle_max_ms"), 0),
                  fnum(M.get("load_p50_ms"), 0), fnum(M.get("load_p95_ms"), 0),
                  fnum(M.get("load_max_ms"), 0), M.get("load_samples", "—"),
                  fnum(M.get("rtt_inflation"), 1), fnum(M.get("load_foreign_p50_ms"), 0),
                  fnum(M.get("rpm"), 0), fnum(M.get("base_rtt_ms"), 0)))
        infl = M.get("rtt_inflation") or 0
        rpm = M.get("rpm") or 0
        if infl >= TH["inflation_bad"] or rpm < 100:
            add("critical", "队列拥塞", "路由器缓冲队列膨胀（Bufferbloat）：测速数字好看，但一有人下载就卡", ev,
                "下载/上传把路由器或光猫的出口队列填满后，交互数据包要在队列里排队，"
                "RTT 从几十毫秒飙到几百毫秒。结果是：测速能跑满带宽，但游戏延迟、视频会议、网页点击响应明显变差。"
                "RPM 是 Apple 对这一现象的量化指标，数值越低说明网络越经不起并发。",
                ["在路由器开启 SQM / FQ-CoDel / CAKE 队列管理（Apple 官方对低响应度的建议）",
                 "把 SQM 上下行限速设为实测带宽的 90%~95%，用少量带宽换稳定低延迟",
                 "限制网内设备的自动备份/云同步上行速率",
                 "改完后重跑本脚本，重点看 RPM 与「膨胀倍数」是否下降"])
        elif infl >= TH["inflation_warn"] or rpm < TH["rpm_medium"]:
            add("warning", "队列拥塞", "负载下延迟明显升高，多设备共用时会偶发卡顿", ev,
                "队列在高负载时被撑大，虽然还没到严重程度，但已能让实时应用出现瞬时停顿。"
                "这类问题用「只测下载速度」的工具完全看不出来。",
                ["路由器启用 SQM 并限速到实测值的 90%~95%", "避免测速的同时进行视频通话", "用 RPM 作为优化前后的对比指标"])
        else:
            add("good", "队列拥塞", "负载下延迟稳定，未见明显缓冲膨胀", ev,
                "并发流量没有把队列撑大，网络对多设备共享与实时应用的承载良好。", [])

    # --- 空闲状态下的偶发尖峰 ---
    if M.get("idle_spike"):
        add("warning", "链路稳定性", "空闲状态下也出现秒级延迟尖峰，链路存在偶发抖动",
            "无负载时 %s 个 RTT 样本：P50 仅 %s ms，但 P95 %s ms、峰值 %s ms；"
            "公网 ICMP 抖动 %s ms。" % (
                M.get("idle_samples", "—"), fnum(M.get("idle_p50_ms"), 0),
                fnum(M.get("idle_p95_ms"), 0), fnum(M.get("idle_max_ms"), 0),
                fnum(M.get("pub_jitter_ms"), 0)),
            "空闲时的秒级尖峰来自无线重传/信道扫描、后台程序突发流量、或本地代理排队，"
            "与带宽大小无关，但会让网页点击、语音通话、游戏「偶发卡一下」。"
            "注意：尖峰会把 P95 抬高，因此本报告的膨胀倍数统一用中位数（P50）对比。",
            ["检查后台云同步、系统更新与下载任务", "关闭本地代理或改用有线连接后复测对比",
             "在不同时段多跑几次，确认尖峰是否稳定复现", "若持续存在，检查 Wi-Fi 信道干扰与路由器负载"])

    # --- 丢包 ---
    if M.get("pub_loss_pct") is not None and M["pub_loss_pct"] > 0:
        lvl = "critical" if M["pub_loss_pct"] >= TH["loss_warn_pct"] else "warning"
        add(lvl, "公网丢包", "公网存在丢包，TCP 吞吐会非线性下降",
            "对 %s 的 ICMP 测试平均丢包 %s%%；不可达目标：%s。" % (
                "、".join(t[0] for t in PING_TARGETS), fnum(M["pub_loss_pct"], 1),
                ", ".join(M.get("pub_unreachable") or []) or "无"),
            "TCP 吞吐约与 1/(RTT·√丢包率) 成正比，即使 1% 丢包也足以让单连接吞吐腰斩，"
            "并触发重传超时。注意：部分服务器会主动限速 ICMP，需结合多目标与吞吐结果判断。",
            ["换多个目标复测，区分「链路丢包」与「ICMP 被限速」",
             "检查光猫光功率、网线、水晶头与接口错误计数",
             "持续丢包时带本报告 traceroute 结果联系运营商"])
    elif M.get("pub_loss_pct") == 0:
        add("good", "公网丢包", "公网 ICMP 零丢包",
            "对 %s 的测试均未观察到丢包。" % "、".join(t[0] for t in PING_TARGETS),
            "链路层没有明显丢包，吞吐不会被重传机制额外压制。", [])

    # --- 基础延迟 / 跨境路径 ---
    rtt = M.get("idle_rtt_ms") or M.get("pub_avg_ms")
    if rtt is not None and rtt >= TH["rtt_warn_ms"]:
        extra = ""
        if M.get("trace_jumps"):
            j = M["trace_jumps"][0]
            extra = " traceroute 显示第 %s 跳（%s）从 %s ms 跃升到 %s ms。" % (
                j["hop"], j["host"], j["from_ms"], j["to_ms"])
        add("warning", "路径延迟", "到测速目标往返延迟偏高，带宽未必不足但交互会慢",
            "空闲 RTT %s ms、公网 ICMP 均值 %s ms、networkQuality base_rtt %s ms（目标：%s）。%s" % (
                fnum(M.get("idle_rtt_ms"), 0), fnum(M.get("pub_avg_ms"), 0),
                fnum(M.get("base_rtt_ms"), 0), "、".join(t[0] for t in PING_TARGETS), extra),
            "RTT 由物理距离、路由绕行、跨境出口与排队共同决定。高 RTT 会限制单条 TCP 连接的窗口增长，"
            "并让所有交互操作变「钝」；它和「带宽大小」是两个独立指标。",
            ["优先选择地理上就近的测速节点复测，避免跨境节点",
             "用 --mode full 生成 traceroute，定位延迟在哪一跳引入",
             "若跃升发生在运营商网段，携带结果向运营商报障"])

    # --- 单流 vs 多流 ---
    if M.get("single_mbps") and M.get("multi_mbps"):
        ratio = M["multi_mbps"] / max(M["single_mbps"], 0.01)
        add("warning" if ratio >= 2 else "info", "连接数", "单连接吞吐明显低于多连接并发" if ratio >= 2 else "单流与多流吞吐接近",
            "curl 单流直连 %s Mbps，4 并发合计 %s Mbps（%.1f 倍），networkQuality 多流 %s Mbps。" % (
                fnum(M["single_mbps"]), fnum(M["multi_mbps"]), ratio, fnum(M.get("nq_dl_mbps"))),
            "单条 TCP 连接的吞吐受拥塞窗口、RTT 与丢包共同约束：链路越长、丢包越多，单流越难填满管道；"
            "多连接通过并行窗口绕过这一限制。因此「单文件下载慢、但整体带宽正常」通常不是宽带缩水，"
            "而是单流受限或链路质量问题。",
            ["大文件用多线程下载工具或支持分片的 CDN", "结合丢包与 RTT 结果排查链路质量", "检查 MTU/隧道导致的分片（--mode full）"])
        if ratio < 2:
            add("good", "连接数", "单连接即可跑满大部分带宽",
                "单流 %s Mbps vs 4 并发 %s Mbps，差距不足 2 倍。" % (fnum(M["single_mbps"]), fnum(M["multi_mbps"])),
                "说明单条连接没有被 RTT 或丢包明显限制，日常单文件下载体验应与测速值接近。", [])

    # --- 上行 ---
    if M.get("dl_mbps") and M.get("ul_mbps"):
        if M["ul_mbps"] < 5 and M["dl_mbps"] > 30:
            add("warning", "上行带宽", "上行明显不足，会影响会议/上传/云同步",
                "下行 %s Mbps，上行仅 %s Mbps（比值 1:%.1f）。" % (
                    fnum(M["dl_mbps"]), fnum(M["ul_mbps"]), M["dl_mbps"] / max(M["ul_mbps"], 0.01)),
                "家宽常做非对称限速；上行一旦被备份、云盘或视频通话占满，还会连带拖慢下行 ACK，"
                "造成「上传时全网卡顿」。", ["避免测速同时运行云同步/备份", "向运营商确认上行配额", "在路由器对上行做 SQM 限速"])

    # --- 套餐达成率 ---
    if cfg["plan_given"] and M.get("dl_mbps") is not None:
        ratio = M["dl_mbps"] / cfg["dl"] * 100
        if ratio < TH["plan_ratio_bad"] * 100:
            add("critical", "套餐达成率", "实测下行仅为签约带宽的 %s%%" % fnum(ratio, 0),
                "签约 %s Mbps，实测 %s Mbps（直连、多流）。" % (fnum(cfg["dl"], 0), fnum(M["dl_mbps"])),
                "达成率明显偏低时，按本报告的分层结果从近到远定位：Wi-Fi 空口 → 路由器队列/代理 → 测速节点 → 运营商接入。",
                ["用网线直连光猫复测，隔离 Wi-Fi 因素", "确认测速工具未走代理、节点就近", "持续偏低时带报告向运营商报障"])
        elif ratio < TH["plan_ratio_good"] * 100:
            add("warning", "套餐达成率", "实测下行为签约带宽的 %s%%，略低于预期" % fnum(ratio, 0),
                "签约 %s Mbps，实测 %s Mbps。" % (fnum(cfg["dl"], 0), fnum(M["dl_mbps"])),
                "80% 以下通常有可定位的损耗点（空口、拥塞、TCP 开销或server-side 限速）。",
                ["在不同时段复测 2~3 次取中位数", "按上面的分层结论逐项排除"])
        else:
            add("good", "套餐达成率", "实测下行达到签约带宽的 %s%%" % fnum(ratio, 0),
                "签约 %s Mbps，实测 %s Mbps。" % (fnum(cfg["dl"], 0), fnum(M["dl_mbps"])),
                "带宽本身达标；若体感仍卡，请优先看「队列拥塞」与「延迟」两项，而非继续升级套餐。", [])

    # --- VPN / 接口错误 / MTU ---
    if E.get("vpn_default"):
        add("warning", "隧道", "默认路由走 VPN/隧道接口，所有流量都被额外封装",
            "默认接口 %s，检测到隧道接口 %s。" % (E.get("iface"), ", ".join(E.get("tunnels", [])[:5])),
            "隧道封装会带来 MTU 下降、加解密开销与额外跳数，测速值反映的是隧道后的路径。",
            ["临时关闭 VPN 复测对比", "必要时调整 MSS/MTU 避免分片"])
    if E.get("ierrs") or E.get("oerrs") or E.get("coll"):
        add("info", "网卡错误", "接口存在错误/冲突计数",
            "%s：输入错误 %s、输出错误 %s、冲突 %s（自开机累计）。" % (
                E.get("iface"), E.get("ierrs", 0), E.get("oerrs", 0), E.get("coll", 0)),
            "累计值不为零不一定是现网故障，但持续增长通常指向网线、接口或双工协商问题。",
            ["间隔一段时间重跑，观察计数是否增长", "更换网线或端口验证"])
    if M.get("path_mtu") or (M.get("mtu_1500_ok") is False and M.get("mtu_small_ok")):
        if M.get("path_mtu"):
            pm = M["path_mtu"]
            ev = ("向 1.1.1.1 发送 1500 字节 DF 大包，网关 %s 返回 ICMP「frag needed and DF set (MTU %d)」；"
                  "56 字节小包%s；相比标准 1500 少 %d 字节，通常被隧道 / PPPoE / IPsec 封装占用。" % (
                      E.get("gateway") or "?", pm, "可达" if M.get("mtu_small_ok") else "也不可达", 1500 - pm))
            title = "路径 MTU 仅 %d 字节（小于 1500），大包需分片或被丢弃" % pm
        else:
            ev = "1500 字节 DF 大包无响应、56 字节小包可达；未捕获到明确的 ICMP 需分片报文（可能被过滤）。"
            title = "大包不通、小包可达，路径 MTU 可能受限"
        add("warning", "MTU", title, ev,
            "端到端 MTU 变小会增加分片与重传；若应用或中间设备未正确处理 PMTUD，"
            "会出现「小网页能开、大文件传不动」，并压低单条 TCP 连接的吞吐——"
            "这也可能放大本报告中的「单流 vs 多流」差距。",
            ["检查 PPPoE / VPN / 隧道封装，把隧道接口 MTU 设为实测路径 MTU 或更低",
             "在路由器启用 TCP MSS Clamping（MSS = MTU - 40）",
             "用 ping -D -s <递增> 二分确认真实 PMTU 后固定配置"])
    elif M.get("mtu_1500_ok") is False:
        add("info", "MTU", "大包测试未通过，但无法确认是 MTU 问题",
            "1500 字节 DF 大包与 56 字节小包均未成功。",
            "目标可能整体过滤 ICMP，不能据此判定 PMTU 受限。",
            ["换一个允许 ICMP 的目标复测"])

    order = {"critical": 0, "warning": 1, "info": 2, "good": 3}
    F.sort(key=lambda x: order.get(x["level"], 9))
    return F


def build_conclusion(ctx, score, g):
    M = ctx["m"]
    F = ctx["findings"]
    bad = [x for x in F if x["level"] == "critical"]
    warn = [x for x in F if x["level"] == "warning"]
    dl, ul = M.get("dl_mbps"), M.get("ul_mbps")
    head = "实测下行 %s Mbps、上行 %s Mbps" % (fnum(dl), fnum(ul) if ul else "—")
    if g == "不理想":
        if bad:
            return "%s。综合 %s/100（不理想），主因：%s。" % (head, score, "；".join(x["title"] for x in bad[:2]))
        return "%s。综合 %s/100（不理想），主要短板：%s。" % (
            head, score, "；".join(x["title"] for x in warn[:2]) if warn else "多项指标偏低")
    if bad:
        return "%s。综合 %s/100（%s），主要问题：%s。" % (
            head, score, g, "；".join(x["title"] for x in bad[:2]))
    if g == "优秀":
        return "%s，各项指标良好，网络状态优秀（%s/100）。" % (head, score)
    if warn:
        return "%s，带宽可用（%s/100，%s），但需留意：%s。" % (
            head, score, g, "；".join(x["title"] for x in warn[:2]))
    return "%s，网络状态%s（%s/100）。" % (head, g, score)


def scenario_check(M):
    dl = M.get("dl_mbps") or 0
    ul = M.get("ul_mbps") or 0
    rtt = M.get("idle_rtt_ms") or M.get("pub_avg_ms") or 999
    rpm = M.get("rpm") or 0
    loss = M.get("pub_loss_pct") or 0
    dns = M.get("dns_ms") or 0
    infl = M.get("rtt_inflation") or 1

    def mk(name, ok, need, note):
        return {"name": name, "status": "ok" if ok else ("warn" if note[0] else "bad"), "need": need, "note": note[1]}

    items = [
        mk("网页浏览 / 首屏", dns < 150 and rtt < 120, "DNS < 150ms、RTT < 120ms",
           (dns < 300 and rtt < 200, "DNS %s ms、RTT %s ms" % (fnum(dns, 0), fnum(rtt, 0)))),
        mk("4K 流媒体", dl >= 25, "下行 ≥ 25 Mbps",
           (dl >= 15, "下行 %s Mbps" % fnum(dl))),
        mk("高清视频会议", ul >= 3 and rtt < 150 and infl < 4, "上行 ≥ 3 Mbps、RTT < 150ms、低队列膨胀",
           (ul >= 1.5 and rtt < 250, "上行 %s Mbps、RTT %s ms、膨胀 %s 倍" % (fnum(ul), fnum(rtt, 0), fnum(infl, 1)))),
        mk("竞技类网游", rtt < 60 and loss == 0 and infl < 2.5, "RTT < 60ms、零丢包、负载下不膨胀",
           (rtt < 100 and loss < 1, "RTT %s ms、丢包 %s%%、膨胀 %s 倍" % (fnum(rtt, 0), fnum(loss, 1), fnum(infl, 1)))),
        mk("大文件下载", dl >= 50, "下行 ≥ 50 Mbps",
           (dl >= 20, "下行 %s Mbps、单流 %s Mbps" % (fnum(dl), fnum(M.get("single_mbps"))))),
    ]
    return items


# ---------------------------------------------------------------------------
# 4. 报告渲染
# ---------------------------------------------------------------------------
CSS = """
:root{color-scheme:light dark;--bg:#f5f7fa;--card:#ffffff;--fg:#1b2330;--sub:#5c6a7d;--line:#e3e8ef;
--good:#0f9d58;--warn:#e8912d;--bad:#e0483b;--info:#3b7ddd;--accent:#4b6bfb;--chip:#eef2f8;--shadow:0 2px 14px rgba(20,40,80,.07)}
@media (prefers-color-scheme:dark){:root{--bg:#0d1117;--card:#171d26;--fg:#e6edf5;--sub:#98a6b8;--line:#2a3442;
--good:#3ddc84;--warn:#f5b041;--bad:#ff6b6b;--info:#6ea8fe;--accent:#7c93ff;--chip:#212b38;--shadow:0 2px 16px rgba(0,0,0,.35)}}
*{box-sizing:border-box}body{margin:0;padding:32px 18px 64px;background:var(--bg);color:var(--fg);
font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Helvetica Neue","Microsoft YaHei",sans-serif;line-height:1.65}
.wrap{max-width:1000px;margin:0 auto}h1{font-size:26px;margin:0 0 6px}h2{font-size:18px;margin:36px 0 14px;padding-left:11px;border-left:4px solid var(--accent)}
.sub{color:var(--sub);font-size:13px}.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px 22px;box-shadow:var(--shadow);margin-bottom:16px}
.hero{display:flex;gap:26px;align-items:center;flex-wrap:wrap}
.ring{width:122px;height:122px;border-radius:50%;display:grid;place-items:center;flex:0 0 auto;position:relative}
.ring::before{content:"";position:absolute;inset:11px;background:var(--card);border-radius:50%}
.ring b{position:relative;font-size:34px;line-height:1}.ring span{position:relative;display:block;font-size:11px;color:var(--sub);text-align:center;margin-top:3px}
.hero-txt{flex:1;min-width:260px}.badge{display:inline-block;padding:3px 12px;border-radius:20px;font-size:13px;font-weight:600;margin-right:8px}
.b-good{background:rgba(15,157,88,.14);color:var(--good)}.b-ok{background:rgba(59,125,221,.14);color:var(--info)}
.b-warn{background:rgba(232,145,45,.16);color:var(--warn)}.b-bad{background:rgba(224,72,59,.15);color:var(--bad)}
.concl{font-size:15px;margin:12px 0 0}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.kpi .l{font-size:12px;color:var(--sub)}.kpi .v{font-size:23px;font-weight:650;margin-top:4px;letter-spacing:-.5px}
.kpi .v small{font-size:12px;font-weight:400;color:var(--sub);margin-left:3px}.kpi .n{font-size:11px;color:var(--sub);margin-top:3px}
table{width:100%;border-collapse:collapse;font-size:13.5px}th,td{padding:9px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{color:var(--sub);font-weight:600;font-size:12px;background:var(--chip)}tr:last-child td{border-bottom:none}
.find{border:1px solid var(--line);border-left-width:4px;border-radius:10px;padding:14px 17px;margin-bottom:12px;background:var(--card)}
.find.critical{border-left-color:var(--bad)}.find.warning{border-left-color:var(--warn)}
.find.info{border-left-color:var(--info)}.find.good{border-left-color:var(--good)}
.find h3{margin:0 0 6px;font-size:15px}.tag{font-size:11px;color:var(--sub);border:1px solid var(--line);border-radius:5px;padding:1px 7px;margin-left:8px;font-weight:400}
.find p{margin:6px 0;font-size:13.5px}.lbl{color:var(--sub);font-size:12px;font-weight:600;display:block;margin-top:7px}
.ev{background:var(--chip);border-radius:7px;padding:8px 11px;font-size:12.5px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;white-space:pre-wrap;word-break:break-word}
ul.act{margin:5px 0 0;padding-left:20px;font-size:13px}ul.act li{margin:3px 0}
.bar{height:7px;background:var(--chip);border-radius:5px;overflow:hidden;margin-top:7px}.bar i{display:block;height:100%;border-radius:5px;background:var(--accent)}
.pill{display:inline-block;font-size:11px;padding:2px 9px;border-radius:20px;font-weight:600}
.p-ok{background:rgba(15,157,88,.14);color:var(--good)}.p-warn{background:rgba(232,145,45,.16);color:var(--warn)}.p-bad{background:rgba(224,72,59,.15);color:var(--bad)}
details{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 16px;margin-bottom:10px}
summary{cursor:pointer;font-size:14px;font-weight:600}pre{white-space:pre-wrap;word-break:break-all;font-size:11.5px;color:var(--sub);max-height:340px;overflow:auto}
footer{color:var(--sub);font-size:12px;text-align:center;margin-top:38px;line-height:1.9}
.code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;background:var(--chip);padding:2px 6px;border-radius:4px;font-size:12px}
"""


def render_terminal(ctx):
    M, E = ctx["m"], ctx["env"]
    s = ctx["score"]
    g, cls = grade(s)
    C = {"good": "\033[32m", "ok": "\033[36m", "warn": "\033[33m", "bad": "\033[31m"}
    if not sys.stderr.isatty():
        C = dict.fromkeys(C, "")
    R = "\033[0m" if sys.stderr.isatty() else ""
    B = "\033[1m" if sys.stderr.isatty() else ""
    out = []
    out.append("")
    out.append("%s╔══════════════════════════════════════════════════════════════╗%s" % (B, R))
    out.append("%s║            本 地 网 速 体 检 报 告  ·  netcheck %-9s║%s" % (B, VERSION, R))
    out.append("%s╚══════════════════════════════════════════════════════════════╝%s" % (B, R))
    out.append("  %s  %s  %s/100  (%s)%s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), C[cls] + g + R, s, E.get("iface") or "?", R))
    out.append("  %s" % ctx["conclusion"])
    out.append("")
    out.append("  %-14s %-14s %-14s %-14s" % ("下行", "上行", "空闲 RTT", "响应度 RPM"))
    out.append("  %-14s %-14s %-14s %-14s" % (
        fnum(M.get("dl_mbps")) + " Mbps", fnum(M.get("ul_mbps")) + " Mbps" if M.get("ul_mbps") else "—",
        fnum(M.get("idle_rtt_ms"), 0) + " ms", fnum(M.get("rpm"), 0)))
    out.append("  %-14s %-14s %-14s %-14s" % ("空闲/负载 P50", "膨胀倍数", "公网丢包", "DNS 解析"))
    out.append("  %-14s %-14s %-14s %-14s" % (
        "%s/%s ms" % (fnum(M.get("idle_p50_ms"), 0), fnum(M.get("load_p50_ms"), 0)),
        fnum(M.get("rtt_inflation"), 1) + "x",
        fnum(M.get("pub_loss_pct"), 1) + "%", fnum(M.get("dns_ms"), 0) + " ms"))
    out.append("")
    key = [x for x in ctx["findings"] if x["level"] in ("critical", "warning")]
    if key:
        out.append("  %s发现的问题与具体原因：%s" % (B, R))
        for i, f in enumerate(key[:8], 1):
            col = C["bad"] if f["level"] == "critical" else C["warn"]
            out.append("   %s%d.%s [%s] %s" % (col, i, R, f["tag"], f["title"]))
            out.append("      证据: %s" % f["evidence"][:150])
            if f["actions"]:
                out.append("      建议: %s" % f["actions"][0])
    else:
        out.append("  %s未发现明显问题，各项指标正常。%s" % (C["good"], R))
    out.append("")
    out.append("  报告目录: %s" % ctx["out_dir"])
    out.append("  可视化报告: %s" % os.path.join(ctx["out_dir"], "report.html"))
    out.append("")
    sys.stdout.write("\n".join(out) + "\n")
    sys.stdout.flush()


def render_markdown(ctx):
    M, E = ctx["m"], ctx["env"]
    g, _ = grade(ctx["score"])
    L = []
    A = L.append
    A("# 本地网速体检报告")
    A("")
    A("> 生成时间：%s　|　工具：netcheck.py %s　|　结论：**%s（%d/100）**" % (
        ctx["ts"].strftime("%Y-%m-%d %H:%M:%S"), VERSION, g, ctx["score"]))
    A("")
    A("**一句话结论**：%s" % ctx["conclusion"])
    A("")
    A("## 1. 核心指标")
    A("")
    A("| 指标 | 实测值 | 说明 |")
    A("| --- | --- | --- |")
    rows = [
        ("下行吞吐", fnum(M.get("dl_mbps")) + " Mbps", "Apple networkQuality 多流直连" if M.get("nq_dl_mbps") else "curl 多流"),
        ("上行吞吐", fnum(M.get("ul_mbps")) + " Mbps", "并发上传"),
        ("空闲 RTT P50", fnum(M.get("idle_p50_ms"), 0) + " ms", "无负载基线（中位数，抗偶发尖峰）"),
        ("负载下 RTT P50", fnum(M.get("load_p50_ms"), 0) + " ms", "满载时自身流量延迟，峰值 %s ms" % fnum(M.get("load_max_ms"), 0)),
        ("空闲 RTT P95 / 峰值", "%s / %s ms" % (fnum(M.get("idle_p95_ms"), 0), fnum(M.get("idle_max_ms"), 0)), "尖峰反映链路偶发抖动"),
        ("延迟膨胀倍数", fnum(M.get("rtt_inflation"), 1) + " ×", "负载 P50 / 空闲 P50（同口径），>2.5 提示队列拥塞"),
        ("networkQuality base_rtt", fnum(M.get("base_rtt_ms"), 0) + " ms", "工具原始值，含握手开销，不用于评分"),
        ("响应度 RPM", fnum(M.get("rpm"), 0), "Apple 网络响应度，越高越经得起并发"),
        ("网关延迟 / 丢包", "%s ms / %s%%" % (fnum(M.get("gw_avg_ms")), fnum(M.get("gw_loss_pct"), 1)), "本机 → 路由器"),
        ("公网延迟 / 丢包", "%s ms / %s%%" % (fnum(M.get("pub_avg_ms")), fnum(M.get("pub_loss_pct"), 1)), "1.1.1.1 / 8.8.8.8 / Apple CDN 中位数"),
        ("DNS 解析", fnum(M.get("dns_ms"), 0) + " ms", "中位耗时，服务器 %s" % (", ".join(E.get("dns_servers") or []) or "未知")),
        ("Wi-Fi 信号", "%s dBm / SNR %s dB" % (fnum(M.get("wifi_rssi"), 0), fnum(M.get("wifi_snr"), 0)), "%s，信道 %s，协商 %s Mbps" % (
            E.get("wifi_phy") or "—", E.get("wifi_channel") or "—", fnum(M.get("wifi_txrate"), 0))),
        ("单流 / 4 并发", "%s / %s Mbps" % (fnum(M.get("single_mbps")), fnum(M.get("multi_mbps"))), "curl 直连单连接 vs 并发"),
    ]
    for a, b, c in rows:
        A("| %s | %s | %s |" % (a, b, c))
    A("")
    if ctx["cfg"]["plan_given"]:
        ratio = (M.get("dl_mbps") or 0) / ctx["cfg"]["dl"] * 100
        A("**签约带宽达成率**：下行 %s Mbps / 签约 %s Mbps = **%s%%**" % (
            fnum(M.get("dl_mbps")), fnum(ctx["cfg"]["dl"], 0), fnum(ratio, 0)))
        A("")
    A("## 2. 多源交叉验证")
    A("")
    A("| 数据源 | 下行 | 上行 | 延迟 | 是否可信 |")
    A("| --- | --- | --- | --- | --- |")
    A("| networkQuality（Apple CDN，直连） | %s Mbps | %s Mbps | %s ms | 主结论 |" % (
        fnum(M.get("nq_dl_mbps")), fnum(M.get("nq_ul_mbps")), fnum(M.get("idle_rtt_ms"), 0)))
    if M.get("ookla_server"):
        A("| speedtest-cli（%s） | %s | %s Mbps | %s ms | %s |" % (
            M["ookla_server"],
            "未完成（0 字节）" if M.get("ookla_failed") else fnum(M.get("ookla_dl_mbps")) + " Mbps",
            fnum(M.get("ookla_ul_mbps")), fnum(M.get("ookla_ping_ms"), 0),
            "可信" if M.get("ookla_valid") else "**不可信**：" + "；".join(M.get("ookla_invalid_reasons", []))))
    else:
        A("| speedtest-cli（交叉验证） | %s | — | — | %s |" % (
            "已跳过" if ctx["args"].no_ookla else "未完成",
            "使用 `--no-ookla`" if ctx["args"].no_ookla else (M.get("ookla_error") or "不可用")))
    A("| curl 单流（直连） | %s Mbps | — | — | 参考 |" % fnum(M.get("single_mbps")))
    A("| curl 4 并发（直连） | %s Mbps | — | — | 参考 |" % fnum(M.get("multi_mbps")))
    if M.get("proxy_mbps"):
        A("| curl 单流（走系统代理） | %s Mbps | — | — | 仅用于对照，不代表本机带宽 |" % fnum(M.get("proxy_mbps")))
    A("")
    A("## 3. 归因诊断（网速不理想的具体原因）")
    A("")
    bad = [f for f in ctx["findings"] if f["level"] in ("critical", "warning")]
    if not bad:
        A("本次未发现导致网速不理想的明确原因，各项指标均在合理范围。")
    for i, f in enumerate(bad, 1):
        A("### %d. [%s] %s" % (i, "严重" if f["level"] == "critical" else "警告", f["title"]))
        A("")
        A("- **数值证据**：%s" % f["evidence"])
        A("- **原因机理**：%s" % f["why"])
        if f["actions"]:
            A("- **建议操作**：")
            for a in f["actions"]:
                A("  - %s" % a)
        A("")
    good = [f for f in ctx["findings"] if f["level"] == "good"]
    if good:
        A("### 已排除的因素（分层排查结论）")
        A("")
        for f in good:
            A("- **%s**：%s" % (f["title"], f["evidence"]))
        A("")
    A("## 4. 场景适用性")
    A("")
    A("| 场景 | 结论 | 依据 | 要求 |")
    A("| --- | --- | --- | --- |")
    mark = {"ok": "✔ 适合", "warn": "⚠ 勉强", "bad": "✘ 不适合"}
    for it in ctx["scenarios"]:
        A("| %s | %s | %s | %s |" % (it["name"], mark[it["status"]], it["note"], it["need"]))
    A("")
    A("## 5. 评分明细")
    A("")
    A("| 维度 | 扣分 | 依据 |")
    A("| --- | --- | --- |")
    for p in ctx["score_parts"]:
        A("| %s | -%s | %s |" % (p["name"], fnum(p["deduct"], 1), p["reason"]))
    A("| **合计** | **%d / 100** | %s |" % (ctx["score"], g))
    A("")
    A("## 6. 环境与原始数据")
    A("")
    A("- 系统：%s；主接口：%s（%s）；网关：%s" % (
        E.get("os"), E.get("iface"), E.get("local_ip") or "—", E.get("gateway") or "—"))
    A("- DNS：%s；系统代理：%s；环境变量代理：%s" % (
        ", ".join(E.get("dns_servers") or []) or "—",
        "开启" if E.get("sys_proxy") else "关闭",
        "存在（%s）" % ", ".join(sorted(E.get("proxy_vars", {}).keys())) if E.get("proxy_env") else "无"))
    A("- 测速节点：%s；并发流数：下行 %s / 上行 %s；测试时长 %s s" % (
        M.get("nq_endpoint") or "—", M.get("nq_dl_flows") or "—", M.get("nq_ul_flows") or "—",
        fnum(M.get("nq_duration_s"), 1)))
    A("- 原始数据目录：`%s`（每条命令的 stdout/stderr 均保留，可独立复核）" % ctx["raw_dir"])
    if ctx["notes"]:
        A("- 运行备注：%s" % "；".join(ctx["notes"]))
    A("")
    A("---")
    A("")
    A("> 方法说明：`networkQuality` 吞吐字段单位为 bit/s（见 `man networkQuality`）。RPM（Round-trips Per Minute）"
      "由 Apple 定义并分为 Low/Medium/High 三级，官方未公开固定数值阈值，本报告中的 300/1000 RPM 参考线为工程经验值，"
      "可在脚本顶部 `TH` 中调整。ICMP 丢包可能受目标限速影响，curl 单次采样波动较大仅作参考，"
      "主结论以 networkQuality 多流直连为准，并以多源交叉验证辅助判断。"
      "未指定 `--plan` 时按 %s/%s Mbps 通用基准评估。" % (fnum(TH["default_dl_mbps"], 0), fnum(TH["default_ul_mbps"], 0)))
    return "\n".join(L) + "\n"


def render_html(ctx):
    M, E = ctx["m"], ctx["env"]
    g, cls = grade(ctx["score"])
    score = ctx["score"]
    color = {"good": "var(--good)", "ok": "var(--info)", "warn": "var(--warn)", "bad": "var(--bad)"}[cls]
    H = []
    A = H.append
    A("<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">")
    A("<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">")
    A("<title>本地网速体检报告 · %s</title>" % esc(ctx["ts"].strftime("%Y-%m-%d %H:%M")))
    A("<style>%s</style></head><body><div class=\"wrap\">" % CSS)

    A("<h1>本地网速体检报告</h1>")
    A("<div class=\"sub\">生成于 %s　·　netcheck.py %s　·　%s / %s　·　主接口 %s</div>" % (
        esc(ctx["ts"].strftime("%Y-%m-%d %H:%M:%S")), VERSION, esc(E.get("os")),
        esc(platform.machine()), esc(E.get("iface"))))
    A("<h2>总体结论</h2>")
    A("<div class=\"card hero\">")
    A("<div class=\"ring\" style=\"background:conic-gradient(%s %d%%,var(--chip) 0)\"><div style=\"text-align:center;position:relative\"><b style=\"color:%s\">%d</b><span>/ 100</span></div></div>" % (
        color, score, color, score))
    A("<div class=\"hero-txt\"><span class=\"badge b-%s\">%s</span><span class=\"sub\">综合评分</span>" % (cls, esc(g)))
    A("<p class=\"concl\">%s</p>" % esc(ctx["conclusion"]))
    if ctx["cfg"]["plan_given"] and M.get("dl_mbps"):
        ratio = min(100, M["dl_mbps"] / ctx["cfg"]["dl"] * 100)
        A("<div class=\"sub\">签约带宽 %s Mbps　达成率 %s%%</div><div class=\"bar\"><i style=\"width:%.1f%%\"></i></div>" % (
            fnum(ctx["cfg"]["dl"], 0), fnum(M["dl_mbps"] / ctx["cfg"]["dl"] * 100, 0), ratio))
    A("</div></div>")

    # 指标卡
    def kpi(label, value, unit, note):
        A("<div class=\"kpi\"><div class=\"l\">%s</div><div class=\"v\">%s<small>%s</small></div><div class=\"n\">%s</div></div>" % (
            esc(label), esc(value), esc(unit), esc(note)))

    A("<h2>核心指标</h2><div class=\"grid\">")
    kpi("下行吞吐", fnum(M.get("dl_mbps")), "Mbps", "多流直连实测")
    kpi("上行吞吐", fnum(M.get("ul_mbps")) if M.get("ul_mbps") else "—", "Mbps", "并发上传")
    kpi("空闲 RTT P50", fnum(M.get("idle_rtt_ms"), 0), "ms", "无负载基线")
    kpi("响应度 RPM", fnum(M.get("rpm"), 0), "RPM", "≥300 参考线")
    kpi("空闲 RTT P95", fnum(M.get("idle_p95_ms"), 0), "ms", "峰值 %s ms" % fnum(M.get("idle_max_ms"), 0))
    kpi("负载 RTT P50", fnum(M.get("load_p50_ms"), 0), "ms", "自身流量，峰值 %s ms" % fnum(M.get("load_max_ms"), 0))
    kpi("延迟膨胀", fnum(M.get("rtt_inflation"), 1), "×", "负载 P50 / 空闲 P50")
    kpi("公网丢包", fnum(M.get("pub_loss_pct"), 1), "%", "ICMP 多目标中位")
    kpi("DNS 解析", fnum(M.get("dns_ms"), 0), "ms", "中位耗时")
    kpi("网关延迟", fnum(M.get("gw_avg_ms")), "ms", "本机 → 路由器")
    kpi("单流下载", fnum(M.get("single_mbps")), "Mbps", "4 并发 %s Mbps" % fnum(M.get("multi_mbps")))
    kpi("Wi-Fi 信号", fnum(M.get("wifi_rssi"), 0) if M.get("wifi_rssi") is not None else "—", "dBm",
        "SNR %s dB" % fnum(M.get("wifi_snr"), 0))
    A("</div>")

    # 交叉验证
    A("<h2>多源交叉验证</h2><div class=\"card\"><table><tr><th>数据源</th><th>下行</th><th>上行</th><th>延迟</th><th>评价</th></tr>")
    A("<tr><td>networkQuality（Apple CDN，直连）</td><td><b>%s Mbps</b></td><td>%s Mbps</td><td>%s ms</td><td><span class=\"pill p-ok\">主结论</span></td></tr>" % (
        fnum(M.get("nq_dl_mbps")), fnum(M.get("nq_ul_mbps")), fnum(M.get("idle_rtt_ms"), 0)))
    if M.get("ookla_server"):
        verdict = ("<span class=\"pill p-ok\">可信</span>" if M.get("ookla_valid") else
                   "<span class=\"pill p-bad\">不可信</span> " + esc("；".join(M.get("ookla_invalid_reasons", []))))
        A("<tr><td>speedtest-cli（%s）</td><td>%s</td><td>%s Mbps</td><td>%s ms</td><td>%s</td></tr>" % (
            esc(M["ookla_server"]),
            "未完成（0 字节）" if M.get("ookla_failed") else fnum(M.get("ookla_dl_mbps")) + " Mbps",
            fnum(M.get("ookla_ul_mbps")), fnum(M.get("ookla_ping_ms"), 0), verdict))
    else:
        A("<tr><td>speedtest-cli（交叉验证）</td><td>%s</td><td>—</td><td>—</td><td><span class=\"sub\">%s</span></td></tr>" % (
            "已跳过" if ctx["args"].no_ookla else "未完成",
            esc("使用 --no-ookla" if ctx["args"].no_ookla else (M.get("ookla_error") or "不可用"))))
    A("<tr><td>curl 单流（--noproxy 直连）</td><td>%s Mbps</td><td>—</td><td>—</td><td><span class=\"sub\">参考</span></td></tr>" % fnum(M.get("single_mbps")))
    A("<tr><td>curl %s 并发（直连）</td><td>%s Mbps</td><td>—</td><td>—</td><td><span class=\"sub\">参考</span></td></tr>" % (
        M.get("multi_flows") or 4, fnum(M.get("multi_mbps"))))
    if M.get("proxy_mbps"):
        A("<tr><td>curl 单流（走系统代理）</td><td>%s Mbps</td><td>—</td><td>—</td><td><span class=\"pill p-warn\">仅作对照</span></td></tr>" % fnum(M.get("proxy_mbps")))
    A("</table></div>")

    # 归因诊断
    bad = [f for f in ctx["findings"] if f["level"] in ("critical", "warning")]
    info = [f for f in ctx["findings"] if f["level"] == "info"]
    good = [f for f in ctx["findings"] if f["level"] == "good"]
    A("<h2>归因诊断 · 网速不理想的具体原因</h2>")
    if not bad:
        A("<div class=\"card\"><b style=\"color:var(--good)\">未发现明确问题</b><p class=\"sub\">各项指标均在合理范围，无需处理。</p></div>")
    for i, f in enumerate(bad, 1):
        A("<div class=\"find %s\">" % f["level"])
        A("<h3>%d. %s<span class=\"tag\">%s · %s</span></h3>" % (
            i, esc(f["title"]), esc(f["tag"]), "严重" if f["level"] == "critical" else "警告"))
        A("<span class=\"lbl\">数值证据</span><div class=\"ev\">%s</div>" % esc(f["evidence"]))
        A("<span class=\"lbl\">原因机理</span><p>%s</p>" % esc(f["why"]))
        if f["actions"]:
            A("<span class=\"lbl\">建议操作</span><ul class=\"act\">")
            for a in f["actions"]:
                A("<li>%s</li>" % esc(a))
            A("</ul>")
        A("</div>")
    if info:
        A("<details><summary>补充观察（%d 项）</summary><div style=\"margin-top:10px\">" % len(info))
        for f in info:
            A("<div class=\"find info\" style=\"margin-top:8px\"><h3>%s<span class=\"tag\">%s</span></h3><div class=\"ev\">%s</div><p>%s</p></div>" % (
                esc(f["title"]), esc(f["tag"]), esc(f["evidence"]), esc(f["why"])))
        A("</div></details>")
    if good:
        A("<details><summary>已排除的因素 · 分层排查结论（%d 项）</summary><div style=\"margin-top:10px\">" % len(good))
        for f in good:
            A("<div class=\"find good\" style=\"margin-top:8px\"><h3>%s<span class=\"tag\">%s</span></h3><div class=\"ev\">%s</div><p>%s</p></div>" % (
                esc(f["title"]), esc(f["tag"]), esc(f["evidence"]), esc(f["why"])))
        A("</div></details>")

    # 场景
    A("<h2>场景适用性</h2><div class=\"card\"><table><tr><th>场景</th><th>结论</th><th>实测依据</th><th>要求</th></tr>")
    mk = {"ok": ("p-ok", "✔ 适合"), "warn": ("p-warn", "⚠ 勉强"), "bad": ("p-bad", "✘ 不适合")}
    for it in ctx["scenarios"]:
        c, t = mk[it["status"]]
        A("<tr><td><b>%s</b></td><td><span class=\"pill %s\">%s</span></td><td>%s</td><td class=\"sub\">%s</td></tr>" % (
            esc(it["name"]), c, t, esc(it["note"]), esc(it["need"])))
    A("</table></div>")

    # 评分明细
    A("<h2>评分明细</h2><div class=\"card\"><table><tr><th>维度</th><th>扣分</th><th>依据</th></tr>")
    for p in ctx["score_parts"]:
        A("<tr><td>%s</td><td>-%s</td><td class=\"sub\">%s</td></tr>" % (esc(p["name"]), fnum(p["deduct"], 1), esc(p["reason"])))
    A("<tr><td><b>合计</b></td><td><b>%d / 100</b></td><td><b>%s</b></td></tr>" % (score, esc(g)))
    A("</table></div>")

    # 环境 + 原始数据
    A("<h2>测试环境与原始数据</h2><div class=\"card\"><table>")
    env_rows = [
        ("系统 / 接口", "%s / %s（%s）" % (E.get("os"), E.get("iface"), E.get("local_ip") or "—")),
        ("网关 / DNS", "%s / %s" % (E.get("gateway") or "—", ", ".join(E.get("dns_servers") or []) or "—")),
        ("无线链路", "%s，信道 %s（%s），协商 %s Mbps，邻居 AP %s 个" % (
            E.get("wifi_phy") or "—", E.get("wifi_channel") or "—", E.get("wifi_band_detail") or "—",
            fnum(M.get("wifi_txrate"), 0), M.get("wifi_neighbors", "—"))),
        ("代理状态", "系统代理 %s；环境变量代理 %s" % (
            "开启" if E.get("sys_proxy") else "关闭",
            ", ".join(sorted(E.get("proxy_vars", {}).keys())) if E.get("proxy_env") else "无")),
        ("VPN / 隧道", "%s（默认路由 %s）" % (", ".join(E.get("tunnels", [])[:6]) or "无",
                                          "经隧道" if E.get("vpn_default") else "直连物理接口")),
        ("测速节点", "%s，下行 %s 流 / 上行 %s 流，持续 %s s" % (
            M.get("nq_endpoint") or "—", M.get("nq_dl_flows") or "—", M.get("nq_ul_flows") or "—",
            fnum(M.get("nq_duration_s"), 1))),
        ("原始数据", "%s" % ctx["raw_dir"]),
    ]
    for k, v in env_rows:
        A("<tr><th style=\"width:150px\">%s</th><td>%s</td></tr>" % (esc(k), esc(v)))
    if ctx["notes"]:
        A("<tr><th>运行备注</th><td>%s</td></tr>" % esc("；".join(ctx["notes"])))
    A("</table></div>")

    if M.get("trace_hops"):
        A("<details><summary>traceroute 路径（%d 跳）</summary><pre>" % len(M["trace_hops"]))
        for h in M["trace_hops"]:
            A("%2d  %-42s %8.1f ms" % (h["hop"], h["host"], h["ms"]))
        A("</pre></details>")

    A("<footer>方法说明：`networkQuality` 吞吐单位为 bit/s（见 man networkQuality）；RPM 由 Apple 定义为「每分钟往返次数」，"
      "官方给出 Low/Medium/High 三级语义但未公开固定数值，本报告 300 / 1000 RPM 参考线为工程经验值（可在脚本 TH 中调整）。<br>"
      "ICMP 丢包可能受目标限速影响，curl 单次采样波动较大仅作参考，主结论以 networkQuality 多流直连为准；"
      "未指定 <span class=\"code\">--plan</span> 时按 %s/%s Mbps 通用基准评估。<br>"
      "每条命令的原始 stdout/stderr 均保存在 raw/ 目录，可独立复核；复测建议在不同时段运行 2~3 次取中位数。</footer>" % (
          fnum(TH["default_dl_mbps"], 0), fnum(TH["default_ul_mbps"], 0)))
    A("</div></body></html>")
    return "\n".join(H)


# ---------------------------------------------------------------------------
# 5. 主流程
# ---------------------------------------------------------------------------
def parse_args():
    p = argparse.ArgumentParser(
        description="本地网速体检 + 归因诊断 + 报告生成",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""示例:
  python3 netcheck.py                       标准体检
  python3 netcheck.py --plan 1000/1000     按签约带宽 1000M 对称评估达成率
  python3 netcheck.py --plan 300/100       下行 300M / 上行 100M
  python3 netcheck.py --mode full          追加 traceroute、MTU 检查
  python3 netcheck.py --no-ookla           跳过第三方测速（更快、更省流量）
  python3 netcheck.py --out ./reports/a    指定报告目录

说明: 测试会真实消耗流量（标准模式约 300~600 MB），计费网络请酌情使用。""")
    p.add_argument("--plan", default=None, metavar="DL[/UL]",
                   help="签约带宽 Mbps，如 1000 或 1000/1000；用于判定达成率")
    p.add_argument("--mode", choices=["quick", "full"], default="quick",
                   help="quick=标准测试；full=追加 traceroute/MTU（默认 quick）")
    p.add_argument("--out", default=None, metavar="DIR", help="报告输出目录")
    p.add_argument("--iface", default=None, metavar="IFACE", help="绑定测速到指定网卡，如 en0")
    p.add_argument("--no-ookla", action="store_true", help="跳过 speedtest-cli 交叉验证")
    p.add_argument("--no-curl", action="store_true", help="跳过 curl 单流/多流/代理对比")
    p.add_argument("--quiet", action="store_true", help="不打印进度")
    p.add_argument("--version", action="version", version="netcheck.py " + VERSION)
    return p.parse_args()


def main():
    args = parse_args()
    cfg = {"dl": TH["default_dl_mbps"], "ul": TH["default_ul_mbps"], "plan_given": False}
    if args.plan:
        try:
            parts = [float(x) for x in args.plan.replace(",", "/").split("/")]
            cfg["dl"] = parts[0]
            cfg["ul"] = parts[1] if len(parts) > 1 else parts[0] * 0.2
            cfg["plan_given"] = True
        except (ValueError, IndexError):
            sys.stderr.write("警告：--plan 格式应为 1000 或 1000/1000，已忽略。\n")

    ts = datetime.datetime.now()
    out_dir = args.out or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       "reports", "netcheck-" + ts.strftime("%Y%m%d-%H%M%S"))
    out_dir = os.path.abspath(out_dir)
    raw_dir = os.path.join(out_dir, "raw")
    os.makedirs(raw_dir, exist_ok=True)

    ctx = {
        "args": args, "cfg": cfg, "ts": ts, "out_dir": out_dir, "raw_dir": raw_dir,
        "m": {}, "env": {}, "raw": {}, "notes": [], "step_no": 0,
        "total_steps": 7 if args.mode == "quick" else 10,
    }

    def stage(label, fn):
        if not args.quiet:
            step(ctx, label)
        try:
            fn(ctx)
        except Exception as e:  # 单项失败不阻断整体
            ctx["notes"].append("%s 阶段异常：%s: %s" % (label, type(e).__name__, e))

    if not args.quiet:
        sys.stderr.write("\nnetcheck %s · 开始本地网速体检（测试会产生真实流量）\n" % VERSION)
        sys.stderr.write("输出目录：%s\n\n" % out_dir)

    stage("采集本机网络环境", collect_env)
    stage("测试本机 → 网关（局域网段）", test_gateway)
    stage("测试 DNS 解析耗时", test_dns)
    stage("测试公网延迟 / 抖动 / 丢包", test_public_ping)
    stage("吞吐与响应度测试（networkQuality，约 20-40 秒）", test_network_quality)
    stage("交叉验证（speedtest-cli / curl 直连与代理）", lambda c: (test_ookla(c), test_curl_streams(c)))
    if args.mode == "full":
        stage("路径追踪（traceroute）", test_traceroute)
        stage("MTU / 大包可达性", test_mtu)

    if not args.quiet:
        step(ctx, "评分、归因诊断与生成报告")

    ctx["score"], ctx["score_parts"] = compute_score(ctx["m"], cfg)
    ctx["findings"] = diagnose(ctx)
    ctx["scenarios"] = scenario_check(ctx["m"])
    ctx["conclusion"] = build_conclusion(ctx, ctx["score"], grade(ctx["score"])[0])

    result = {
        "meta": {"version": VERSION, "generated_at": ts.isoformat(timespec="seconds"),
                 "os": ctx["env"].get("os"), "out_dir": out_dir, "mode": args.mode,
                 "plan_given": cfg["plan_given"], "plan_dl_mbps": cfg["dl"], "plan_ul_mbps": cfg["ul"]},
        "score": ctx["score"], "grade": grade(ctx["score"])[0], "conclusion": ctx["conclusion"],
        "metrics": {k: v for k, v in ctx["m"].items() if k != "dns_details"},
        "env": ctx["env"], "findings": ctx["findings"], "scenarios": ctx["scenarios"],
        "score_parts": ctx["score_parts"], "notes": ctx["notes"],
        "raw": {"network_quality": ctx["raw"].get("nq"), "ookla": ctx["raw"].get("ookla"),
                "gateway_ping": ctx["raw"].get("gateway_ping"),
                "public_ping": ctx["raw"].get("public_ping"),
                "dns_details": ctx["m"].get("dns_details")},
    }
    with open(os.path.join(out_dir, "result.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2, default=str)
    with open(os.path.join(out_dir, "report.md"), "w", encoding="utf-8") as f:
        f.write(render_markdown(ctx))
    with open(os.path.join(out_dir, "report.html"), "w", encoding="utf-8") as f:
        f.write(render_html(ctx))

    render_terminal(ctx)
    return 0


if __name__ == "__main__":
    sys.exit(main())
