import json
import tempfile
import unittest
from pathlib import Path

from gtm_pilot import charts

GB = 1024 ** 3

SAMPLE = {
    "taken": 1795977468.2,
    "gpu": "Test GPU A",
    "vram_total": 8 * GB,
    "vram_used": 4 * GB,
    "shared_used": 200 * 1024 ** 2,
    "device": {"util_gpu": 88, "util_mem": 98, "temp": 73, "power_w": 60.4, "power_limit_w": 135.0},
    "processes": [
        {"name": "dwm.exe", "kind": "compositor", "vram_bytes": 300 * 1024 ** 2, "gpu_pct": 1},
        {"name": "python.exe", "kind": "AI", "vram_bytes": int(2.4 * GB), "gpu_pct": 87.0},
        {"name": "idle.exe", "kind": "app", "vram_bytes": 0},
    ],
    "system": {"cpu": {"pct": 15.0}, "ram": {"total": 16 * GB, "used": 12 * GB}},
}


class ParseTests(unittest.TestCase):
    def test_reads_gputaskmans_numbers(self):
        r = charts.parse_sample(SAMPLE)
        self.assertEqual(r.gpu_name, "Test GPU A")
        self.assertEqual(r.vram_used, 4 * GB)
        self.assertEqual(r.gpu_util, 88)
        self.assertEqual(r.mem_util, 98)
        self.assertEqual(r.temp, 73)
        self.assertEqual(r.power, 60.4)
        self.assertEqual(r.ram_used, 12 * GB)
        self.assertEqual(r.cpu, 15.0)
        # Biggest VRAM user first
        self.assertEqual([p.name for p in r.processes], ["python.exe", "dwm.exe", "idle.exe"])

    def test_missing_values_are_none(self):
        """A GPU without NVML (or a --no-system recording) has gaps, not zeros"""
        r = charts.parse_sample({"taken": 1, "vram_used": 5, "device": None})
        self.assertIsNone(r.gpu_util)
        self.assertIsNone(r.temp)
        self.assertIsNone(r.ram_total)
        self.assertEqual(r.processes, ())

    def test_bad_lines_are_skipped(self):
        lines = [json.dumps(SAMPLE).encode(), b"not json", b"[1, 2]"]
        self.assertEqual(len(charts.parse_lines(lines)), 1)


class DrawTests(unittest.TestCase):
    def test_sparkline_scales_and_right_aligns(self):
        self.assertEqual(charts.sparkline([0, 50, 100], 100, 3), "▁▄█")
        self.assertEqual(charts.sparkline([100], 100, 4), "   █")
        self.assertEqual(charts.sparkline([None, 100], 100, 2), " █")
        self.assertEqual(charts.sparkline([200], 100, 1), "█")  # clamped
        self.assertEqual(charts.sparkline(list(range(10)), 9, 3), "▆▇█")  # only the newest fit

    def test_size_text(self):
        self.assertEqual(charts.size_text(2.36 * GB), "2.36 GB")
        self.assertEqual(charts.size_text(288 * 1024 ** 2), "288 MB")
        self.assertEqual(charts.size_text(None), "n/a")

    def test_render_shows_every_chart(self):
        readings = [charts.parse_sample(SAMPLE)] * 5
        text = charts.render_charts(readings, 100).plain
        for part in ("Test GPU A", "73°C", "60/135 W", "VRAM", "4.00 GB / 8.00 GB", "shared(RAM) 200 MB",
                     "GPU    88%", "98% activity", "Power", "RAM", "75%", "CPU", "python.exe 2.40 GB AI"):
            self.assertIn(part, text)
        self.assertNotIn("idle.exe", text)  # no VRAM: not a top user
        for line in text.splitlines():
            self.assertLessEqual(len(line), 100, line)

    def test_render_leaves_out_what_the_recording_lacks(self):
        bare = {"taken": 1, "gpu": "Old GPU", "vram_used": GB, "vram_total": 2 * GB}
        text = charts.render_charts([charts.parse_sample(bare)], 80).plain
        self.assertIn("GPU    n/a", text)
        self.assertNotIn("Temp", text)
        self.assertFalse([l for l in text.splitlines() if l.startswith("RAM")])
        self.assertNotIn("CPU", text)

    def test_render_before_any_sample(self):
        self.assertIn("first sample", charts.render_charts([], 80).plain)


class TailTests(unittest.TestCase):
    def test_reads_only_the_last_complete_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.jsonl"
            path.write_bytes(b"".join(b'{"n": %d}\n' % i for i in range(1000)) + b'{"n": ')
            last = charts.tail_lines(path, 3, chunk=64)  # small chunks: several reads
            self.assertEqual(last, [b'{"n": 997}', b'{"n": 998}', b'{"n": 999}'])
            self.assertEqual(len(charts.tail_lines(path, 5000)), 1000)
            self.assertEqual(charts.tail_lines(Path(tmp) / "missing.jsonl", 3), [])

    def test_history_keeps_the_newest(self):
        h = charts.History(size=3)
        h.add([charts.Reading(cpu=i) for i in range(5)])
        self.assertEqual([r.cpu for r in h.readings], [2, 3, 4])


if __name__ == "__main__":
    unittest.main()
