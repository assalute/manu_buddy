// Ephemeral KWin 6 JavaScript bridge for Manu Desktop Buddy.
// Loaded dynamically via org.kde.KWin /Scripting loadScript(..., "manu_buddy_bridge")
// and unloaded cleanly on shutdown.

var trackedWindow = null;
var GEOMETRY_THROTTLE_MS = 33;
var lastEmittedKey = null;
var lastGeometryEmitMs = 0;

function resolveAppClass(win) {
    if (!win) {
        return "";
    }
    var resourceClass = String(win.resourceClass || "").trim();
    if (resourceClass) {
        return resourceClass;
    }
    var resourceName = String(win.resourceName || "").trim();
    if (resourceName) {
        return resourceName;
    }
    var desktopFileName = String(win.desktopFileName || "").trim();
    if (desktopFileName) {
        return desktopFileName;
    }
    return "";
}

function formatWorkAreaKey(workArea) {
    if (!workArea) {
        return "null";
    }
    return [
        Math.round(workArea.x),
        Math.round(workArea.y),
        Math.round(workArea.width),
        Math.round(workArea.height)
    ].join(",");
}

function formatWindowsKey(windows) {
    if (!windows || !windows.length) {
        return "";
    }
    var parts = [];
    for (var i = 0; i < windows.length; i++) {
        var w = windows[i];
        parts.push([
            w.window_id,
            Math.round(w.x),
            Math.round(w.y),
            Math.round(w.width),
            Math.round(w.height),
            w.is_fullscreen ? 1 : 0,
            w.is_maximized ? 1 : 0
        ].join(","));
    }
    return parts.join(";");
}

function buildStateKey(payload) {
    var waKey = formatWorkAreaKey(payload.work_area);
    var winsKey = formatWindowsKey(payload.windows);
    if (!payload.has_window) {
        return "none|" + waKey + "|" + winsKey;
    }
    return [
        "win",
        payload.window_id,
        Math.round(payload.x),
        Math.round(payload.y),
        Math.round(payload.width),
        Math.round(payload.height),
        payload.is_fullscreen ? 1 : 0,
        payload.is_minimized ? 1 : 0,
        payload.is_normal ? 1 : 0,
        waKey,
        winsKey
    ].join("|");
}

function getWorkArea(win) {
    try {
        var area = null;
        if (win) {
            area = workspace.clientArea(KWin.MaximizeArea, win);
        } else if (workspace.activeScreen !== undefined && workspace.currentDesktop !== undefined) {
            area = workspace.clientArea(KWin.MaximizeArea, workspace.activeScreen, workspace.currentDesktop);
        } else {
            area = workspace.clientArea(KWin.MaximizeArea, workspace.activeScreen, 1);
        }
        if (area && area.width > 0 && area.height > 0) {
            return {
                x: Number(area.x) || 0,
                y: Number(area.y) || 0,
                width: Number(area.width) || 0,
                height: Number(area.height) || 0
            };
        }
    } catch (e) {
        // Fallback if clientArea is momentarily unavailable
    }
    return null;
}

function isWindowMaximized(win, workArea) {
    if (!win || win.fullScreen || win.minimized || win.hidden) {
        return false;
    }
    if (win.maximizeMode !== undefined && Number(win.maximizeMode) === 3) {
        return true;
    }
    if (!workArea || !win.frameGeometry) {
        return false;
    }
    var g = win.frameGeometry;
    return (
        Math.abs(g.x - workArea.x) <= 2 &&
        Math.abs(g.y - workArea.y) <= 2 &&
        Math.abs(g.width - workArea.width) <= 2 &&
        Math.abs(g.height - workArea.height) <= 2
    );
}

function isOnCurrentDesktop(win) {
    try {
        if (win.onAllDesktops) {
            return true;
        }
        if (workspace.currentDesktop !== undefined && win.desktops && typeof win.desktops.indexOf === "function") {
            return win.desktops.indexOf(workspace.currentDesktop) !== -1;
        }
    } catch (e) {
        // Fallback when desktop metadata is unavailable
    }
    return true;
}

