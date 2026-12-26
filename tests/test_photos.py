from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

import ipod_photos as p


class PhotoTests(unittest.TestCase):
    def test_pixel_encodings(self):
        image = Image.new("RGB", (3, 1))
        image.putdata([(255, 0, 0), (0, 255, 0), (0, 0, 255)])
        self.assertEqual(p.rgb565(image), bytes.fromhex("00 f8 e0 07 1f 00"))
        image = Image.new("RGB", (2, 4))
        for y, colour in enumerate(("black", "red", "white", "blue")):
            image.paste(colour, (0, y, 2, y + 1))
        self.assertEqual(p.uyvy_fields(image), bytes([
            128, 16, 128, 16, 128, 235, 128, 235,   # even rows
            90, 82, 240, 82, 240, 41, 110, 41,     # odd rows
        ]))

    def test_qvga_aspect_and_alpha(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "portrait.png"
            Image.new("RGBA", (40, 80), (255, 0, 0, 128)).save(path)
            img = p.qvga_photo(path)
            self.assertEqual(img.size, (320, 240))
            self.assertEqual(img.getpixel((0, 120)), (0, 0, 0))
            self.assertEqual(img.getpixel((160, 120)), (128, 0, 0))

    def test_qvga_exif_orientation(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "rotate.jpg"
            img = Image.new("RGB", (40, 80), "red")
            exif = img.getexif()
            exif[274] = 6
            img.save(path, exif=exif)
            qvga = p.qvga_photo(path)
            # Landscape source after the EXIF rotation.
            self.assertGreaterEqual(qvga.getpixel((0, 120))[0], 250)
            self.assertEqual(qvga.getpixel((160, 0)), (0, 0, 0))

    def test_stage_and_split(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "stage"
            result = p.build_stage(root, [], True, "Prueba de TV", container_limit=691200)
            self.assertEqual(result["photos"], 3)
            self.assertEqual(result["albums"], ["Photo Library", "Prueba de TV"])
            self.assertEqual(result["thumbnail_files"], 6)
            self.assertEqual((root / "Photos/Thumbs/F1024_1.ithmb").stat().st_size, 3 * 153600)
            self.assertEqual((root / "Photos/Thumbs/F1019_3.ithmb").stat().st_size, 691200)
            self.assertEqual(p.verify_stage(root), result)
            # Refuse to overwrite an existing staging folder.
            with self.assertRaises(FileExistsError):
                p.build_stage(root, [], True, "test")
            self.assertEqual(p.verify_stage(root), result)
            # Detect broken payload and broken offsets, not just a plausible header.
            path = root / "Photos/Thumbs/F1019_3.ithmb"
            contents = path.read_bytes()
            path.write_bytes(contents[:-1])
            with self.assertRaisesRegex(ValueError, "Length mismatch"):
                p.verify_stage(root)
            path.write_bytes(contents)
            db = root / p.PHOTO_DB
            data = bytearray(db.read_bytes())
            loc = data.index(b"mhni")
            data[loc + 20] = 1
            db.write_bytes(data)
            with self.assertRaisesRegex(ValueError, "Invalid offset"):
                p.verify_stage(root)

    def test_bad_image_cleans_staging(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "stage"
            bad = Path(temp) / "bad.jpg"
            bad.write_bytes(b"not an image")
            with self.assertRaises(OSError):
                p.build_stage(root, [bad], False, "test")
            self.assertFalse(root.exists())

    def test_real_input_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / "source"
            folder.mkdir()
            Image.new("RGB", (800, 600), "blue").save(folder / "b.png")
            Image.new("RGB", (320, 240), "green").save(folder / "a.jpg")
            (folder / "ignore.txt").write_text("ignored")
            photos = p.collect_sources([str(folder), str(folder / "a.jpg")])
            self.assertEqual([x.name for x in photos], ["a.jpg", "b.png"])
            root = Path(temp) / "stage"
            result = p.build_stage(root, photos, False, "")
            self.assertEqual(result["photos"], 2)
            self.assertEqual(result["albums"], ["Photo Library"])


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source.img"
        self.source.write_bytes(b"original image")
        self.output = self.root / "output.img"
        self.files = {}
        self.corrupt = False
        self.existing = False

    def fake_boot(self, program, *args):
        self.assertEqual(program, "ipod-boot")
        if args[0] == "put-files":
            self.assertNotEqual(args[1], self.source)
            self.assertEqual(args[1].read_bytes(), self.source.read_bytes())
            stage = args[2]
            self.files = {"/" + f.relative_to(stage).as_posix().upper(): f.read_bytes()
                          for f in stage.rglob("*") if f.is_file()}
            args[1].write_bytes(b"modified copy")
            return ""
        self.assertEqual(args[0], "fat")
        if args[2] == "tree":
            if args[1] == self.source:
                if self.existing:
                    return "/PHOTOS/Photo Database\tclus=3\tsize=123\tlba0=24\n"
                return "/PHOTOS/\tclus=3\tsize=0\tlba0=24\n"
            return "".join(f"{name}\tclus=12\tsize={len(data)}\tlba0=21\n"
                           for name, data in self.files.items())
        self.assertEqual(args[2], "cat")
        data = self.files[args[3]]
        args[4].write_bytes(data[:-1] if self.corrupt else data)
        return ""

    def test_import_publishes_only_verified_copy(self):
        with patch.object(p, "boot_command", side_effect=self.fake_boot):
            result = p.import_image(self.source, self.output, [], True, "test", "ipod-boot")
        self.assertEqual(self.source.read_bytes(), b"original image")
        self.assertEqual(self.output.read_bytes(), b"modified copy")
        self.assertTrue(result["readback_verified"])
        self.assertEqual(result["photos"], 3)
        self.assertFalse(list(self.root.glob(".ipod-photos-*")))

    def test_readback_failure_removes_partial_output(self):
        self.corrupt = True
        with patch.object(p, "boot_command", side_effect=self.fake_boot):
            with self.assertRaisesRegex(ValueError, "Read-back mismatch"):
                p.import_image(self.source, self.output, [], True, "test", "ipod-boot")
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.root.glob(".ipod-photos-*")))
        self.assertEqual(self.source.read_bytes(), b"original image")

    def test_existing_library_and_existing_output_are_refused(self):
        self.existing = True
        with patch.object(p, "boot_command", side_effect=self.fake_boot):
            with self.assertRaisesRegex(ValueError, "existing Photos library"):
                p.import_image(self.source, self.output, [], True, "test", "ipod-boot")
        self.assertFalse(self.output.exists())
        self.output.write_bytes(b"do not overwrite")
        with patch.object(p, "boot_command") as runner:
            with self.assertRaisesRegex(ValueError, "Output already exists"):
                p.import_image(self.source, self.output, [], True, "test", "ipod-boot")
            runner.assert_not_called()
        self.assertEqual(self.output.read_bytes(), b"do not overwrite")


if __name__ == "__main__":
    unittest.main()
