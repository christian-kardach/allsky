#!/usr/bin/python3
"""Allsky focus mode: live camera frames and star measurements, kept in memory only.

Run by allskyfocus.service, which pauses Allsky so this can have the camera.
The WebUI talks to it through a Unix socket: one JSON request line, one JSON reply.
"""

import base64
import grp
import io
import json
import math
import os
import signal
import socketserver
import subprocess
import threading
import time

import numpy as np
from PIL import Image

ALLSKY_HOME = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
RUN_DIR = "/run/allskyfocus"
SOCKET_PATH = f"{RUN_DIR}/focus.sock"
PERIODIC_FLAG = f"{RUN_DIR}/periodic"
WEB_GROUP = "www-data"

IDLE_TIMEOUT = 120			# seconds without a request from the WebUI
MAX_SESSION = 30 * 60		# so a forgotten browser tab can't stop captures all night
PREVIEW_WIDTH = 1014
MIN_BOX, MAX_BOX = 32, 400
MIN_EXPOSURE_MS, MAX_EXPOSURE_MS = 0.1, 10000.0
ZWO_LIBRARY = f"{ALLSKY_HOME}/bin/libASICamera2.so"


def _grow(mask, seed, max_area):
	"""Return the connected part of "mask" containing "seed", or None if larger than "max_area"."""
	region = np.zeros_like(mask)
	region[seed] = True
	while True:
		grown = region.copy()
		grown[1:, :] |= region[:-1, :]
		grown[:-1, :] |= region[1:, :]
		grown[:, 1:] |= region[:, :-1]
		grown[:, :-1] |= region[:, 1:]
		grown &= mask
		if np.count_nonzero(grown) > max_area:
			return None
		if np.array_equal(grown, region):
			return region
		region = grown


