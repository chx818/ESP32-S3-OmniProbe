// SPDX-License-Identifier: GPL-3.0-or-later
/* Read-only probe diagnostics. No target-side transactions are generated. */
#include "CJTAG_DP.h"
#include "soc/io_mux_reg.h"

uint32_t ESP32S3_GPIO_Snapshot(uint8_t *response)
{
    const uint32_t values[] = {
        REG_READ(GPIO_IN_REG),
        REG_READ(GPIO_OUT_REG),
        REG_READ(GPIO_ENABLE_REG),
        REG_READ(IO_MUX_GPIO6_REG),
        REG_READ(IO_MUX_GPIO16_REG),
        REG_READ(IO_MUX_GPIO17_REG),
        REG_READ(GPIO_FUNC6_OUT_SEL_CFG_REG),
        REG_READ(GPIO_FUNC16_OUT_SEL_CFG_REG),
        REG_READ(GPIO_FUNC17_OUT_SEL_CFG_REG),
        DAP_Data.clock_delay,
        DAP_Data.fast_clock,
        CPU_CLOCK,
    };
    response[0] = 1; /* snapshot format */
    response[1] = CJTAG_PIN_SRST;
    response[2] = CJTAG_PIN_TMSC;
    response[3] = CJTAG_PIN_TCK;
    for (uint32_t i = 0; i < sizeof(values) / sizeof(values[0]); ++i) {
        for (uint32_t byte = 0; byte < 4; ++byte) {
            response[4 + 4 * i + byte] = (uint8_t)(values[i] >> (8 * byte));
        }
    }
    return 4 + sizeof(values);
}
