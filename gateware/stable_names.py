"""Deterministic Verilog names from the module tree.

Migen/LiteX names a signal from its creation backtrace: enclosing objects appear as
``classname + global creation index`` (``framearbiter2``, ``syncfifo0``) and the namer
keeps only the shortest suffix that is unique across the whole design. Adding one module
anywhere therefore renumbers or re-prefixes unrelated signals, memories and BSRAM
instances, which makes netlists, timing reports and PnR results hard to compare.

``install(top, platform)`` assigns every unnamed signal and memory a ``name_override``
just before Verilog generation:

* modules are named by their submodule attribute path from ``top``
  (``sfp_router_tun_q_reg``); anonymous submodules by class name plus an index that is
  local to their parent;
* a signal is owned by the innermost module of the tree in its creation backtrace and is
  named ``<module path>_<variable name>``; a memory by the innermost module whose
  fragment holds it;
* names given explicitly with ``name=`` (signals and memories) are kept verbatim while
  unique, since constraints refer to them; colliding explicit names get the module path;
* existing ``name_override`` values (clock domains, IO pads, constraint anchors) stay.

Remaining collisions get ``_1``, ``_2``... in creation order inside their own group, so a
change only renames signals of the module where it happens.
"""

import collections
import itertools
import re

from migen.fhdl import tracer
from migen.fhdl.module import Module
from migen.fhdl.specials import Memory
from migen.fhdl.structure import Signal
from migen.fhdl.tools import list_signals, list_special_ios

_EXPLICIT = '_stable_explicit_name'
_tracking = False


_CALL_OPS = {'CALL_FUNCTION', 'CALL_FUNCTION_KW', 'CALL_FUNCTION_EX', 'CALL_METHOD',
             'CALL_METHOD_KW', 'CALL', 'CALL_KW'}
_SKIP_OPS = {'LOAD_GLOBAL', 'LOAD_NAME', 'LOAD_ATTR', 'LOAD_FAST', 'LOAD_DEREF', 'DUP_TOP',
             'BUILD_LIST', 'CACHE', 'COPY', 'EXTENDED_ARG'}
_STORE_OPS = {'STORE_NAME', 'STORE_ATTR', 'STORE_FAST', 'STORE_DEREF', 'STORE_GLOBAL'}
_instr_cache = {}


def _get_var_name(frame):
    """tracer.get_var_name with operands decoded by ``dis`` for the running Python."""
    import dis
    code = frame.f_code
    instrs = _instr_cache.get(code)
    if instrs is None:
        instrs = _instr_cache[code] = list(dis.get_instructions(code))
    offsets = [i.offset for i in instrs]
    import bisect
    k = bisect.bisect_right(offsets, frame.f_lasti) - 1
    while k > 0 and instrs[k].opname == 'CACHE':
        k -= 1
    if k < 0 or instrs[k].opname not in _CALL_OPS:
        return None
    # Comprehensions run inline since Python 3.12 (PEP 709): the call is followed by
    # LIST_APPEND/MAP_ADD/SET_ADD, and the result is stored after the loop's END_FOR,
    # among stores that restore the comprehension's own variables. (Before 3.12 the
    # comprehension has its own frame and trace_back reaches the store one frame out.)
    comp_vars = {i.argval for i in instrs if i.opname == 'LOAD_FAST_AND_CLEAR'}
    j = k + 1
    after_comp = False
    while j < len(instrs):
        ins = instrs[j]
        if ins.opname in ('LIST_APPEND', 'MAP_ADD', 'SET_ADD'):
            after_comp = True
            depth = 1
            while depth and j + 1 < len(instrs):
                j += 1
                op = instrs[j].opname
                depth += (op == 'FOR_ITER') - (op == 'END_FOR')
            if depth:
                return None
        elif ins.opname in _STORE_OPS and not (ins.opname == 'STORE_FAST' and ins.argval in comp_vars):
            return ins.argval
        elif ins.opname in _SKIP_OPS or (after_comp and ins.opname in ('SWAP', 'POP_TOP', 'STORE_FAST')):
            pass
        else:
            return None
        j += 1
    return None


def track_explicit_names():
    """Record which signals/memories get an explicit ``name=``; call before elaboration."""
    global _tracking
    if _tracking:
        return
    _tracking = True
    import inspect
    import sys
    import types
    import migen.fhdl.structure as structure
    import migen.genlib.record as record_mod
    record_code = record_mod.Record.__init__.__code__
    signal_code = Signal.__init__.__code__

    # Signal.__init__ calls ``_tracer.trace_back(name)``, which walks frames from a fixed
    # depth. A wrapper frame would leak into every backtrace, so the wrapper calls a copy
    # of trace_back that starts one frame further out.
    source = inspect.getsource(tracer.trace_back).replace('f_back.f_back', 'f_back.f_back.f_back')
    namespace = dict(vars(tracer))
    # ... and resolves the assigned variable with ``dis``: Migen's get_var_name decodes
    # raw bytecode with 3.11+ STORE_DEREF semantics, so on older Pythons a signal stored
    # into a closure variable is named after an unrelated local.
    namespace['get_var_name'] = _get_var_name
    exec(compile(source, tracer.__file__, 'exec'), namespace)
    deep_trace_back = namespace['trace_back']

    def trace_back(varname=None):
        if varname is not None:
            init = sys._getframe(1)
            # Record field names are derived (prefix + field), not chosen by the author
            if init.f_code is signal_code and sys._getframe(2).f_code is not record_code:
                setattr(init.f_locals['self'], _EXPLICIT, varname)
        return deep_trace_back(varname)

    shim = types.SimpleNamespace(**{k: v for k, v in vars(tracer).items() if not k.startswith('__')})
    shim.trace_back = trace_back
    structure._tracer = shim

    mem_init = Memory.__init__
    sequence = itertools.count()

    def memory_init(self, width, depth, init=None, name=None):
        mem_init(self, width, depth, init=init, name=name)
        self._stable_inferred_name = None if name is not None else self.name_override
        self._stable_seq = next(sequence)    # creation order, the final tie-breaker

    Memory.__init__ = memory_init