function collectVisibleWindows(workArea, activeWin, promoteActive) {
    var entries = [];
    try {
        var stack = workspace.stackingOrder;
        if (!stack || !stack.length) {
            return [];
        }
        // stackingOrder is bottom-to-top; iterate in reverse for front-to-back Z-order
        for (var i = stack.length - 1; i >= 0 && entries.length < 64; i--) {
            var w = stack[i];
            if (!w || w.deleted || w.minimized || w.hidden || w.specialWindow) {
                continue;
            }
            if (!w.normalWindow && !w.fullScreen) {
                continue;
            }
            if (w.skipTaskbar && !w.fullScreen) {
                continue;
            }
            if (w.opacity !== undefined && Number(w.opacity) <= 0) {
                continue;
            }
            // Exclude Notification/Popup/OSD/Overlay layers (>= 5), EXCEPT fullscreen windows
            // (KWin 6 places active fullscreen windows on ActiveLayer = 6).
            var layer = w.layer !== undefined ? Number(w.layer) : 2;
            if (layer >= 5 && !w.fullScreen) {
                continue;
            }
            if (!isOnCurrentDesktop(w)) {
                continue;
            }
            var g = w.frameGeometry;
            if (!g || g.width <= 0 || g.height <= 0) {
                continue;
            }
            var wa = getWorkArea(w) || workArea;
            var idVal = w.internalId !== undefined ? String(w.internalId) : String(w.windowId || "");
            entries.push({
                layer: layer,
                data: {
                    window_id: idVal,
                    app_class: resolveAppClass(w),
                    pid: Number(w.pid) || 0,
                    x: Number(g.x) || 0,
                    y: Number(g.y) || 0,
                    width: Number(g.width) || 0,
                    height: Number(g.height) || 0,
                    is_fullscreen: Boolean(w.fullScreen),
                    is_maximized: isWindowMaximized(w, wa),
                    is_minimized: false,
                    is_normal: true
                }
            });
        }
        // In KWin 6, windowActivated often fires before stackingOrder is updated.
        // Promote the newly activated window ahead of same/lower-layer windows immediately
        // (preserving higher-layer keepAbove windows) until stackingOrderChanged confirms.
        if (promoteActive && activeWin && !activeWin.deleted && !activeWin.minimized && !activeWin.hidden) {
            var activeId = activeWin.internalId !== undefined ? String(activeWin.internalId) : String(activeWin.windowId || "");
            var activeIdx = -1;
            for (var j = 0; j < entries.length; j++) {
                if (entries[j].data.window_id === activeId) {
                    activeIdx = j;
                    break;
                }
            }
            if (activeIdx > 0) {
                var activeEntry = entries[activeIdx];
                var insertAt = activeIdx;
                for (var k = 0; k < activeIdx; k++) {
                    if (entries[k].layer <= activeEntry.layer) {
                        insertAt = k;
                        break;
                    }
                }
                if (insertAt < activeIdx) {
                    entries.splice(activeIdx, 1);
                    entries.splice(insertAt, 0, activeEntry);
                }
            }
        }
    } catch (e) {
        // Never abort emission on transient KWin stackingOrder changes
    }
    var result = [];
    for (var m = 0; m < entries.length; m++) {
        result.push(entries[m].data);
    }
    return result;
}

