"""Transaction arbitration for the untagged, single-beat DDR3 user interface."""
from migen import Cat, Constant, If, Mux, NextState, NextValue, Signal
from litex.gen import LiteXModule
from gateware.machines.mega138k_ae350.onehot_fsm import OneHotFSM
from litex.soc.interconnect import stream


def perf_counters(module, flags, clear, prefix, enabled=True):
    """32-bit debug counters, one per flag, each adding its registered value.

    A flag may be several bits wide (a per-cycle amount). Returns the counter
    signals; ``clear`` zeroes them all. Disabled, it returns constant zeros
    and adds no logic.
    """
    if not enabled:
        return [Constant(0, 32) for _ in flags]
    out = []
    for k, flag in enumerate(flags):
        fq = Signal(len(flag), reset=0, name=f"{prefix}_f{k}")
        lo = Signal(17, reset_less=True, name=f"{prefix}_lo{k}")
        hi = Signal(16, reset_less=True, name=f"{prefix}_hi{k}")
        v = Signal(32, name=f"{prefix}{k}")
        module.sync += [
            fq.eq(flag),
            If(clear,
                lo.eq(0), hi.eq(0),
            ).Else(
                lo.eq(lo[:16] + fq),
                If(lo[16], hi.eq(hi + 1)),
            ),
        ]
        module.comb += v.eq(Cat(lo[:16], hi))
        out.append(v)
    return out


