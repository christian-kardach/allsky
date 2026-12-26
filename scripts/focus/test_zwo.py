"""Tests the ZWO camera against a fake SDK built from the real header.

Run with: python3 -m unittest discover -s scripts/focus
"""

import os
import shutil
import subprocess
import tempfile
import unittest

from focusServer import ALLSKY_HOME, Focus
from zwo import ZwoCamera

# Including the real header makes the compiler check these functions' signatures,
# and lay out the structures that zwo.py has to match.
FAKE_SDK = r"""
#include <math.h>
#include <string.h>
#include "ASICamera2.h"

static long values[32] = {100, 1000};
static const long limits[][3] = {	// control, minimum, maximum
	{ASI_GAIN, 0, 570}, {ASI_EXPOSURE, 32, 2000000000}, {ASI_FLIP, 0, 3},
	{ASI_AUTO_MAX_GAIN, 0, 570}, {ASI_AUTO_MAX_EXP, 1, 60000} };
static int width, height, type, running;

int ASIGetNumOfConnectedCameras() { return 1; }
ASI_ERROR_CODE ASIGetCameraProperty(ASI_CAMERA_INFO *info, int) {
	memset(info, 0, sizeof(*info));
	strcpy(info->Name, "Fake ASI224MC");
	info->CameraID = 7;
	info->MaxWidth = 1306;
	info->MaxHeight = 977;
	info->SupportedVideoFormat[0] = ASI_IMG_RAW8;
	info->SupportedVideoFormat[1] = ASI_IMG_Y8;
	info->SupportedVideoFormat[2] = ASI_IMG_END;
	return ASI_SUCCESS;
}
#define CHECK(id) if (id != 7) return ASI_ERROR_INVALID_ID
ASI_ERROR_CODE ASIOpenCamera(int id) { CHECK(id); return ASI_SUCCESS; }
ASI_ERROR_CODE ASIInitCamera(int id) { CHECK(id); return ASI_SUCCESS; }
ASI_ERROR_CODE ASICloseCamera(int id) { CHECK(id); return ASI_SUCCESS; }
ASI_ERROR_CODE ASIGetNumOfControls(int id, int *count) { CHECK(id); *count = 5; return ASI_SUCCESS; }
ASI_ERROR_CODE ASIGetControlCaps(int id, int index, ASI_CONTROL_CAPS *caps) {
	CHECK(id);
	memset(caps, 0, sizeof(*caps));
	caps->ControlType = (ASI_CONTROL_TYPE) limits[index][0];
	caps->MinValue = limits[index][1];
	caps->MaxValue = limits[index][2];
	caps->IsWritable = ASI_TRUE;
	return ASI_SUCCESS;
}
ASI_ERROR_CODE ASIGetControlValue(int id, ASI_CONTROL_TYPE control, long *value, ASI_BOOL *isAuto) {
	CHECK(id); *value = values[control]; *isAuto = ASI_FALSE; return ASI_SUCCESS;
}
ASI_ERROR_CODE ASISetControlValue(int id, ASI_CONTROL_TYPE control, long value, ASI_BOOL) {
	CHECK(id); values[control] = value; return ASI_SUCCESS;
}
ASI_ERROR_CODE ASISetROIFormat(int id, int w, int h, int, ASI_IMG_TYPE imageType) {
	CHECK(id);
	if (w % 8 || h % 2) return ASI_ERROR_INVALID_SIZE;
	width = w; height = h; type = imageType;
	return ASI_SUCCESS;
}
ASI_ERROR_CODE ASIStartVideoCapture(int id) { CHECK(id); running = 1; return ASI_SUCCESS; }
ASI_ERROR_CODE ASIStopVideoCapture(int id) { CHECK(id); running = 0; return ASI_SUCCESS; }
// A dark sky with one star at (400, 300).
ASI_ERROR_CODE ASIGetVideoData(int id, unsigned char *buffer, long size, int wait) {
	CHECK(id);
	if (!running || type != ASI_IMG_Y8 || size < (long) width * height) return ASI_ERROR_GENERAL_ERROR;
	if (wait == 0) return ASI_ERROR_TIMEOUT;
	for (int y = 0; y < height; y++)
		for (int x = 0; x < width; x++)
			buffer[y * width + x] = 10 + 180 * exp(-((x - 400.) * (x - 400.) + (y - 300.) * (y - 300.)) / 8);
	return ASI_SUCCESS;
}
"""


@unittest.skipUnless(shutil.which("g++"), "needs g++")
class ZwoTest(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.directory = tempfile.TemporaryDirectory()
		cls.library = os.path.join(cls.directory.name, "fake.so")
		subprocess.run(["g++", "-shared", "-fPIC", "-D_LIN", "-x", "c++", f"-I{ALLSKY_HOME}/src/include",
			"-o", cls.library, "-"], input=FAKE_SDK, text=True, check=True)

	@classmethod
	def tearDownClass(cls):
		cls.directory.cleanup()

	def test_finds_a_star_and_applies_manual_exposure(self):
		camera = ZwoCamera({"cameranumber": 0, "flip": 0}, self.library, 1014)
		focus = Focus(camera, default_gain=900)
		reply = focus.frame({"auto": False, "exposure_ms": 25, "gain": 250, "box_x": 410 / 1304,
			"box_y": 290 / 976, "box_size": 100, "follow": True})

		self.assertEqual((camera.width, camera.height), (1304, 976))
		self.assertEqual(reply["state"], "ok")
		self.assertAlmostEqual(reply["box"]["x"] * 1304 + reply["cx"], 400, delta=0.5)
		self.assertAlmostEqual(reply["box"]["y"] * 976 + reply["cy"], 300, delta=0.5)
		self.assertEqual((reply["exposure_ms"], reply["gain"]), (25, 250))
		# The camera's own gain range, with the default kept inside it.
		self.assertEqual((reply["gain_min"], reply["gain_max"], reply["gain_default"]), (0, 570, 570))
		focus.close()


if __name__ == "__main__":
	unittest.main()