function emitWindowState(win, forceImmediate, promoteActive) {
    try {
        var now = Date.now();
        if (!forceImmediate && (now - lastGeometryEmitMs) < GEOMETRY_THROTTLE_MS) {
            return;
        }

        var workArea = getWorkArea(win);
        var visibleWindows = collectVisibleWindows(workArea, win, Boolean(promoteActive));
        var payload;
        if (!win) {
            payload = {
                has_window: false,
                work_area: workArea,
                windows: visibleWindows
            };
        } else {
            var g = win.frameGeometry || { x: 0, y: 0, width: 0, height: 0 };
            var idVal = win.internalId !== undefined ? String(win.internalId) : String(win.windowId || "");
            payload = {
                has_window: true,
                window_id: idVal,
                title: String(win.caption || ""),
                app_class: resolveAppClass(win),
                pid: Number(win.pid) || 0,
                x: Number(g.x) || 0,
                y: Number(g.y) || 0,
                width: Number(g.width) || 0,
                height: Number(g.height) || 0,
                is_fullscreen: Boolean(win.fullScreen),
                is_maximized: isWindowMaximized(win, workArea),
                is_minimized: Boolean(win.minimized || win.hidden),
                is_normal: Boolean(win.normalWindow),
                work_area: workArea,
                windows: visibleWindows
            };
        }

        var stateKey = buildStateKey(payload);
        if (stateKey === lastEmittedKey) {
            return;
        }

        lastEmittedKey = stateKey;
        lastGeometryEmitMs = now;

        callDBus(
            "dev.manubuddy.Bridge",
            "/WindowTracker",
            "dev.manubuddy.WindowTracker",
            "OnWindowChanged",
            JSON.stringify(payload)
        );
    } catch (e) {
        // Never abort the KWin script on transient window teardown errors
    }
}

function onGeometryChanged() {
    if (trackedWindow) {
        emitWindowState(trackedWindow, false);
    }
}

function onInteractiveMoveResizeFinished() {
    if (trackedWindow) {
        emitWindowState(trackedWindow, true);
    }
}

function onFullScreenChanged() {
    if (trackedWindow) {
        emitWindowState(trackedWindow, true);
    }
}

function onMinimizedChanged() {
    if (trackedWindow) {
        emitWindowState(trackedWindow, true);
    }
}

function onWindowClosed() {
    unbindWindow();
    emitWindowState(workspace.activeWindow || null, true);
}

function onWindowStateChangedImmediate() {
    emitWindowState(workspace.activeWindow || trackedWindow || null, true, false);
}

var watchedWindows = [];

function watchWindow(win) {
    if (!win || win.deleted || win.specialWindow) {
        return;
    }
    if (watchedWindows.indexOf(win) !== -1) {
        return;
    }
    watchedWindows.push(win);
    try {
        if (win.stackingOrderChanged) {
            win.stackingOrderChanged.connect(onWindowStateChangedImmediate);
        }
        if (win.minimizedChanged) {
            win.minimizedChanged.connect(onWindowStateChangedImmediate);
        }
        if (win.hiddenChanged) {
            win.hiddenChanged.connect(onWindowStateChangedImmediate);
        }
        if (win.hiddenByShowDesktopChanged) {
            win.hiddenByShowDesktopChanged.connect(onWindowStateChangedImmediate);
        }
        if (win.desktopsChanged) {
            win.desktopsChanged.connect(onWindowStateChangedImmediate);
        }
    } catch (e) {
        // Ignore connection failures for special/transient surfaces
    }
}

function unwatchWindow(win) {
    if (!win) {
        return;
    }
    var idx = watchedWindows.indexOf(win);
    if (idx !== -1) {
        watchedWindows.splice(idx, 1);
    }
    try {
        if (win.stackingOrderChanged) {
            win.stackingOrderChanged.disconnect(onWindowStateChangedImmediate);
        }
        if (win.minimizedChanged) {
            win.minimizedChanged.disconnect(onWindowStateChangedImmediate);
        }
        if (win.hiddenChanged) {
            win.hiddenChanged.disconnect(onWindowStateChangedImmediate);
        }
        if (win.hiddenByShowDesktopChanged) {
            win.hiddenByShowDesktopChanged.disconnect(onWindowStateChangedImmediate);
        }
        if (win.desktopsChanged) {
            win.desktopsChanged.disconnect(onWindowStateChangedImmediate);
        }
    } catch (e) {
        // Window object may already be destroyed
    }
}

