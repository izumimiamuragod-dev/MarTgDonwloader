import os
from pathlib import Path
import webview

from storage import BUNDLE_DIR
from tdl_backend import Api

UI_INDEX = BUNDLE_DIR / "ui" / "index.html"


def main() -> None:
    webview.settings["DRAG_REGION_DIRECT_TARGET_ONLY"] = True
    api = Api()

    win_w, win_h = 1080, 720
    pos_x, pos_y = None, None
    try:
        screens = webview.screens
        if screens:
            scr = screens[0]
            win_w = min(win_w, max(860, scr.width - 80))
            win_h = min(win_h, max(580, scr.height - 80))
            pos_x = max(0, (scr.width - win_w) // 2)
            pos_y = max(0, (scr.height - win_h) // 2)
    except Exception:
        pass

    window = webview.create_window(
        title="MarTgDonwloader",
        url=str(UI_INDEX),
        js_api=api,
        width=win_w,
        height=win_h,
        x=pos_x,
        y=pos_y,
        min_size=(860, 580),
        frameless=True,
        easy_drag=False,
        background_color="#06070A",
    )
    api.attach_window(window)
    window.events.closed += api.shutdown
    try:
        webview.start(debug=False)
    finally:
        api.shutdown()
        os._exit(0)


if __name__ == "__main__":
    main()
