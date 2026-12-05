from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import (
    Image,
    ImageChops,
    ImageCms,
    ImageDraw,
    ImageFont,
    ImageOps,
    JpegImagePlugin,
    PngImagePlugin,
)

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills/image-watermark/scripts/watermark.py"
spec = importlib.util.spec_from_file_location("image_watermark", SCRIPT)
wm = importlib.util.module_from_spec(spec)
# Dataclasses resolve string annotations through sys.modules.
sys.modules[spec.name] = wm
spec.loader.exec_module(wm)


def photo(size=(640, 480)):
    """A photo-like test image: smooth gradients, shapes, and fine noise."""
    width, height = size
    red = Image.linear_gradient("L").resize(size)
    green = Image.linear_gradient("L").rotate(90).resize(size)
    blue = Image.radial_gradient("L").resize(size)
    image = Image.merge("RGB", (red, green, blue))
    draw = ImageDraw.Draw(image)
    for i in range(8):
        x, y = (i * 97) % width, (i * 61) % height
        draw.ellipse((x, y, x + width // 5, y + height // 5), fill=((i * 40) % 256, 180, (255 - i * 30) % 256))
    noise = Image.effect_noise(size, 18)
    return Image.blend(image, Image.merge("RGB", (noise, noise, noise)), 0.12)


def colorful(size=(800, 600)):
    """photo() plus saturated blocks: sharp color edges suffer most from 4:2:0 round trips."""
    image = photo(size)
    draw = ImageDraw.Draw(image)
    colors = [(230, 20, 40), (20, 60, 230), (250, 210, 0), (0, 170, 90), (200, 0, 200)]
    for i in range(40):
        x, y = (i * 53) % size[0], (i * 37) % size[1]
        draw.rectangle((x, y, x + 37, y + 23), fill=colors[i % 5])
    return image


def srgb_profile():
    return ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


class WatermarkTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def run_cli(self, *args):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = wm.main([str(arg) for arg in args])
        return code, [json.loads(line) for line in stdout.getvalue().splitlines()]

    def watermark(self, source, *extra, text="@ScarletKc"):
        code, records = self.run_cli(source, "--text", text, *extra)
        self.assertEqual(code, 0, records)
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0]["ok"], records[0])
        return records[0]

    def assert_changes_near(self, before, after, box, reach):
        """Changed pixels exist and all fall within `reach` px of the watermark box."""
        diff = ImageChops.difference(before.convert(after.mode), after).getbbox()
        self.assertIsNotNone(diff, "the watermark changed nothing")
        left, top, right, bottom = box
        self.assertGreaterEqual(diff[0], left - reach)
        self.assertGreaterEqual(diff[1], top - reach)
        self.assertLessEqual(diff[2], right + reach)
        self.assertLessEqual(diff[3], bottom + reach)


class LosslessOutputTests(WatermarkTestCase):
    def test_png_changes_only_the_watermark_area(self):
        source = self.root / "photo.png"
        photo().save(source)
        record = self.watermark(source)

        output = Path(record["output"])
        self.assertEqual(output, self.root / "photo-watermarked.png")
        self.assertEqual(record["outside_watermark"], {"identical": True})
        self.assertEqual(record["watermark"]["position"], "bottom-right")
        with Image.open(source) as before, Image.open(output) as after:
            self.assertEqual(after.size, before.size)
            self.assertEqual(after.mode, before.mode)
            self.assert_changes_near(before, after, record["watermark"]["box"], 2 * record["watermark"]["font_px"])
        left, top, _, _ = record["watermark"]["box"]
        self.assertGreater(left, 640 / 2)
        self.assertGreater(top, 480 / 2)

    def test_png_keeps_alpha_and_metadata(self):
        source = self.root / "sticker.png"
        image = photo().convert("RGBA")
        image.putalpha(Image.linear_gradient("L").resize(image.size))
        info = PngImagePlugin.PngInfo()
        info.add_text("Author", "tester")
        icc = srgb_profile()
        image.save(source, pnginfo=info, icc_profile=icc, dpi=(144, 144))
        record = self.watermark(source, "--style", "glass")

        with Image.open(source) as before, Image.open(record["output"]) as after:
            self.assertEqual(after.mode, "RGBA")
            self.assertEqual(after.text.get("Author"), "tester")
            self.assertEqual(after.info.get("icc_profile"), icc)
            self.assertEqual(tuple(round(v) for v in after.info["dpi"]), (144, 144))
            self.assert_changes_near(before, after, record["watermark"]["box"], 3 * record["watermark"]["font_px"])

    def test_palette_png_is_expanded_without_changing_pixels(self):
        source = self.root / "palette.png"
        photo().quantize(32).save(source)
        record = self.watermark(source)

        self.assertEqual(record["outside_watermark"], {"identical": True})
        self.assertTrue(any("Expanded P" in note for note in record["notes"]))
        with Image.open(record["output"]) as after:
            self.assertEqual(after.mode, "RGB")

    def test_exif_orientation_places_by_display_and_keeps_storage(self):
        display = photo((300, 400))
        stored = display.transpose(Image.Transpose.ROTATE_90)
        exif = Image.Exif()
        exif[0x0112] = 6
        source = self.root / "portrait.png"
        stored.save(source, exif=exif.tobytes())
        record = self.watermark(source, "--position", "bottom-right")

        self.assertEqual(record["size"], [300, 400])
        with Image.open(record["output"]) as after:
            self.assertEqual(after.size, stored.size)
            self.assertEqual(after.getexif().get(0x0112), 6)
            shown = ImageOps.exif_transpose(after)
        changed = ImageChops.difference(display, shown.convert("RGB")).getbbox()
        self.assertIsNotNone(changed)
        self.assertGreater(changed[0], 150)
        self.assertGreater(changed[1], 200)

    def test_lossy_webp_is_saved_lossless(self):
        source = self.root / "photo.webp"
        photo().save(source, quality=70)
        record = self.watermark(source)

        self.assertEqual(record["format"], "WEBP")
        self.assertEqual(record["outside_watermark"], {"identical": True})
        self.assertTrue(any("lossy" in note for note in record["notes"]))

    def test_jpeg_can_be_written_as_png_without_any_loss(self):
        source = self.root / "photo.jpg"
        photo().save(source, quality=85)
        record = self.watermark(source, "--format", "png")

        self.assertEqual(record["output"], str(self.root / "photo-watermarked.png"))
        self.assertEqual(record["outside_watermark"], {"identical": True})


