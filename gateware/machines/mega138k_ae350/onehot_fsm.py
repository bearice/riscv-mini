"""Migen FSM whose state register GowinSynthesis implements one-hot."""
from migen import Case, Constant, FSM, If, Module, Mux, Signal
from migen.fhdl.bitcontainer import value_bits_sign
from migen.fhdl.structure import _Assign
from migen.fhdl.visit import NodeTransformer
from migen.genlib.fsm import NextState, NextValue, _target_eq


def _balanced_or(items):
    """OR a sequence of signals/expressions using a balanced binary tree."""
    items = list(items)
    if not items:
        return Constant(0, 1)
    while len(items) > 1:
        nxt = []
        for i in range(0, len(items), 2):
            if i + 1 < len(items):
                nxt.append(items[i] | items[i + 1])
            else:
                nxt.append(items[i])
        items = nxt
    return items[0]


def _collect_targets(node, encoding, aliases, targets):
    """Collect ordered unique target state indices referenced by NextState."""
    if isinstance(node, NextState):
        actual_state = aliases.get(node.state, node.state)
        idx = encoding[actual_state]
        if idx not in targets:
            targets.append(idx)
    elif isinstance(node, If):
        _collect_targets(node.t, encoding, aliases, targets)
        _collect_targets(node.f, encoding, aliases, targets)
    elif isinstance(node, Case):
        for stmts in node.cases.values():
            _collect_targets(stmts, encoding, aliases, targets)
    elif isinstance(node, (list, tuple)):
        for stmt in node:
            _collect_targets(stmt, encoding, aliases, targets)


class _LowerExplicitState(NodeTransformer):
    """Lower NextState, NextValue and comb assigns for a single FSM state."""

    def __init__(self, state_idx, encoding, aliases, stmts):
        self.encoding = encoding
        self.aliases = aliases
        self.targets = []
        _collect_targets(stmts, encoding, aliases, self.targets)
        self.local_next = (
            Signal(max=len(self.targets) + 1, name=f"oh_nxt_{state_idx}")
            if self.targets
            else None
        )
        self.nv_drivers = []    # [(target, ce, val), ...]
        self.comb_drivers = []  # [(target, ce, val), ...]

    def _get_driver(self, table, target):
        for t, ce, val in table:
            if _target_eq(target, t):
                return ce, val
        raise KeyError

    def visit_Assign(self, node):
        try:
            ce, val = self._get_driver(self.comb_drivers, node.l)
        except KeyError:
            related = node.l if isinstance(node.l, Signal) else None
            val = Signal(bits_sign=value_bits_sign(node.l), related=related)
            ce = Signal(related=related)
            self.comb_drivers.append((node.l, ce, val))
        return (val.eq(node.r), ce.eq(1))

    def visit_unknown(self, node):
        if isinstance(node, NextState):
            actual_state = self.aliases.get(node.state, node.state)
            idx = self.encoding[actual_state]
            return self.local_next.eq(self.targets.index(idx) + 1)
        elif isinstance(node, NextValue):
            try:
                ce, val = self._get_driver(self.nv_drivers, node.target)
            except KeyError:
                related = node.target if isinstance(node.target, Signal) else None
                val = Signal(bits_sign=value_bits_sign(node.target), related=related)
                ce = Signal(related=related)
                self.nv_drivers.append((node.target, ce, val))
            return (val.eq(node.value), ce.eq(1))
        else:
            return node


