"""DMA ownership, DDR byte masks, ring wrap and delayed memory responses."""
import struct
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from migen import Signal, Module
from migen.fhdl.specials import Memory
from migen.sim import run_simulation, passive
from gateware.machines.mega138k_ae350.peripherals.ethernet_dma import EthernetDMA
from gateware.machines.mega138k_ae350.ddr3_ahb import DDR3UI
from gateware.machines.mega138k_ae350.video_memory import DDRMemoryArbiter

BASE=0x100000
ram=bytearray(b'\xa5'*0x10000)
dut=EthernetDMA(ram_bytes=BASE+len(ram),min_address=BASE)
top=Module();top.submodules.dma=dut
ui=DDR3UI();cpu=DDR3UI();video=DDR3UI()
rename=__import__('migen').ClockDomainsRenamer
top.submodules.arbiter=arbiter=rename('ddr')(DDRMemoryArbiter(ui,cpu,video,dut.memory.ui))
top.comb += arbiter.network_pending.eq(dut.memory.pending)
sent=[];current=bytearray();writes=[];responses={'cpu':0,'video':0}
def put(addr,data):ram[addr-BASE:addr-BASE+len(data)]=data
def get(addr,n):return bytes(ram[addr-BASE:addr-BASE+n])
def desc(addr,buf,n):put(addr,struct.pack('<8I',buf,1536,n,0x80000000,0xabcdef01,0,0,0))

@passive
def memory():
    # The controller queues reads and returns them in command order; the
    # data is that of the read's position in the command stream.
    cycle=0;pending=[];previous=False
    while True:
        ready=cycle%5!=1;wready=cycle%7!=2
        yield ui.rd_data_valid.eq(0)
        if pending and pending[0][0]<=cycle:
            _,data=pending.pop(0)
            yield ui.rd_data.eq(data)
            yield ui.rd_data_valid.eq(1)
        if (yield ui.cmd_en) and (yield ui.cmd_ready):
            assert (yield ui.cmd) in (0,1)
            addr=(yield ui.addr)*4
            assert addr%32==0 and BASE<=addr<=BASE+len(ram)-32,hex(addr)
            if (yield ui.cmd)==0:
                assert (yield ui.wr_data_en) and (yield ui.wr_data_rdy)
                data=(yield ui.wr_data).to_bytes(32,'little');mask=(yield ui.wr_data_mask)
                old=bytearray(get(addr,32))
                for i in range(32):
                    if not (mask>>i)&1:old[i]=data[i]
                put(addr,old);writes.append((addr,mask))
            else:
                assert len(pending)<8,'controller read queue overflow'
                pending.append((max(cycle+4,pending[-1][0]+1 if pending else 0),
                                int.from_bytes(get(addr,32),'little')))
        yield ui.cmd_ready.eq(ready);yield ui.wr_data_rdy.eq(wready)
        cycle+=1
        yield

@passive
def capture():
    cycle=0
    while True:
        if (yield dut.sink.valid) and (yield dut.sink.ready):
            word=(yield dut.sink.data).to_bytes(4,'little');be=(yield dut.sink.be)
            current.extend(word[i] for i in range(4) if be&(1<<i))
            if (yield dut.sink.last):sent.append(bytes(current));current.clear()
        yield dut.sink.ready.eq(cycle%5!=0)
        cycle+=1
        yield

