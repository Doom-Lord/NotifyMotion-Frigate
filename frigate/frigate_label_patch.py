"""NotifyMotion: readable labels on Frigate's boxes (debug view, the DVR picture, bbox snapshots).

Frigate writes the "person: 87% ..." label in black on the label's colour, which is unreadable on dark colours
(people are blue). Run at container start (docker-compose entrypoint) before Frigate: picks white text on dark
colours, black on light ones, and a slightly larger font. If Frigate's code changed (an update), it changes
nothing and says so; Frigate starts normally either way."""
import sys

PATH = "/opt/frigate/frigate/util/image.py"
OLD_TEXT = """        fontScale=font_scale,
        color=(0, 0, 0),
        thickness=2,
    )"""
NEW_TEXT = """        fontScale=font_scale,
        color=(0, 0, 0)
        if 0.114 * color[0] + 0.587 * color[1] + 0.299 * color[2] > 150
        else (255, 255, 255),  # NotifyMotion: readable label text
        thickness=2,
    )"""
OLD_SCALE = "    cv2.rectangle(frame, (x_min, y_min), (x_max, y_max), color, thickness)\n    font_scale = 0.5\n"
NEW_SCALE = "    cv2.rectangle(frame, (x_min, y_min), (x_max, y_max), color, thickness)\n    font_scale = 0.6\n"

try:
    src = open(PATH).read()
except OSError as e:
    print(f"notifymotion label patch: {e}", file=sys.stderr)
    sys.exit(0)
if "NotifyMotion: readable label text" in src:
    print("notifymotion label patch: already applied")
    sys.exit(0)
start = src.find("def draw_box_with_label(")
end = src.find("\ndef ", start + 10)
body = src[start:end] if start >= 0 else ""
if body.count(OLD_TEXT) != 1 or body.count(OLD_SCALE) != 1:
    print("notifymotion label patch: Frigate's drawing code changed; not patched", file=sys.stderr)
    sys.exit(0)
body = body.replace(OLD_TEXT, NEW_TEXT).replace(OLD_SCALE, NEW_SCALE)
compile(src[:start] + body + src[end:], PATH, "exec")   # never leave Frigate with broken code
open(PATH, "w").write(src[:start] + body + src[end:])
print("notifymotion label patch: applied")