class DDRMemoryArbiter(LiteXModule):
    """One registered round-robin grant across CPU, video and network.

    A single arbitration level avoids a ready/command/ready cone through
    cascaded arbiters. An accepted untagged read keeps its owner until its
    actual response, regardless of a client's subsequent pending level.

    Each port has at most one read in flight, and a port with an
    outstanding read is not granted again until that read returns, so every
    client sees the same per-port ordering as with a single global read.
    The GFX port may keep up to ``gfx_reads`` reads in flight and the CPU
    port up to ``cpu_reads`` (its next-block prefetch); their responses also
    return in each port's issue order. Accepted writes are published as a
    snoop so that the CPU port's prefetch buffer stays coherent.
    Different ports' reads and writes overlap in the controller's command
    queue. The controller returns reads in command order, so each read takes
    a sequence number at issue and a return counter selects the owner of
    each response.

    Accepted commands are posted into one output register that alone drives
    the DDR controller. Client readiness therefore depends only on arbiter
    registers, never on the controller's ready or another client's command.
    A port is regranted at most every other cycle either way.
    """
    def __init__(self,memory,cpu,video,network,usb=None,gfx2d=None,router=None,video_priority=False,
                 gfx_reads=1,cpu_reads=1,perf=True):
        from migen import Array, Cat, Case
        self.cpu_pending, self.video_pending, self.network_pending = Signal(), Signal(), Signal()
        self.cpu_commands, self.video_commands, self.network_commands = Signal(32), Signal(32), Signal(32)
        ports = [cpu]
        pending = [self.cpu_pending]
        counts = [self.cpu_commands]
        video_idx = None
        if video is not None:
            video_idx = len(ports)
            ports.append(video)
            pending.append(self.video_pending)
            counts.append(self.video_commands)
        if network is not None:
            ports.append(network)
            pending.append(self.network_pending)
            counts.append(self.network_commands)
        self.usb_pending = Signal()
        self.usb_commands = Signal(32)
        if usb is not None:
            ports.append(usb)
            pending.append(self.usb_pending)
            counts.append(self.usb_commands)
        self.gfx2d_commands = Signal(32)
        if gfx2d is not None:
            ports.append(gfx2d)
            # GFX holds its buffered command valid until accepted, even before grant.
            # Requesting on engine busy would hold the grant during computation.
            pending.append(gfx2d.cmd_en)
            counts.append(self.gfx2d_commands)
        self.router_pending = Signal()
        self.router_commands = Signal(32)
        if router is not None:
            ports.append(router)
            pending.append(self.router_pending)
            counts.append(self.router_commands)
        # Client pending levels come from distant domains and modules; the
        # grant logic sees them one cycle late. A stale level at most offers
        # one unused grant, which the next cycle withdraws.
        pend_q=[Signal() for _ in pending]
        video_prio_q=Signal()
        video_prio_q.attr.add(("syn_preserve", 1))
        self.sync += [video_prio_q.eq(self.video_pending if video_priority else 0),
                      *[q.eq(p) for q,p in zip(pend_q,pending)]]
        # Reads each port may keep in flight. A port at its limit is not
        # eligible for a grant; its reservation would only block the others
        # until a response. own: any read in flight; full: at the limit.
        limits=[1]*len(ports)
        limits[0]=cpu_reads
        if gfx2d is not None:
            gfx_idx = len(ports) - (2 if router is not None else 1)
            limits[gfx_idx]=gfx_reads
        own=[Signal() for _ in ports];full=[Signal() for _ in ports]
        pending=[Signal() for _ in ports]
        self.comb += [e.eq(q & ~f) for e,q,f in zip(pending,pend_q,full)]
        def _choice_match(previous, target):
            rank = (target - previous - 1) % len(ports)
            higher = [(previous + 1 + r) % len(ports) for r in range(rank)]
            expr = Constant(1, 1) if target == previous else pending[target]
            for h in higher:
                expr = expr & ~pending[h]
            return expr
        chosen_oh = [Signal() for _ in ports]
        grant_next_oh = [Signal() for _ in ports]
        self.max_video_wait=Signal(32);self.unexpected_response=Signal()
        self.read_pending=busy=Signal()
        self.comb += busy.eq(Cat(*own)!=0)
        # Sequence numbers distinguish up to 2**seq_bits outstanding reads,
        # at least the sum of the per-port limits.
        seq_bits=max(1,(sum(limits)-1).bit_length())
        issue_seq=Signal(seq_bits);ret_seq=Signal(seq_bits)
        seq=[Signal(seq_bits) for _ in ports];match=[Signal() for _ in ports]
        id_bits=(len(ports)-1).bit_length()
        grant,owner,last=Signal(id_bits),Signal(id_bits),Signal(id_bits,reset=len(ports)-1)
        valid=Signal();chosen=Signal(id_bits)
        any_pending=Signal();active=Signal();command=Signal()
        selected_pending=Array(pending)[grant]
        def select(field):return Array([getattr(p,field) for p in ports])[grant]
        read=Signal()
        out_valid_ctrl = Signal(reset=0, name="arb_out_valid_ctrl")
        out_valid_rdy = [Signal(reset=0, name=f"arb_out_vld_rdy{i}") for i in range(len(ports))]
        out_valid_mem = Signal(reset=0, name="arb_out_valid_mem")
        out_free_ctrl = Signal(reset=1, name="arb_out_free_ctrl")
        out_free_data = [Signal(reset=1, name=f"arb_out_free_d{k}") for k in range(8)]
        for _s in (out_valid_ctrl, *out_valid_rdy, out_valid_mem,
                   out_free_ctrl, *out_free_data):
            _s.attr.add(("syn_preserve", 1))
        out_read=Signal(reset_less=True);issued=Signal()
        out={field:Signal(len(getattr(memory,field)),reset_less=True)
             for field in ('addr','cmd','wr_data','wr_data_mask')}
        # Per-port readiness and response ownership are registered from the
        # next arbiter state, so each client's handshake starts at arbiter
        # registers.
        ready=[Signal() for _ in ports]
        ready_q=[Signal() for _ in ports]
        ready_q_rdy=[Signal() for _ in ports]
        for s in ready_q_rdy:
            s.attr.add(("syn_preserve", 1))
        hit=[Signal() for _ in ports]
        # One-hot copy of grant for the wide payload mux, so the binary
        # grant register does not fan out across every payload bit.
        grant_sel=[Signal(reset_less=True) for _ in ports]
        for s in grant_sel:
            s.attr.add(("syn_maxfan", 32))
        valid_next=Signal();grant_next=Signal(id_bits)
        out_valid_next=Signal()
        raw_cmd = Signal(name="arb_raw_cmd")
        out_vld_nxt_rdy = [Signal(name=f"arb_ov_nxt_rdy{i}") for i in range(len(ports))]
        for s in out_vld_nxt_rdy:
            s.attr.add(("syn_keep", 1))
        # Next state assuming no command this cycle. An accepted command
        # clears valid_next, so it only needs to gate readiness at the end.
        valid_idle=Signal()
        # Priority applies only while video can be granted; a video read in
        # flight must not hold the grant away from the other clients.
        video_prio=Signal()
        self.comb += video_prio.eq((video_prio_q & ~full[video_idx]) if video_idx is not None else 0)
        rr_oh = [Signal() for _ in ports]
        self.comb += [
            *[
                Case(last, {prev: rr_oh[i].eq(_choice_match(prev, i)) for prev in range(len(ports))})
                for i in range(len(ports))
            ],
            *[
                chosen_oh[i].eq(Mux(video_prio, Constant(1 if i == video_idx else 0, 1), rr_oh[i]))
                for i in range(len(ports))
            ],
        ]
        for bit in range(id_bits):
            ones = [chosen_oh[i] for i in range(len(ports)) if (i >> bit) & 1]
            expr = ones[0] if ones else Constant(0, 1)
            for term in ones[1:]:
                expr = expr | term
            self.comb += chosen[bit].eq(expr)
        self.comb += [any_pending.eq(Cat(*pending)!=0),
            # The registered grant owns readiness. Pending selects the next
            # grant; cmd_en remains the validity qualifier for acceptance.
            active.eq(Cat(*ready)!=0),read.eq(select('cmd')==1),
            # Writers raise cmd_en together with their data only after seeing
            # ready, so readiness must not depend on either enable.
            command.eq(raw_cmd & ~out_valid_ctrl),
            valid_idle.eq(valid),grant_next.eq(grant),
            If(~valid & any_pending,valid_idle.eq(1),grant_next.eq(chosen)),
            If(valid & ~selected_pending,valid_idle.eq(0)),
            *[grant_next_oh[i].eq(Mux(~valid & any_pending, chosen_oh[i], grant == i)) for i in range(len(ports))],
            valid_next.eq(valid_idle & ~command),
            # A command is only possible with the slot empty, and the slot
            # can only issue when full, so each side needs one term only.
            raw_cmd.eq(Cat(*[q & p.cmd_en for q,p in zip(ready_q,ports)])!=0),
            out_valid_next.eq(Mux(out_valid_ctrl,~issued,raw_cmd)),
            *[v.eq(Mux(out_valid_ctrl,~issued,Cat(*[q & p.cmd_en for q,p in zip(ready_q_rdy,ports)])!=0))
              for v in out_vld_nxt_rdy],
            *[getattr(memory,field).eq(value) for field,value in out.items()],
            memory.burst.eq(0),
            # Gowin DDR3 gw_cmd0 registers cmd_en and accepts one extra cycle after
            # cmd_ready (~full) falls (cmd_push = app_en & ~(full_r & full_rr)).
            # Never assert cmd_en while cmd_ready is low, or phantom commands enter
            # gw_cmd0 without matching wr_data_en or arbiter issue tracking.
            memory.cmd_en.eq(out_valid_mem & memory.cmd_ready & (out_read | memory.wr_data_rdy)),
            memory.wr_data_en.eq(out_valid_mem & ~out_read & memory.cmd_ready & memory.wr_data_rdy),
            memory.wr_data_end.eq(memory.wr_data_en),
            issued.eq(memory.cmd_en)]
        # The payload loads whenever the slot is free, so its enable is a
        # register and not the selected client's command decode.
        def select_onehot(field):
            terms=[Mux(s,getattr(p,field),0) for s,p in zip(grant_sel,ports)]
            value=terms[0]
            for t in terms[1:]:
                value=value|t
            return value
        self.sync += [
            *[s.eq(grant_next_oh[i]) for i,s in enumerate(grant_sel)],
            If(out_free_ctrl,
               out['addr'].eq(select_onehot('addr')),
               out['cmd'].eq(select_onehot('cmd')),
               out_read.eq(read)),
            *[
                If(out_free_data[k],
                   out['wr_data'][32 * k:32 * (k + 1)].eq(select_onehot('wr_data')[32 * k:32 * (k + 1)]),
                   out['wr_data_mask'][4 * k:4 * (k + 1)].eq(select_onehot('wr_data_mask')[4 * k:4 * (k + 1)]),
                )
                for k in range(8)
            ],
            out_valid_ctrl.eq(out_valid_next),
            *[r.eq(nxt) for r,nxt in zip(out_valid_rdy,out_vld_nxt_rdy)],
            out_valid_mem.eq(out_valid_next),
            out_free_ctrl.eq(~out_valid_next),
            *[out_free_data[k].eq(~out_valid_next) for k in range(8)]]
        # Read responses are registered once beside the controller, one cycle
        # after the raw response; each port's valid is its own register.
        rd_data_q=Signal(len(memory.rd_data),reset_less=True)
        rd_valid_q=[Signal() for _ in ports]
        self.sync += rd_data_q.eq(memory.rd_data)
        # The registered readiness assumes no command this cycle; a command
        # always fills the output slot, so gating with out_valid withdraws it
        # in the following cycle without client enables reaching the register.
        # Without a command the slot's next state is out_valid & ~issued, so
        # the same gate also covers a slot still waiting for the controller.
        # Write snoop: a write accepted from any port, with its block, one
        # cycle later (the output register holds its address then).
        self.wr_snoop=Signal();self.wr_snoop_blk=Signal(26)
        self.sync += self.wr_snoop.eq(command & ~read)
        self.comb += self.wr_snoop_blk.eq(out['addr'][3:29])
        self.sync += [
            If(command & read,issue_seq.eq(issue_seq+1)),
            If(memory.rd_data_valid,ret_seq.eq(ret_seq+1))]
        for i,p in enumerate(ports):
            # Once granted, this port's command is the selected command.
            port_fire = Signal()
            # Readiness also assumes the port is below its read limit. A
            # grant only goes to such a port, so this term only matters on
            # the cycle the port's last allowed read is accepted.
            full_idle = Signal()
            pop = Signal()
            push = Signal()
            self.comb += [ready[i].eq(ready_q[i] & ~out_valid_rdy[i]),
                port_fire.eq(ready_q[i] & ~out_valid_ctrl & p.cmd_en),
                pop.eq(memory.rd_data_valid & match[i]),
                push.eq(port_fire & (p.cmd == 1)),
                full_idle.eq(full[i] & ~pop),
                p.cmd_ready.eq(ready[i]),p.wr_data_rdy.eq(ready[i]),
                p.rd_data.eq(rd_data_q),p.rd_data_valid.eq(rd_valid_q[i])]
            if limits[i] == 1:
                self.comb += [match[i].eq(own[i] & (seq[i] == ret_seq)),
                              full[i].eq(own[i])]
                self.sync += If(push, own[i].eq(1), seq[i].eq(issue_seq)
                            ).Elif(pop, own[i].eq(0))
            else:
                # In-order queue of this port's sequence numbers. The head
                # entry is kept in its own register and the occupancy as a
                # thermometer code, so a response match updates own/full
                # through one LUT level instead of a ring read, a compare
                # and a counter.
                L = limits[i]
                ring = [Signal(seq_bits) for _ in range(L)]
                wp = Signal(max=L); rp = Signal(max=L)
                rp1 = Signal(max=L)
                head = Signal(seq_bits)
                occ = Signal(L, reset=0)   # occ[k]: more than k reads queued
                grow = Signal(); shrink = Signal()
                self.comb += [match[i].eq(own[i] & (head == ret_seq)),
                              rp1.eq(Mux(rp == L - 1, 0, rp + 1)),
                              grow.eq(push & ~pop), shrink.eq(pop & ~push),
                              own[i].eq(occ[0]), full[i].eq(occ[L - 1])]
                self.sync += [
                    If(push, Array(ring)[wp].eq(issue_seq),
                       wp.eq(Mux(wp == L - 1, 0, wp + 1))),
                    If(pop, rp.eq(rp1),
                       # The new head is the next queued entry, or the read
                       # pushed now when this was the only one.
                       head.eq(Mux(occ[1], Array(ring)[rp1], issue_seq)),
                    ).Elif(push & ~occ[0], head.eq(issue_seq)),
                    *[If(grow, occ[k].eq(1 if k == 0 else occ[k - 1])
                       ).Elif(shrink, occ[k].eq(0 if k == L - 1 else occ[k + 1]))
                      for k in range(L)]]
            self.sync += [
                ready_q[i].eq(valid_idle & ~full_idle & grant_next_oh[i]),
                ready_q_rdy[i].eq(valid_idle & ~full_idle & grant_next_oh[i]),
                rd_valid_q[i].eq(memory.rd_data_valid & match[i]),
                hit[i].eq(port_fire),
                If(hit[i],counts[i].eq(counts[i]+1))]
        # Debug counters (read through the GFX3D perf window; cleared with
        # it). Each counts a registered flag.
        self.perf_clear = Signal()
        # Reads accepted by the controller and not yet returned; summed per
        # cycle it gives total controller read latency.
        ctrl_rd_out = Signal(seq_bits + 1, reset=0)
        self.sync += ctrl_rd_out.eq(ctrl_rd_out + (memory.cmd_en & out_read)
                                    - memory.rd_data_valid)
        gfx_i = len(ports) - 1 if gfx2d is not None else None
        perf_flags = [
            memory.cmd_en & out_read,                                   # arb_ctrl_reads
            ctrl_rd_out,                                                # arb_ctrl_rd_lat
            busy,                                                       # arb_rd_busy
            out_valid_mem & ~(memory.cmd_ready & (out_read | memory.wr_data_rdy)),  # arb_ctrl_stall
            rd_valid_q[0],                                              # arb_resp_cpu
            rd_valid_q[video_idx] if video_idx is not None else Constant(0, 1),  # arb_resp_video
            rd_valid_q[gfx_i] if gfx_i is not None else Constant(0, 1), # arb_resp_gfx
            memory.cmd_en,                                              # arb_cmds
        ]
        self.perf = perf_counters(self, perf_flags, self.perf_clear, "arb_perf", perf)
        self.sync += [
            valid.eq(valid_next),grant.eq(grant_next),
            If(command,last.eq(grant),If(read,owner.eq(grant))),
            If(memory.rd_data_valid & (Cat(*match)==0),self.unexpected_response.eq(1))]
        if video_idx is not None:
            video_waiting = Signal()
            self.sync += video_waiting.eq(self.video_pending | own[video_idx])
            waited=Signal(24)
            self.sync += [
                If(video.rd_data_valid | ~video_waiting,waited.eq(0))
                .Elif(waited!=0xffffff,waited.eq(waited+1)),
                If(waited>self.max_video_wait,self.max_video_wait.eq(waited))]


