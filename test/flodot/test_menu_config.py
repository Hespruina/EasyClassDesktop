"""FloDot 菜单编排（简易 / 完全自定义）配置模型、迁移与布局适配测试。

运行：python -m unittest test.flodot.test_menu_config -v
"""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parent.parent.parent / 'src'
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from widgets_service.flodot import config, layout

try:
    from PySide6.QtWidgets import QApplication
except Exception:  # pragma: no cover - 无 PySide6 时仍可测试纯 Python 部分
    QApplication = None

_APP = None


def ensure_app():
    global _APP
    if QApplication is None:
        return False
    if QApplication.instance() is None:
        _APP = QApplication([])
    return True


def make_button(btn_id='b1', label='按钮一', action_type='system', rect=None):
    btn = {
        'id': btn_id,
        'label': label,
        'icon': {'mode': 'auto', 'asset': None},
        'action': {
            'type': action_type,
            'app_id': '',
            'shortcut_id': '',
            'system_id': 'lock' if action_type == 'system' else '',
            'params': {},
            'template_id': 'default',
        },
    }
    if rect is not None:
        btn['rect'] = rect
    return btn


def merged_with_menu(menu):
    cfg = config.default_config()
    cfg['menu'] = menu
    return config.merge_config_defaults(cfg)


class ConfigModelTest(unittest.TestCase):
    def test_schema_and_default_menu(self):
        self.assertEqual(config.SCHEMA, 2)
        cfg = config.default_config()
        menu = cfg['menu']
        self.assertEqual(menu['mode'], 'simple')
        self.assertAlmostEqual(menu['radius'], 0.1875)
        self.assertEqual(menu['simple']['rows'], 2)
        self.assertEqual(menu['simple']['cols'], 1)
        self.assertNotIn('custom', menu)
        self.assertEqual(config.validate_config(cfg, screen_size=(1920, 1080)), [])

    def test_legacy_migration_keeps_visual_size_on_current_screen(self):
        avail = (1920, 1040)
        s = layout.screen_scale(*avail)
        legacy = {
            'schema': 1,
            'enabled': True,
            'ball': {'diameter': 80, 'x': 0, 'y': 0, 'snapped': True, 'snap_side': 'right', 'content_color': '#FFFFFF'},
            'menu': {
                'width': 180, 'height': 80, 'rows': 2, 'cols': 1,
                'buttons': [make_button()],
            },
        }
        mig = config.migrate_legacy_menu(legacy, *avail)
        menu = mig['menu']
        self.assertEqual(menu['mode'], 'simple')
        self.assertNotIn('custom', menu)
        self.assertEqual(menu['simple']['rows'], 2)
        self.assertEqual(menu['simple']['cols'], 1)
        # 回算到当前屏像素与原配置一致
        base_w = menu['simple']['cols'] * menu['simple']['button_width'] * layout.BASE_W
        base_h = menu['simple']['rows'] * menu['simple']['button_height'] * layout.BASE_H
        self.assertAlmostEqual(base_w * s, 180.0, places=6)
        self.assertAlmostEqual(base_h * s, 80.0, places=6)
        self.assertAlmostEqual(menu['radius'], 15.0 / 80.0, places=6)
        merged = config.merge_config_defaults(mig)
        self.assertEqual(config.validate_config(merged, screen_size=avail), [])
        cleaned = config.clean_config(merged)
        self.assertEqual(cleaned['schema'], 2)
        self.assertNotIn('custom', cleaned['menu'])
        self.assertNotIn('rect', cleaned['menu']['buttons'][0])

    def test_load_config_migrates_and_reports_flag(self):
        legacy = {
            'schema': 1,
            'enabled': True,
            'ball': {'diameter': 80, 'x': 100, 'y': 100, 'snapped': False, 'snap_side': None, 'content_color': '#FFFFFF'},
            'menu': {'width': 240, 'height': 120, 'rows': 2, 'cols': 2, 'buttons': [make_button()]},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps(legacy, ensure_ascii=False), encoding='utf-8')
            with mock.patch.object(config, 'config_path', return_value=path):
                cfg, needs_init, migrated = config.load_config(screen_provider=lambda ball: (1920, 1040))
        self.assertFalse(needs_init)
        self.assertTrue(migrated)
        self.assertEqual(cfg['menu']['mode'], 'simple')
        self.assertEqual(cfg['menu']['simple']['rows'], 2)
        self.assertEqual(cfg['menu']['simple']['cols'], 2)
        self.assertEqual(len(cfg['menu']['buttons']), 1)

    def test_load_config_tolerates_legacy_buttons_below_fit_floor(self):
        # 旧网格可能非常小（以前是裁剪显示）；加载时不应因内容适配下限而回退默认配置
        legacy = {
            'schema': 1,
            'enabled': True,
            'ball': {'diameter': 80, 'x': 100, 'y': 100},
            'menu': {'width': 120, 'height': 48, 'rows': 5, 'cols': 5, 'buttons': [make_button()]},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps(legacy, ensure_ascii=False), encoding='utf-8')
            with mock.patch.object(config, 'config_path', return_value=path):
                cfg, needs_init, migrated = config.load_config(screen_provider=lambda ball: (1920, 1040))
        self.assertFalse(needs_init)
        self.assertTrue(migrated)
        # 保存校验（默认 check_fit=True）会要求修正过小的标准按钮
        errs = config.validate_config(config.merge_config_defaults(cfg))
        self.assertTrue(any(e['path'] == 'menu.buttons[0].label' for e in errs))