def _module_paths(top):
    paths = {}
    order = []

    def walk(module, path, depth):
        paths[id(module)] = (path, depth)
        order.append(module)
        counts = collections.Counter()
        for name, sub in module._submodules:
            if name is None:
                cls = tracer.remove_underscore(sub.__class__.__name__.lower())
                name = '%s%d' % (cls, counts[cls])
                counts[cls] += 1
            walk(sub, path + '_' + name if path else name, depth + 1)

    walk(top, '', 0)
    return paths, order


def _resolve(name, idx):
    for key in (name, '_' + name):
        objs = tracer.classname_to_objs.get(key)
        if objs is not None and idx < len(objs):
            return objs[idx]
    return None


def _clean(name):
    name = re.sub(r'[^A-Za-z0-9_]', '_', name).strip('_') or 'sig'
    return name if not name[0].isdigit() else 'n' + name


def _signal_name(sig, paths):
    bt = sig.backtrace
    owner_i, owner_path = -1, ''
    for i, (name, idx) in enumerate(bt):
        obj = _resolve(name, idx)
        if obj is not None and id(obj) in paths:
            owner_i, owner_path = i, paths[id(obj)][0]
    leaf = None
    if bt and owner_i < len(bt) - 1:
        last, idx = bt[-1]
        obj = _resolve(last, idx)
        if obj is None or not isinstance(obj, Module):
            leaf = last
    return owner_path, _clean(leaf or 'sig')


def _join(path, leaf):
    return _clean(path + '_' + leaf if path else leaf)


def assign(top, fragment, io_signals=()):
    """Set ``name_override`` on every unnamed signal/memory of ``fragment`` (from ``top``)."""
    paths, order = _module_paths(top)
    io_signals = set(io_signals)
    signals = list_signals(fragment) | list_special_ios(fragment, True, True, True)
    memories = {s for s in fragment.specials if isinstance(s, Memory)}

    # Memory owner: innermost module whose fragment holds it (fragments include children).
    mem_owner = {}
    for module in order:
        depth = paths[id(module)][1]
        for special in module._fragment.specials:
            if isinstance(special, Memory) and special in memories:
                if special not in mem_owner or depth > mem_owner[special][1]:
                    mem_owner[special] = (paths[id(module)][0], depth)

    fixed = set()          # names already taken by existing overrides
    wanted = []            # (object, explicit_name or None, owner path, leaf, creation key)
    for sig in signals:
        if sig.name_override is not None:
            fixed.add(sig.name_override)
            continue
        if sig in io_signals:
            continue
        path, leaf = _signal_name(sig, paths)
        wanted.append((sig, getattr(sig, _EXPLICIT, None), path, leaf, (0, sig.duid)))
    for mem in memories:
        # explicit: given as name=, or name_override set by the author after construction
        explicit = (mem.name_override
                    if getattr(mem, '_stable_inferred_name', mem.name_override) != mem.name_override
                    else None)
        path = mem_owner.get(mem, ('', 0))[0]
        wanted.append((mem, explicit, path, _clean(mem.name_override or 'mem'),
                       (1, getattr(mem, '_stable_seq', 0))))

    # Explicit names stay verbatim while unique; otherwise everything is path-qualified.
    explicit_count = collections.Counter(e for _, e, _, _, _ in wanted if e is not None)
    named = collections.defaultdict(list)
    for obj, explicit, path, leaf, key in wanted:
        if explicit is not None and explicit_count[explicit] == 1 and explicit not in fixed:
            name = _clean(explicit)
        else:
            name = _join(path, _clean(explicit) if explicit is not None else leaf)
        named[name].append((key, obj))

    taken = set(fixed)
    for name in sorted(named):
        group = sorted(named[name], key=lambda t: t[0])
        for n, (_, obj) in enumerate(group):
            candidate = name if n == 0 else '%s_%d' % (name, n)
            while candidate in taken:
                n += 1
                candidate = '%s_%d' % (name, n)
            taken.add(candidate)
            obj.name_override = candidate
    return len(wanted)


def install(top, platform):
    """Name ``top``'s signals deterministically whenever ``platform`` emits Verilog."""
    track_explicit_names()
    original = platform.get_verilog

    def get_verilog(fragment, **kwargs):
        top.finalize()
        target = fragment if not isinstance(fragment, Module) else fragment.get_fragment()
        assign(top, target, platform.constraint_manager.get_io_signals())
        return original(target, **kwargs)

    platform.get_verilog = get_verilog
