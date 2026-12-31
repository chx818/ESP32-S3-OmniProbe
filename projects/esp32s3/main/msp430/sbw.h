// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define MSP430_GPIO_NRST 11
#define MSP430_GPIO_TEST 12
#define MSP430_MAX_XFER   48
#define MSP430_EXT_VERSION 2

/*
 * Standalone CMSIS-DAP vendor packet (ID_DAP_Vendor28 = 0x9C):
 *   9C 'M' 'S' opcode [args...]
 * Response:
 *   9C status [data...]
 */
uint16_t msp430_command(const uint8_t *req, size_t size, uint8_t *out, bool busy);
void msp430_release(void);
void msp430_poll(void);
