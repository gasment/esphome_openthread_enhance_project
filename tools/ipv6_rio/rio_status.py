#!/usr/bin/env python3
"""Read-only diagnostics for learn_routes.py. Never probes or modifies routes."""
import argparse
from collections import deque
import json
import math
from pathlib import Path
import sys
import time


def boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return None


def tail_events(path, count):
    """Include the previous rotation if the current log was just rolled."""
    with path.open(encoding="utf-8", errors="replace") as stream:
        lines = deque(stream, maxlen=count)
    if len(lines) < count:
        try:
            with Path(str(path) + ".1").open(encoding="utf-8", errors="replace") as stream:
                older = deque(stream, maxlen=count - len(lines))
            lines.extendleft(reversed(older))
        except FileNotFoundError:
            pass
    return [line.rstrip() for line in lines]


def snapshot(data, local_boot, now, mono):
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("不支持的状态文件版本")
    boot, interface, table, metric = data["scope"]
    warnings = []
    same_boot = local_boot == boot if local_boot else None
    if same_boot is False:
        warnings.append("启动 ID 不匹配，快照来自上次启动或另一台主机")
    elif same_boot is None:
        warnings.append("本机无法核对启动 ID")
    saved = data.get("saved_at")
    if saved is not None:
        age = now - saved
        if age > 60:
            warnings.append("快照已超过 60 秒未更新，请确认服务是否仍在运行")
        elif age < -5:
            warnings.append("快照时间晚于本机时间，请核对系统时钟")
    else:
        warnings.append("缺少快照时间，无法确认数据新鲜度")
    if "health" not in data:
        warnings.append("旧版状态文件未记录健康状态")

    # Monotonic deadlines from another boot are not comparable to our clock.
    ref = mono if same_boot else data.get("saved_mono")
    if not same_boot and ref is not None:
        warnings.append("时间差按快照保存时刻计算")

    def age_of(stamp):
        if stamp is None or ref is None:
            return None
        return round(max(0.0, ref - stamp), 1)

    learned = {(p, r): (pref, expiry) for p, r, pref, expiry in data["entries"]}
    health = {(h["prefix"], h["router"]): h for h in data.get("health", [])}
    installed = {(p, r): pref for p, pref, hops in data.get("installed", []) for r, _ in hops}
    pending = {(p, r) for p, _, hops in data.get("pending", []) for r, _ in hops}
    if pending:
        warnings.append("存在待确认的路由写入，下一次同步后请复核")
    rows = []
    for key in sorted(learned.keys() | installed.keys() | pending | health.keys()):
        prefix, router = key
        h = health.get(key, {})
        pref, expiry = learned.get(key, (None, None))
        ttl = None if expiry is None or ref is None else max(0, math.ceil(expiry - ref))
        state = h.get("state", "UNKNOWN")
        if state in ("DOWN", "RECOVERING") and key in installed:
            warnings.append("{} {} 仍保留在安装记录中，请核对末路保护或同步结果".format(prefix, router))
        rows.append(dict(h, prefix=prefix, router=router, state=state,
                         learned=key in learned, installed=key in installed, pending=key in pending,
                         preference=pref, installed_preference=installed.get(key),
                         ttl_s=ttl, infinite=key in learned and expiry is None,
                         ra_age_s=age_of(h.get("last_ra")), reply_age_s=age_of(h.get("last_reply")),
                         forward_age_s=age_of(h.get("last_forward"))))
    return dict(interface=interface, table=table, metric=metric, same_boot=same_boot,
                observed_at=now, saved_at=saved, warnings=warnings, routes=rows)


def seconds(value):
    return "—" if value is None else "{:.1f}s".format(value)


def render(report):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(report["observed_at"]))
    age = seconds(report["observed_at"] - report["saved_at"]) if report["saved_at"] is not None else "—"
    out = [f"{stamp}  {report['interface']}  表 {report['table']}  基础 metric {report['metric']}  快照距今 {age}",
           "只读学习器快照，安装记录未经内核实时核验"]
    out.extend("注意  " + w for w in report["warnings"])
    prefix = None
    for row in report["routes"]:
        if row["prefix"] != prefix:
            prefix = row["prefix"]
            out.append(prefix)
        ttl = "无限" if row["infinite"] else seconds(row["ttl_s"])
        flags = ["已学习" if row["learned"] else "未学习", "已安装" if row["installed"] else "未安装"]
        if row["pending"]:
            flags.append("待确认")
        fault = {"forward": "转发", "link": "链路"}.get(row.get("fault"), "")
        out.append("  {}  {}  {}  租期剩余 {}  {} {}".format(
            row["router"], row["state"], " / ".join(flags), ttl, fault, row.get("reason") or "").rstrip())
        out.append("    距上次 RA {}  周期 {}  距链路应答 {}  距转发应答 {}  失败 {}  成功 {}".format(
            seconds(row["ra_age_s"]), seconds(row.get("period")), seconds(row["reply_age_s"]),
            seconds(row["forward_age_s"]), row.get("misses", "—"), row.get("successes", "—")))
        if row.get("targets"):
            out.append("    转发探测目标  " + ", ".join(row["targets"]))
    if not report["routes"]:
        out.append("暂无路由记录")
    if report.get("events"):
        out.append("最近事件")
        out.extend(report["events"])
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description="查看 RA 学习器快照与事件，不发包、不改变路由")
    parser.add_argument("--interface", default="ovs_eth2")
    parser.add_argument("--table", default="main")
    parser.add_argument("--state-file", type=Path, help="默认 /run/thread-rio-接口-表.json")
    parser.add_argument("--event-log", type=Path, help="默认在状态文件路径后加 .events")
    parser.add_argument("--events", type=int, default=0, metavar="N", help="显示最后 N 条事件")
    parser.add_argument("--watch", type=float, metavar="秒", help="持续输出快照")
    parser.add_argument("--json", action="store_true", help="每行输出一份 JSON")
    args = parser.parse_args(argv)
    if args.watch is not None and (not math.isfinite(args.watch) or args.watch <= 0):
        parser.error("--watch 需要正数秒数")
    if args.events < 0:
        parser.error("--events 不能小于 0")
    path = args.state_file or Path(f"/run/thread-rio-{args.interface}-{args.table}.json")
    event_log = args.event_log or Path(str(path) + ".events")
    local_boot = boot_id()
    while True:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            report = snapshot(data, local_boot, time.time(), time.monotonic())
            if args.events:
                try:
                    report["events"] = tail_events(event_log, args.events)
                except OSError as exc:
                    report["warnings"].append(f"无法读取事件日志 {exc}")
            print(json.dumps(report, ensure_ascii=False, allow_nan=False) if args.json else render(report),
                  flush=True)
        except (OSError, KeyError, TypeError, ValueError, OverflowError) as exc:
            print(f"读取状态文件 {path} 失败，{exc}", file=sys.stderr)
            if args.watch is None:
                return 1
        if args.watch is None:
            return 0
        time.sleep(args.watch)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
