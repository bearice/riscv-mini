"""Pure-Python ChaCha20-Poly1305 (RFC 8439) and WireGuard transport-data packets.

Reference model for the router's WireGuard decrypt engine simulations and board
tests. Not constant-time; test use only. Run directly to check the RFC 8439
test vectors.
"""
import struct

MASK32 = 0xFFFFFFFF
P1305 = (1 << 130) - 5


def _rotl(v, n):
    return ((v << n) & MASK32) | (v >> (32 - n))


def _qr(s, a, b, c, d):
    s[a] = (s[a] + s[b]) & MASK32; s[d] = _rotl(s[d] ^ s[a], 16)
    s[c] = (s[c] + s[d]) & MASK32; s[b] = _rotl(s[b] ^ s[c], 12)
    s[a] = (s[a] + s[b]) & MASK32; s[d] = _rotl(s[d] ^ s[a], 8)
    s[c] = (s[c] + s[d]) & MASK32; s[b] = _rotl(s[b] ^ s[c], 7)


def chacha20_block(key, counter, nonce):
    """One 64-byte ChaCha20 block (RFC 8439 2.3). key 32 B, nonce 12 B."""
    state = [0x61707865, 0x3320646e, 0x79622d32, 0x6b206574,
             *struct.unpack('<8I', key), counter & MASK32, *struct.unpack('<3I', nonce)]
    s = list(state)
    for _ in range(10):
        _qr(s, 0, 4, 8, 12); _qr(s, 1, 5, 9, 13); _qr(s, 2, 6, 10, 14); _qr(s, 3, 7, 11, 15)
        _qr(s, 0, 5, 10, 15); _qr(s, 1, 6, 11, 12); _qr(s, 2, 7, 8, 13); _qr(s, 3, 4, 9, 14)
    return struct.pack('<16I', *[(x + y) & MASK32 for x, y in zip(s, state)])


def chacha20_xor(key, counter, nonce, data):
    out = bytearray()
    for i in range(0, len(data), 64):
        ks = chacha20_block(key, counter + i // 64, nonce)
        out += bytes(a ^ b for a, b in zip(data[i:i + 64], ks))
    return bytes(out)


def poly1305_mac(otk, msg):
    """Poly1305 (RFC 8439 2.5). otk 32 B one-time key."""
    r = int.from_bytes(otk[:16], 'little') & 0x0ffffffc0ffffffc0ffffffc0fffffff
    s = int.from_bytes(otk[16:32], 'little')
    acc = 0
    for i in range(0, len(msg), 16):
        block = msg[i:i + 16]
        n = int.from_bytes(block + b'\x01', 'little')
        acc = ((acc + n) * r) % P1305
    return ((acc + s) & ((1 << 128) - 1)).to_bytes(16, 'little')


def _pad16(b):
    return b'\x00' * (-len(b) % 16)


def aead_encrypt(key, nonce, plaintext, aad=b''):
    """ChaCha20-Poly1305 AEAD (RFC 8439 2.8): returns ciphertext || tag."""
    otk = chacha20_block(key, 0, nonce)[:32]
    ct = chacha20_xor(key, 1, nonce, plaintext)
    mac_data = aad + _pad16(aad) + ct + _pad16(ct) + struct.pack('<QQ', len(aad), len(ct))
    return ct + poly1305_mac(otk, mac_data)


def aead_decrypt(key, nonce, sealed, aad=b''):
    """Returns plaintext, or None if the tag does not verify."""
    if len(sealed) < 16:
        return None
    ct, tag = sealed[:-16], sealed[-16:]
    otk = chacha20_block(key, 0, nonce)[:32]
    mac_data = aad + _pad16(aad) + ct + _pad16(ct) + struct.pack('<QQ', len(aad), len(ct))
    if poly1305_mac(otk, mac_data) != tag:
        return None
    return chacha20_xor(key, 1, nonce, ct)


# ---------------------------------------------------------------------------
# WireGuard transport data message (type 4)
# ---------------------------------------------------------------------------
WG_TYPE_DATA = 4


def wg_nonce(counter):
    """WireGuard nonce: 32 zero bits || 64-bit little-endian counter."""
    return b'\x00' * 4 + struct.pack('<Q', counter)


def wg_data_message(receiver_index, counter, key, inner_packet):
    """UDP payload of a WireGuard data message carrying ``inner_packet`` (an IP
    packet, or b'' for a keepalive). Plaintext is zero-padded to 16 bytes."""
    plain = inner_packet + _pad16(inner_packet)
    sealed = aead_encrypt(key, wg_nonce(counter), plain)
    return struct.pack('<BxxxIQ', WG_TYPE_DATA, receiver_index, counter) + sealed


def wg_parse_data_message(payload, key):
    """Inverse of wg_data_message: returns (receiver_index, counter, plaintext or
    None). Plaintext still carries its zero padding."""
    msg_type, receiver_index, counter = struct.unpack('<BxxxIQ', payload[:16])
    assert msg_type == WG_TYPE_DATA
    return receiver_index, counter, aead_decrypt(key, wg_nonce(counter), payload[16:])


def _selftest():
    # RFC 8439 2.3.2 block function
    key = bytes(range(32))
    nonce = bytes.fromhex('000000090000004a00000000')
    blk = chacha20_block(key, 1, nonce)
    assert blk.hex().startswith('10f1e7e4d13b5915500fdd1fa32071c4'), blk.hex()
    # RFC 8439 2.5.2 Poly1305
    otk = bytes.fromhex('85d6be7857556d337f4452fe42d506a80103808afb0db2fd4abff6af4149f51b')
    tag = poly1305_mac(otk, b'Cryptographic Forum Research Group')
    assert tag.hex() == 'a8061dc1305136c6c22b8baf0c0127a9', tag.hex()
    # RFC 8439 2.8.2 AEAD
    key = bytes(range(0x80, 0xa0))
    nonce = bytes.fromhex('070000004041424344454647')
    aad = bytes.fromhex('50515253c0c1c2c3c4c5c6c7')
    pt = (b"Ladies and Gentlemen of the class of '99: If I could offer you only one tip "
          b"for the future, sunscreen would be it.")
    sealed = aead_encrypt(key, nonce, pt, aad)
    assert sealed[-16:].hex() == '1ae10b594f09e26a7e902ecbd0600691', sealed[-16:].hex()
    assert sealed[:16].hex() == 'd31a8d34648e60db7b86afbc53ef7ec2', sealed[:16].hex()
    assert aead_decrypt(key, nonce, sealed, aad) == pt
    bad = bytearray(sealed); bad[0] ^= 1
    assert aead_decrypt(key, nonce, bytes(bad), aad) is None
    # WireGuard round trip
    k = bytes(range(32))
    msg = wg_data_message(0x11223344, 7, k, b'\x45' + b'x' * 40)
    ri, ctr, plain = wg_parse_data_message(msg, k)
    assert (ri, ctr) == (0x11223344, 7) and plain[:41] == b'\x45' + b'x' * 40 and len(plain) == 48
    print('wg_ref selftest OK')


if __name__ == '__main__':
    _selftest()
