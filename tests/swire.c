// SPDX-License-Identifier: GPL-3.0-or-later
#include <assert.h>
#include "codec.h"

static unsigned transfers, releases;
void swire_release(void) { releases++; }
int swire_start(uint8_t mode, uint8_t ticks, uint8_t *out) { return SW_OK; }
int swire_loopback(uint8_t *out) { return SW_OK; }
int swire_transfer(uint32_t a, bool r, uint8_t *d, size_t n)
{
    assert(a == 0x123456 && n == 1);
    if (r) *d = 42;
    else assert(*d == 55);
    transfers++;
    return SW_OK;
}

int main(void)
{
    assert(swire_word(0x5a, true) == 0x2b4);
    assert(swire_word(0xff, true) == 0x3fe);
    for (unsigned b = 0; b < 256; b++) {
        uint16_t lo[10] = {UNIT}, hi[10] = {0};
        lo[9] = UNIT;
        for (int i = 1; i < 9; i++) {
            lo[i] = (b & (256 >> i)) ? 82 : 23;
            hi[i] = 100 - lo[i];
        }
        uint8_t v;
        assert(swire_decode(lo, hi, 10, &v) == SW_OK && v == b);
        assert(swire_decode(lo, hi, 1, &v) == SW_TIMEOUT);
        assert(swire_decode(lo, hi, 9, &v) == SW_FRAME);
        hi[2] = lo[2] = 50;
        assert(swire_decode(lo, hi, 10, &v) == SW_FRAME);
    }
    uint8_t p[64] = {0x9e,'S','W',1,0x12,0x34,0x56,1,55}, r[64];
    assert(swire_command(p, 8, r, true) == 2 && r[1] == SW_BUSY);
    assert(swire_command(p, 8, r, false) == 3 && r[2] == 42);
    p[3] = 2;
    for (int n = 0; n < 9; n++)
        assert(swire_command(p, n, r, false) == 2 && r[1] == SW_PACKET);
    assert(swire_command(p, 9, r, false) == 2 && !r[1]);
    p[7] = 49;
    assert(swire_command(p, 57, r, false) == 2 && r[1] == SW_PACKET);
    p[3] = 3;
    assert(swire_command(p, 4, r, true) == 2 && releases == 1);
    p[3] = 5;
    p[4] = 1;
    p[5] = 40;
    assert(swire_command(p, 6, r, true) == 2 && r[1] == SW_BUSY);
    assert(swire_command(p, 6, r, false) == 10 && r[1] == SW_OK);
    p[5] = 0;
    assert(swire_command(p, 6, r, false) == 2 && r[1] == SW_PACKET);
    assert(transfers == 2);
}