class ExplicitOneHotFSM(FSM):
    """Explicit 1-FF-per-state one-hot FSM with decentralized next-state logic.

    Each state transition and output term is gated directly by its source
    state's individual FF without a global N-state default retention NOR/AND
    tree, eliminating deep ``state_next`` cascades on large FSMs.
    """

    def __init__(self, reset_state=None):
        super().__init__(reset_state=reset_state)
        self._ongoing_signals = []
        self._next_ongoing_signals = []

    def next_ongoing(self, state):
        """Combinational: FSM will be in ``state`` on the next cycle."""
        if state not in self.actions:
            self.actions[state] = []
        sig = Signal()
        self._next_ongoing_signals.append((state, sig))
        return sig

    def ongoing(self, state):
        if state not in self.actions:
            self.actions[state] = []
        is_ongoing = Signal()
        self._ongoing_signals.append((state, is_ongoing))
        return is_ongoing

    def do_finalize(self):
        nstates = len(self.actions)
        self.encoding = dict((s, n) for n, s in enumerate(self.actions.keys()))
        self.decoding = {n: s for s, n in self.encoding.items()}
        reset_idx = self.encoding[self.reset_state]

        self.state_bits = [
            Signal(reset=1 if i == reset_idx else 0, name=f"oh_{str(s).lower()}")
            for i, s in enumerate(self.actions.keys())
        ]
        for sb in self.state_bits:
            sb.attr.add(("syn_maxfan", 32))
        self.next_state_bits = [
            Signal(name=f"oh_d_{str(s).lower()}")
            for s in self.actions.keys()
        ]

        for state, sig in self._ongoing_signals:
            self.comb += sig.eq(self.state_bits[self.encoding[state]])
        for state, sig in self._next_ongoing_signals:
            self.comb += sig.eq(self.next_state_bits[self.encoding[state]])

        incoming = [[] for _ in range(nstates)]
        all_nv = []    # [(target, [(state_idx, ce, val), ...]), ...]
        all_comb = []  # [(target, [(state_idx, ce, val), ...]), ...]

        def _append_global(table, target, entry):
            for t, entries in table:
                if _target_eq(target, t):
                    entries.append(entry)
                    return
            table.append((target, [entry]))

        for s_name, stmts in self.actions.items():
            i = self.encoding[s_name]
            ls = _LowerExplicitState(i, self.encoding, self.state_aliases, stmts)
            if stmts:
                self.comb += ls.visit(stmts)
            if not ls.targets:
                stay_i = self.state_bits[i]
            else:
                stay_i = self.state_bits[i] & (ls.local_next == 0)
                for slot, j in enumerate(ls.targets, 1):
                    incoming[j].append(self.state_bits[i] & (ls.local_next == slot))
            incoming[i].insert(0, stay_i)

            for target, ce, val in ls.nv_drivers:
                _append_global(all_nv, target, (i, ce, val))
            for target, ce, val in ls.comb_drivers:
                _append_global(all_comb, target, (i, ce, val))

        for j in range(nstates):
            self.comb += self.next_state_bits[j].eq(_balanced_or(incoming[j]))
            self.sync += self.state_bits[j].eq(self.next_state_bits[j])

        for state, signal in self.before_leaving_signals.items():
            idx = self.encoding[state]
            self.comb += signal.eq(self.state_bits[idx] & ~self.next_state_bits[idx])
        if self.reset_state in self.after_entering_signals:
            self.after_entering_signals[self.reset_state].reset = 1
        for state, signal in self.before_entering_signals.items():
            idx = self.encoding[state]
            self.comb += signal.eq(~self.state_bits[idx] & self.next_state_bits[idx])

        for target, drivers in all_nv:
            nbits, _ = value_bits_sign(target)
            ens = [self.state_bits[i] & ce for i, ce, _ in drivers]
            ce_total = Signal(related=target if isinstance(target, Signal) else None)
            if nbits >= 24:
                ce_total.attr.add(("syn_maxfan", 32))
            self.comb += ce_total.eq(_balanced_or(ens))
            if len(drivers) == 1:
                val_total = drivers[0][2]
            elif len(drivers) == 2:
                val_total = Mux(ens[0], drivers[0][2], drivers[1][2])
            else:
                terms = []
                for en_k, (_, _, val_k) in zip(ens, drivers):
                    t = Signal(nbits)
                    self.comb += If(en_k, t.eq(val_k))
                    terms.append(t)
                val_total = _balanced_or(terms)
            self.sync += If(ce_total, target.eq(val_total))

        for target, drivers in all_comb:
            nbits, _ = value_bits_sign(target)
            ens = [self.state_bits[i] & ce for i, ce, _ in drivers]
            terms = []
            for en_k, (_, _, val_k) in zip(ens, drivers):
                t = Signal(nbits)
                self.comb += If(en_k, t.eq(val_k))
                terms.append(t)
            or_val = _balanced_or(terms)
            default_val = target.reset.value if isinstance(target, Signal) else 0
            if default_val != 0:
                any_en = _balanced_or(ens)
                self.comb += target.eq(Mux(any_en, or_val, Constant(default_val, nbits)))
            else:
                self.comb += target.eq(or_val)


class OneHotFSM(FSM):
    """SUG550 §5.7: binary state needs a two-level decode before every
    ``ongoing``/``NextValue`` enable; one-hot reduces each to a single FF.

    GowinSynthesis extracts the FSM, and so honours ``syn_encoding``, only
    when the state register is declared before its next value. LiteX sorts
    declarations by name, hence ``state_next`` instead of ``next_state``.
    """
    def do_finalize(self):
        nstates = len(self.actions)
        self.encoding = dict((s, n) for n, s in enumerate(self.actions.keys()))
        self.decoding = {n: s for s, n in self.encoding.items()}

        self.state = Signal(max=nstates, reset=self.encoding[self.reset_state])
        self.state.attr.add(("syn_encoding", "onehot"))
        self.state._enumeration = self.decoding
        self.next_state = Signal(max=nstates, name="state_next")
        self.next_state._enumeration = {n: "{}:{}".format(n, s) for n, s in self.decoding.items()}

        for state, signal in self.before_leaving_signals.items():
            encoded = self.encoding[state]
            self.comb += signal.eq((self.state == encoded) & ~(self.next_state == encoded))
        if self.reset_state in self.after_entering_signals:
            self.after_entering_signals[self.reset_state].reset = 1
        for state, signal in self.before_entering_signals.items():
            encoded = self.encoding[state]
            self.comb += signal.eq(~(self.state == encoded) & (self.next_state == encoded))

        self._finalize_sync(self._lower_controls())
