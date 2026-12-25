import os
from pathlib import Path
import unittest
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

    @unittest.skipUnless(os.environ.get('IPOD_TVOUT_FIXTURES'), 'Local firmware not supplied')
    def test_exact_fixtures(self):
        root=Path(os.environ['IPOD_TVOUT_FIXTURES'])
        for filename in ['IPOD-5.5-1.3patchedbylinka.bin','5g Firmware.bin']:
            orig=(root/filename).read_bytes()
            p=m.validate(orig)
            for mode in ('dac-only','redirect'):
                for standard in ('pal','ntsc'):
                    patched, metadata=m.patch(orig,mode,standard)
                    self.assertEqual(len(orig),len(patched))
                    self.assertEqual(m.word(patched,0x421c),m.checksum(patched,p))
                    allowed=bytearray(orig)
                    for lo,hi in [(0x421c,0x4220),(p.startup,p.startup+4),
                                  (p.marker+4,p.osos+p.osos_size)]:
                        allowed[lo:hi]=patched[lo:hi]
                    if mode=='redirect':
                        allowed[p.packet:p.packet+4]=patched[p.packet:p.packet+4]
                    self.assertEqual(bytes(allowed),patched)
                    self.assertEqual(m.branch_target(p.startup,m.word(patched,p.startup)),p.marker+4)
                    if mode=='redirect':
                        rd=int(metadata['redirect_stub'],16)
                        self.assertEqual(m.branch_target(p.packet,m.word(patched,p.packet)),rd)
                    else:
                        self.assertEqual(m.word(patched,p.packet),m.word(orig,p.packet))
                    self.assertEqual(m.sha(orig),p.sha256)


if __name__ == '__main__':
    unittest.main()
