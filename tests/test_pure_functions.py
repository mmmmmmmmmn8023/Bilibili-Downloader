"""纯函数单元测试（零依赖，用标准库 unittest 跑）。

只测不依赖网络/文件系统的纯逻辑：
- sanitize_filename / render_template（命名与文件名清理）
- _normalize_window / in_upload_window（网盘上传时间窗）

运行：python3 -m unittest discover -s tests -v
"""

import os
import sys
import unittest

# 让 tests/ 能 import 项目根目录下的 blbl 包
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blbl.bilibili import sanitize_filename, render_template
from blbl.cloudsync import _normalize_window, in_upload_window


class TestSanitizeFilename(unittest.TestCase):
    def test_slash_to_underscore(self):
        self.assertEqual(sanitize_filename("a/b"), "a_b")

    def test_windows_illegal_chars(self):
        self.assertEqual(sanitize_filename("a:b*c?d\"e<f>g|h"), "a_b_c_d_e_f_g_h")

    def test_reserved_device_name(self):
        self.assertEqual(sanitize_filename("CON"), "CON_")
        self.assertEqual(sanitize_filename("COM1"), "COM1_")

    def test_trailing_dot_space(self):
        self.assertEqual(sanitize_filename("a. "), "a")

    def test_percent_hash_amp(self):
        self.assertEqual(sanitize_filename("a%b#c&d"), "a_b_c_d")

    def test_control_chars(self):
        self.assertEqual(sanitize_filename("a\nb\tc"), "a_b_c")


class TestRenderTemplate(unittest.TestCase):
    def test_simple_var(self):
        self.assertEqual(
            render_template("视频/avTitle", {"avTitle": "标题"}),
            "视频/标题",
        )

    def test_var_value_with_slash_escaped(self):
        # 变量值里的斜杠会被清理成下划线（避免误建子目录）
        self.assertEqual(
            render_template("视频/avTitle", {"avTitle": "标题/带斜杠"}),
            "视频/标题_带斜杠",
        )

    def test_conditional_with_default(self):
        self.assertEqual(
            render_template("(:pubdate 未知)-avTitle", {"avTitle": "T", "pubdate": "2026-12-11"}),
            "2026-12-11-T",
        )

    def test_conditional_empty_var_uses_default(self):
        self.assertEqual(
            render_template("(:pubdate 未知日期)-avTitle", {"avTitle": "T", "pubdate": ""}),
            "未知日期-T",
        )

    def test_empty_template_uses_default(self):
        self.assertEqual(
            render_template("", {"avTitle": "T"}),
            "视频/T",
        )


class TestNormalizeWindow(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(_normalize_window(""), "")

    def test_cross_midnight(self):
        self.assertEqual(_normalize_window("23:00-06:00"), "23:00-06:00")

    def test_normal(self):
        self.assertEqual(_normalize_window("01:00-05:00"), "01:00-05:00")

    def test_invalid(self):
        self.assertEqual(_normalize_window("bad"), "")

    def test_invalid_hour(self):
        self.assertEqual(_normalize_window("25:00-06:00"), "")

    def test_same_start_end(self):
        # 起止相同视为全天（空窗口）
        self.assertEqual(_normalize_window("08:00-08:00"), "")

    def test_half_range(self):
        self.assertEqual(_normalize_window("23:00-"), "")

    def test_fullwidth_dash(self):
        # 全角破折号等分隔符应被归一化
        self.assertEqual(_normalize_window("23:00～06:00"), "23:00-06:00")


class _Time:
    def __init__(self, h, m=0):
        self.tm_hour = h
        self.tm_min = m


class TestInUploadWindow(unittest.TestCase):
    def test_empty_window_always_true(self):
        self.assertTrue(in_upload_window("", _Time(3, 0)))

    def test_cross_midnight_inside(self):
        # 23:00-06:00 跨零点，03:00 应在窗内
        self.assertTrue(in_upload_window("23:00-06:00", _Time(3, 0)))

    def test_cross_midnight_outside(self):
        self.assertFalse(in_upload_window("23:00-06:00", _Time(12, 0)))

    def test_cross_midnight_start_boundary(self):
        self.assertTrue(in_upload_window("23:00-06:00", _Time(23, 30)))

    def test_normal_window_inside(self):
        self.assertTrue(in_upload_window("01:00-05:00", _Time(3, 0)))

    def test_normal_window_outside(self):
        self.assertFalse(in_upload_window("01:00-05:00", _Time(6, 0)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