class JpegTests(WatermarkTestCase):
    def make_jpeg(self, name, **options):
        source = self.root / name
        exif = Image.Exif()
        exif[0x010F] = "TestCam"
        self.exif = exif.tobytes()
        self.icc = srgb_profile()
        colorful().save(source, exif=self.exif, icc_profile=self.icc, **options)
        return source

    def test_reuses_tables_subsampling_and_metadata(self):
        source = self.make_jpeg("photo.jpg", quality=85, subsampling=2, progressive=True)
        record = self.watermark(source)

        with Image.open(source) as before, Image.open(record["output"]) as after:
            self.assertEqual(after.quantization, before.quantization)
            self.assertEqual(JpegImagePlugin.get_sampling(after), 2)
            self.assertTrue(after.info.get("progressive"))
            self.assertEqual(after.info.get("exif"), self.exif)
            self.assertEqual(after.info.get("icc_profile"), self.icc)
        outside = record["outside_watermark"]
        self.assertFalse(outside["identical"])
        # On this image a plain decode and re-encode, through RGB or YCbCr,
        # lands near 43 dB; keeping the stored chroma planes stays above 70.
        self.assertGreater(outside["psnr_db"], 60)
        self.assertIn("4:2:0", record["encoding"])

    def test_grayscale_jpeg_round_trips(self):
        source = self.root / "gray.jpg"
        photo().convert("L").save(source, quality=90)
        record = self.watermark(source)

        with Image.open(source) as before, Image.open(record["output"]) as after:
            self.assertEqual(after.mode, "L")
            self.assertEqual(after.quantization, before.quantization)
        self.assertGreater(record["outside_watermark"]["psnr_db"], 55)

    def test_mpo_keeps_primary_image_and_says_what_was_dropped(self):
        source = self.root / "camera.jpg"
        first, second = photo(), photo().transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        first.save(source, "MPO", save_all=True, append_images=[second])
        record = self.watermark(source)

        self.assertEqual(record["format"], "JPEG")
        self.assertTrue(any("secondary image" in note for note in record["notes"]))
        with Image.open(record["output"]) as after:
            self.assertEqual(getattr(after, "n_frames", 1), 1)


class PlacementTests(WatermarkTestCase):
    def test_auto_avoids_a_busy_corner(self):
        image = Image.new("RGB", (600, 400), (128, 128, 128))
        image.paste(Image.effect_noise((300, 200), 90).convert("RGB"), (300, 200))
        source = self.root / "busy.png"
        image.save(source)
        record = self.watermark(source, "--position", "auto")

        self.assertEqual(record["watermark"]["auto_choice"], "bottom-left")

    def test_at_centers_the_watermark_on_a_point(self):
        source = self.root / "photo.png"
        photo().save(source)
        record = self.watermark(source, "--at", "50%,25%")

        left, top, right, bottom = record["watermark"]["box"]
        self.assertAlmostEqual((left + right) / 2, 320, delta=1)
        self.assertAlmostEqual((top + bottom) / 2, 120, delta=1)
        self.assertEqual(record["watermark"]["position"], "custom")

    def test_logo_with_text_and_logo_alone(self):
        logo = self.root / "logo.png"
        Image.new("RGB", (64, 48), (220, 40, 90)).save(logo)
        source = self.root / "photo.png"
        photo().save(source)
        with_text = self.watermark(source, "--logo", logo, "--logo-shape", "circle", "--style", "pill", "--out-dir", self.root / "a")
        code, records = self.run_cli(source, "--logo", logo, "--out-dir", self.root / "b")

        self.assertEqual(code, 0, records)
        self.assertIsNone(records[0]["watermark"]["font"])
        logo_only = records[0]["watermark"]["box"]
        self.assertGreater(with_text["watermark"]["box"][2] - with_text["watermark"]["box"][0], logo_only[2] - logo_only[0])

    def test_config_provides_defaults_and_flags_win(self):
        logo = self.root / "brand" / "logo.png"
        logo.parent.mkdir()
        Image.new("RGBA", (32, 32), (0, 0, 0, 255)).save(logo)
        config = self.root / "brand" / "preset.json"
        config.write_text(
            json.dumps({"text": "@ScarletKc", "style": "glass", "position": "top-left", "logo": "logo.png"}),
            encoding="utf-8",
        )
        source = self.root / "photo.png"
        photo().save(source)
        code, records = self.run_cli(source, "--config", config, "--position", "bottom-left")

        self.assertEqual(code, 0, records)
        self.assertEqual(records[0]["watermark"]["style"], "glass")
        self.assertEqual(records[0]["watermark"]["position"], "bottom-left")


