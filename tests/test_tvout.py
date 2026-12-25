import os
from pathlib import Path
import unittest
import tempfile
import zipfile
import ipod_tvout as m


class StaticTests(unittest.TestCase):
    def test_branch_round_trip(self):
        for at, target in [(0x100,0x500), (0x760000,0x280000), (0x160000,0x730000)]:
            for link in (False, True):
                self.assertEqual(m.branch_target(at, m.branch(at, target, link)), target)
        with self.assertRaises(ValueError):
            m.branch(0, 3)
        with self.assertRaises(ValueError):
            m.branch(0, 0x4000000)

    def test_unsupported(self):
        with self.assertRaisesRegex(ValueError, 'Unsupported exact input'):
            m.validate(b'not firmware')

    def test_stubs(self):
        for p in m.PROFILES:
            at = p.marker+4
            for standard, encoding in [('pal',1),('ntsc',5)]:
                stub=m.build_dac_stub(p,at,standard)
                self.assertEqual(m.branch_target(at+8,m.word(stub,8)),at+40)
                self.assertEqual(m.branch_target(at+32,m.word(stub,32)),p.gencmd)
                self.assertEqual(m.branch_target(at+48,m.word(stub,48)),p.startup+4)
                self.assertEqual(m.word(stub,52),p.startup_literal)
                self.assertEqual(stub[56:],f'display_control 2 dac=1 encoding={encoding}'.encode()+b'\0')
                rd=(at+len(stub)+3)&~3
                s=m.build_redirect_stub(p,rd)
                self.assertEqual(m.word(s,0),0xe3510000)
                self.assertEqual(m.word(s,4),0x03a01002)
                self.assertEqual(m.word(s,8),0xe58d1028)
                self.assertEqual(m.branch_target(rd+12,m.word(s,12)),p.packet+4)

    def _check_variants(self, orig):
        p = m.validate(orig)
        for mode in ('dac-only', 'redirect'):
            for standard in ('pal', 'ntsc'):
                with self.subTest(profile=p.name, mode=mode, standard=standard):
                    patched, metadata = m.patch(orig, mode, standard)
                    self.assertEqual(len(orig), len(patched))
                    self.assertEqual(m.word(patched, 0x421c), m.checksum(patched, p))
                    allowed = bytearray(orig)
                    for lo, hi in [(0x421c, 0x4220), (p.startup, p.startup+4),
                                   (p.marker+4, p.osos+p.osos_size)]:
                        allowed[lo:hi] = patched[lo:hi]
                    if mode == 'redirect':
                        allowed[p.packet:p.packet+4] = patched[p.packet:p.packet+4]
                    self.assertEqual(bytes(allowed), patched)
                    self.assertEqual(m.branch_target(p.startup, m.word(patched, p.startup)), p.marker+4)
                    if mode == 'redirect':
                        rd = int(metadata['redirect_stub'], 16)
                        self.assertEqual(m.branch_target(p.packet, m.word(patched, p.packet)), rd)
                    else:
                        self.assertEqual(m.word(patched, p.packet), m.word(orig, p.packet))
                    self.assertEqual(m.sha(orig), p.sha256)

    @unittest.skipUnless(os.environ.get('IPOD_TVOUT_FIXTURES'), 'Local firmware not supplied')
    def test_exact_fixtures(self):
        root = Path(os.environ['IPOD_TVOUT_FIXTURES'])
        for filename in ['IPOD-5.5-1.3patchedbylinka.bin', '5g Firmware.bin']:
            self._check_variants((root/filename).read_bytes())

    @unittest.skipUnless(os.environ.get('IPOD_TVOUT_FIXTURES'), 'Local firmware not supplied')
    def test_official_ipsw(self):
        path = Path(os.environ['IPOD_TVOUT_FIXTURES']) / 'iPod_25.1.3.ipsw'
        if not path.is_file():
            self.skipTest('Official IPSW not supplied')
        source = m.read_input(path)
        self.assertEqual(m.validate(source.data).name, '5.5G Apple 1.3')
        self.assertEqual(m.word(source.data, 0x421c), 0x2c7c48f3)
        self.assertEqual(source.member, 'Firmware-25.6.3')
        self.assertIsNotNone(source.manifest)
        self._check_variants(source.data)

        with tempfile.TemporaryDirectory() as tmp:
            for mode in ('dac-only', 'redirect'):
                with self.subTest(mode=mode):
                    out = Path(tmp) / (mode + '.ipsw')
                    patched, _ = m.patch(source.data, mode, 'pal')
                    m.write_output(out, patched, source)
                    with zipfile.ZipFile(out) as archive:
                        self.assertIsNone(archive.testzip())
                        self.assertEqual(archive.namelist(), [source.member, 'manifest.plist'])
                    repacked = m.read_input(out)
                    self.assertEqual(repacked.data, patched)
                    self.assertEqual(repacked.member, source.member)
                    self.assertEqual(repacked.manifest, source.manifest)
                    with self.assertRaises(FileExistsError):
                        m.write_output(out, patched, source)
                    with self.assertRaisesRegex(ValueError, 'Unsupported exact input'):
                        m.validate(repacked.data)
                    # Original NOR updater and resources must stay byte-for-byte identical.
                    self.assertEqual(patched[0x73b000:], source.data[0x73b000:])
                    self.assertEqual(patched[0x4250:0x4278], source.data[0x4250:0x4278])

            raw = Path(tmp) / 'stock.bin'
            m.write_output(raw, source.data, source)
            self.assertEqual(m.read_input(raw).data, source.data)
            self.assertEqual(m.validate(m.read_input(raw).data).name, '5.5G Apple 1.3')

    def test_bad_ipsw(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i, files in enumerate([
                {'manifest.plist': b''},
                {'Firmware-25.6.3': b'bad size'},
                {'Firmware-25.6.3': b'', 'Firmware-20.6.3': b''},
                {'Firmware-25.6.3': b'', 'unknown': b''},
            ]):
                path = root / (str(i) + '.ipsw')
                with zipfile.ZipFile(path, 'w') as archive:
                    for name, data in files.items():
                        archive.writestr(name, data)
                with self.subTest(files=list(files)):
                    with self.assertRaises(ValueError):
                        m.read_input(path)
            raw = m.FirmwareInput(b'raw')
            with self.assertRaisesRegex(ValueError, 'requires an IPSW input'):
                m.write_output(root/'from-raw.ipsw', raw.data, raw)
            self.assertFalse((root/'from-raw.ipsw').exists())


if __name__ == '__main__':
    unittest.main()