class CustomMenuValidationTest(unittest.TestCase):
    def custom_base(self):
        cfg = config.default_config()
        menu = cfg['menu']
        menu['mode'] = 'custom'
        menu['custom'] = {'width': 0.6, 'height': 0.3}
        menu['buttons'] = [
            make_button('a', rect={'x': 0.0, 'y': 0.0, 'w': 0.5, 'h': 0.5}),
            make_button('b', rect={'x': 0.5, 'y': 0.0, 'w': 0.5, 'h': 0.5}),
        ]
        return cfg

    def test_valid_custom_and_adjacent_rects(self):
        cfg = self.custom_base()
        merged = config.merge_config_defaults(cfg)
        self.assertEqual(config.validate_config(merged, screen_size=(1920, 1080)), [])

    def test_overlap_rejected(self):
        cfg = self.custom_base()
        cfg['menu']['buttons'][1]['rect'] = {'x': 0.4, 'y': 0.2, 'w': 0.4, 'h': 0.4}
        merged = config.merge_config_defaults(cfg)
        errors = config.validate_config(merged)
        paths = {e['path'] for e in errors}
        self.assertIn('menu.buttons[0].rect', paths)
        self.assertIn('menu.buttons[1].rect', paths)

    def test_out_of_bounds_rejected(self):
        cfg = self.custom_base()
        cfg['menu']['buttons'][1]['rect'] = {'x': 0.6, 'y': 0.0, 'w': 0.5, 'h': 0.5}
        merged = config.merge_config_defaults(cfg)
        errors = config.validate_config(merged)
        self.assertTrue(any(e['path'] == 'menu.buttons[1].rect' for e in errors))

    def test_tiny_rect_fails_fit_check(self):
        cfg = self.custom_base()
        cfg['menu']['buttons'][1]['rect'] = {'x': 0.5, 'y': 0.0, 'w': 0.01, 'h': 0.01}
        merged = config.merge_config_defaults(cfg)
        errors = config.validate_config(merged)
        self.assertTrue(any(e['path'] == 'menu.buttons[1].rect' for e in errors))

    def test_unplaced_button_allowed(self):
        cfg = self.custom_base()
        del cfg['menu']['buttons'][1]['rect']
        merged = config.merge_config_defaults(cfg)
        self.assertEqual(config.validate_config(merged, screen_size=(1920, 1080)), [])
        cleaned = config.clean_config(merged)
        self.assertNotIn('rect', cleaned['menu']['buttons'][1])
        self.assertIn('rect', cleaned['menu']['buttons'][0])

    def test_custom_missing_block_rejected(self):
        cfg = self.custom_base()
        cfg['menu']['custom'] = None
        merged = config.merge_config_defaults(cfg)
        errors = config.validate_config(merged)
        self.assertTrue(any(e['path'] == 'menu.custom' for e in errors))

    def test_radius_bounds(self):
        cfg = self.custom_base()
        cfg['menu']['radius'] = 0.6
        errors = config.validate_config(config.merge_config_defaults(cfg))
        self.assertTrue(any(e['path'] == 'menu.radius' for e in errors))

    def test_screen_ninety_percent_limit(self):
        cfg = config.default_config()
        cfg['menu']['simple'].update({'cols': 5, 'button_width': 0.2})
        merged = config.merge_config_defaults(cfg)
        errs = config.validate_config(merged, screen_size=(1920, 1040))
        self.assertTrue(any(e['path'] == 'menu.simple.button_width' for e in errs))
        self.assertEqual(config.validate_config(merged), [])


