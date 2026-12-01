import unittest

try:
    from surgboardbench import render as RD
except ImportError:  # numpy/Pillow not installed
    RD = None


@unittest.skipIf(RD is None, "renderer dependencies not installed")
class TestRender(unittest.TestCase):
    def test_k_for(self):
        self.assertEqual(RD.k_for(0, 0), 0)
        self.assertEqual(RD.k_for(0, 1), 8)
        self.assertEqual(RD.k_for(4, 2), 6)
        with self.assertRaises(ValueError):
            RD.k_for(16, 1)

    def test_select_frames_skips_bad_and_never_reuses(self):
        times = [i / 10 for i in range(40)]
        sel = RD.select_frames(times, 4.0, 4, bad={5, 15})
        frames = [s["frame"] for s in sel]
        self.assertEqual(len(set(frames)), 4)
        self.assertFalse({5, 15} & set(frames))

    def test_short_clip_is_a_clear_error(self):
        with self.assertRaises(ValueError):
            RD.select_frames([0.0, 0.1, 0.2], 0.3, 8, bad=set())


if __name__ == "__main__":
    unittest.main()
