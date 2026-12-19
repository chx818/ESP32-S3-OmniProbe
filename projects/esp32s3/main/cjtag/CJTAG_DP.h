/*
 * cJTAG (IEEE 1149.7) platform layer for ESP32-S3.
 *
 * Adapted from projects/HSLink-Lite/CJTAG_DP/CJTAG_DP.h (BSD-3-Clause,
 * Copyright (c) 2025 runcheng,lu). The cJTAG protocol logic in CJTAG_DP.c is
 * target independent; only the pin access and delay primitives are ported here.
 *
 * Pins are the same physical pins as the SWD port: TCK=GPIO17, TMSC=GPIO16
 * (TMSC is bidirectional, direction switched via the GPIO enable register),
 * nSRST=GPIO6.
 */
#ifndef CJTAG_DP_H_
#define CJTAG_DP_H_

#include <stdint.h>
#include <stdbool.h>

#include "DAP_config.h"
#include "DAP.h"

#include "driver/gpio.h"
#include "esp_rom_sys.h"
#include "soc/soc.h"
#include "soc/gpio_reg.h"

#ifndef USE_SHORT_CONNECT_SEQ
#define USE_SHORT_CONNECT_SEQ 0
#endif

#ifndef USE_JLINK_STANDARD_SEQUENCE
#define USE_JLINK_STANDARD_SEQUENCE 1
#endif

#ifndef USE_OSCAN1_NOT_LOGIC_RESET
#define USE_OSCAN1_NOT_LOGIC_RESET 0
#endif

/* ------------------------------------------------------------------ pins */

#define CJTAG_PIN_TCK   PIN_SWCLK_TCK
#define CJTAG_PIN_TMSC  PIN_SWDIO_TMS
#define CJTAG_PIN_SRST  PIN_nRESET

#define CJTAG_TCK_MASK  (1u << CJTAG_PIN_TCK)
#define CJTAG_TMSC_MASK (1u << CJTAG_PIN_TMSC)

/*
 * Minimum delay only. The slow path must also honour DAP_Data.clock_delay;
 * GPIO access and the software loop add overhead, so scope calibration is
 * still required before claiming any particular TCK frequency.
 */
#ifndef CJTAG_DELAY_LOOPS
#define CJTAG_DELAY_LOOPS 6
#endif

#define CJTAG_NOP_LOOP(n)                                                  \
    do {                                                                   \
        for (volatile uint32_t _cjtag_i = 0;                                \
             _cjtag_i < (uint32_t)(n); _cjtag_i++) {                        \
            __asm__ volatile("nop");                                       \
        }                                                                  \
    } while (0)

#define PIN_DELAY_FAST()   CJTAG_NOP_LOOP(CJTAG_DELAY_LOOPS)
#define PIN_DELAY_SLOW(d)  CJTAG_NOP_LOOP(((uint32_t)(d) > CJTAG_DELAY_LOOPS) ? (uint32_t)(d) : CJTAG_DELAY_LOOPS)

/* -------------------------------------------------------------- bit banging */

static inline void PIN_CJTAG_TCK_SET(void) { REG_WRITE(GPIO_OUT_W1TS_REG, CJTAG_TCK_MASK); }
static inline void PIN_CJTAG_TCK_CLR(void) { REG_WRITE(GPIO_OUT_W1TC_REG, CJTAG_TCK_MASK); }

static inline uint32_t PIN_CJTAG_TCK_IN(void)
{
    return (REG_READ(GPIO_IN_REG) >> CJTAG_PIN_TCK) & 1u;
}

static inline void PIN_CJTAG_TMSC_SET(void) { REG_WRITE(GPIO_OUT_W1TS_REG, CJTAG_TMSC_MASK); }
static inline void PIN_CJTAG_TMSC_CLR(void) { REG_WRITE(GPIO_OUT_W1TC_REG, CJTAG_TMSC_MASK); }

static inline void PIN_CJTAG_TMSC_OUT(uint32_t bit)
{
    if (bit & 1u) {
        REG_WRITE(GPIO_OUT_W1TS_REG, CJTAG_TMSC_MASK);
    } else {
        REG_WRITE(GPIO_OUT_W1TC_REG, CJTAG_TMSC_MASK);
    }
}

static inline void PIN_CJTAG_TMSC_OUT_TOGGLE(void)
{
    if (REG_READ(GPIO_OUT_REG) & CJTAG_TMSC_MASK) {
        REG_WRITE(GPIO_OUT_W1TC_REG, CJTAG_TMSC_MASK);
    } else {
        REG_WRITE(GPIO_OUT_W1TS_REG, CJTAG_TMSC_MASK);
    }
}

/* Release the line so the target can drive it (ESP32-S3 has no DIR pin). */
static inline void PIN_CJTAG_TMSC_DIR_IN(void)
{
    REG_WRITE(GPIO_ENABLE_W1TC_REG, CJTAG_TMSC_MASK);
}

static inline void PIN_CJTAG_TMSC_DIR_OUT(void)
{
    REG_WRITE(GPIO_ENABLE_W1TS_REG, CJTAG_TMSC_MASK);
}

static inline uint32_t PIN_CJTAG_TMSC_IN(void)
{
    return (REG_READ(GPIO_IN_REG) >> CJTAG_PIN_TMSC) & 1u;
}

/* ------------------------------------------------------- protocol helpers */

void CJTAG_write_escape_seq(uint32_t num_toggle);
void CJTAG_write_tmsc(uint32_t data, uint32_t num_bits);
void CJTAG_zero_bit_DR_scans(void);
void CJTAG_lock_zbs(void);
void CJTAG_set_cmd_level(uint8_t level);
void CJTAG_write_TAP7_cmd_param(uint8_t cmd, uint8_t param);
void CJTAG_write_OScan1(uint32_t TMSData, uint32_t TDIData, uint32_t NumBits);
void CJTAG_standard_connect_seq(void);
void CJTAG_short_connect_seq(void);
void CJTAG_write_OScan1_cmd_param(uint8_t cmd, uint8_t param);

#endif /* CJTAG_DP_H_ */
