"""Record the README walkthrough: a late train -> Follow one train -> its trace.

    pip install playwright && playwright install chromium
    python scripts/record-demo.py "PYO 274" "Stopped 51 min at Rovaniemi"

Argument 1: a train that is in the *Trains that arrived 5+ minutes late* table right now.
Argument 2 (optional): text of the span to open in the raw trace; default: the first stop.
Needs the stack running on localhost:3000 (anonymous access on, as in docker-compose.yml).
Writes a .webm into ./demo-video and prints its path and the timestamps of each step.

To the files in docs/ (ffmpeg; cut times from the printed marks):
    ffmpeg -ss 7 -i in.webm -c:v libx264 -crf 26 -pix_fmt yuv420p -movflags +faststart -an docs/video/follow-one-train.mp4
    ffmpeg -ss A -to B -i in.webm -vf "fps=6,scale=800:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=64:stats_mode=diff[p];[b][p]paletteuse=dither=none:diff_mode=rectangle" docs/img/NAME.gif
"""
import sys
import time

from playwright.sync_api import sync_playwright

GRAFANA = "http://localhost:3000"
W, H = 1440, 900
TRAIN = sys.argv[1] if len(sys.argv) > 1 else "PYO 274"
SPAN = sys.argv[2] if len(sys.argv) > 2 else "Stopped "

# Headless video has no mouse pointer: draw one. Also collapse Grafana's side menu.
INIT_JS = """
window.addEventListener('DOMContentLoaded', () => {
  const c = document.createElement('div');
  c.style.cssText = 'position:fixed;left:0;top:0;width:22px;height:22px;z-index:2147483647;' +
    'pointer-events:none;transform:translate(-3px,-2px);transition:transform .08s';
  c.innerHTML = '<svg width="22" height="22" viewBox="0 0 24 24"><path d="M3 2l7 19 2.5-7.5L20 11z" ' +
    'fill="white" stroke="black" stroke-width="1.5" stroke-linejoin="round"/></svg>';
  document.documentElement.appendChild(c);
  document.addEventListener('mousemove', e => { c.style.left = e.clientX + 'px'; c.style.top = e.clientY + 'px'; }, true);
  document.addEventListener('mousedown', () => c.style.transform = 'translate(-3px,-2px) scale(.8)', true);
  document.addEventListener('mouseup', () => c.style.transform = 'translate(-3px,-2px)', true);
});
try { localStorage.setItem('grafana.navigation.docked', 'false'); } catch (e) {}
"""

# Smoothly scroll the dashboard so that `el` ends up `top` px from the top of the window.
# (Mouse-wheel scrolling would scroll whichever table or log panel is under the pointer.)
SCROLL_JS = """(el, [top, ms]) => new Promise(done => {
  let sc = el.parentElement;
  while (sc && !(sc.scrollHeight > sc.clientHeight + 5 && /(auto|scroll)/.test(getComputedStyle(sc).overflowY)))
    sc = sc.parentElement;
  sc = sc || document.scrollingElement;
  const start = sc.scrollTop, delta = el.getBoundingClientRect().top - top, t0 = performance.now();
  const ease = t => t < .5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2;
  (function step(now) {
    const t = Math.min(1, (now - t0) / ms);
    sc.scrollTop = start + delta * ease(t);
    t < 1 ? requestAnimationFrame(step) : done();
  })(t0);
})"""


def header(pg, title):
    return pg.locator(f'[data-testid^="data-testid Panel header {title}"]')


def panel(pg, title):
    return pg.locator(".react-grid-item").filter(has=header(pg, title))


def scroll_to(pg, loc, top, ms=1500):
    loc.evaluate(SCROLL_JS, [top, ms])
    pg.wait_for_timeout(300)


def center(loc):
    b = loc.bounding_box()
    return b["x"] + b["width"] / 2, b["y"] + b["height"] / 2


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": W, "height": H},
                                  record_video_dir="demo-video", record_video_size={"width": W, "height": H})
        ctx.add_init_script(INIT_JS)
        pg = ctx.new_page()
        t0 = time.time()

        def mark(name):
            print(f"{time.time() - t0:6.1f}s  {name}", flush=True)

        def move(x, y, steps=25):
            pg.mouse.move(x, y, steps=steps)

        # 1. Main dashboard -> late trains table -> Follow this train
        pg.goto(f"{GRAFANA}/d/trainspotting?orgId=1&from=now-6h&to=now")
        pg.wait_for_timeout(9000)
        mark("main dashboard loaded")
        move(W * 0.3, H * 0.55)
        pg.wait_for_timeout(1500)
        scroll_to(pg, header(pg, "Trains that arrived 5+ minutes late"), 140, 2500)
        pg.wait_for_timeout(1500)
        cell = panel(pg, "Trains that arrived 5+ minutes late").get_by_role("gridcell").filter(has_text=TRAIN).first
        x, y = center(cell)
        move(x, y, 35)
        pg.wait_for_timeout(700)
        pg.mouse.click(x, y)
        pg.wait_for_timeout(1800)
        x, y = center(pg.get_by_text("Follow this train").first)
        move(x, y, 20)
        pg.wait_for_timeout(900)
        mark("click Follow this train")
        pg.mouse.click(x, y)
        pg.wait_for_url("**/trainspotting-journey**")
        pg.wait_for_timeout(7000)

        # 2. Follow one train: numbers, delay chart, map, table
        mark("follow one train loaded")
        move(W * 0.5, H * 0.6, 20)
        pg.wait_for_timeout(1500)
        bar = header(pg, "How late, station after station")
        scroll_to(pg, bar, 180)
        pg.wait_for_timeout(800)
        bb = bar.bounding_box()
        for f in (0.15, 0.35, 0.55, 0.75, 0.9):
            move(bb["x"] + bb["width"] * f, bb["y"] + bb["height"] * 0.6, 20)
            pg.wait_for_timeout(900)
        mark("map and table")
        route = header(pg, "The route so far")
        scroll_to(pg, route, 120)
        pg.wait_for_timeout(2500)
        bb = route.bounding_box()
        move(bb["x"] + bb["width"] * 0.5, bb["y"] + 300)
        pg.wait_for_timeout(1500)
        bb = header(pg, "Station by station").bounding_box()
        move(bb["x"] + bb["width"] * 0.4, bb["y"] + 250)
        pg.wait_for_timeout(2500)

        # 3. Announcements, raw trace, one span opened
        mark("logs and trace")
        scroll_to(pg, header(pg, "What the stations"), 110)
        pg.wait_for_timeout(2500)
        scroll_to(pg, header(pg, "The raw trace"), 110)
        pg.wait_for_timeout(2000)
        x, y = center(panel(pg, "The raw trace").get_by_text(SPAN).first)
        move(x, y, 30)
        pg.wait_for_timeout(700)
        pg.mouse.click(x, y)
        pg.wait_for_timeout(2700)
        for _ in range(8):
            pg.mouse.wheel(0, 20)
            pg.wait_for_timeout(60)
        pg.wait_for_timeout(4000)
        mark("end")

        video = pg.video.path()
        ctx.close()
        browser.close()
        print(video)


if __name__ == "__main__":
    main()
