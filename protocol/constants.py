"""Constants of the MV2 USB stream (docs/protocol.md).

Frame, all little-endian:
    FE FD FC FB | len u16 | id u16 | delta u32 | sampleCount u32 | U1..U3 3 x f32
    | per block m: I[6] f32 sum of squares, P[6] f32 sum | crc u8

len counts the bytes after the len field up to the end of the payload (CRC
excluded); crc is the XOR of every byte from len to the end of the payload.
"""

BAUD_RATE = 921_600

SYNC = b"\xfe\xfd\xfc\xfb"
LEN_SIZE = 2
CRC_SIZE = 1
FRAME_OVERHEAD = len(SYNC) + LEN_SIZE + CRC_SIZE  # bytes not counted in len

HEADER_LEN = 22  # id 2 + delta 4 + sampleCount 4 + 3 x U 4, counted in len
PHASES = 3
CHANNELS_PER_BLOCK = 6
BLOCK_LEN = 48  # 6 x I f32 + 6 x P f32
MIN_BLOCKS = 1  # the master block is always present
MAX_BLOCKS = 9  # master + 8 x 6I
MAX_FRAME_SIZE = FRAME_OVERHEAD + HEADER_LEN + BLOCK_LEN * MAX_BLOCKS  # 461 B

# The device ADC rate; sampleCount counts the samples of a half-cycle at this rate.
SAMPLE_RATE_HZ = 15_625
NS_PER_SAMPLE = 1_000_000_000 // SAMPLE_RATE_HZ  # 64,000 ns, exact
FRAMES_PER_S = 100  # one frame per mains half-cycle at 50 Hz

# Fixed divisor of the payload sums at 50 Hz: the header sampleCount is NOT the
# count behind the sums (boot frames carry counts 0/24/147 with full-size sums).
DIVISOR_50HZ = 156
# Inclusive steady-state band of sampleCount at 50 Hz: the mean is 154.7-157.8
# over 50 Hz +/-1 % and the count jitters +/-2 around it.
SAMPLE_COUNT_BAND_50HZ = (153, 159)

ID_MODULO = 1 << 16  # the frame id is a u16 that wraps cleanly

# The master payload (U and block 0) is refreshed every 4th frame only, and the
# master payload of frame j describes the half-cycle of the 6I blocks of frame j + 2.
MASTER_REFRESH_FRAMES = 4
MASTER_LAG_FRAMES = 2

# Tri master: block 0 ch4-6 always read exactly 0.0.
TRI_MASTER_CHANNELS = 3


def payload_len(n_blocks: int) -> int:
    """Value of the len field for a frame with n_blocks blocks."""
    return HEADER_LEN + BLOCK_LEN * n_blocks


def frame_size(n_blocks: int) -> int:
    """Whole frame size in bytes, sync and CRC included: 29 + 48 M."""
    return FRAME_OVERHEAD + payload_len(n_blocks)


def blocks_for_len(length: int) -> int | None:
    """Block count for a len field value, None when it is not a valid length."""
    n_blocks, rest = divmod(length - HEADER_LEN, BLOCK_LEN)
    if rest or not MIN_BLOCKS <= n_blocks <= MAX_BLOCKS:
        return None
    return n_blocks
