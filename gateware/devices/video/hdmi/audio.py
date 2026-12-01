"""48 kHz stereo LPCM data islands for an RGB HDMI transmitter."""
from functools import reduce
from operator import xor

from migen import Array, Cat, Constant, If, Module, Mux, Signal
from migen.genlib.cdc import MultiReg


TERC4 = (0x29c, 0x263, 0x2e4, 0x2e2, 0x171, 0x11e, 0x18e, 0x13c,
         0x2cc, 0x139, 0x19c, 0x2c6, 0x28e, 0x271, 0x163, 0x2c3)
CONTROL = (0x354, 0x0ab, 0x154, 0x2ab)


def byte_word(*values):
    return sum(value << (8 * i) for i, value in enumerate(values))


def ecc_step(state, bit):
    return (state >> 1) ^ Mux(state[0] ^ bit, 0x83, 0)


class HDMIAudio(Module):
    def __init__(self, tx, pixels):
        # Assemble four consecutive frames at the DAC boundary. The mailbox
        # remains stable for 83 us while its toggle crosses the clock boundary.
        index = Signal(2)
        block = Signal(max=192)
        staging = Signal(128)
        mailbox = Signal(128)
        first = Signal(8)
        toggle = Signal()
        self.sync += If(tx.frame_strobe,
            staging.eq(Cat(staging[32:], tx.frame_sample)), index.eq(index + 1),
            block.eq(Mux(block == 191, 0, block + 1)),
            If(index == 3, mailbox.eq(Cat(staging[32:], tx.frame_sample)),
               first.eq(block - 3), toggle.eq(~toggle)))
        changed = Signal()
        self.specials += MultiReg(toggle, changed, 'hdmi_pix')
        seen, pending = Signal(), Signal()
        samples, base = Signal(128), Signal(8)
        sync = self.sync.hdmi_pix
        # N=6144: one CTS interval spans exactly 48 audio frames.
        ticks, cts = Signal(20), Signal(20)
        measuring, acr = Signal(), Signal()
        sync += ticks.eq(ticks + 1)
        x, y = pixels.x, pixels.y
        width, height = pixels.width, pixels.height
        end = pixels.line_last
        # Mode timing is stable across the line. Count locally during blanking
        # so packet serializers need only six-bit comparisons on each pixel.
        enough, last_active = Signal(), Signal(12)
        video_pre_x, video_guard_x = Signal(12), Signal(12)
        sync += [enough.eq(end >= width + 61), last_active.eq(width - 1),
                 video_pre_x.eq(end - 9), video_guard_x.eq(end - 1)]
        blank = Signal(6, reset=63)
        sync += If((x == last_active) & enough, blank.eq(0)
            ).Elif(blank < 48, blank.eq(blank + 1))
        load = blank == 13
        info, avi = Signal(), Signal()
        sync += If(pixels.frame_start, info.eq(1), avi.eq(1))
        header = Signal(24)
        payload = [Signal(56) for _ in range(4)]
        audio_words = []
        for i in range(4):
            left, right = samples[32*i:32*i+16], samples[32*i+16:32*i+32]
            # IEC 60958 consumer PCM: channel number, 48 kHz, 16 bits.
            flags = []
            for channel, pcm in enumerate((left, right), 1):
                status_word = (channel << 20) | (2 << 24) | (2 << 32)
                status = reduce(lambda a,b: a | b,
                                [base == bit-i for bit in range(i, 40, 4)
                                 if status_word & (1 << bit)] or [Constant(0)])
                flags.append(Cat(Constant(0, 2), status, reduce(xor, pcm) ^ status))
            audio_words.append(Cat(Constant(0, 8), left, Constant(0, 8), right, *flags))
        acr_word = Cat(Constant(0, 8), cts[16:20], Constant(0, 4), cts[8:16],
                       cts[:8], Constant(0, 8), Constant(0x18, 8), Constant(0, 8))
        # InfoFrames use RGB with unspecified VIC and stereo stream coding.
        def infoframe(kind, version, length, first_byte):
            checksum = -(kind + version + length + first_byte) & 255
            return [header.eq(byte_word(kind, version, length)),
                    payload[0].eq(byte_word(checksum, first_byte)),
                    *[p.eq(0) for p in payload[1:]]]
        sync += If(load,
            If(pending, header.eq(0xf02 | ((base == 0) << 20)),
                  *[p.eq(w) for p,w in zip(payload,audio_words)], pending.eq(0))
            .Elif(acr, header.eq(1), *[p.eq(acr_word) for p in payload], acr.eq(0))
            .Elif(info, *infoframe(0x84, 1, 10, 1), info.eq(0))
            .Elif(avi, *infoframe(0x82, 2, 13, 0), avi.eq(0))
            .Else(header.eq(0), *[p.eq(0) for p in payload]))
        sync += If(changed != seen,
            seen.eq(changed), samples.eq(mailbox), base.eq(first), pending.eq(1),
            If((first == 0) | (first == 48) | (first == 96) | (first == 144),
               ticks.eq(0), measuring.eq(1), acr.eq(measuring), cts.eq(ticks + 1)))

        island = (blank >= 14) & (blank < 46)
        nibbles = [[], [], []]
        for i, word in enumerate([header, *payload]):
            parity = Signal(8)
            stride = 1 if i == 0 else 2
            use_ecc = blank >= 14 + len(word)//stride
            bits = Mux(use_ecc, parity[:stride], word[:stride])
            if i == 0:
                nibbles[0] = [pixels.hsync, pixels.vsync, bits, Constant(1)]
            else:
                nibbles[1].append(bits[0])
                nibbles[2].append(bits[1])
            step = ecc_step(parity, word[0])
            if stride == 2:
                # Keep an explicit intermediate to bound expression width.
                middle = Signal(8)
                self.comb += middle.eq(step)
                step = ecc_step(middle, word[1])
            sync += If(load, parity.eq(0)).Elif(island,
                word.eq(word >> stride),
                parity.eq(Mux(use_ecc, parity >> stride, step)))

        pre = (blank >= 4) & (blank < 12)
        guard = ((blank >= 12) & (blank < 14)) | ((blank >= 46) & (blank < 48))
        next_active = Signal()
        sync += next_active.eq((y < height - 1) | (y == pixels.frame_last))
        vp = enough & next_active & (x >= video_pre_x) & (x < video_guard_x)
        vg = enough & next_active & (x >= video_guard_x)
        self.override = pre | guard | island | vp | vg
        self.symbols = []
        table = Array(Constant(w, 10) for w in TERC4)
        ctrl = Cat(pixels.hsync, pixels.vsync)
        for lane in range(3):
            control = (Array(CONTROL)[ctrl], CONTROL[1], Mux(pre, CONTROL[1], CONTROL[0]))[lane]
            di_guard = table[Cat(ctrl, Constant(3, 2))] if lane == 0 else 0x133
            self.symbols.append(Mux(island, table[Cat(*nibbles[lane])],
                Mux(guard, di_guard, Mux(vg, (0x2cc, 0x133, 0x2cc)[lane], control))))