class VideoMemoryArbiter(LiteXModule):
    """Round-robin CPU transactions and read-only scanout, in the DDR domain.

    A read retains ownership until the actual response arrives, even if its
    client times out. An untagged late response must never complete the other
    client's read. CPU writes accept command and data together, as required
    by the existing AHB adapter. ``cpu_pending`` is independent of ready: a
    write's enables alone cannot indicate demand because they depend on grant.
    """
    def __init__(self, memory, cpu, video, video_read_only=True):
        self.cpu_pending = Signal()
        self.video_pending = Signal()
        self.cpu_commands = Signal(32)
        self.video_commands = Signal(32)
        self.max_video_wait = Signal(32)
        self.unexpected_response = Signal()
        self.read_pending = busy = Signal()
        owner = Signal()  # 0 CPU, 1 video
        last = Signal(reset=1)
        choose_video = Signal()
        grant_valid = Signal()
        grant_owner = Signal()
        next_video = Signal()
        selected_pending = Signal()
        active = Signal()
        selected_read = Signal()
        command = Signal()
        waited = Signal(24)
        self.comb += [
            next_video.eq(self.video_pending & (~self.cpu_pending | ~last)),
            choose_video.eq(grant_owner),
            selected_pending.eq(Mux(grant_owner,self.video_pending,self.cpu_pending)),
            active.eq(grant_valid & ~busy),
            selected_read.eq(Mux(choose_video, 1 if video_read_only else video.cmd == 1, cpu.cmd == 1)),
            memory.addr.eq(Mux(choose_video, video.addr, cpu.addr)),
            memory.cmd.eq(Mux(choose_video, 1 if video_read_only else video.cmd, cpu.cmd)),
            memory.burst.eq(0),
            memory.wr_data.eq(cpu.wr_data if video_read_only else Mux(choose_video,video.wr_data,cpu.wr_data)),
            memory.wr_data_mask.eq(cpu.wr_data_mask if video_read_only else Mux(choose_video,video.wr_data_mask,cpu.wr_data_mask)),
            memory.wr_data_en.eq(active & ~selected_read &
                Mux(choose_video,0 if video_read_only else video.wr_data_en & video.cmd_en,
                    cpu.wr_data_en & cpu.cmd_en) & memory.cmd_ready & memory.wr_data_rdy),
            memory.wr_data_end.eq(memory.wr_data_en),
            memory.cmd_en.eq(active & memory.cmd_ready & Mux(choose_video, video.cmd_en if video_read_only else
                video.cmd_en & ((video.cmd==1)|(video.wr_data_en & memory.wr_data_rdy)),
                cpu.cmd_en & ((cpu.cmd == 1) | (cpu.wr_data_en & memory.wr_data_rdy)))),
            cpu.cmd_ready.eq(active & ~choose_video & memory.cmd_ready &
                              ((cpu.cmd == 1) | memory.wr_data_rdy)),
            cpu.wr_data_rdy.eq(active & ~choose_video & memory.cmd_ready & memory.wr_data_rdy),
            video.cmd_ready.eq(active & choose_video & memory.cmd_ready &
                (1 if video_read_only else ((video.cmd==1)|memory.wr_data_rdy))),
            video.wr_data_rdy.eq(0 if video_read_only else
                active & choose_video & memory.cmd_ready & memory.wr_data_rdy),
            command.eq(memory.cmd_en & memory.cmd_ready),
            cpu.rd_data.eq(memory.rd_data), video.rd_data.eq(memory.rd_data),
            # The physical DRAM response has at least one clock of latency;
            # never reinterpret an unsolicited beat as a newly accepted read.
            cpu.rd_data_valid.eq(memory.rd_data_valid & busy & ~owner),
            video.rd_data_valid.eq(memory.rd_data_valid & busy & owner),
        ]
        # Grants can be reserved while a previous read waits for its beat.
        # They are independent of this cycle's client enables, cutting the
        # client -> arbitration -> ready -> client state combinational loop.
        video.cmd_ready.attr.add(('syn_keep',1))
        cpu.cmd_ready.attr.add(('syn_keep',1))
        cpu_accepted,video_accepted=Signal(),Signal()
        self.sync += [cpu_accepted.eq(command & ~choose_video),
                      video_accepted.eq(command & choose_video),
                      If(cpu_accepted,self.cpu_commands.eq(self.cpu_commands+1)),
                      If(video_accepted,self.video_commands.eq(self.video_commands+1))]
        self.sync += [
            If(~grant_valid & (self.cpu_pending | self.video_pending),
                grant_valid.eq(1),grant_owner.eq(next_video)),
            If(grant_valid & ~selected_pending,grant_valid.eq(0)),
            If(command,
                grant_valid.eq(0),
                last.eq(choose_video),
                If(selected_read,
                    busy.eq(1), owner.eq(choose_video)),
            ),
            If(busy & memory.rd_data_valid, busy.eq(0)),
            If(memory.rd_data_valid & ~busy,
                self.unexpected_response.eq(1)),
            # Include both arbitration and physical DRAM response latency.
            If(video.rd_data_valid | (~self.video_pending & ~(busy & owner)), waited.eq(0))
            .Elif(waited != Constant(0xffffff, 24), waited.eq(waited + 1)),
            If(waited > self.max_video_wait, self.max_video_wait.eq(waited)),
        ]


