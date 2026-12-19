"""YOLOv9-s IR (640, baked anchor grid) -> 320 IR: rebuild the anchor and stride constants for the new size,
reshape the input, save; then compare detections of both on test photos."""
import sys
import time

import cv2
import numpy as np
import openvino as ov
import openvino.runtime.opset13 as ops

core = ov.Core()
SRC = "/config/model_cache/yolov9/yolov9-s-640.xml"
DST = "/config/model_cache/yolov9/yolov9-s-320.xml"


def grid(size):
    xs, ss = [], []
    for s in (8, 16, 32):
        n = size // s
        yy, xx = np.meshgrid(np.arange(n), np.arange(n), indexing="ij")
        xs.append(np.stack([xx.reshape(-1) + 0.5, yy.reshape(-1) + 0.5]))
        ss.append(np.full(n * n, s))
    return np.concatenate(xs, 1)[None].astype(np.float32), np.concatenate(ss)[None, None].astype(np.float32)


def convert(size):
    m = core.read_model(SRC)
    anchors, strides = grid(size)
    a640, s640 = grid(640)
    done = 0
    for op in m.get_ordered_ops():
        if op.get_type_name() != "Constant":
            continue
        shp = list(op.get_output_shape(0))
        if shp == [1, 2, 8400]:
            assert np.allclose(op.get_data().astype(np.float32), a640), "anchor layout differs"
            new = anchors
        elif shp == [1, 1, 8400]:
            assert np.allclose(op.get_data().astype(np.float32), s640), "stride layout differs"
            new = strides
        else:
            continue
        # the constant feeds a Convert (f16 -> f32): replace the Convert's output with an f32 constant
        conv = next(iter(op.output(0).get_target_inputs())).get_node()
        c = ops.constant(new)
        for t in list(conv.output(0).get_target_inputs()):
            t.replace_source_output(c.output(0))
        done += 1
    assert done == 2, f"replaced {done} constants"
    m.get_parameters()[0].set_partial_shape(ov.PartialShape([1, size, size, 3]))
    m.validate_nodes_and_infer_types()
    return m


def letterbox(img, size):
    h, w = img.shape[:2]
    s = size / max(h, w)
    nw, nh = round(w * s), round(h * s)
    out = np.full((size, size, 3), 114, np.uint8)
    top, left = (size - nh) // 2, (size - nw) // 2
    out[top:top + nh, left:left + nw] = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_AREA)
    return out[None], s, left, top


def detect(cm, img, size):
    x, s, left, top = letterbox(img, size)
    req = cm.create_infer_request()
    p = req.infer({0: x})[cm.outputs[0]][0].T          # (N, 84)
    scores = p[:, 4:].max(1)
    keep = scores > 0.4
    p, scores = p[keep], scores[keep]
    cls = p[:, 4:].argmax(1)
    boxes = p[:, :4].copy()
    xywh = np.stack([boxes[:, 0] - boxes[:, 2] / 2, boxes[:, 1] - boxes[:, 3] / 2, boxes[:, 2], boxes[:, 3]], 1)
    idx = cv2.dnn.NMSBoxes(xywh.tolist(), scores.tolist(), 0.4, 0.4)
    res = []
    for i in np.array(idx).reshape(-1):
        bx = (xywh[i] - [left, top, 0, 0]) / s
        res.append((int(cls[i]), float(scores[i]), [round(float(v)) for v in bx]))
    return sorted(res, key=lambda r: -r[1])


m320 = convert(320)
ov.save_model(m320, DST, compress_to_fp16=True)
print("saved", DST, [(i.get_partial_shape(), i.get_element_type()) for i in m320.inputs],
      [o.get_partial_shape() for o in m320.outputs])

cm640 = core.compile_model(SRC, "GPU")
cm320 = core.compile_model(DST, "GPU")
names = {0: "person", 2: "car", 14: "bird"}
for path in sys.argv[1:]:
    img = cv2.imread(path)
    print("==", path.rsplit("/", 1)[-1], img.shape[1], "x", img.shape[0])
    for label, cm, size in (("640", cm640, 640), ("320", cm320, 320)):
        d = detect(cm, img, size)
        print(" ", label, [(names.get(c, c), round(sc, 2), b) for c, sc, b in d[:8]])

x = np.random.randint(0, 255, (1, 320, 320, 3), np.uint8)
req = cm320.create_infer_request()
for _ in range(3):
    req.infer({0: x})
t = time.perf_counter()
for _ in range(40):
    req.infer({0: x})
print("320 on GPU: %.1f ms" % ((time.perf_counter() - t) / 40 * 1000))
