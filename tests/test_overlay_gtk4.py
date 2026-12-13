"""Regression tests for Gtk4LayerOverlay sizing, layer-shell config, and input mask."""

from __future__ import annotations

import os
import unittest
from unittest import mock

import cairo

from manu_buddy.core.menu import MenuAction, MenuActionKind
from manu_buddy.core.models import (
    Facing,
    Particle,
    ParticleKind,
    PetState,
    Rect,
    RenderFrame,
)
from manu_buddy.platform.linux.overlay_gtk4 import (
    Gdk,
    GLib,
    Gtk,
    Gtk4LayerShell,
    Gtk4LayerOverlay,
)


class OverlayGtk4Tests(unittest.TestCase):
    def test_layer_window_is_resizable_and_full_output_exclusive_zone(self) -> None:
        """Window must stay resizable so GTK4 honors zwlr_layer_surface_v1.configure."""
        if Gdk.Display.get_default() is None:
            self.skipTest("No display available for GTK4 window creation")

        overlay = Gtk4LayerOverlay()
        try:
            overlay._ensure_window()
            window = overlay.window
            self.assertIsNotNone(window)
            assert window is not None
            self.assertTrue(
                window.get_resizable(),
                "Layer-shell overlay window must be resizable; resizable=False clamps GTK4 to 200x200",
            )
            if Gtk4LayerShell.is_supported():
                self.assertEqual(
                    Gtk4LayerShell.get_exclusive_zone(window),
                    -1,
                    "exclusive_zone=-1 is required so the overlay spans the full output without panel offset",
                )
        finally:
            overlay.close()

    @unittest.skipUnless(os.environ.get("WAYLAND_DISPLAY"), "Requires active Wayland session")
    def test_live_wayland_drawing_area_matches_full_screen_and_contains_manu(self) -> None:
        """Verify live Wayland layer surface allocates full monitor size so Manu is not clipped."""
        observed_sizes: list[tuple[int, int]] = []
        screen_size: list[tuple[int, int]] = []

        app = Gtk.Application(application_id=None)
        overlay = Gtk4LayerOverlay(application=app)

        def on_activate(_gtk_app: Gtk.Application) -> None:
            overlay.attach_application(app)
            geom = overlay.get_screen_geometry()
            screen_size.append((int(geom.screen.width), int(geom.screen.height)))

            # Render Manu near bottom-center (exact region clipped by the 200x200 bug).
            frame = RenderFrame(
                visible=True,
                clip_name="idle_sit",
                frame_index=0,
                x=geom.screen.width * 0.5 - 64.0,
                y=geom.screen.height - 140.0,
                width=128.0,
                height=128.0,
                facing=Facing.RIGHT,
                state=PetState.SITTING_IDLE,
            )
            overlay.render(frame)

            def sample_and_quit() -> bool:
                if overlay._drawing_area is not None:
                    observed_sizes.append(
                        (overlay._drawing_area.get_width(), overlay._drawing_area.get_height())
                    )
                overlay.close()
                app.quit()
                return False

            GLib.timeout_add(350, sample_and_quit)

        app.connect("activate", on_activate)
        app.run([])

        self.assertTrue(observed_sizes, "DrawingArea was never sampled")
        draw_w, draw_h = observed_sizes[-1]
        scr_w, scr_h = screen_size[-1]
        self.assertEqual(
            (draw_w, draw_h),
            (scr_w, scr_h),
            f"DrawingArea size {(draw_w, draw_h)} must match screen {(scr_w, scr_h)} so Manu is visible",
        )

    def test_drag_velocity_ignores_stale_samples(self) -> None:
        """Pausing briefly before dropping Manu must yield zero stale upward velocity."""
        import time

        overlay = Gtk4LayerOverlay()
        now = time.monotonic()
        overlay._drag_samples.append((now - 0.30, 500.0, 800.0))
        overlay._drag_samples.append((now - 0.20, 500.0, 400.0))
        vx, vy = overlay._compute_drag_velocity()
        self.assertEqual((vx, vy), (0.0, 0.0))

    def test_context_menu_uses_flat_sections_showing_all_snooze_options(self) -> None:
        """Right-click menu should expose all snooze presets + Custom + Quit without a clipped submenu."""
        if Gdk.Display.get_default() is None:
            self.skipTest("No display available for GTK4 window creation")

        overlay = Gtk4LayerOverlay(snooze_presets=(15, 30, 60))
        try:
            overlay._ensure_window()
            popover = overlay._popover
            self.assertIsNotNone(popover)
            assert popover is not None
            model = popover.get_menu_model()
            self.assertIsNotNone(model)
            assert model is not None

            # Expect 5 flat sections (Actions, Do Trick, Behavior, Snooze, App) and zero nested submenus.
            self.assertEqual(model.get_n_items(), 5)
            for idx in range(5):
                self.assertIsNotNone(model.get_item_link(idx, "section"))
                self.assertIsNone(model.get_item_link(idx, "submenu"))
            trick_sec = model.get_item_link(1, "section")
            snooze_sec = model.get_item_link(3, "section")
            app_sec = model.get_item_link(4, "section")
            assert trick_sec is not None and snooze_sec is not None and app_sec is not None
            self.assertEqual(trick_sec.get_n_items(), 6)  # Big Stretch, Sleepy Yawn, Zoomies!, ...
            self.assertEqual(snooze_sec.get_n_items(), 4)  # 15m, 30m, 60m, Custom...
            self.assertEqual(app_sec.get_n_items(), 2)  # Reload Config, Quit
        finally:
            overlay.close()

    def test_multimonitor_work_area_rejection_and_clamping(self) -> None:
        """Disjoint second-monitor work areas must be rejected; spanning ones clamped to monitor."""
        overlay = Gtk4LayerOverlay()
        primary_rect = Rect(0.0, 0.0, 1920.0, 1080.0)

        with mock.patch.object(overlay, "_get_monitor_geometry", return_value=(primary_rect, 1.0)):
            # Apply valid primary-monitor work area (44px bottom panel).
            overlay.set_work_area(Rect(0.0, 0.0, 1920.0, 1036.0))
            geom = overlay.get_screen_geometry()
            self.assertEqual(geom.screen, primary_rect)
            self.assertEqual(geom.work_area, Rect(0.0, 0.0, 1920.0, 1036.0))

            # Disjoint work area from a second monitor to the right must be ignored,
            # preserving the primary monitor's valid work area.
            overlay.set_work_area(Rect(1920.0, 0.0, 2560.0, 1396.0))
            geom = overlay.get_screen_geometry()
            self.assertEqual(geom.work_area, Rect(0.0, 0.0, 1920.0, 1036.0))

            # Combined spanning work area across both monitors must be clamped to primary_rect.
            overlay.set_work_area(Rect(0.0, 0.0, 4480.0, 1040.0))
            geom = overlay.get_screen_geometry()
            self.assertEqual(geom.work_area, Rect(0.0, 0.0, 1920.0, 1040.0))

            # If no prior valid override exists and a disjoint rect arrives, fall back to screen_rect.
            overlay.set_work_area(None)
            overlay.set_work_area(Rect(1920.0, 0.0, 2560.0, 1396.0))
            geom = overlay.get_screen_geometry()
            self.assertEqual(geom.work_area, primary_rect)

    def test_multimonitor_work_area_reclamped_when_monitor_changes(self) -> None:
        """Even if a stored work_area came from monitor 1, moving to monitor 2 falls back cleanly."""
        overlay = Gtk4LayerOverlay()
        mon1 = Rect(0.0, 0.0, 1920.0, 1080.0)
        mon2 = Rect(1920.0, 0.0, 2560.0, 1440.0)

        with mock.patch.object(overlay, "_get_monitor_geometry", return_value=(mon1, 1.0)):
            overlay.set_work_area(Rect(0.0, 0.0, 1920.0, 1036.0))

        with mock.patch.object(overlay, "_get_monitor_geometry", return_value=(mon2, 1.0)):
            geom = overlay.get_screen_geometry()
            self.assertEqual(geom.screen, mon2)
            self.assertEqual(geom.work_area, mon2)

    def test_dirty_rect_bounds_and_full_clear_fallbacks(self) -> None:
        """Dirty-rect clip clears union(prev, curr) + particles + pad, and full-clears on resize/hide."""
        overlay = Gtk4LayerOverlay()

        # Verify bounds calculation includes sprite + particles + 32px pad, clamped to surface.
        frame1 = RenderFrame(
            visible=True,
            clip_name="idle_sit",
            frame_index=0,
            x=100.0,
            y=200.0,
            width=128.0,
            height=128.0,
            facing=Facing.RIGHT,
            particles=(Particle(kind=ParticleKind.HEART, x=150.0, y=160.0, alpha=1.0, scale=1.0),),
            state=PetState.REACT_HAPPY,
        )
        bounds1 = overlay._compute_frame_bounds(frame1, 800, 600)
        self.assertIsNotNone(bounds1)
        assert bounds1 is not None
        bx, by, bw, bh = bounds1
        # Particle at y=160 with radius 20 -> min_y=140 -> padded by 32 -> 108
        self.assertEqual(bx, 100 - 32)
        self.assertEqual(by, 140 - 32)
        self.assertEqual(bx + bw, 228 + 32)
        self.assertEqual(by + bh, 328 + 32)

        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 800, 600)
        cr = cairo.Context(surface)

        # Paint a canary pixel far outside Manu's region at (750, 550)
        def paint_canary() -> None:
            cr.save()
            cr.set_operator(cairo.OPERATOR_SOURCE)
            cr.set_source_rgba(1.0, 0.0, 0.0, 1.0)
            cr.rectangle(740, 540, 20, 20)
            cr.fill()
            cr.restore()

        def read_alpha(px: int, py: int) -> int:
            surface.flush()
            stride = surface.get_stride()
            data = surface.get_data()
            return data[py * stride + px * 4 + 3]

        # 1) First draw must do a full clear (canary wiped).
        paint_canary()
        self.assertEqual(read_alpha(750, 550), 255)
        overlay._current_frame = frame1
        overlay._on_draw(None, cr, 800, 600)  # type: ignore[arg-type]
        self.assertTrue(overlay._last_clear_was_full)
        self.assertEqual(read_alpha(750, 550), 0)

        # 2) Incremental move must clip clear to union(prev, curr), leaving far canary intact
        # while clearing a stale pixel inside the previous sprite bounds.
        paint_canary()
        cr.save()
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0.0, 1.0, 0.0, 1.0)
        cr.rectangle(110, 210, 10, 10)  # inside frame1
        cr.fill()
        cr.restore()
        self.assertEqual(read_alpha(115, 215), 255)

        frame2 = RenderFrame(
            visible=True,
            clip_name="walk",
            frame_index=1,
            x=260.0,
            y=200.0,
            width=128.0,
            height=128.0,
            facing=Facing.RIGHT,
            state=PetState.WALKING,
        )
        overlay._current_frame = frame2
        overlay._on_draw(None, cr, 800, 600)  # type: ignore[arg-type]
        self.assertFalse(overlay._last_clear_was_full)
        self.assertIsNotNone(overlay._last_dirty_rect)
        # Old sprite pixel cleared (no visual trails!)
        self.assertEqual(read_alpha(115, 215), 0)
        # Far canary pixel untouched (proving clear was clipped to dirty rect!)
        self.assertEqual(read_alpha(750, 550), 255)

        # 3) Surface resize must fall back to full clear.
        overlay._on_draw(None, cr, 790, 590)  # type: ignore[arg-type]
        self.assertTrue(overlay._last_clear_was_full)

        # 4) Hiding (visible=False) must fall back to full clear and reset drawn rect.
        hidden = RenderFrame(
            visible=False,
            clip_name="idle_sit",
            frame_index=0,
            x=260.0,
            y=200.0,
            width=128.0,
            height=128.0,
            facing=Facing.RIGHT,
            state=PetState.SNOOZING,
        )
        overlay._current_frame = hidden
        overlay._on_draw(None, cr, 790, 590)  # type: ignore[arg-type]
        self.assertTrue(overlay._last_clear_was_full)
        self.assertIsNone(overlay._last_drawn_rect)

        # 5) Becoming visible again after hidden must also start with a full clear.
        overlay._current_frame = frame2
        overlay._on_draw(None, cr, 790, 590)  # type: ignore[arg-type]
        self.assertTrue(overlay._last_clear_was_full)

    def test_custom_snooze_dialog_public_api_and_keys(self) -> None:
        """show_custom_snooze_dialog() is public and closes cleanly on close/destroy."""
        self.assertTrue(callable(getattr(Gtk4LayerOverlay, "show_custom_snooze_dialog", None)))
        if Gdk.Display.get_default() is None:
            self.skipTest("No display available for GTK4 window creation")

        snoozed: list[int] = []
        overlay = Gtk4LayerOverlay()
        overlay.set_on_menu_action(
            lambda act: snoozed.append(int(act.value)) if act.kind == MenuActionKind.SNOOZE else None
        )
        try:
            overlay.show_custom_snooze_dialog()
            dialog = overlay._custom_snooze_dialog
            self.assertIsNotNone(dialog)
            assert dialog is not None
            # Verify spin button activate (Enter) triggers snooze callback cleanly.
            box = dialog.get_child()
            self.assertIsInstance(box, Gtk.Box)
            assert isinstance(box, Gtk.Box)
            child = box.get_first_child()
            spin = None
            while child is not None:
                if isinstance(child, Gtk.SpinButton):
                    spin = child
                    break
                child = child.get_next_sibling()
            self.assertIsNotNone(spin)
            assert spin is not None
            spin.set_value(25)
            spin.emit("activate")
            self.assertEqual(snoozed, [25])

            # Re-open dialog and verify Escape key closes without calling on_snooze.
            overlay.show_custom_snooze_dialog()
            dialog2 = overlay._custom_snooze_dialog
            self.assertIsNotNone(dialog2)
            assert dialog2 is not None
            controllers = dialog2.observe_controllers()
            key_ctrl = None
            for i in range(controllers.get_n_items()):
                ctrl = controllers.get_item(i)
                if isinstance(ctrl, Gtk.EventControllerKey):
                    key_ctrl = ctrl
                    break
            self.assertIsNotNone(key_ctrl)
            assert key_ctrl is not None
            handled = key_ctrl.emit("key-pressed", Gdk.KEY_Escape, 9, Gdk.ModifierType(0))
            self.assertTrue(handled)
            self.assertEqual(snoozed, [25])
        finally:
            overlay.close()


if __name__ == "__main__":
    unittest.main()
