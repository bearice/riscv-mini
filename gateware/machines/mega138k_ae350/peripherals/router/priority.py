"""Balanced-tree priority select shared by the Phase 2 lookup tables."""
from migen import Cat, Mux


def priority_select(matches, values):
    """Return ``(hit, value)`` for the lowest-index asserted match.

    ``matches`` is a list of 1-bit expressions and ``values`` a same-length list
    of equal-width expressions. The tree is log2(N) Mux levels deep instead of a
    linear N-deep chain, which matters at 78.125 MHz for 16..64-entry tables.
    """
    nodes = [(m, v) for m, v in zip(matches, values)]
    while len(nodes) > 1:
        nxt = []
        for i in range(0, len(nodes) - 1, 2):
            (h_lo, v_lo), (h_hi, v_hi) = nodes[i], nodes[i + 1]
            nxt.append((h_lo | h_hi, Mux(h_lo, v_lo, v_hi)))
        if len(nodes) % 2:
            nxt.append(nodes[-1])
        nodes = nxt
    return nodes[0]
