"""Low-area clock-domain crossings for wide status words and counters.

Both helpers use one request/acknowledge toggle handshake. The destination
domain owns the request; the source domain loads a snapshot register on the
synchronized request edge and toggles the acknowledge; the destination copies
the snapshot once the synchronized acknowledge matches its request. The
snapshot therefore stays unchanged from at least two destination cycles before
it is sampled until at least two source cycles after.

Every handshake register is reset-less and starts from its configuration value,
so a reset of either domain cannot put the two toggles out of phase. All clock
groups in this design are declared asynchronous, so the snapshot paths are
untimed, as they are for every async FIFO's storage read here; the handshake
gives them at least two destination periods, far above any on-die route delay.
"""
from migen import *
from migen.genlib.cdc import MultiReg


class CounterMirror(Module):
    """Round-robin coherent mirror of source-domain counters into ``dst``.

    One shared snapshot register lives in ``src``; ``o[k]`` in ``dst`` is
    refreshed in turn, one value per round trip. Each published value is a
    value counter ``k`` really held (no torn words). The snapshot carries the
    index it was read from, and ``dst`` writes the slot named by that tag, so a
    value can never land in another counter's slot.

    Compared with a 2-stage ``MultiReg`` per counter this keeps one ``dst`` copy
    per counter plus one shared snapshot.
    """
    def __init__(self, values, src, dst="sys"):
        n = len(values)
        width = max(len(v) for v in values)
        self.o = [Signal(len(v), reset_less=True) for v in values]
        sync_s = getattr(self.sync, src)
        sync_d = getattr(self.sync, dst)

        ib = max(1, (n - 1).bit_length())
        idx = Signal(ib, reset_less=True)
        req = Signal(reset_less=True)
        req_s = Signal()
        req_s_d = Signal(reset_less=True)
        ack = Signal(reset_less=True)
        ack_d = Signal()
        snap = Signal(width, reset_less=True)
        snap_idx = Signal(ib, reset_less=True)
        for s in (idx, snap, snap_idx):
            s.attr.add("no_retiming")
        self.specials += [MultiReg(req, req_s, src), MultiReg(ack, ack_d, dst)]

        sync_s += [
            req_s_d.eq(req_s),
            If(req_s != req_s_d,
                snap.eq(Array(values)[idx] if n > 1 else values[0]),
                snap_idx.eq(idx),
                ack.eq(~ack)),
        ]
        # The first round trip after configuration copies the snapshot's
        # initial value (zero) into slot 0, which is harmless for counters.
        sync_d += If(ack_d == req,
            Case(snap_idx, {k: self.o[k].eq(snap) for k in range(n)}),
            If(idx == n - 1, idx.eq(0)).Else(idx.eq(idx + 1)),
            req.eq(~req))


class LeanBusSynchronizer(Module):
    """Coherent transfer of a wide word, a drop-in for ``BusSynchronizer``.

    The same handshake as ``CounterMirror`` with one value: no data
    ``MultiReg`` (Migen's version keeps two extra ``width``-bit copies) and no
    timeout re-request that could overlap an outstanding one.
    """
    def __init__(self, width, idomain, odomain):
        self.i = Signal(width)
        self.o = Signal(width, reset_less=True)
        if width == 1:
            self.specials += MultiReg(self.i, self.o, odomain)
            return
        self.submodules.mirror = CounterMirror([self.i], idomain, odomain)
        self.comb += self.o.eq(self.mirror.o[0])
