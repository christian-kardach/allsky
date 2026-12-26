"""ZWO camera for focus mode, using the ZWO SDK through ctypes.

Allsky includes the SDK as a static library; "make -C src zwo_lib" turns it into
the shared library loaded here.
"""

import ctypes
from ctypes import POINTER, byref, c_char, c_double, c_float, c_int, c_long, c_ubyte

import numpy as np
from PIL import Image

# From src/include/ASICamera2.h.
GAIN, EXPOSURE, BANDWIDTH, FLIP, AUTO_MAX_GAIN, AUTO_MAX_EXP = 0, 1, 6, 9, 10, 11
IMG_RAW8, IMG_Y8, IMG_END = 0, 3, -1
AUTO_MAX_EXPOSURE_MS = 500


class CameraInfo(ctypes.Structure):
	_fields_ = [
		("Name", c_char * 64), ("CameraID", c_int), ("MaxHeight", c_long), ("MaxWidth", c_long),
		("IsColorCam", c_int), ("BayerPattern", c_int), ("SupportedBins", c_int * 16),
		("SupportedVideoFormat", c_int * 8), ("PixelSize", c_double), ("MechanicalShutter", c_int),
		("ST4Port", c_int), ("IsCoolerCam", c_int), ("IsUSB3Host", c_int), ("IsUSB3Camera", c_int),
		("ElecPerADU", c_float), ("BitDepth", c_int), ("IsTriggerCam", c_int), ("Unused", c_char * 16),
	]


class ControlCaps(ctypes.Structure):
	_fields_ = [
		("Name", c_char * 64), ("Description", c_char * 128), ("MaxValue", c_long),
		("MinValue", c_long), ("DefaultValue", c_long), ("IsAutoSupported", c_int),
		("IsWritable", c_int), ("ControlType", c_int), ("Unused", c_char * 32),
	]


_ARGUMENTS = {
	"ASIGetNumOfConnectedCameras": [],
	"ASIGetCameraProperty": [POINTER(CameraInfo), c_int],
	"ASIOpenCamera": [c_int],
	"ASIInitCamera": [c_int],
	"ASICloseCamera": [c_int],
	"ASIGetNumOfControls": [c_int, POINTER(c_int)],
	"ASIGetControlCaps": [c_int, c_int, POINTER(ControlCaps)],
	"ASIGetControlValue": [c_int, c_int, POINTER(c_long), POINTER(c_int)],
	"ASISetControlValue": [c_int, c_int, c_long, c_int],
	"ASISetROIFormat": [c_int, c_int, c_int, c_int, c_int],
	"ASIStartVideoCapture": [c_int],
	"ASIStopVideoCapture": [c_int],
	"ASIGetVideoData": [c_int, POINTER(c_ubyte), c_long, c_int],
}