function unbindWindow() {
    if (!trackedWindow) {
        return;
    }
    try {
        if (trackedWindow.frameGeometryChanged) {
            trackedWindow.frameGeometryChanged.disconnect(onGeometryChanged);
        }
        if (trackedWindow.interactiveMoveResizeFinished) {
            trackedWindow.interactiveMoveResizeFinished.disconnect(onInteractiveMoveResizeFinished);
        }
        if (trackedWindow.fullScreenChanged) {
            trackedWindow.fullScreenChanged.disconnect(onFullScreenChanged);
        }
        if (trackedWindow.minimizedChanged) {
            trackedWindow.minimizedChanged.disconnect(onMinimizedChanged);
        }
        if (trackedWindow.maximizedChanged) {
            trackedWindow.maximizedChanged.disconnect(onWindowStateChangedImmediate);
        }
        if (trackedWindow.tileChanged) {
            trackedWindow.tileChanged.disconnect(onWindowStateChangedImmediate);
        }
        if (trackedWindow.quickTileModeChanged) {
            trackedWindow.quickTileModeChanged.disconnect(onWindowStateChangedImmediate);
        }
        if (trackedWindow.closed) {
            trackedWindow.closed.disconnect(onWindowClosed);
        }
    } catch (e) {
        // Window object may already be destroyed
    }
    trackedWindow = null;
}

function bindWindow(win, promoteActive) {
    if (win) {
        watchWindow(win);
    }
    if (win === trackedWindow) {
        emitWindowState(trackedWindow, true, Boolean(promoteActive));
        return;
    }
    unbindWindow();
    trackedWindow = win || null;
    if (trackedWindow) {
        try {
            if (trackedWindow.frameGeometryChanged) {
                trackedWindow.frameGeometryChanged.connect(onGeometryChanged);
            }
            if (trackedWindow.interactiveMoveResizeFinished) {
                trackedWindow.interactiveMoveResizeFinished.connect(onInteractiveMoveResizeFinished);
            }
            if (trackedWindow.fullScreenChanged) {
                trackedWindow.fullScreenChanged.connect(onFullScreenChanged);
            }
            if (trackedWindow.minimizedChanged) {
                trackedWindow.minimizedChanged.connect(onMinimizedChanged);
            }
            if (trackedWindow.maximizedChanged) {
                trackedWindow.maximizedChanged.connect(onWindowStateChangedImmediate);
            }
            if (trackedWindow.tileChanged) {
                trackedWindow.tileChanged.connect(onWindowStateChangedImmediate);
            }
            if (trackedWindow.quickTileModeChanged) {
                trackedWindow.quickTileModeChanged.connect(onWindowStateChangedImmediate);
            }
            if (trackedWindow.closed) {
                trackedWindow.closed.connect(onWindowClosed);
            }
        } catch (e) {
            // Ignore connection failures for special/transient surfaces
        }
    }
    emitWindowState(trackedWindow, true, Boolean(promoteActive));
}

if (workspace.windowList) {
    try {
        var existing = workspace.windowList();
        for (var i = 0; i < existing.length; i++) {
            watchWindow(existing[i]);
        }
    } catch (e) {
        // Ignore transient startup list errors
    }
}

workspace.windowActivated.connect(function (win) {
    bindWindow(win, true);
});

if (workspace.screensChanged) {
    workspace.screensChanged.connect(function () {
        emitWindowState(trackedWindow, true, false);
    });
}
if (workspace.windowAdded) {
    workspace.windowAdded.connect(function (win) {
        watchWindow(win);
        emitWindowState(trackedWindow, true, false);
    });
}
if (workspace.windowRemoved) {
    workspace.windowRemoved.connect(function (win) {
        unwatchWindow(win);
        emitWindowState(workspace.activeWindow || trackedWindow || null, true, false);
    });
}
if (workspace.stackingOrderChanged) {
    workspace.stackingOrderChanged.connect(function () {
        emitWindowState(trackedWindow, true, false);
    });
}
if (workspace.currentDesktopChanged) {
    workspace.currentDesktopChanged.connect(function () {
        emitWindowState(trackedWindow, true, false);
    });
}

bindWindow(workspace.activeWindow || null, false);
