"""Payload contract tests for the Agnes 2.5 Flash image-to-video path.

The live endpoint rejects a keyframe request that also carries an
``aspect_ratio`` ("keyframe 模式不能设置 aspect_ratio，输出宽高比跟随输入图片").
The payload builder used to always emit ``aspect_ratio``, so every
image-to-video call failed with a 400 before a task was ever created. These
tests pin the mode split: keyframe derives its ratio from the first frame and
must not send one, while text-to-video still needs an explicit ratio.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.video.agnes_video import AgnesVideo  # noqa: E402


class FlashKeyframePayloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tool = AgnesVideo()

    def test_keyframe_payload_omits_aspect_ratio(self):
        payload = self.tool._flash_payload(
            {}, prompt="a woman sits on a sofa", image="data:image/png;base64,AAAA"
        )

        self.assertEqual(payload["mode"], "keyframe")
        self.assertEqual(payload["first_frame"], "data:image/png;base64,AAAA")
        self.assertNotIn("aspect_ratio", payload)

    def test_keyframe_rejects_explicit_aspect_ratio(self):
        with self.assertRaises(ValueError) as raised:
            self.tool._flash_payload(
                {"aspect_ratio": "9:16"},
                prompt="a woman sits on a sofa",
                image="data:image/png;base64,AAAA",
            )

        self.assertIn("keyframe", str(raised.exception))
        self.assertIn("aspect_ratio", str(raised.exception))

    def test_keyframe_still_pins_size_and_seconds(self):
        payload = self.tool._flash_payload(
            {"size": "720P", "seconds": "5"},
            prompt="a woman sits on a sofa",
            image="data:image/png;base64,AAAA",
        )

        self.assertEqual(payload["size"], "720P")
        self.assertEqual(payload["seconds"], "5")


class FlashTextPayloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tool = AgnesVideo()

    def test_text_payload_keeps_aspect_ratio(self):
        payload = self.tool._flash_payload({}, prompt="a woman sits on a sofa", image=None)

        self.assertEqual(payload["mode"], "text")
        self.assertEqual(payload["aspect_ratio"], "16:9")
        self.assertNotIn("first_frame", payload)

    def test_text_payload_honours_vertical_ratio(self):
        payload = self.tool._flash_payload(
            {"aspect_ratio": "9:16"}, prompt="a woman sits on a sofa", image=None
        )

        self.assertEqual(payload["aspect_ratio"], "9:16")

    def test_text_payload_rejects_unknown_ratio(self):
        with self.assertRaises(ValueError):
            self.tool._flash_payload(
                {"aspect_ratio": "2:1"}, prompt="a woman sits on a sofa", image=None
            )


if __name__ == "__main__":
    unittest.main()