class FailureTests(WatermarkTestCase):
    def run_parser_error(self, *args):
        with contextlib.redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as raised:
            self.run_cli(*args)
        self.assertEqual(raised.exception.code, 2)
        return stderr.getvalue()

    def test_requires_text_or_logo(self):
        source = self.root / "photo.png"
        photo().save(source)
        self.assertIn("nothing to draw", self.run_parser_error(source))

    def test_rejects_unknown_config_keys(self):
        config = self.root / "preset.json"
        config.write_text(json.dumps({"text": "x", "colour": "red"}), encoding="utf-8")
        source = self.root / "photo.png"
        photo().save(source)
        self.assertIn("colour", self.run_parser_error(source, "--config", config))

    def test_refuses_to_overwrite_without_force(self):
        source = self.root / "photo.png"
        photo().save(source)
        self.watermark(source)
        code, records = self.run_cli(source, "--text", "@ScarletKc")
        self.assertEqual(code, 1)
        self.assertIn("already exists", records[0]["error"])
        self.watermark(source, "--force")

    def test_refuses_to_replace_the_input_without_force(self):
        source = self.root / "photo.png"
        photo().save(source)
        code, records = self.run_cli(source, "--text", "x", "--output", source)
        self.assertEqual(code, 1)
        self.assertIn("replace the input", records[0]["error"])

    def test_rejects_animation_and_16_bit_png(self):
        animated = self.root / "anim.gif"
        frames = [Image.new("RGB", (40, 40), color) for color in ("red", "green", "blue")]
        frames[0].save(animated, save_all=True, append_images=frames[1:])
        deep = self.root / "deep.png"
        Image.new("I;16", (40, 40), 1000).save(deep)
        code, records = self.run_cli(animated, deep, "--text", "x")

        self.assertEqual(code, 1)
        self.assertIn("animated", records[0]["error"])
        self.assertIn("16-bit", records[1]["error"])

    def test_reports_glyphs_the_font_lacks(self):
        source = self.root / "photo.png"
        photo().save(source)
        # The bundled Inter has no CJK glyphs.
        code, records = self.run_cli(source, "--text", "诗音", "--font", wm.BUNDLED_FONT)
        self.assertEqual(code, 1)
        self.assertIn("no glyphs", records[0]["error"])

    def test_machine_without_system_fonts(self):
        source = self.root / "photo.png"
        photo().save(source)
        with (
            mock.patch.object(wm, "font_directories", return_value=[]),
            mock.patch.object(wm, "_FONT_INDEX", None),
            mock.patch.object(wm.sys, "platform", "linux"),
        ):
            latin = self.watermark(source)
            code, records = self.run_cli(source, "--text", "诗音", "--force")
        self.assertEqual(latin["watermark"]["font"], "Inter 600 (bundled)")
        self.assertEqual(code, 1)
        self.assertIn("no installed font covers", records[0]["error"])
        self.assertIn("fonts-noto-cjk", records[0]["error"])

    def test_one_bad_input_does_not_stop_the_batch(self):
        good = self.root / "good.png"
        photo().save(good)
        missing = self.root / "missing.png"
        code, records = self.run_cli(missing, good, "--text", "x")
        self.assertEqual(code, 1)
        self.assertFalse(records[0]["ok"])
        self.assertTrue(records[1]["ok"])


class FontTests(unittest.TestCase):
    def test_cmap_lookup_reports_coverage(self):
        covers = wm.cmap_lookup(ImageFont.load_default(20).font_bytes)
        self.assertTrue(covers(ord("A")))
        self.assertFalse(covers(ord("诗")))

    def test_latin_text_uses_the_bundled_font_at_the_requested_weight(self):
        choice = wm.resolve_font("@ScarletKc", None, 600, 32)
        self.assertEqual(choice.label, "Inter 600 (bundled)")
        weight = next(axis for axis in choice.font.get_variation_axes() if axis["name"] in (b"Weight", "Weight"))
        self.assertEqual(weight["minimum"] <= 600 <= weight["maximum"], True)


if __name__ == "__main__":
    unittest.main()
