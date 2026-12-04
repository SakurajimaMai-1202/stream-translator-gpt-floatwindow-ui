"""Regenerate app/app_icon.ico from app/app_icon.svg (developer tool, not shipped).

Needs Pillow and Playwright with Chromium:
    python app/packaging/render_app_icon.py
"""
import io
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

APP_DIR = Path(__file__).resolve().parent.parent
SIZES = [16, 20, 24, 32, 40, 48, 64, 128, 256]


def main() -> None:
    svg = (APP_DIR / "app_icon.svg").read_text(encoding="utf-8")
    images = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for size in SIZES:
            page = browser.new_page(viewport={"width": size, "height": size})
            sized = svg.replace("<svg ", f'<svg width="{size}" height="{size}" ', 1)
            page.set_content(f'<html><body style="margin:0;background:transparent">{sized}</body></html>')
            png = page.screenshot(omit_background=True)
            images.append(Image.open(io.BytesIO(png)).convert("RGBA"))
            page.close()
        browser.close()
    out = APP_DIR / "app_icon.ico"
    images[-1].save(out, format="ICO", sizes=[(s, s) for s in SIZES], append_images=images[:-1])
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
