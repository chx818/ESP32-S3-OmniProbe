// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once
#include "swire.h"

// 20 MHz RMT, 1 us unit, five units/bit. MSB first, including the command flag.
#define UNIT 20
static inline uint16_t swire_word(uint8_t value, bool command)
{
    return ((uint16_t)command << 9) | (value << 1); // trailing short low
}

// Low pulses: master's read strobe, eight target bits and stop.
// Ignore high time before the strobe and after stop (RMT idle threshold).
static inline int swire_decode(const uint16_t *low, const uint16_t *high,
                               size_t n, uint8_t *out)
{
    if (n < 2) return SW_TIMEOUT;
    if (n != 10 || low[0] < UNIT/2 || low[0] > 2*UNIT) return SW_FRAME;
    uint8_t value = 0;
    for (int i = 1; i <= 8; ++i) {
        unsigned period = low[i] + high[i];
        if (period < 3*UNIT || period > 7*UNIT || !low[i] || !high[i])
            return SW_FRAME;
        if (low[i]*3 > period && high[i]*3 > period) return SW_FRAME;
        value = (value << 1) | (low[i] > high[i]);
    }
    if (low[9] < UNIT/2 || low[9] > 2*UNIT) return SW_FRAME;
    *out = value;
    return SW_OK;
}
