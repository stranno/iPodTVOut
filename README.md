# iPod TV-Out research (0.1.0)

**Experimental, unverified on hardware or in a full emulator.** This project is an
offline research tool, not a flasher or a confirmed TV mirroring solution. It only
accepts the exact two supplied firmware files by SHA-256. No Apple firmware,
resources, ROM or executable is included. Keep binary images private.

## Findings

Both containers have a `]ih[` header, a `!ATAsoso` image entry and a plain A32
(ARM) RetailOS reset vector. The OSOS entry gives a DRAM load address of
`0x10000000`; the additive byte checksum at file offset `0x421c` was independently
verified against both complete OSOS payloads. Treat file offsets, OSOS-relative
addresses and DRAM load addresses as distinct; the firmware also uses low aliases.

| Observation | 5.5G Linka 1.3 (file offsets) | supplied 5G (file offsets) |
|---|---:|---:|
| OSOS payload | `0x5000` | `0x4600` |
| OSOS size | `0x736000` | `0x727400` |
| OSOS checksum | `0x2c7c4fa7` | `0x2bfda581` |
| UI present routine | `0x169f44` | `0x164100` |
| Element/composition RPC wrapper | `0x28bb6c` | `0x281364` |
| Store of display ID in opcode-3 payload | `0x28bb88` | `0x281380` |
| After initial layer allocation | `0x1b5390` | `0x1ad0a0` |
| Formatted GENCMD wrapper | `0x28c664` | `0x281e5c` |
| Slideshow mode selection | `0x1cc7b8` | `0x1c4370` |
| Slideshow analog-output switch | `0x1cc6f0` | `0x1c42a8` |

The 5.5G display wrapper serializes its second argument (`r1`) as the first
32-bit word of a 32-byte opcode-3 request. The normal UI layer creation supplies
zero, which is also the display ID observed in the public emulator traces.
The slideshow routine explicitly associates mode 1 with display 0 and a
320x240 destination. Its TV modes 2 and 3 associate display 2 with 720x480
and 720x576 respectively. The slideshow path uses
`display_control %d dac=1 encoding=%d`. The encoding value for mode 3 is 1
(PAL) and otherwise 5 (NTSC). Two other code paths explicitly turn the DAC off.
The analogous functions were matched independently in both files by machine
instruction sequences and checked by disassembly.

This supports a *routing* hypothesis: UI updates may be routable to display 2,
provided the DAC is powered and the VideoCore firmware accepts the element.
It is not proof of an existing universal TV-out preference, and it is not
proof of simultaneous LCD/TV mirroring.

## Reference research

The 2026 [ipod-emulator](https://github.com/siggifly/ipod-emulator) project
boots Apple's own 5.5G RetailOS, and its maintainers report rendering the UI
and playing Brick. Its [display investigation](https://github.com/siggifly/ipod-emulator/blob/main/research/12-how-retailos-draws.md)
identifies this exact opcode-3 wrapper and confirms the first payload word
and resource handles in traces. Its [VideoCore runtime investigation](https://github.com/siggifly/ipod-emulator/blob/main/research/11-the-videocore-runtime.md)
explores the display command interface. The supplied 5.5G image matches the
reported OSOS-relative positions of the present and composition routines.
This project uses independent static inspection of the supplied binaries; it
contains no emulator implementation or copied proprietary firmware image.

## Offline use (Python 3.8+)

Read-only validation (safe; refuses unknown inputs):

```powershell
python .\ipod_tvout.py inspect 'D:\IPOD-5.5-1.3patchedbylinka.bin'
```

Generate a copy with only the DAC probe (does not change LCD routing):

```powershell
python .\ipod_tvout.py make 'D:\IPOD-5.5-1.3patchedbylinka.bin' 'D:\IPOD-5.5-tvout-dac-pal.bin' --mode dac-only --standard pal --acknowledge-untested
```

Generate a separate copy that also redirects *LCD-targeted* opcode-3 elements
from display 0 to display 2:

```powershell
python .\ipod_tvout.py make 'D:\IPOD-5.5-1.3patchedbylinka.bin' 'D:\IPOD-5.5-tvout-redirect-pal.bin' --mode redirect --standard pal --acknowledge-untested
```

`--standard ntsc` selects encoding 5. Use the original supplied file as input
each time, not an already modified copy. The code checks the full-file hash,
individual instruction signatures, available zero padding after an end
marker, and the OSOS checksum, never overwrites an input/output file, never
changes other images in the container, and recomputes the verified OSOS byte
sum. This does **not** establish that the ROM/loader will accept the modified
file. Test on a **disposable emulator disk image first**.

### Hypothesis and experiment boundaries

The first hook executes a short ARM stub after the initial UI-layer allocation,
when the VideoCore services should be available. If allocation returns a
negative value, the stub does not send anything. It calls the existing formatted
command transport with a literal `display_control 2 dac=1 encoding=1` (PAL),
restores registers needed by the original caller, and executes the displaced
literal load. The second hook operates only on the common element-add packet
and changes its LCD target to display 2. Existing nonzero targets remain intact.

These are deliberately separate interventions. Do not infer that DAC-only
should display the UI: it can result in a valid black video signal. Redirect
can leave the physical LCD blank/frozen, may render an unscaled/cropped picture,
may fail to initialize the physical encoder, and may not cover alternate game
rendering/overlay paths. The original video/slideshow routines may also disable
the DAC again. This is **redirection**, not mirroring; preserving the LCD would
require independent output objects and lifetime/synchronization management.
The stubs use verified zero tail padding within the OSOS length, but whether
that region remains executable at the intended point must be checked dynamically.
A real device may have additional signature/checksum/boot constraints.

### Validation plan (not yet run)

1. Boot the unmodified firmware in a disposable emulator image; record UI and
   game traces. With the 5.5G image, observe OSOS-relative PCs `0x164f44`,
   `0x286b6c`, `0x286b88`, `0x1b0390`, `0x287664`. Use the runtime alias/load
   address appropriate to the emulator. At the composition entry, `r1==0`
   denotes LCD, and the outgoing opcode-3 payload starts with that value.
2. Load a disposable image containing the DAC-only variant and confirm the
   new hook executes, GENCMD returns, and the UI still works. Record the
   command and its response. Do not assume a simulated DAC response is proof
   of physical behavior.
3. Test the redirect variant. Inspect opcode 3 after packet construction: LCD
   elements should now start with 2; already nonzero destinations should be
   unchanged. Test a menu and a game; inspect error replies, freezes and frame
   geometry. The emulator may model only one output and therefore cannot
   validate analog video; a display-ID-aware probe is needed.
4. Only after boot/trace validation on an emulator, consider physical testing
   on a recoverable spare iPod with a verified stock backup and a verified
   restore method, using the same composite cable/capture device that is known
   to work with native video. No direct flashing workflow is provided.

### Tests

`python -m unittest discover -s tests` runs the no-firmware tests. Optional
fixture validation uses the two local files (never commit them):

```powershell
$env:IPOD_TVOUT_FIXTURES='D:\'; python -m unittest discover -s tests
```

The source was verified with both exact user-supplied files and both modes and
encoding standards (8 variants). All modifications stayed within the OSOS
payload and verified OSOS checksum field, all branch targets were checked, and
both ARM stub variants were disassembled. These are static checks, not a
successful firmware boot or TV-out demonstration.
