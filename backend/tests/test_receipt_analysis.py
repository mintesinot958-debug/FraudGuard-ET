import struct
import unittest

from app.receipt_analysis import analyze_receipt_image


class ReceiptAnalysisTests(unittest.TestCase):
    def test_clean_jpeg_has_no_obvious_editing_indicators(self) -> None:
        image = b"\xff\xd8\xff\xe0\x00\x02\xff\xda\x00\x02\x00\xff\xd9"

        result = analyze_receipt_image(image)

        self.assertEqual(result["status"], "no_obvious_signals")
        self.assertEqual(result["signals"], [])

    def test_editor_metadata_and_trailing_data_are_reported(self) -> None:
        metadata = b"Exif\x00\x00Software\x00Adobe Photoshop"
        image = (
            b"\xff\xd8\xff\xe1"
            + struct.pack(">H", len(metadata) + 2)
            + metadata
            + b"\xff\xda\x00\x02\x00\xff\xd9"
            + b"extra"
        )

        result = analyze_receipt_image(image)

        self.assertEqual(result["status"], "review_recommended")
        self.assertEqual(
            result["signals"],
            ["editing_software_metadata", "data_after_image_end"],
        )
        self.assertIn("not proof", result["note"])

    def test_unparseable_image_is_reported_without_claiming_authenticity(self) -> None:
        result = analyze_receipt_image(b"not an image")

        self.assertEqual(result["status"], "analysis_unavailable")
        self.assertEqual(result["signals"], [])


if __name__ == "__main__":
    unittest.main()