@passive
def cpu_traffic():
    while True:
        yield cpu.addr.eq((BASE+0x800)//4);yield cpu.cmd.eq(1)
        yield cpu.cmd_en.eq(1);yield arbiter.cpu_pending.eq(1)
        yield
        while not (yield cpu.cmd_ready):yield
        yield cpu.cmd_en.eq(0);yield arbiter.cpu_pending.eq(0)
        yield
        while not (yield cpu.rd_data_valid):yield
        assert (yield cpu.rd_data)==int.from_bytes(b'\xa5'*32,'little'),'read owner mixed'
        responses['cpu']+=1
        for _ in range(20):yield


@passive
def video_traffic():
    while True:
        yield video.addr.eq((BASE+0xc00)//4);yield video.cmd.eq(1)
        yield video.cmd_en.eq(1);yield arbiter.video_pending.eq(1)
        yield
        while not (yield video.cmd_ready):yield
        yield video.cmd_en.eq(0);yield arbiter.video_pending.eq(0)
        yield
        while not (yield video.rd_data_valid):yield
        assert (yield video.rd_data)==int.from_bytes(b'\x3c'*32,'little'),'video read owner mixed'
        responses['video']+=1
        for _ in range(11):yield


def wr(off,value):
    yield dut.off.eq(off);yield dut.wdata.eq(value);yield dut.write.eq(1);yield dut.selected.eq(1)
    yield;yield
    assert (yield dut.ok),(hex(off),hex(value))
    yield dut.commit.eq(1);yield
    yield dut.commit.eq(0);yield dut.selected.eq(0);yield

def rd(off):
    yield dut.off.eq(off);yield dut.write.eq(0);yield dut.selected.eq(1);yield;yield
    value=(yield dut.rdata);yield dut.selected.eq(0);return value

def wait(off,value):
    for _ in range(4000):
        if (yield from rd(off))==value:return
        yield
    raise AssertionError(('DMA stalled',hex(off),value,'state',(yield dut.fsm.state),'backend',(yield dut.memory.backend.state),'fault',(yield from rd(0xac)),'desc',get(BASE,32).hex()))

def bench():
    yield from wr(0x88,BASE);yield from wr(0x8c,BASE+0x100);yield from wr(0x90,1)
    yield from wr(0xa8,7);yield from wr(0x80,1)
    for seq,n in enumerate((14,31,32,33,95)):
        slot=seq&1;buf=BASE+0x1000+slot*0x800
        payload=bytes((i*37+seq)&255 for i in range(n));put(buf,payload)
        desc(BASE+slot*32,buf,n)
        yield from wr(0x94,seq+1);yield from wait(0x98,seq+1)
        assert sent[-1]==payload,(seq,sent[-1].hex(),payload.hex())
        words=struct.unpack('<8I',get(BASE+slot*32,32))
        assert words[2]==n and words[3]==0x40000000 and words[4]==0xabcdef01,words
        assert (yield dut.irq)
        yield from wr(0xa4,7)
        assert not (yield dut.irq),'IRQ W1C did not clear'
    for seq,n in enumerate((60,98,1101)):
        slot=seq&1;buf=BASE+0x4000+slot*0x800;put(buf,b'\xa5'*1536)
        desc(BASE+0x100+slot*32,buf,0)
        payload=bytes((i*71+seq)&255 for i in range(n))
        for i in range(0,n,4):
            word=payload[i:i+4]
            yield dut.source.valid.eq(1);yield dut.source.data.eq(int.from_bytes(word,'little'))
            yield dut.source.be.eq((1<<len(word))-1)
            yield dut.source.last.eq(i+4>=n);yield
        yield dut.source.valid.eq(0);yield dut.source.last.eq(0);yield
        yield from wait(0x9c,seq+1)
        assert get(buf,n)==payload,('RX data',seq)
        assert get(buf+n,1536-n)==b'\xa5'*(1536-n),'RX tail clobbered'
        words=struct.unpack('<8I',get(BASE+0x100+slot*32,32))
        assert words[2]==n and words[3]==0x40000000,words
        yield from wr(0xa0,seq+1)
    # An invalid buffer must complete with ERROR, never issue a DDR access.
    desc(BASE+32,0xffffffe0,60)
    yield from wr(0x94,6);yield from wait(0x98,6)
    assert struct.unpack('<8I',get(BASE+32,32))[3]==0x60000000
    assert len(sent)==5
    # A stop drains the accepted descriptor but must not start the queued one.
    desc(BASE,BASE+0x1000,33);desc(BASE+32,BASE+0x1800,33)
    yield from wr(0x94,8)
    for _ in range(100):
        if (yield from rd(0x84))&1:break
        yield
    else:raise AssertionError('TX did not start')
    yield from wr(0x80,0)
    yield from wait(0x98,7)
    for _ in range(100):yield
    assert (yield from rd(0x98))==7
    assert struct.unpack('<8I',get(BASE+32,32))[3]==0x80000000,'queued ownership lost'
    assert len(sent)==6
    for _ in range(20):yield
    assert (yield from rd(0x84))==0
    assert (yield from rd(0x40))==0 and (yield from rd(0x44))==0
    assert responses['cpu'] and responses['video']
    assert not (yield arbiter.unexpected_response)
    # A PHY reset may abort a frame being discarded while DMA is disabled.
    # Such a frame owns no descriptor/buffer and must not wedge reinitialization.
    yield dut.source.valid.eq(1);yield dut.source.be.eq(15);yield dut.source.last.eq(0)
    for _ in range(3):yield
    yield dut.source.valid.eq(0);yield
    assert (yield from rd(0x84))==0
    # The PHY reset/link drop takes far longer than the RX quiet window.
    for _ in range(520):yield
    yield from wr(0x80,2)
    assert (yield from rd(0x84))==0
    # Dynamic IODELAY tap updates require DMA stopped & drained and tap <= 240.
    assert ((yield from rd(0x68)) & 0xff) == 200
    yield from wr(0x68, 0x80000090)
    assert ((yield from rd(0x68)) & 0xff) == 0x90
    assert (yield from rd(0x6c)) == 0x90909090
    yield from wr(0x6c, 0x78563412)
    assert (yield from rd(0x6c)) == 0x78563412
    yield dut.off.eq(0x68);yield dut.wdata.eq(241);yield dut.write.eq(1);yield dut.selected.eq(1)
    yield;yield
    assert not (yield dut.ok),'tap > 240 accepted'
    yield dut.selected.eq(0);yield
    # Re-enable DMA and verify bounded first-bad-frame capture + RX_ER vs FCS separation.
    desc(BASE+0x100,BASE+0x4000,0)
    yield from wr(0x80,1)
    yield dut.off.eq(0x68);yield dut.wdata.eq(100);yield dut.write.eq(1);yield dut.selected.eq(1)
    yield;yield
    assert not (yield dut.ok),'tap update while enabled accepted'
    yield dut.selected.eq(0);yield
    # Inject a bad frame with RX_ER on byte 5 (word 1 lane 1) and FCS error:
    # must lock diag buffer, increment rx_errors/rx_fcs_errors/rx_er_frames, and NOT advance rxprod.
    yield from wr(0x70,3)
    bad_words = [0x11223344, 0x55667788, 0x99aabbcc]
    for idx, w in enumerate(bad_words):
        yield dut.source.valid.eq(1);yield dut.source.data.eq(w);yield dut.source.be.eq(15)
        yield dut.rx_word_rx_er.eq(0b0010 if idx == 1 else 0)
        yield dut.source.error.eq(1 if idx == 2 else 0)
        yield dut.rx_frame_fcs_error.eq(1 if idx == 2 else 0)
        yield dut.rx_fcs_rx_er.eq(0b0100 if idx == 2 else 0)
        yield dut.source.last.eq(idx == 2);yield
    yield dut.source.valid.eq(0);yield dut.source.last.eq(0);yield dut.source.error.eq(0)
    yield dut.rx_word_rx_er.eq(0);yield dut.rx_frame_fcs_error.eq(0);yield dut.rx_fcs_rx_er.eq(0);yield
    for _ in range(10):yield
    assert (yield from rd(0x9c)) == 0,'bad frame leaked into RX ring'
    assert (yield from rd(0x44)) == 1 and (yield from rd(0x48)) == 1 and (yield from rd(0x64)) == 1
    diag_status = yield from rd(0x70)
    assert (diag_status & 0x3) == 0x3 and ((diag_status >> 8) & 0xf) == 0x3 and (diag_status >> 16) == 12, hex(diag_status)
    for idx, expected_w in enumerate(bad_words):
        yield from wr(0x78, idx)
        assert (yield from rd(0x7c)) == expected_w
        err_info = yield from rd(0x74)
        assert (err_info & 0x7ff) == 5 and ((err_info >> 16) & 0xf) == 0x4, hex(err_info)
        assert ((err_info >> 24) & 0xf) == (0x2 if idx == 1 else 0), hex(err_info)
    # Second bad frame while locked must not overwrite the first bad frame capture.
    yield dut.source.valid.eq(1);yield dut.source.data.eq(0xdeadbeef);yield dut.source.be.eq(15)
    yield dut.source.error.eq(1);yield dut.rx_frame_fcs_error.eq(1);yield dut.source.last.eq(1);yield
    yield dut.source.valid.eq(0);yield dut.source.last.eq(0);yield dut.source.error.eq(0);yield dut.rx_frame_fcs_error.eq(0);yield
    assert (yield from rd(0x44)) == 2 and (yield from rd(0x48)) == 2 and (yield from rd(0x64)) == 1
    yield from wr(0x78, 0)
    assert (yield from rd(0x7c)) == 0x11223344,'locked first bad frame overwritten'
    # A frame that starts around an accepted reset (beat at the ok sample, valid bubble
    # at the commit cycle) must be dropped through its last; its suffix must never be
    # published as a frame. A later frame must still be received normally.
    accepted=0
    for disabled in (False,True):
      for gap in range(1,5):
        # disabled: the straddling frame's first beat is discarded (RX off) at admission
        yield from wr(0x80,0 if disabled else 1)
        desc(BASE+0x100,BASE+0x4000,0);put(BASE+0x4000,b'\xa5'*64)
        yield dut.off.eq(0x80);yield dut.wdata.eq(3);yield dut.write.eq(1);yield dut.selected.eq(1)
        yield
        for i in range(gap):
            yield dut.source.valid.eq(i==gap-1);yield dut.source.data.eq(0xc0de0000|i)
            yield dut.source.be.eq(15);yield dut.source.last.eq(0);yield
        ok=(yield dut.ok)
        yield dut.source.valid.eq(0);yield dut.commit.eq(1);yield
        yield dut.commit.eq(0);yield dut.selected.eq(0)
        # Re-enable (reset disables the DMA) before the suffix resumes.
        if ok:yield from wr(0x80,1)
        for i in range(15):
            yield dut.source.valid.eq(1);yield dut.source.data.eq(0x5afe0000|i)
            yield dut.source.be.eq(15);yield dut.source.last.eq(i==14);yield
        yield dut.source.valid.eq(0);yield dut.source.last.eq(0)
        for _ in range(60):yield
        if not ok:
            yield from wr(0x80,3);yield from wr(0x80,1);continue
        accepted+=1
        assert (yield from rd(0x9c))==0,('reset-straddling frame suffix published',gap,disabled)
        payload=bytes((i*13+gap)&255 for i in range(60))
        for i in range(0,60,4):
            yield dut.source.valid.eq(1);yield dut.source.data.eq(int.from_bytes(payload[i:i+4],'little'))
            yield dut.source.be.eq(15);yield dut.source.last.eq(i+4>=60);yield
        yield dut.source.valid.eq(0);yield dut.source.last.eq(0)
        yield from wait(0x9c,1)
        assert get(BASE+0x4000,60)==payload,('RX after reset',gap,disabled)
    assert accepted,'no reset accepted'
    # An accepted frame aborted upstream (MAC/PHY reset: no last ever) keeps the DMA
    # busy only until the RX quiet window expires; then a reset is admitted, restarts
    # assembly, and the next frame is received intact.
    yield from wr(0x80,1)
    desc(BASE+0x100,BASE+0x4000,0);put(BASE+0x4000,b'\xa5'*64)
    for i in range(3):
        yield dut.source.valid.eq(1);yield dut.source.data.eq(0xab0de000|i)
        yield dut.source.be.eq(15);yield dut.source.last.eq(0);yield
    yield dut.source.valid.eq(0);yield
    assert (yield from rd(0x84))&1,'open accepted frame not busy'
    for _ in range(520):yield
    assert not ((yield from rd(0x84))&1),'aborted accepted frame still busy after quiet window'
    yield from wr(0x80,2);yield from wr(0x80,1)
    payload=bytes((i*29+5)&255 for i in range(60))
    for i in range(0,60,4):
        yield dut.source.valid.eq(1);yield dut.source.data.eq(int.from_bytes(payload[i:i+4],'little'))
        yield dut.source.be.eq(15);yield dut.source.last.eq(i+4>=60);yield
    yield dut.source.valid.eq(0);yield dut.source.last.eq(0)
    yield from wait(0x9c,1)
    assert get(BASE+0x4000,60)==payload,'RX after aborted accepted frame'
    yield from wr(0xa0,1)
    # Same abort, then a ring swap without a reset: the aborted prefix must have been
    # retired, so the replacement ring receives exactly the new frame.
    drops=yield from rd(0x40)
    for i in range(3):
        yield dut.source.valid.eq(1);yield dut.source.data.eq(0xab0de100|i)
        yield dut.source.be.eq(15);yield dut.source.last.eq(0);yield
    yield dut.source.valid.eq(0);yield
    for _ in range(520):yield
    assert (yield from rd(0x40))==drops+1,'aborted frame not counted as a drop'
    yield from wr(0x80,0)
    yield from wr(0x8c,BASE+0x200)
    desc(BASE+0x200+32,BASE+0x5000,0);put(BASE+0x5000,b'\xa5'*96)
    yield from wr(0x80,1)
    payload=bytes((i*31+9)&255 for i in range(60))
    for i in range(0,60,4):
        yield dut.source.valid.eq(1);yield dut.source.data.eq(int.from_bytes(payload[i:i+4],'little'))
        yield dut.source.be.eq(15);yield dut.source.last.eq(i+4>=60);yield
    yield dut.source.valid.eq(0);yield dut.source.last.eq(0)
    yield from wait(0x9c,2)
    words=struct.unpack('<8I',get(BASE+0x200+32,32))
    assert words[2]==60,('replacement ring length',words)
    assert get(BASE+0x5000,60)==payload,'replacement ring data'
    # A reset landing anywhere around the quiet-retirement edge counts the aborted
    # (discarded) prefix exactly once.
    yield from wr(0x80,0)
    for wait_cycles in range(500,516):
        drops=yield from rd(0x40)
        for i in range(3):
            yield dut.source.valid.eq(1);yield dut.source.data.eq(0xed9e0000|i)
            yield dut.source.be.eq(15);yield dut.source.last.eq(0);yield
        yield dut.source.valid.eq(0)
        for _ in range(wait_cycles):yield
        yield from wr(0x80,2)
        for _ in range(520):yield
        assert (yield from rd(0x40))==drops+1,('drop count at retire edge',wait_cycles,(yield from rd(0x40))-drops)
    yield from wr(0x80,0)

put(BASE+0xc00,b'\x3c'*32)
fragment=top.get_fragment()
for memory_block in fragment.specials:
    if isinstance(memory_block,Memory):
        for port in memory_block.ports:
            if port.dat_r is None:port.dat_r=Signal(memory_block.width)
run_simulation(fragment,{'sys':[bench(),capture()],'ddr':[memory(),cpu_traffic(),video_traffic()]},clocks={'sys':20,'ddr':10})
print('PASS Ethernet DMA rings: TX/RX, wrap, masks, descriptor ownership, invalid address')
