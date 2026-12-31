"""Read-only shell probes (status, health) and their parsers/renderers. POSIX sh compatible."""

from __future__ import annotations

import time

import texts as T

STATUS_CMD = r'''
echo "host=$(hostname)"
. /etc/os-release 2>/dev/null; echo "os=${PRETTY_NAME:-$(uname -sr)}"
echo "cores=$(nproc 2>/dev/null || echo 1)"
read -r _ u n s i w q sq st _ < /proc/stat; t1=$((u+n+s+i+w+q+sq+st)); i1=$((i+w))
sleep 0.5
read -r _ u n s i w q sq st _ < /proc/stat; t2=$((u+n+s+i+w+q+sq+st)); i2=$((i+w))
dt=$((t2-t1)); di=$((i2-i1))
if [ "$dt" -gt 0 ]; then echo "cpu=$(( 100*(dt-di)/dt ))"; else echo "cpu=0"; fi
awk '/^MemTotal:/{t=$2}/^MemAvailable:/{a=$2}/^SwapTotal:/{st=$2}/^SwapFree:/{sf=$2}
 END{printf "mem_total=%d\nmem_used=%d\nswap_total=%d\nswap_used=%d\n",t,t-a,st,st-sf}' /proc/meminfo
df -Pk / | awk 'NR==2{printf "disk_total=%d\ndisk_used=%d\n",$2,$3}'
echo "load=$(cut -d' ' -f1-3 /proc/loadavg)"
echo "uptime=$(cut -d. -f1 /proc/uptime)"
echo "failed=$(systemctl --failed --no-legend --plain 2>/dev/null | grep -c .)"
echo "---top---"
ps -eo pcpu=,pmem=,comm= --sort=-pcpu 2>/dev/null | head -n 5
'''

_INT_KEYS = ("cores", "cpu", "mem_total", "mem_used", "swap_total", "swap_used",
             "disk_total", "disk_used", "uptime", "failed")


def parse_status(output: str) -> dict:
    head, _, top = output.partition("---top---")
    d: dict = {"top": [ln.strip() for ln in top.strip().splitlines() if ln.strip()]}
    for line in head.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            d[key.strip()] = value.strip()
    for k in _INT_KEYS:
        try:
            d[k] = int(d.get(k, 0))
        except (TypeError, ValueError):
            d[k] = 0
    return d


def pct(used: int, total: int) -> int:
    return round(100 * used / total) if total > 0 else 0


def bar(p: int, width: int = 10) -> str:
    filled = max(0, min(width, round(p * width / 100)))
    return "▰" * filled + "▱" * (width - filled)


def fmt_uptime(seconds: int) -> str:
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return T.UPTIME_FMT_DAYS.format(d=d, h=h)
    if h:
        return T.UPTIME_FMT_HOURS.format(h=h, m=m)
    return T.UPTIME_FMT_MIN.format(m=m)


def _mb(kb: int) -> str:
    return f"{kb / 1024:.0f}" if kb < 1024 * 1024 * 10 else f"{kb / 1024 / 1024:.1f}G"


def render_status(name: str, d: dict, esc) -> str:
    cpu = d["cpu"]
    mem = pct(d["mem_used"], d["mem_total"])
    disk = pct(d["disk_used"], d["disk_total"])
    lines = [
        T.DASH_TITLE.format(name=esc(name), hostname=esc(d.get("host", "?"))),
        T.DASH_OS.format(os=esc(d.get("os", "?")), cores=d["cores"], uptime=fmt_uptime(d["uptime"])),
        "",
        T.DASH_LINE.format(label="CPU", bar=bar(cpu), pct=cpu, extra=""),
        T.DASH_LINE.format(label="RAM", bar=bar(mem), pct=mem,
                           extra=f"{_mb(d['mem_used'])}/{_mb(d['mem_total'])} MB"),
    ]
    if d["swap_total"]:
        sw = pct(d["swap_used"], d["swap_total"])
        lines.append(T.DASH_LINE.format(label="Swap", bar=bar(sw), pct=sw,
                                        extra=f"{_mb(d['swap_used'])}/{_mb(d['swap_total'])} MB"))
    lines.append(T.DASH_LINE.format(
        label="Disk", bar=bar(disk), pct=disk,
        extra=f"{d['disk_used'] / 1048576:.1f}/{d['disk_total'] / 1048576:.1f} GB"))
    lines += ["", T.DASH_LOAD.format(load=esc(d.get("load", "?"))),
              T.DASH_FAILED.format(n=d["failed"]) if d["failed"] else T.DASH_NO_FAILED]
    if d["top"]:
        lines += ["", T.DASH_TOP, "<pre>" + esc("\n".join(d["top"])) + "</pre>"]
    lines.append(T.DASH_UPDATED.format(time=time.strftime("%H:%M:%S")))
    return "\n".join(lines)


def compact(d: dict) -> dict:
    return {
        "cpu": d["cpu"],
        "ram": pct(d["mem_used"], d["mem_total"]),
        "disk": pct(d["disk_used"], d["disk_total"]),
        "up": fmt_uptime(d["uptime"]),
    }


if __name__ == "__main__":
    import html
    sample = (
        "host=vps1\nos=Ubuntu 22.04.4 LTS\ncores=2\ncpu=37\nmem_total=980000\nmem_used=600000\n"
        "swap_total=0\nswap_used=0\ndisk_total=20000000\ndisk_used=5000000\n"
        "load=0.10 0.20 0.30\nuptime=200000\nfailed=1\n---top---\n 5.0  2.1 python3\n"
    )
    d = parse_status(sample)
    assert d["cpu"] == 37 and d["failed"] == 1 and d["top"] == ["5.0  2.1 python3"]
    out = render_status("s<1>", d, html.escape)
    assert "s&lt;1&gt;" in out and "Swap" not in out and "37%" in out
    assert compact(d)["ram"] == 61 and bar(50) == "▰▰▰▰▰▱▱▱▱▱"
    assert parse_status("garbage")["cpu"] == 0
    print("probes.py OK")