class ZwoCamera:
	def __init__(self, settings, library, preview_width):
		try:
			self.sdk = ctypes.CDLL(library)
		except OSError as error:
			raise RuntimeError(f"ERROR: Unable to load {library}; run 'make -C src zwo_lib'. {error}")
		for name, arguments in _ARGUMENTS.items():
			getattr(self.sdk, name).argtypes = arguments

		number = int(settings.get("cameranumber") or 0)
		if self.sdk.ASIGetNumOfConnectedCameras() <= number:
			raise RuntimeError("ERROR: No ZWO camera found.")
		info = CameraInfo()
		self._call("ASIGetCameraProperty", byref(info), number)
		self.id = info.CameraID
		self._call("ASIOpenCamera", self.id)
		self._call("ASIInitCamera", self.id)
		self.controls = self._read_controls()

		formats = []
		for image_type in info.SupportedVideoFormat:
			if image_type == IMG_END:
				break
			formats.append(image_type)
		# Y8 is brightness without the color filter pattern of color cameras.
		image_type = IMG_Y8 if IMG_Y8 in formats else IMG_RAW8

		# The SDK requires these multiples.
		self.width = info.MaxWidth - info.MaxWidth % 8
		self.height = info.MaxHeight - info.MaxHeight % 2
		self._call("ASISetROIFormat", self.id, self.width, self.height, 1, image_type)
		self.buffer = (c_ubyte * (self.width * self.height))()
		self.factor = max(1, round(self.width / preview_width))

		self.gain_min = self.controls[GAIN].MinValue
		self.gain_max = self.controls[GAIN].MaxValue

		self._set(FLIP, settings.get("flip") or 0)
		if settings.get("usb") not in (None, ""):
			self._set(BANDWIDTH, settings["usb"], bool(settings.get("autousb", True)))
		self._call("ASIStartVideoCapture", self.id)
		print(f"INFO: {info.Name.decode(errors='replace')}, {self.width}x{self.height}, "
			f"{'Y8' if image_type == IMG_Y8 else 'RAW8'}", flush=True)

	def _call(self, name, *arguments):
		status = getattr(self.sdk, name)(*arguments)
		if status != 0:
			raise RuntimeError(f"ERROR: ZWO {name}() returned error {status}.")

	def _read_controls(self):
		count = c_int()
		self._call("ASIGetNumOfControls", self.id, byref(count))
		controls = {}
		for index in range(count.value):
			caps = ControlCaps()
			self._call("ASIGetControlCaps", self.id, index, byref(caps))
			controls[caps.ControlType] = caps
		return controls

	def _get(self, control):
		value, auto = c_long(), c_int()
		self._call("ASIGetControlValue", self.id, control, byref(value), byref(auto))
		return value.value

	def _set(self, control, value, auto=False):
		"""Set a control if this camera has it, keeping the value in its range."""
		caps = self.controls.get(control)
		if caps is None or not caps.IsWritable:
			return
		value = min(max(int(float(value)), caps.MinValue), caps.MaxValue)
		self._call("ASISetControlValue", self.id, control, value, int(auto and bool(caps.IsAutoSupported)))

	def set_exposure(self, auto, exposure_ms, gain):
		if auto:
			self._set(AUTO_MAX_EXP, AUTO_MAX_EXPOSURE_MS)		# in ms, as capture_ZWO uses it
			self._set(AUTO_MAX_GAIN, self.gain_max // 2)
			self._set(EXPOSURE, self._get(EXPOSURE), True)
			self._set(GAIN, self._get(GAIN), True)
		else:
			self._set(EXPOSURE, exposure_ms * 1000)
			self._set(GAIN, round(gain))

	def _read_frame(self, wait_ms):
		return self.sdk.ASIGetVideoData(self.id, self.buffer, len(self.buffer), wait_ms)

	def capture(self, x, y, size):
		"""Return the box at full resolution, the small preview, and the frame's metadata."""
		# Drop frames that were waiting to be read; they can be old.
		for _ in range(5):
			if self._read_frame(0) != 0:
				break

		wait_ms = int(max(self._get(EXPOSURE) / 1000, 500) * 2 + 2000)
		status = self._read_frame(wait_ms)
		if status != 0:
			# Restart the video so the next request has a chance.
			self.sdk.ASIStopVideoCapture(self.id)
			self.sdk.ASIStartVideoCapture(self.id)
			raise RuntimeError(f"ERROR: ZWO ASIGetVideoData() returned error {status}.")

		frame = np.frombuffer(self.buffer, np.uint8).reshape(self.height, self.width)
		roi = frame[y:y + size, x:x + size].copy()
		factor = self.factor
		usable = frame[:self.height // factor * factor, :self.width // factor * factor]
		preview = np.array(Image.fromarray(usable).reduce(factor))
		return roi, preview, {"ExposureTime": self._get(EXPOSURE), "AnalogueGain": self._get(GAIN)}

	def close(self):
		self.sdk.ASIStopVideoCapture(self.id)
		self.sdk.ASICloseCamera(self.id)
