// SPDX-License-Identifier: GPL-3.0-or-later
#include "usb2uart_parity.h"
#include <assert.h>

int main(void)
{
    assert(cherrydap_uart_parity_from_cdc(0u) == CHERRYDAP_UART_PARITY_NONE);
    assert(cherrydap_uart_parity_from_cdc(1u) == CHERRYDAP_UART_PARITY_ODD);
    assert(cherrydap_uart_parity_from_cdc(2u) == CHERRYDAP_UART_PARITY_EVEN);
    assert(cherrydap_uart_parity_from_cdc(3u) == CHERRYDAP_UART_PARITY_INVALID);
    assert(cherrydap_uart_parity_from_cdc(4u) == CHERRYDAP_UART_PARITY_INVALID);
    assert(cherrydap_uart_parity_from_cdc(0xFFu) == CHERRYDAP_UART_PARITY_INVALID);
    return 0;
}
