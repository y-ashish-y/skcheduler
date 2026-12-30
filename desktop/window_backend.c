// GNOME's Wayland compositor does not implement xdg-decoration, so the UI
// toolkit's Wayland windows open without a titlebar (no minimize, maximize or
// close controls). When an X server/XWayland is available, prefer the X11
// backend so the window manager supplies native window decorations.
#include <stdlib.h>

int skcheduler_prefer_x11_window(void) {
    const char *display = getenv("DISPLAY");
    const char *wayland = getenv("WAYLAND_DISPLAY");
    if (display && display[0] && wayland && wayland[0]) {
        unsetenv("WAYLAND_DISPLAY");
        return 1;
    }
    return 0;
}