class LayoutFitTest(unittest.TestCase):
    def setUp(self):
        self.qt = ensure_app()

    def test_scale_and_runtime_metrics(self):
        menu = config.default_config()['menu']
        s = layout.screen_scale(1920, 1040)
        self.assertAlmostEqual(s, 1040 / 1080)
        base = layout.menu_base_size(menu)
        self.assertAlmostEqual(base['width'], 180.0)
        self.assertAlmostEqual(base['height'], 80.0)
        eff, scale, k = layout.effective_scale(menu, 1920, 1040)
        self.assertAlmostEqual(eff, s)
        self.assertAlmostEqual(k, 1.0)
        # 8K 16:9 下按 4 倍放大
        eff8, s8, k8 = layout.effective_scale(menu, 7680, 4320)
        self.assertAlmostEqual(s8, 4.0)
        self.assertAlmostEqual(k8, 1.0)
        self.assertAlmostEqual(eff8, 4.0)

    def test_runtime_shrinks_to_ninety_percent_on_smaller_screen(self):
        menu = config.default_config()['menu']
        menu['mode'] = 'custom'
        menu['custom'] = {'width': 0.95, 'height': 0.8}
        eff, s, k = layout.effective_scale(menu, 1280, 720)
        base = layout.custom_base_size(menu['custom'])
        self.assertLess(k, 1.0)
        self.assertLessEqual(base['width'] * eff, 0.9 * 1280 + 1e-6)
        self.assertLessEqual(base['height'] * eff, 0.9 * 720 + 1e-6)

    def test_fit_ladder_and_wrap(self):
        if not self.qt:
            self.skipTest('PySide6 不可用')
        fit = layout.fit_button(180, 40, '打开应用', True)
        self.assertTrue(fit['fits'])
        self.assertEqual(fit['font'], 10)
        self.assertEqual(fit['icon'], 20.0)
        self.assertEqual(fit['lines'], ['打开应用'])
        # 窄按钮自动换行
        fit2 = layout.fit_button(40, 80, '按钮一', False)
        self.assertTrue(fit2['fits'])
        self.assertGreater(len(fit2['lines']), 1)
        # 过小尺寸在下限字号下仍放不下
        fit3 = layout.fit_button(23.04, 6.48, '按钮一', True)
        self.assertFalse(fit3['fits'])
        fit4 = layout.fit_button(180, 40, '按钮一', False)
        self.assertTrue(fit4['fits'])

    def test_custom_rects_base_and_overlap(self):
        menu = config.default_config()['menu']
        menu['mode'] = 'custom'
        menu['custom'] = {'width': 0.5, 'height': 0.5}
        menu['buttons'] = [
            make_button('a', rect={'x': 0, 'y': 0, 'w': 0.5, 'h': 0.5}),
            make_button('b', rect={'x': 0.5, 'y': 0, 'w': 0.5, 'h': 0.5}),
            make_button('c'),
        ]
        placed = layout.placed_buttons_base(menu)
        self.assertEqual([p['index'] for p in placed], [0, 1])
        self.assertAlmostEqual(placed[0]['w'], 480.0)
        self.assertFalse(layout.rects_overlap((0, 0, 0.5, 0.5), (0.5, 0, 0.5, 0.5)))
        self.assertTrue(layout.rects_overlap((0, 0, 0.6, 0.5), (0.5, 0, 0.5, 0.5)))


class OverlaySmokeTest(unittest.TestCase):
    def test_overlay_metrics_and_custom_hits(self):
        if not ensure_app():
            self.skipTest('PySide6 不可用')
        from widgets_service.flodot.overlay import FloDotOverlay

        cfg = config.default_config()
        cfg['menu']['buttons'] = [make_button()]
        ov = FloDotOverlay(cfg)
        try:
            self.assertEqual(ov._menu_mode, 'simple')
            self.assertEqual(len(ov._menu_hits), 2)
            self.assertGreaterEqual(ov._menu_w, 1)
            self.assertGreater(ov._menu_radius, 0)
            cfg2 = copy.deepcopy(cfg)
            cfg2['menu']['mode'] = 'custom'
            cfg2['menu']['custom'] = {'width': 0.6, 'height': 0.3}
            cfg2['menu']['buttons'][0]['rect'] = {'x': 0.1, 'y': 0.1, 'w': 0.4, 'h': 0.4}
            cfg2['menu']['radius'] = 0.25
            ov.apply_config(cfg2)
            self.assertEqual(ov._menu_mode, 'custom')
            self.assertEqual(len(ov._menu_hits), 1)
            idx, rect = ov._menu_hits[0]
            self.assertEqual(idx, 0)
            base = layout.custom_base_size(cfg2['menu']['custom'])
            self.assertAlmostEqual(rect.width(), 0.4 * base['width'] * ov._menu_scale, delta=2)
            # 稳定状态（含展开菜单）不应使用 1 位 QRegion 蒙版，避免圆角出现锯齿
            ov._update_mask()
            self.assertTrue(ov.mask().isEmpty())
            ov._menu_open = True
            ov._update_mask()
            self.assertTrue(ov.mask().isEmpty())
            # 拖动贴边的裁切进度中仍需要蒙版
            ov._menu_open = False
            ov._is_dragging = True
            ov._drag_from_snap = True
            ov._clip_factor = 0.5
            ov._update_mask()
            self.assertFalse(ov.mask().isEmpty())
        finally:
            ov.shutdown()


if __name__ == '__main__':
    unittest.main()
