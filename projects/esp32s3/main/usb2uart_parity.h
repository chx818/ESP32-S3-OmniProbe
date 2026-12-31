// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once
#include <stdint.h>

enum {
    CHERRYDAP_UART_PARITY_INVALID = -1,
    CHERRYDAP_UART_PARITY_NONE = 0,
    CHERRYDAP_UART_PARITY_EVEN = 2,
    CHERRYDAP_UART_PARITY_ODD = 3,
};

/* USB CDC ACM bParityType: 0=None, 1=Odd, 2=Even, 3=Mark, 4=Space. */
static inline int cherrydap_uart_parity_from_cdc(uint8_t parity)
{
    switch (parity) {
    case 0u:
        return CHERRYDAP_UART_PARITY_NONE;
    case 1u:
        return CHERRYDAP_UART_PARITY_ODD;
    case 2u:
        return CHERRYDAP_UART_PARITY_EVEN;
    default:
        return CHERRYDAP_UART_PARITY_INVALID;
    }
}
