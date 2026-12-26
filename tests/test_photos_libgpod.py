"""Optional independent parser/decoder check; mandatory in the Ubuntu CI job."""
import ctypes as C
from ctypes.util import find_library
import os
from pathlib import Path
import tempfile
import unittest

import ipod_photos as p


class GList(C.Structure):
    pass


GListPtr = C.POINTER(GList)
GList._fields_ = [("data", C.c_void_p), ("next", GListPtr), ("prev", GListPtr)]


class PhotoDB(C.Structure):
    _fields_ = [("photos", GListPtr), ("photoalbums", GListPtr), ("device", C.c_void_p)]


def values(node):
    while node:
        yield node.contents.data
        node = node.contents.next


class LibgpodTests(unittest.TestCase):
    def test_libgpod_reads_and_decodes_all_four_formats(self):
        name = find_library("gpod")
        if not name:
            if os.environ.get("REQUIRE_LIBGPOD") == "1":
                self.fail("libgpod is required for this CI job")
            self.skipTest("libgpod is not installed")
        gpod = C.CDLL(name)
        pixbuf = C.CDLL(find_library("gdk_pixbuf-2.0"))
        glib = C.CDLL(find_library("glib-2.0"))
        gobject = C.CDLL(find_library("gobject-2.0"))

        def signature(lib, name, args, restype):
            fn = getattr(lib, name)
            fn.argtypes, fn.restype = args, restype
            return fn

        parse = signature(gpod, "itdb_photodb_parse", [C.c_char_p, C.c_void_p], C.POINTER(PhotoDB))
        free = signature(gpod, "itdb_photodb_free", [C.POINTER(PhotoDB)], None)
        decode = signature(gpod, "itdb_thumb_to_pixbufs", [C.c_void_p, C.c_void_p], GListPtr)
        width = signature(pixbuf, "gdk_pixbuf_get_width", [C.c_void_p], C.c_int)
        height = signature(pixbuf, "gdk_pixbuf_get_height", [C.c_void_p], C.c_int)
        stride = signature(pixbuf, "gdk_pixbuf_get_rowstride", [C.c_void_p], C.c_int)
        channels = signature(pixbuf, "gdk_pixbuf_get_n_channels", [C.c_void_p], C.c_int)
        pixels = signature(pixbuf, "gdk_pixbuf_get_pixels", [C.c_void_p], C.POINTER(C.c_ubyte))
        unref = signature(gobject, "g_object_unref", [C.c_void_p], None)
        list_free = signature(glib, "g_list_free", [GListPtr], None)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "stage"
            p.build_stage(root, [], True, "test")
            # Only for this independent host-side test: give libgpod a model.
            # The normal importer never writes or replaces SysInfo on the image.
            device_path = root / "iPod_Control" / "Device"
            device_path.mkdir(parents=True)
            (device_path / "SysInfo").write_text("ModelNumStr: MA444\n")
            db = parse(os.fsencode(root), None)
            self.assertTrue(db, "libgpod rejected the generated Photo Database")
            try:
                self.assertEqual(len(list(values(db.contents.photos))), 3)
                self.assertEqual(len(list(values(db.contents.photoalbums))), 2)
                for photo_index, artwork in enumerate(values(db.contents.photos)):
                    thumb = C.cast(artwork, C.POINTER(C.c_void_p)).contents.value
                    pictures = decode(db.contents.device, thumb)
                    try:
                        dimensions = {(width(pic), height(pic)) for pic in values(pictures)}
                        self.assertEqual(dimensions, {(f.width, f.height) for f in p.FORMATS})
                        # The first diagnostic photo has a pure red band at these
                        # coordinates. Verify both the LCD and the field-ordered TV
                        # encoding against a decoder other than our own writer.
                        if photo_index == 0:
                            for pic in values(pictures):
                                dims = width(pic), height(pic)
                                point = {(320, 240): (220, 30), (720, 480): (480, 60)}.get(dims)
                                if point:
                                    x, y = point
                                    at = y * stride(pic) + x * channels(pic)
                                    rgb = pixels(pic)
                                    self.assertGreater(rgb[at], 220, f"red band {dims}")
                                    self.assertLess(rgb[at + 1], 40, f"green in red band {dims}")
                                    self.assertLess(rgb[at + 2], 40, f"blue in red band {dims}")
                    finally:
                        for pic in values(pictures):
                            unref(pic)
                        list_free(pictures)
            finally:
                free(db)