class VideoFrameReader(LiteXModule):
    """One RGB565 frame per request, with cancellable prefetch and tagged beats.

    A fresh vblank request supersedes unsent work. An accepted read is drained
    first. A timed-out untagged read stays quarantined until its real response,
    so neither the arbiter nor the next frame can consume it accidentally.
    Backpressure may stop prefetch indefinitely without sending extra commands.
    """
    def __init__(self, ui, width=640, height=480, min_base=0x100000,
                 ram_bytes=1 << 30, response_timeout=1 << 18, runtime=False):
        if width <= 0 or width % 16 or height <= 0:
            raise ValueError('RGB565 frame width must be a positive multiple of 16')
        if runtime:
            self.row_bytes = Signal(16, reset=width * 2)
            self.rows = Signal(12, reset=height)
            row_bytes, height = self.row_bytes, self.rows
            blocks_per_row = Signal(11)
            rows_q = Signal(12)
            blocks_per_row.attr.add(("syn_preserve", 1))
            rows_q.attr.add(("syn_preserve", 1))
            blocks = Signal(23)
            self.sync += [blocks_per_row.eq(self.row_bytes >> 5),
                          rows_q.eq(self.rows),
                          blocks.eq(blocks_per_row * rows_q)]
        else:
            row_bytes = width * 2
            blocks_per_row = width // 16
        if not runtime:
            blocks = blocks_per_row * height
        self.request = request = stream.Endpoint([('base', 32), ('stride', 32), ('epoch', 32), ('run', 1),
                                                  ('wrap_start', 32), ('wrap_end', 32)])
        self.source = source = stream.Endpoint([('data', 256), ('block', 32), ('epoch', 32)])
        self.pending = Signal()
        # Registered source.block == 0, valid whenever source.valid is.
        self.first_block = Signal()
        self.reserve_next = Signal()
        self.wants_next = Signal()
        self.address_error = Signal()
        self.timeout_error = Signal()
        self.frames = Signal(32)
        self.cancelled = Signal(32)
        self.busy = Signal()
        self.enabled = Signal()
        base = Signal(32)
        stride = Signal(32)
        epoch = Signal(32)
        address = Signal(32)
        row_base = Signal(32)
        wrap_start = Signal(32)
        wrap_end = Signal(32)
        wrap_enabled = Signal()
        wrap_valid = Signal()
        wrap_valid_pre = Signal()
        wrap_span = Signal(32)
        wrap_limit = Signal(32)
        wrapped_row = Signal(32)
        column = Signal(11) if runtime else Signal(max=max(2, blocks_per_row))
        index = Signal(23 if runtime else 32)
        data = Signal(256)
        elapsed = Signal(max=response_timeout + 1)
        end = Signal(33)
        self.fsm = fsm = OneHotFSM(reset_state='IDLE')
        self.comb += [
            ui.cmd.eq(1), ui.burst.eq(0),
            ui.addr.eq(address[2:31] & ~Constant(7, 29)),
            ui.wr_data_en.eq(0), ui.wr_data_end.eq(0), ui.wr_data_mask.eq(0xffffffff),
            source.data.eq(data), source.block.eq(index), source.epoch.eq(epoch),
            self.busy.eq(~fsm.ongoing('IDLE')),
        ]

        def accept():
            return [NextValue(base, request.base), NextValue(stride, request.stride),
                    NextValue(epoch, request.epoch), NextValue(self.enabled, request.run),
                    NextValue(wrap_start, request.wrap_start), NextValue(wrap_end, request.wrap_end),
                    NextValue(address, request.base),
                    NextValue(row_base, request.base), NextValue(column, 0), NextValue(index, 0),
                    NextValue(elapsed, 0), NextState('EXTENT')]

        fsm.act('IDLE', request.ready.eq(1), If(request.valid, *accept()))
        # Bound calculation is once per frame, away from the FIFO admission
        # and invalid-address state transition. It adds no per-block latency.
        # The base/stride checks are registered in BOUND, so CHECK only ORs
        # flags into the address error and state decode.
        layout_bad = Signal()
        layout_check = NextValue(layout_bad,
            (base < min_base) | (base[:5] != 0) | (stride < row_bytes) |
            (stride[:5] != 0) | (stride >= 65536))
        if runtime:
            row_span = Signal(32)
            # Inputs are stable from accept() onward; BOUND reads the value
            # sampled in EXTENT, so no FSM-decoded enable is needed.
            self.sync += row_span.eq((height-1)*stride[:16])
            fsm.act('EXTENT',
                NextValue(wrap_span, wrap_end - wrap_start),
                NextValue(wrap_limit, wrap_end - row_bytes),
                NextValue(wrap_valid_pre,
                    (wrap_start[:5] == 0) & (wrap_end[:5] == 0) &
                    (wrap_start >= min_base) & (wrap_end <= ram_bytes) &
                    (wrap_end > wrap_start) & (base >= wrap_start)
                ),
                NextState('BOUND')
            )
            fsm.act('BOUND',
                NextValue(end, base + row_span + row_bytes),
                layout_check,
                NextValue(wrap_enabled, wrap_end != 0),
                NextValue(wrap_valid,
                    wrap_valid_pre & (wrap_span >= stride) & (base <= wrap_limit)
                ),
                NextState('CHECK')
            )
        else:
            fsm.act('EXTENT',
                NextValue(end, base + (height-1)*stride + row_bytes),
                NextValue(wrap_span, wrap_end - wrap_start),
                NextValue(wrap_limit, wrap_end - row_bytes),
                NextValue(wrap_valid_pre,
                    (wrap_start[:5] == 0) & (wrap_end[:5] == 0) &
                    (wrap_start >= min_base) & (wrap_end <= ram_bytes) &
                    (wrap_end > wrap_start) & (base >= wrap_start)
                ),
                NextState('BOUND')
            )
            fsm.act('BOUND',
                layout_check,
                NextValue(wrap_enabled, wrap_end != 0),
                NextValue(wrap_valid,
                    wrap_valid_pre & (wrap_span >= stride) & (base <= wrap_limit)
                ),
                NextState('CHECK')
            )
        fsm.act('CHECK',
            If(~self.enabled, NextState('IDLE'))
            .Elif(layout_bad | Mux(wrap_enabled, ~wrap_valid, end > ram_bytes),
                NextValue(self.address_error, 1), NextState('IDLE'),
            ).Else(NextState('SEND')),
        )
        # A request superseding SEND or PUSH work is a cancellation.
        self.sync += If((fsm.ongoing('SEND') | fsm.ongoing('PUSH')) & request.valid,
                        self.cancelled.eq(self.cancelled + 1))
        fsm.act('SEND',
            request.ready.eq(1),
            If(request.valid,
                *accept(),
            ).Else(
                self.pending.eq(1), ui.cmd_en.eq(1),
                If(ui.cmd_ready,
                    NextValue(elapsed, 0), NextState('READ'),
                ).Elif(elapsed == response_timeout,
                    NextValue(self.timeout_error, 1), NextState('IDLE'),
                ).Else(NextValue(elapsed, elapsed + 1)),
            ),
        )
        fsm.act('READ',
            If(ui.rd_data_valid,
                NextValue(data, ui.rd_data), NextState('PUSH'),
            ).Elif(elapsed == response_timeout,
                NextValue(self.timeout_error, 1), NextState('DRAIN'),
            ).Else(NextValue(elapsed, elapsed + 1)),
        )
        fsm.act('DRAIN', If(ui.rd_data_valid, NextState('IDLE')))
        last_block = Signal()
        last_column = Signal()
        nxt_normal_row = Signal(32)
        nxt_wrapped_row = Signal(32)
        nxt_will_wrap = Signal()
        nxt_row = Signal(32)
        self.comb += nxt_row.eq(Mux(wrap_enabled & nxt_will_wrap, nxt_wrapped_row, nxt_normal_row))
        # Index/column settle in SEND/READ before PUSH. Reuse their
        # registered terminal flags rather than a subtract/compare CE cone.
        # Next-row addresses are also registered ahead of time so last_column
        # carries no 32-bit addition or comparator cones.
        index_p1 = Signal(len(index))
        self.sync += [
            index_p1.eq(index + 1),
            self.first_block.eq(index == 0),
            last_block.eq(index == blocks - 1),
            last_column.eq(column == blocks_per_row - 1),
            nxt_normal_row.eq(row_base + stride),
            nxt_wrapped_row.eq(nxt_normal_row - wrap_span),
            nxt_will_wrap.eq(nxt_normal_row > wrap_limit),
        ]
        self.comb += self.reserve_next.eq(fsm.ongoing('PUSH') & source.ready &
                                         ~request.valid & ~last_block)
        # While this block's read is in flight, the previous block has already
        # left the sink (source.ready = consumer idle) and another block is
        # due. Announcing it now lets the arbiter withdraw a reservation made
        # for another client during the read, so scanout reads are not
        # interleaved one-for-one with other clients' reads. A full FIFO keeps
        # source.ready low, so a well-fed scanout never claims the grant.
        self.comb += self.wants_next.eq(fsm.ongoing('READ') & source.ready & ~last_block)
        fsm.act('PUSH',
            request.ready.eq(1),
            If(request.valid,
                *accept(),
            ).Else(
                source.valid.eq(1),
                If(source.ready,
                    If(last_block,
                        NextValue(self.frames, self.frames + 1), NextState('IDLE'),
                    ).Else(
                        NextValue(index, index_p1), NextValue(elapsed, 0),
                        If(last_column,
                            NextValue(column, 0),
                            NextValue(row_base, nxt_row),
                            NextValue(address, nxt_row),
                        ).Else(NextValue(column, column + 1), NextValue(address, address + 32)),
                        NextState('SEND'),
                    ),
                ),
            ),
        )
