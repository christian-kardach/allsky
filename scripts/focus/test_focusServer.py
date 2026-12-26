"""Run with: python3 -m unittest discover -s scripts/focus"""

import unittest

import numpy as np

from focusServer import box_origin, measure


def scene(*stars, size=100, seed=1):
	"""A noisy dark sky with Gaussian stars, given as (x, y, sigma, brightness)."""
	image = np.random.default_rng(seed).normal(12, 1.5, (size, size))
	y, x = np.mgrid[0:size, 0:size]
	for star_x, star_y, sigma, brightness in stars:
		image += brightness * np.exp(-((x - star_x) ** 2 + (y - star_y) ** 2) / (2 * sigma ** 2))
	return np.clip(image, 0, 255).astype(np.uint8)


class MeasureTest(unittest.TestCase):
	def test_size_grows_with_defocus_and_position_is_found(self):
		sharp = measure(scene((40, 60, 1.5, 180)))
		soft = measure(scene((40, 60, 4, 180)))
		self.assertEqual((sharp["state"], soft["state"]), ("ok", "ok"))
		self.assertAlmostEqual(sharp["cx"], 40, delta=0.3)
		self.assertAlmostEqual(sharp["cy"], 60, delta=0.3)
		# The half-flux diameter of a Gaussian is about 2.5 sigma.
		self.assertAlmostEqual(sharp["hfd"], 3.76, delta=0.5)
		self.assertAlmostEqual(soft["hfd"], 10.0, delta=1.0)

	def test_hot_pixel_and_empty_sky_are_not_stars(self):
		sky = scene()
		self.assertEqual(measure(sky)["state"], "none")
		sky[20, 20] = 255
		self.assertEqual(measure(sky)["state"], "none")

	def test_cut_off_large_and_saturated_objects(self):
		self.assertEqual(measure(scene((1, 50, 2, 180)))["state"], "edge")
		self.assertEqual(measure(scene((50, 50, 30, 150)))["state"], "none")
		self.assertTrue(measure(scene((50, 50, 3, 600)))["saturated"])

	def test_box_stays_inside_the_image(self):
		self.assertEqual(box_origin(0, 3040, 100, 4056, 3040), (0, 2940))
		self.assertEqual(box_origin(2028, 1520, 100, 4056, 3040), (1978, 1470))


if __name__ == "__main__":
	unittest.main()