def measure(roi):
	"""Measure the brightest star in an 8-bit grayscale box.

	"hfd" (half-flux diameter, in pixels) is smallest at best focus.  "state" is
	"ok", "edge" (the star is cut off by the box) or "none" (no star, or what's
	bright is too big to be one).  "sharpness" is for daytime scenes: higher is better.
	"""
	pixels = roi.astype(np.float32)
	background = float(np.median(pixels))
	noise = max(1.4826 * float(np.median(np.abs(pixels - background))), 1.0)

	gradient = np.mean(np.diff(pixels, axis=0) ** 2) + np.mean(np.diff(pixels, axis=1) ** 2)
	result = {
		"state": "none", "hfd": None, "cx": None, "cy": None,
		"peak": int(roi.max()), "background": round(background, 1),
		"sharpness": round(float(gradient) / max(float(pixels.mean()), 1.0) ** 2 * 1000, 2),
		"saturated": False,
	}

	# Find the peak in a 3x3 average so a single hot pixel doesn't win.
	rows = pixels.copy()
	rows[1:-1, :] += pixels[:-2, :] + pixels[2:, :]
	smooth = rows.copy()
	smooth[:, 1:-1] += rows[:, :-2] + rows[:, 2:]
	smooth[[0, -1], :] = 0
	smooth[:, [0, -1]] = 0
	seed = np.unravel_index(int(np.argmax(smooth)), smooth.shape)

	amplitude = float(smooth[seed]) / 9 - background
	if amplitude < max(5 * noise, 10):
		return result

	mask = pixels > background + max(3 * noise, 0.05 * amplitude)
	if not mask[seed]:
		return result
	star = _grow(mask, seed, roi.size // 4)
	if star is None or np.count_nonzero(star) < 5:
		return result

	y, x = np.nonzero(star)
	flux = pixels[star] - background
	cx = float(np.sum(x * flux) / np.sum(flux))
	cy = float(np.sum(y * flux) / np.sum(flux))
	result["cx"], result["cy"] = round(cx, 2), round(cy, 2)
	result["saturated"] = bool(roi[star].max() >= 250)

	if x.min() == 0 or y.min() == 0 or x.max() == roi.shape[1] - 1 or y.max() == roi.shape[0] - 1:
		result["state"] = "edge"
		return result

	radius = np.hypot(x - cx, y - cy)
	result["state"] = "ok"
	result["hfd"] = round(float(2 * np.sum(radius * flux) / np.sum(flux)), 2)
	return result


def box_origin(center_x, center_y, size, width, height):
	"""Top left corner of a box around the center, kept inside the image."""
	x = min(max(int(round(center_x - size / 2)), 0), width - size)
	y = min(max(int(round(center_y - size / 2)), 0), height - size)
	return x, y


def _number(value, low, high, default):
	try:
		value = float(value)
	except (TypeError, ValueError):
		return default
	return min(max(value, low), high) if math.isfinite(value) else default


def _encode(pixels, image_format, **options):
	buffer = io.BytesIO()
	Image.fromarray(pixels).save(buffer, image_format, **options)
	return base64.b64encode(buffer.getvalue()).decode("ascii")


class RPiCamera:
	def __init__(self, settings):
		from libcamera import Transform
		from picamera2 import MappedArray, Picamera2

		self._mapped = MappedArray
		self.picam = Picamera2(int(_number(settings.get("cameranumber"), 0, 9, 0)))
		self.width, self.height = self.picam.sensor_resolution
		preview_width = min(PREVIEW_WIDTH, self.width)
		self.preview = (preview_width, self.height * preview_width // self.width // 2 * 2)

		flip = int(_number(settings.get("flip"), 0, 3, 0))
		rotated = _number(settings.get("rotation"), 0, 360, 0) == 180
		config = self.picam.create_video_configuration(
			main={"size": (self.width, self.height), "format": "YUV420"},
			lores={"size": self.preview, "format": "YUV420"},
			transform=Transform(hflip=(flip in (1, 3)) != rotated, vflip=(flip in (2, 3)) != rotated),
			buffer_count=3,
			queue=False,
			# Noise reduction and sharpening would change the size of small stars.
			controls={"NoiseReductionMode": 0, "Sharpness": 0.0},
		)
		self.picam.configure(config)
		self.gain_min, self.gain_max = self.picam.camera_controls["AnalogueGain"][:2]
		self.picam.start()

	def close(self):
		self.picam.close()

	def set_exposure(self, auto, exposure_ms, gain):
		if auto:
			self.picam.set_controls({"AeEnable": True, "FrameDurationLimits": (100, 500000)})
		else:
			exposure = int(exposure_ms * 1000)
			self.picam.set_controls({
				"AeEnable": False, "ExposureTime": exposure, "AnalogueGain": gain,
				"FrameDurationLimits": (exposure, exposure),
			})

	def capture(self, x, y, size):
		"""Return the box at full resolution, the small preview, and the frame's metadata."""
		request = self.picam.capture_request()
		try:
			# Only the Y (brightness) plane is needed.  It comes first in YUV420.
			with self._mapped(request, "main") as mapped:
				roi = mapped.array[y:y + size, x:x + size].copy()
			with self._mapped(request, "lores") as mapped:
				preview = mapped.array[:self.preview[1], :self.preview[0]].copy()
			return roi, preview, request.get_metadata()
		finally:
			request.release()


class Focus:
	def __init__(self, camera, default_gain=None):
		self.camera = camera
		# The WebUI's gain slider starts here; each camera has its own gain scale.
		self.default_gain = _number(default_gain, camera.gain_min, camera.gain_max, camera.gain_min)
		self.lock = threading.Lock()
		self.center = (camera.width / 2, camera.height / 2)
		self.size = 100
		self.exposure = None
		self.sequence = 0
		self.started = self.last_request = time.monotonic()

	def frame(self, params):
		"""Apply any changed settings, then capture and measure one frame."""
		self.last_request = time.monotonic()
		with self.lock:
			camera = self.camera
			self.size = int(_number(params.get("box_size"), MIN_BOX, MAX_BOX, self.size)) // 2 * 2
			# The box position is a fraction of the image, only given when the user moves it.
			if params.get("box_x") is not None and params.get("box_y") is not None:
				self.center = (
					_number(params["box_x"], 0, 1, 0.5) * camera.width,
					_number(params["box_y"], 0, 1, 0.5) * camera.height)

			if params.get("auto", True):
				exposure = (True, None, None)
			else:
				exposure = (
					False,
					_number(params.get("exposure_ms"), MIN_EXPOSURE_MS, MAX_EXPOSURE_MS, 100),
					_number(params.get("gain"), camera.gain_min, camera.gain_max, self.default_gain))
			if exposure != self.exposure:
				camera.set_exposure(*exposure)
				self.exposure = exposure

			x, y = box_origin(*self.center, self.size, camera.width, camera.height)
			roi, preview, metadata = camera.capture(x, y, self.size)
			result = measure(roi)
			if params.get("follow") and result["cx"] is not None:
				self.center = (x + result["cx"], y + result["cy"])

			self.sequence += 1
			result.update({
				"sequence": self.sequence,
				"box": {"x": x / camera.width, "y": y / camera.height,
					"width": self.size / camera.width, "height": self.size / camera.height},
				"exposure_ms": round(metadata.get("ExposureTime", 0) / 1000, 3),
				"gain": round(metadata.get("AnalogueGain", 0), 2),
				"gain_min": camera.gain_min,
				"gain_max": camera.gain_max,
				"gain_default": self.default_gain,
				"remaining": int(MAX_SESSION - (time.monotonic() - self.started)),
				"preview": _encode(preview, "JPEG", quality=75),
				"crop": _encode(roi, "PNG", compress_level=1),
			})
		self.last_request = time.monotonic()
		return result

	def expired(self):
		now = time.monotonic()
		return now - self.last_request > IDLE_TIMEOUT or now - self.started > MAX_SESSION

	def close(self):
		"""Release the camera, waiting for a capture in progress to finish."""
		if self.lock.acquire(timeout=15):
			self.camera.close()


class Handler(socketserver.StreamRequestHandler):
	timeout = 30

	def handle(self):
		try:
			params = json.loads(self.rfile.readline(4096))
			if not isinstance(params, dict):
				raise ValueError("request must be a JSON object")
			reply = self.server.focus.frame(params)
		except Exception as error:  # report it to the WebUI rather than drop the connection
			print(f"ERROR: {error}", flush=True)
			reply = {"error": True, "message": str(error)}
		self.wfile.write(json.dumps(reply).encode())


class Server(socketserver.ThreadingUnixStreamServer):
	daemon_threads = True


def allsky_started():
	state = subprocess.run(["systemctl", "is-active", "allsky"], capture_output=True, text=True)
	return state.stdout.strip() in ("active", "activating", "reloading")


def open_camera(settings):
	if settings.get("cameratype") == "RPi":
		return RPiCamera(settings)
	if settings.get("cameratype") == "ZWO":
		from zwo import ZwoCamera
		return ZwoCamera(settings, ZWO_LIBRARY, PREVIEW_WIDTH)
	raise SystemExit("ERROR: Unknown camera type.")


def main():
	with open(f"{ALLSKY_HOME}/config/settings.json", encoding="utf-8") as settings_file:
		settings = json.load(settings_file)

	# Keep the dew heater and other periodic modules running while Allsky is paused.
	# systemd stops this along with us.
	if os.path.exists(PERIODIC_FLAG):
		subprocess.Popen([f"{ALLSKY_HOME}/scripts/periodic.sh"])

	focus = Focus(open_camera(settings), settings.get("nightgain"))
	stop = threading.Event()
	signal.signal(signal.SIGTERM, lambda *_: stop.set())

	if os.path.exists(SOCKET_PATH):
		os.unlink(SOCKET_PATH)
	server = Server(SOCKET_PATH, Handler)
	server.focus = focus
	os.chown(SOCKET_PATH, -1, grp.getgrnam(WEB_GROUP).gr_gid)
	os.chmod(SOCKET_PATH, 0o660)
	threading.Thread(target=server.serve_forever, daemon=True).start()
	print("INFO: Focus mode started.", flush=True)

	while not stop.wait(1) and not focus.expired() and not allsky_started():
		pass

	focus.close()
	print("INFO: Focus mode ended.", flush=True)
	# Don't wait for request threads.
	os._exit(0)


if __name__ == "__main__":
	main()
