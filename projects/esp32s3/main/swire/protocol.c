// SPDX-License-Identifier: GPL-3.0-or-later
#include "swire.h"
#include <string.h>

// USB bulk: 9E 'S' 'W' op addr[3,BE] count [data]. No padding or batching.
uint16_t swire_command(const uint8_t *p, size_t n, uint8_t *out, bool busy)
{
    out[0] = 0x9e;
    out[1] = SW_PACKET;
    if (n < 4 || p[1] != 'S' || p[2] != 'W') return 2;
    if (p[3] == 3 && n == 4) {
        swire_release();
        out[1] = SW_OK;
        return 2;
    }
    if (p[3] == 0 && n == 4) {
        const uint8_t info[] = {SW_OK, 'S', 'W', 1, SWIRE_GPIO, SWIRE_MAX};
        memcpy(out + 1, info, sizeof(info));
        return 1 + sizeof(info);
    }
    if (p[3] == 4 && n == 4) {
        out[1] = busy ? SW_BUSY : swire_loopback(out + 2);
        return out[1] == SW_OK ? 6 : 2;
    }
    if (p[3] == 5 && n == 6 && p[4] <= 2 && p[5] >= 20 && p[5] <= 100) {
        out[1] = busy ? SW_BUSY : swire_start(p[4], p[5], out + 2);
        return out[1] == SW_OK ? 10 : 2;
    }
    if (n < 8 || (p[3] != 1 && p[3] != 2)) return 2;
    bool read = p[3] == 1;
    uint32_t addr = ((uint32_t)p[4] << 16) | (p[5] << 8) | p[6];
    size_t count = p[7];
    if (!count || count > SWIRE_MAX || addr + count > 0x1000000 ||
        n != 8 + (read ? 0 : count)) return 2;
    if (busy) {
        out[1] = SW_BUSY;
        return 2;
    }
    if (!read) memcpy(out + 2, p + 8, count);
    out[1] = swire_transfer(addr, read, out + 2, count);
    return 2 + (read && out[1] == SW_OK ? count : 0);
}
