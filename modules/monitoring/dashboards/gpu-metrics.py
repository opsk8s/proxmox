#!/usr/bin/env python3
"""Collect NVIDIA GPU metrics into the node_exporter textfile collector.

Queries nvidia-smi for every detected GPU and writes Prometheus text format to
/var/lib/node_exporter/textfile_collector/nvidia.prom. Invoked every 15s by
gpu-metrics.timer.

Every field is individually guarded: a driver that answers N/A for a query
(fan.speed on a card with no controllable fan, power.limit on some SKUs), or a
host with no NVLink bridge, simply omits that metric instead of failing the
run. NVLink counters come from `nvidia-smi nvlink -gt d`, which needs root —
the unit runs as root, so they are collected there.
"""
import csv
import io
import os
import re
import subprocess

TEXTFILE_DIR = "/var/lib/node_exporter/textfile_collector"
OUT_PATH = os.path.join(TEXTFILE_DIR, "nvidia.prom")
NVIDIA_SMI = "/usr/bin/nvidia-smi"

MIB = 1024 * 1024

# nvidia-smi --query-gpu fields turned into labels rather than series. The
# first two name the series (gpu = driver index, name = product); driver_version
# is deliberately NOT a label so a driver upgrade does not renumber the series.
LABEL_FIELDS = ["index", "name"]

# (nvidia-smi query field, metric, scale). scale converts the reported unit to
# the SI unit the metric name claims — memory.* is reported in MiB.
GAUGE_FIELDS = [
    ("memory.total", "nvidia_memory_total_bytes", MIB),
    ("memory.used", "nvidia_memory_used_bytes", MIB),
    ("memory.free", "nvidia_memory_free_bytes", MIB),
    ("utilization.gpu", "nvidia_gpu_utilization_percent", None),
    ("utilization.memory", "nvidia_memory_utilization_percent", None),
    ("temperature.gpu", "nvidia_temperature_celsius", None),
    ("power.draw", "nvidia_power_draw_watts", None),
    ("power.limit", "nvidia_power_limit_watts", None),
    ("clocks.current.graphics", "nvidia_clock_graphics_megahertz", None),
    ("clocks.current.memory", "nvidia_clock_memory_megahertz", None),
    ("pcie.link.gen.current", "nvidia_pcie_link_gen", None),
    ("pcie.link.width.current", "nvidia_pcie_link_width", None),
    ("fan.speed", "nvidia_fan_speed_percent", None),
]

QUERY_FIELDS = LABEL_FIELDS + [field for field, _, _ in GAUGE_FIELDS]

# "Link 0: Data Tx: 25104904 KiB" — one line per link per direction.
NVLINK_RE = re.compile(r"Link\s+(\d+):\s+Data\s+(Tx|Rx):\s+(\d+)\s+KiB")

# metric -> (type, help). Drives the # HELP/# TYPE preamble so the two can
# never drift apart when a field is added above.
META = {
    "nvidia_gpu_utilization_percent": ("gauge", "GPU engine utilization (percent)."),
    "nvidia_memory_utilization_percent": ("gauge", "GPU memory controller utilization (percent)."),
    "nvidia_memory_used_bytes": ("gauge", "VRAM used (bytes)."),
    "nvidia_memory_total_bytes": ("gauge", "VRAM total (bytes)."),
    "nvidia_memory_free_bytes": ("gauge", "VRAM free (bytes)."),
    "nvidia_temperature_celsius": ("gauge", "GPU temperature (celsius)."),
    "nvidia_power_draw_watts": ("gauge", "GPU power draw (watts)."),
    "nvidia_power_limit_watts": ("gauge", "GPU power limit (watts)."),
    "nvidia_clock_graphics_megahertz": ("gauge", "Current graphics clock (MHz)."),
    "nvidia_clock_memory_megahertz": ("gauge", "Current memory clock (MHz)."),
    "nvidia_pcie_link_gen": ("gauge", "Current PCIe link generation."),
    "nvidia_pcie_link_width": ("gauge", "Current PCIe link width (lanes)."),
    "nvidia_fan_speed_percent": ("gauge", "Fan speed (percent of maximum)."),
    "nvidia_nvlink_data_tx_bytes_total": ("counter", "NVLink data transmitted (bytes), cumulative since driver load."),
    "nvidia_nvlink_data_rx_bytes_total": ("counter", "NVLink data received (bytes), cumulative since driver load."),
}


def smi(args):
    """Run nvidia-smi, returning stdout or None on any failure."""
    try:
        proc = subprocess.run(
            [NVIDIA_SMI] + args, capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def value(raw, scale):
    """Parse one nvidia-smi field. N/A and [Not Supported] yield None.

    scale is None for fields already reported in their target unit.
    """
    try:
        number = float(raw)
    except (TypeError, ValueError):
        return None
    return number if scale is None else number * scale


def fmt(number):
    if number is None:
        return None
    return str(int(number)) if float(number).is_integer() else repr(float(number))


def label_set(row):
    return 'gpu="%s",name="%s"' % (row["index"], row["name"])


def gpus():
    out = smi(["--query-gpu=" + ",".join(QUERY_FIELDS), "--format=csv,noheader,nounits"])
    if not out:
        return []
    rows = []
    for record in csv.reader(io.StringIO(out)):
        if len(record) != len(QUERY_FIELDS):
            continue
        rows.append(dict(zip(QUERY_FIELDS, (cell.strip() for cell in record))))
    return rows


def gpu_lines(row):
    labels = label_set(row)
    lines = []
    for field, metric, scale in GAUGE_FIELDS:
        number = value(row[field], scale)
        if number is None:
            continue
        lines.append("%s{%s} %s" % (metric, labels, fmt(number)))
    return lines


def nvlink_lines(row):
    out = smi(["nvlink", "-i", row["index"], "-gt", "d"])
    if not out:
        return []
    lines = []
    for link, direction, kib in NVLINK_RE.findall(out):
        metric = "nvidia_nvlink_data_%s_bytes_total" % direction.lower()
        lines.append('%s{gpu="%s",link="%s"} %d' % (metric, row["index"], link, int(kib) * 1024))
    return lines


def main():
    lines = []
    for metric, (kind, help_text) in META.items():
        lines.append("# HELP %s %s" % (metric, help_text))
        lines.append("# TYPE %s %s" % (metric, kind))

    for row in gpus():
        lines.extend(gpu_lines(row))
        lines.extend(nvlink_lines(row))
    lines.append("")

    os.makedirs(TEXTFILE_DIR, exist_ok=True)
    tmp = OUT_PATH + ".tmp"
    with open(tmp, "w", encoding="ascii") as f:
        f.write("\n".join(lines))
    os.replace(tmp, OUT_PATH)


if __name__ == "__main__":
    main()