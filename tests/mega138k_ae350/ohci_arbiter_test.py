"""Four simultaneous DDR readers must keep response ownership and make progress."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from migen import *
from migen.sim import run_simulation
from gateware.machines.mega138k_ae350.ddr3_ahb import DDR3UI
from gateware.machines.mega138k_ae350.video_memory import DDRMemoryArbiter
m=Module();memory=DDR3UI();ports=[DDR3UI() for _ in range(4)]
m.submodules.arbiter=a=DDRMemoryArbiter(memory,*ports)
counts=[0]*4

def bench():
    for signal in (a.cpu_pending,a.video_pending,a.network_pending,a.usb_pending):
        yield signal.eq(1)
    for index,p in enumerate(ports):
        yield p.addr.eq(index*8)
        yield p.cmd.eq(1)
        yield p.cmd_en.eq(1)
    yield memory.cmd_ready.eq(1)
    yield memory.wr_data_rdy.eq(1)
    # The controller returns reads in command order after a fixed latency.
    queue=[];delivered=None;max_inflight=0
    for cycle in range(800):
        # Clients see a response one cycle after the controller returns it.
        seen=[]
        for index,p in enumerate(ports):
            if (yield p.rd_data_valid):
                seen.append(index)
                assert (yield p.rd_data)==0x12340000+index
        assert seen==([] if delivered is None else [delivered]),(seen,delivered)
        delivered=None
        if (yield memory.rd_data_valid):
            owner=queue.pop(0)[1]
            counts[owner]+=1
            delivered=owner
        yield memory.rd_data_valid.eq(0)
        if queue and queue[0][0]==cycle:
            yield memory.rd_data.eq(0x12340000+queue[0][1])
            yield memory.rd_data_valid.eq(1)
        if (yield memory.cmd_en):
            client=(yield memory.addr)//8
            assert 0<=client<4
            assert client not in [c for _,c in queue],'client has two reads in flight'
            queue.append((cycle+12,client))
            max_inflight=max(max_inflight,len(queue))
        yield
    assert min(counts)>10,counts
    assert max(counts)-min(counts)<=1,counts
    # Different clients' reads overlap in the controller.
    assert max_inflight>=3,max_inflight
run_simulation(m,bench())


def _run_gowin_backpressure_case(mode, cycles=6000):
    """Exercise 5-port DDRMemoryArbiter against Gowin gw_cmd0/gw_wr_data0 backpressure."""
    import random

    def lut3(init, i0, i1, i2):
        return (init >> (i0 | (i1 << 1) | (i2 << 2))) & 1

    def lut4(init, i0, i1, i2, i3):
        return (init >> (i0 | (i1 << 1) | (i2 << 2) | (i3 << 3))) & 1

    dut_mod = Module()
    mem = DDR3UI()
    cpu, vid, eth, usb, gfx = [DDR3UI() for _ in range(5)]
    dut_mod.submodules.arb = arb = DDRMemoryArbiter(mem, cpu, vid, eth, usb=usb, gfx2d=gfx)

    stats = {
        'wr_cmds': 0, 'wr_data': 0, 'rd_cmds': 0, 'wr_mismatches': 0,
        'bad_rd': 0, 'overflows': 0, 'unexp_rd': 0, 'wr_empty_pop': 0,
        'wr_drop_on_full': 0, 'cpu_ops': 0, 'gfx_ops': 0,
    }

    def gowin_bench():
        rng = random.Random(123)
        waddr = 0; raddr = 0; full = 0; full_r = 0; full_rr = 0; full_invalid = 0
        app_en = 0; app_cmd = 0; app_addr = 0
        cmd_mem = [(0, 0)] * 8
        wr_wbin = 0; wr_rbin = 0; wr_wrbuf = 0; wr_din = (0, 0)
        wr_buf_full = 0; wr_buf_full_r = 0; wr_buf_rdy = 1; wr_Full = 0
        wr_mem = [(0, 0)] * 16
        ram = {a: 0xDEAD0000 + a for a in range(0x100, 0x200)}
        rd_pipe = []
        wr_lag_q = []

        cpu_gap = 0; cpu_wait_rd = 0; cpu_cur_addr = 0x100; gfx_addr = 0x300; cpu_wr_seq = 0

        yield arb.video_pending.eq(0)
        yield arb.network_pending.eq(0)
        yield arb.usb_pending.eq(0)
        yield gfx.cmd.eq(0); yield gfx.cmd_en.eq(1)
        yield gfx.wr_data_en.eq(1); yield gfx.wr_data_end.eq(1)
        yield gfx.wr_data.eq(0xA55AA55A); yield gfx.wr_data_mask.eq(0); yield gfx.addr.eq(gfx_addr)
        yield mem.cmd_ready.eq(1 - full)
        yield mem.wr_data_rdy.eq(wr_buf_rdy)
        yield mem.rd_data_valid.eq(0)
        yield mem.rd_data.eq(0)

        if mode == 'case5_wr_wr':
            yield arb.cpu_pending.eq(1); yield cpu.cmd.eq(0); yield cpu.cmd_en.eq(1)
            yield cpu.wr_data_en.eq(1); yield cpu.wr_data_end.eq(1)
            yield cpu.addr.eq(0x200); yield cpu.wr_data.eq(0x33CC0000); yield cpu.wr_data_mask.eq(0xFFFFFFF0)
        else:
            yield arb.cpu_pending.eq(0); yield cpu.cmd.eq(1); yield cpu.cmd_en.eq(0); yield cpu.addr.eq(cpu_cur_addr)
            cpu_gap = 25

        yield  # commit initial flop state and propagate combinational signals

        for cyc in range(cycles):
            cmd_ready_val = yield mem.cmd_ready
            wr_rdy_val = yield mem.wr_data_rdy
            assert cmd_ready_val == (1 - full), (cyc, cmd_ready_val, full)
            assert wr_rdy_val == wr_buf_rdy, (cyc, wr_rdy_val, wr_buf_rdy)

            u_cmd_en = yield mem.cmd_en
            u_cmd = yield mem.cmd
            u_addr = yield mem.addr
            u_wr_en = yield mem.wr_data_en
            u_wr_data = yield mem.wr_data
            u_wr_mask = yield mem.wr_data_mask

            if not cmd_ready_val:
                assert u_cmd_en == 0 and u_wr_en == 0, (cyc, mode, cmd_ready_val, u_cmd_en, u_wr_en)
            assert u_wr_en == (1 if (u_cmd_en and (u_cmd == 0)) else 0), (cyc, mode, u_cmd_en, u_cmd, u_wr_en)

            gfx_fire = (yield gfx.cmd_ready) and (yield gfx.wr_data_rdy)
            cpu_fire = (yield cpu.cmd_ready) and (yield cpu.cmd_en)
            cpu_rdv = yield cpu.rd_data_valid
            cpu_rdd = yield cpu.rd_data
            if (yield arb.unexpected_response):
                stats['unexp_rd'] += 1

            next_waddr = (waddr + 1) & 7
            cmd_push = lut3(0x70, full_r, full_rr, app_en)
            n41_4 = lut4(0xEB7D, raddr & 1, (raddr >> 1) & 1, (waddr >> 1) & 1, waddr & 1)
            n41_3 = lut4(0x4100, n41_4, (raddr >> 2) & 1, (next_waddr >> 2) & 1, app_en)
            used = (waddr - raddr) & 7
            used_real = 8 if (used == 0 and full_invalid) else used
            n19_3 = 1 if raddr != waddr else 0
            n27_2 = ((raddr - waddr) >> 2) & 1
            cmd_empty = (waddr == raddr) and (not full_invalid)
            in_ref = (cyc % 400) >= 374
            cmd_accept = 1 if ((not cmd_empty) and (not in_ref) and (rng.random() < 0.28)) else 0
            full_next = (1 - cmd_accept) & (1 - n27_2) & (n19_3 | full_invalid)

            if cmd_push:
                if used_real == 8:
                    stats['overflows'] += 1
                cmd_mem[waddr] = (app_cmd, app_addr)
                if app_cmd == 0:
                    stats['wr_cmds'] += 1
                else:
                    stats['rd_cmds'] += 1

            wr_push = wr_wrbuf & (1 - wr_Full) & (1 - (wr_buf_full & wr_buf_full_r))
            if wr_wrbuf and not wr_push:
                stats['wr_drop_on_full'] += 1
            if wr_push:
                wr_mem[wr_wbin & 15] = wr_din
                stats['wr_data'] += 1

            if cmd_accept and cmd_mem[raddr][0] == 0:
                wr_lag_q.append((cyc + 4, cmd_mem[raddr][1]))
            send_wr = 0; addr_w = 0
            if wr_lag_q and wr_lag_q[0][0] <= cyc:
                _, addr_w = wr_lag_q.pop(0)
                send_wr = 1

            send_rd = 1 if (cmd_accept and cmd_mem[raddr][0] == 1) else 0
            wr_empty = (wr_wbin == wr_rbin)
            wr_pop = 1 if (send_wr and not wr_empty) else 0
            if send_wr:
                if wr_empty:
                    stats['wr_empty_pop'] += 1
                else:
                    d, _ = wr_mem[wr_rbin & 15]
                    if addr_w >= 0x300 and d != 0xA55AA55A:
                        stats['wr_mismatches'] += 1
                    if 0x200 <= addr_w < 0x300 and d == 0xA55AA55A:
                        stats['wr_mismatches'] += 1
                    ram[addr_w] = d
            if send_rd:
                rd_pipe.append((cyc + 10, ram.get(cmd_mem[raddr][1], 0xBAD00000)))

            # Update modeled FFs for next cycle (effective after yield)
            if cmd_push:
                waddr = next_waddr
            if cmd_accept:
                raddr = (raddr + 1) & 7
                full_invalid = 0
            elif n41_3:
                full_invalid = 1
            full_rr = full_r; full_r = full; full = full_next
            app_en = u_cmd_en; app_cmd = u_cmd; app_addr = u_addr

            wbin_next = (wr_wbin + (1 if wr_push else 0)) & 31
            rbin_next = (wr_rbin + (1 if wr_pop else 0)) & 31
            wcnt_sub = (wbin_next - rbin_next) & 31
            wr_Full = 1 if (wcnt_sub == 16) else 0
            awfull = 1 if (wcnt_sub >= 14) else 0
            wr_buf_rdy = 1 - wr_buf_full
            wr_buf_full_r = wr_buf_full; wr_buf_full = awfull
            wr_wbin = wbin_next; wr_rbin = rbin_next
            wr_wrbuf = u_wr_en; wr_din = (u_wr_data, u_wr_mask)

            yield mem.cmd_ready.eq(1 - full)
            yield mem.wr_data_rdy.eq(wr_buf_rdy)
            nxt_rdv = 0; nxt_rdd = 0
            if rd_pipe and rd_pipe[0][0] <= (cyc + 1):
                _, nxt_rdd = rd_pipe.pop(0)
                nxt_rdv = 1
            yield mem.rd_data_valid.eq(nxt_rdv)
            yield mem.rd_data.eq(nxt_rdd)

            if gfx_fire:
                stats['gfx_ops'] += 1
                gfx_addr = 0x300 + (stats['gfx_ops'] & 0xFF)
                yield gfx.addr.eq(gfx_addr)

            if mode == 'case5_wr_wr':
                if cpu_fire:
                    stats['cpu_ops'] += 1
                    cpu_wr_seq += 1
                    yield cpu.addr.eq(0x200 + (cpu_wr_seq & 0xFF))
                    yield cpu.wr_data.eq(0x33CC0000 + cpu_wr_seq)
            else:
                if cpu_fire:
                    cpu_wait_rd = 1
                    yield arb.cpu_pending.eq(0)
                    yield cpu.cmd_en.eq(0)
                if cpu_rdv:
                    exp = 0xDEAD0000 + cpu_cur_addr
                    if cpu_rdd != exp:
                        stats['bad_rd'] += 1
                    stats['cpu_ops'] += 1
                    cpu_wait_rd = 0
                    cpu_gap = 25
                if (not cpu_wait_rd) and cpu_gap > 0:
                    cpu_gap -= 1
                    if cpu_gap == 0:
                        cpu_cur_addr = 0x100 + (stats['cpu_ops'] & 0xFF)
                        yield arb.cpu_pending.eq(1)
                        yield cpu.cmd_en.eq(1)
                        yield cpu.addr.eq(cpu_cur_addr)

            yield  # step posedge sys_clk and propagate combinational signals

    def bench_with_perf():
        yield from gowin_bench()
        stats['perf_end'] = []
        for v in arb.perf:
            stats['perf_end'].append((yield v))
        stats['model_end'] = (stats['rd_cmds'], stats['wr_cmds'])

    run_simulation(dut_mod, bench_with_perf())
    assert stats['wr_cmds'] > 500 and stats['gfx_ops'] > 500 and stats['cpu_ops'] > 50, stats
    # Debug counters: [ctrl_reads, ctrl_rd_lat, rd_busy, ctrl_stall,
    # resp_cpu, resp_video, resp_gfx, cmds]; each lags its event by 2 cycles.
    p = stats['perf_end']
    rd, wr = stats['model_end']
    assert abs(p[0] - rd) <= 2 and abs(p[7] - (rd + wr)) <= 2, (mode, p, rd, wr)
    if rd:
        # >= the model's 10-cycle pipe; queued writes in its FIFO add more.
        assert 9 * rd <= p[1] <= p[2], (mode, p, rd)
        assert abs(p[4] - rd) <= 2, (mode, p, rd)
    assert p[5] == 0 and p[6] == 0, (mode, p)
    assert stats['wr_cmds'] == stats['wr_data'], stats
    for key in ('overflows', 'wr_mismatches', 'bad_rd', 'unexp_rd', 'wr_empty_pop', 'wr_drop_on_full'):
        assert stats[key] == 0, (mode, key, stats)


def _run_video_priority_case(latency=20, cycles=6000, gfx_reads=1):
    """Priority scanout must not alternate one-for-one with a saturating reader.

    The video model mirrors VideoFrameReader: SEND raises pending with cmd_en,
    READ announces the next block (wants_next) a few cycles after its previous
    block left the sink, and one PUSH cycle keeps reserve_next. A FIFO-full
    phase drops every request so the other reader must still progress.
    """
    dut = Module()
    mem = DDR3UI()
    cpu, vid, eth, usb, gfx = [DDR3UI() for _ in range(5)]
    dut.submodules.arb = arb = DDRMemoryArbiter(mem, cpu, vid, eth, usb=usb, gfx2d=gfx,
                                                video_priority=True, gfx_reads=gfx_reads)
    stats = {'video': 0, 'gfx': 0, 'periods': []}

    def bench():
        yield mem.cmd_ready.eq(1); yield mem.wr_data_rdy.eq(1)
        yield gfx.cmd.eq(1); yield gfx.cmd_en.eq(1); yield gfx.addr.eq(0x400)
        yield vid.cmd.eq(1); yield vid.addr.eq(0x200)
        state = 'SEND'; hold = 0; last_fire = None; outstanding = []
        pipe = []; delivered = None; blocks = 0; idle = 0
        for cyc in range(cycles):
            seen = []
            for n, p in (('video', vid), ('gfx', gfx), ('cpu', cpu), ('eth', eth), ('usb', usb)):
                if (yield p.rd_data_valid):
                    seen.append(n)
            assert seen == ([] if delivered is None else [delivered]), (cyc, seen, delivered)
            if seen:
                expect = 0x5000 if delivered == 'video' else 0x6000
                got = yield (vid.rd_data if delivered == 'video' else gfx.rd_data)
                assert got == expect, (cyc, delivered, hex(got))
            delivered = None
            if (yield mem.rd_data_valid):
                delivered = outstanding.pop(0)
            if (yield mem.cmd_en):
                who = 'video' if (yield mem.addr) == 0x200 else 'gfx'
                limit = 1 if who == 'video' else gfx_reads
                assert outstanding.count(who) < limit, (cyc, who, 'read limit exceeded')
                outstanding.append(who)
                stats[who] += 1
                stats['overlap'] = max(stats.get('overlap', 0), len(outstanding))
                pipe.append((cyc + latency, who))
            vfire = (yield vid.cmd_ready) and (yield vid.cmd_en)
            nxt = 0; data = 0
            if pipe and pipe[0][0] <= cyc + 1:
                _, who = pipe.pop(0); nxt = 1; data = 0x5000 if who == 'video' else 0x6000
            yield mem.rd_data_valid.eq(nxt); yield mem.rd_data.eq(data)
            vrd = yield vid.rd_data_valid
            # Video reader model.
            if state == 'IDLE':
                idle -= 1
                pend = 0
                if idle == 0:
                    state = 'SEND'
            elif state == 'SEND':
                pend = 1
                if vfire:
                    if last_fire is not None and blocks % 40:
                        stats['periods'].append(cyc - last_fire)
                    last_fire = cyc; blocks += 1; state = 'READ'; hold = 5
            elif state == 'READ':
                hold = max(0, hold - 1)
                pend = 1 if hold == 0 else 0
                if vrd:
                    state = 'PUSH'
            else:  # PUSH
                pend = 1
                state = 'SEND'
                if blocks % 40 == 0:
                    state = 'IDLE'; idle = 600; pend = 0
            yield vid.cmd_en.eq(1 if state == 'SEND' else 0)
            yield arb.video_pending.eq(pend)
            yield
    run_simulation(dut, bench())
    worst = max(stats['periods'])
    assert worst <= latency + 10, ('scanout interleaved with other reads', worst, latency)
    assert stats['gfx'] > 50 and stats['video'] > 100, stats
    # GFX reads proceed while a scanout read is in flight, up to its limit.
    assert stats['overlap'] == 1 + gfx_reads, stats
    return worst


_run_video_priority_case()
_run_video_priority_case(gfx_reads=4)
_run_gowin_backpressure_case('case1_rd_wr')
_run_gowin_backpressure_case('case5_wr_wr')
print('PASS four-way DDR arbitration: fairness and response ownership',counts)
