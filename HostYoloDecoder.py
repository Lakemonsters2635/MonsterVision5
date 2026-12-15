"""
Host-side YOLO decoding for MonsterVision.

Use this when the blob was made with a plain Ultralytics export (yolo export / blobconverter)
instead of the Luxonis YOLO converter. Those blobs have ONE output of shape [1, 4 + classes, N]
(N = 5376 for a 512x512 input), which DepthAI's YoloDetectionNetwork can't read
("Mask is not defined for output layer with width '5376'").

Here the OAK only runs the network (plain NeuralNetwork node). The Pi then:
  1. decodes boxes + class scores from the output tensor,
  2. runs NMS,
  3. computes X/Y/Z from the aligned depth frame,
and hands back objects that look like dai.SpatialImgDetection, so Detections.py works unchanged.
"""

import cv2
import numpy as np


class _Point3:
    __slots__ = ("x", "y", "z")

    def __init__(self, x=0.0, y=0.0, z=0.0):
        self.x, self.y, self.z = x, y, z


class HostDetection:
    """Same fields Detections.py reads from dai.SpatialImgDetection."""
    __slots__ = ("label", "confidence", "xmin", "ymin", "xmax", "ymax", "spatialCoordinates")

    def __init__(self, label, confidence, xmin, ymin, xmax, ymax):
        self.label = int(label)
        self.confidence = float(confidence)
        self.xmin, self.ymin, self.xmax, self.ymax = xmin, ymin, xmax, ymax
        self.spatialCoordinates = _Point3()


def _num_predictions(w, h, strides=(8, 16, 32)):
    return sum((w // s) * (h // s) for s in strides)


class HostYoloDecoder:

    def __init__(self, inputSize, numClasses, confThreshold=0.5, iouThreshold=0.5,
                 bbFraction=0.2, depthLower=100, depthUpper=5000):
        self.inW, self.inH = inputSize
        self.numClasses = numClasses
        self.conf = confThreshold
        self.iou = iouThreshold
        self.bbFraction = bbFraction
        self.depthLower = depthLower
        self.depthUpper = depthUpper
        self.numPred = _num_predictions(self.inW, self.inH)
        self._checked = False

    # ---------- 1. Decode the raw tensor ----------

    def _tensor(self, nnData):
        out = np.asarray(nnData.getFirstLayerFp16(), dtype=np.float32)
        channels, rem = divmod(out.size, self.numPred)
        if rem != 0:
            raise ValueError(
                f"NN output has {out.size} values, which doesn't fit {self.numPred} predictions "
                f"for a {self.inW}x{self.inH} input. Check input_size in nn.json.")
        if not self._checked:
            self._checked = True
            modelClasses = channels - 4
            if modelClasses != self.numClasses:
                print(f"WARNING: nn.json says {self.numClasses} classes but the blob outputs "
                      f"{modelClasses}. Using {modelClasses}; fix 'classes' and 'labels' in nn.json.")
                self.numClasses = modelClasses
        return out.reshape(channels, self.numPred).T          # (N, 4 + classes)

    def decode(self, nnData):
        pred = self._tensor(nnData)
        scores = pred[:, 4:]
        cls = scores.argmax(axis=1)
        conf = scores[np.arange(len(scores)), cls]

        keep = conf >= self.conf
        if not np.any(keep):
            return []
        boxes, cls, conf = pred[keep, :4], cls[keep], conf[keep]

        # (cx, cy, w, h) in NN-input pixels -> (x, y, w, h) top-left form for NMS
        xywh = boxes.copy()
        xywh[:, 0] -= xywh[:, 2] / 2
        xywh[:, 1] -= xywh[:, 3] / 2

        # Per-class NMS: shift each class far apart so boxes of different classes never suppress each other
        offset = (cls * 4 * max(self.inW, self.inH))[:, None]
        nmsBoxes = xywh.copy()
        nmsBoxes[:, :2] += offset
        idx = cv2.dnn.NMSBoxes(nmsBoxes.tolist(), conf.tolist(), self.conf, self.iou)
        idx = np.array(idx).reshape(-1)

        dets = []
        for i in idx:
            x, y, w, h = xywh[i]
            dets.append(HostDetection(
                cls[i], conf[i],
                float(np.clip(x / self.inW, 0, 1)), float(np.clip(y / self.inH, 0, 1)),
                float(np.clip((x + w) / self.inW, 0, 1)), float(np.clip((y + h) / self.inH, 0, 1))))
        return dets

    # ---------- 2. Spatial coordinates from the depth frame ----------

    def addSpatial(self, dets, depthFrame, ispSize, intrinsics):
        """
        depthFrame: uint16 depth in mm, aligned to the RGB camera (stereo.setDepthAlign(RGB)).
        ispSize:    (width, height) of the RGB ISP frame.
        intrinsics: 3x3 RGB intrinsics for that ISP size.
        Fills det.spatialCoordinates in millimeters, using the same convention as DepthAI
        (X right, Y up, Z forward).
        """
        if depthFrame is None or intrinsics is None:
            return dets

        ispW, ispH = ispSize
        dh, dw = depthFrame.shape[:2]
        fx, fy = intrinsics[0][0], intrinsics[1][1]
        ppx, ppy = intrinsics[0][2], intrinsics[1][2]

        # The 512x512 preview is a center crop of the ISP frame (same mapping as
        # Detections.mapDetectionCoordinatesToFrame): side = ISP height.
        side = min(ispW, ispH)
        offX, offY = (ispW - side) / 2, (ispH - side) / 2

        for d in dets:
            # NN-normalized -> ISP pixels
            x1, x2 = offX + d.xmin * side, offX + d.xmax * side
            y1, y2 = offY + d.ymin * side, offY + d.ymax * side
            cx, cy = (x1 + x2) / 2, (y1 + y2) / 2

            # Inner box (bbFraction of the size) -> depth pixels
            hw, hh = (x2 - x1) * self.bbFraction / 2, (y2 - y1) * self.bbFraction / 2
            dx1 = int(max(0, (cx - hw) * dw / ispW))
            dx2 = int(min(dw, (cx + hw) * dw / ispW) + 1)
            dy1 = int(max(0, (cy - hh) * dh / ispH))
            dy2 = int(min(dh, (cy + hh) * dh / ispH) + 1)

            roi = depthFrame[dy1:dy2, dx1:dx2]
            valid = roi[(roi > self.depthLower) & (roi < self.depthUpper)]
            if valid.size == 0:
                continue

            z = float(np.median(valid))
            d.spatialCoordinates = _Point3(
                (cx - ppx) * z / fx,
                -(cy - ppy) * z / fy,
                z)
        return dets
