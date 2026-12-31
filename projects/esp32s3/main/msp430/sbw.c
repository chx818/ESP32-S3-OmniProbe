// SPDX-License-Identifier: GPL-3.0-or-later
// MSP430 Spy-Bi-Wire on ESP32-S3 GPIO11 (SBWTDIO/NRST) and GPIO12 (SBWTCK/TEST).
// Protocol follows TI SLAU320AJ and the TI Replicator430 reference code.
#include "sbw.h"
#include "DAP_config.h"
#include "esp_attr.h"
#include "esp_cpu.h"
#include "esp_rom_sys.h"
#include "driver/gpio.h"
#include "freertos/FreeRTOS.h"
#include "soc/gpio_reg.h"
#include "soc/soc.h"

#include <string.h>

#define SBW_TDIO GPIO_NUM_11
#define SBW_TCK  GPIO_NUM_12
#define SBW_TDIO_MASK (1u << MSP430_GPIO_NRST)
#define SBW_TCK_MASK  (1u << MSP430_GPIO_TEST)

_Static_assert(MSP430_GPIO_NRST < 32 && MSP430_GPIO_TEST < 32,
              "direct GPIO registers require Bank-0 pins");

enum {
    MSP430_OK = 0,
    MSP430_ERR_PACKET = 1,
    MSP430_ERR_BUSY = 2,
    MSP430_ERR_NO_DEVICE = 3,
    MSP430_ERR_FUSE_BLOWN = 4,
    MSP430_ERR_NO_SESSION = 5,
    MSP430_ERR_UNSUPPORTED_DEVICE = 6,
    MSP430_ERR_ADDR = 7,
    MSP430_ERR_UNSAFE = 8,
    MSP430_ERR_TIMEOUT = 9,
    MSP430_ERR_HW = 10,
};

enum {
    CMD_INFO = 0,
    CMD_ENTER = 1,
    CMD_LEAVE = 2,
    CMD_READ = 3,
    CMD_ERASE_MAIN = 4,
    CMD_ERASE_SEGMENT = 5,
    CMD_WRITE_FLASH = 6,
    CMD_BSL_ENTRY = 7,
    CMD_RESET = 8,
    CMD_FLASH_BEGIN = 9,
    CMD_FLASH_END = 10,
    CMD_INFO_ERASE = 11,
    CMD_INFO_WRITE = 12,
};

enum {
    FUSE_FLAG_BLOWN = 1u << 0,
    FUSE_FLAG_SUPPORTED = 1u << 1,
    FUSE_FLAG_SESSION = 1u << 2,
};

/* TI MSP430 16-bit JTAG instruction register values, bit-reversed for the
 * MSB-first shift routine used by the TI reference implementation. */
#define IR_CNTRL_SIG_16BIT 0xC8u
#define IR_CNTRL_SIG_CAPTURE 0x28u
#define IR_CNTRL_SIG_RELEASE 0xA8u
#define IR_DATA_16BIT 0x82u
#define IR_DATA_QUICK 0xC2u
#define IR_DATA_TO_ADDR 0xA1u
#define IR_ADDR_16BIT 0xC1u
#define IR_ADDR_CAPTURE 0x21u
#define IR_BYPASS 0xFFu
#define JTAG_ID 0x89u

#define ERASE_SEGMENT_MODE 0xA502u
#define ERASE_MAIN_MODE 0xA504u
#define FLASH_WRT 0xA540u
#define FLASH_KEY 0xA500u
#define FLASH_LOCK 0xA510u
#define FCTL1 0x0128u
#define FCTL2 0x012Au
#define FCTL3 0x012Cu
#define FCTL3_LOCKA (1u << 6)
#define WDTCTL 0x0120u
#define WDTPW_WDTHOLD 0x5A80u
#define DEVICE_ID_ADDR 0x0FF0u
#define INFO_START 0x1000u
#define INFO_END 0x10C0u
#define INFO_SEGMENT_SIZE 64u

/* A 1-bit JTAG transfer consists of TMS, TDI and TDO slots.  Keep this well
 * below the 20 MHz SBW limit.  The low SBWTCK phase is guarded by a critical
 * section and remains far below TI's 7 us maximum. */
#define SBW_SLOT_HALF_CYCLES ((uint32_t)(CPU_CLOCK / 5000000u))
/* 350 kHz nominal is required while the flash controller is executing erase
 * or programming. */
#define SBW_TCLK_HALF_CYCLES ((uint32_t)(CPU_CLOCK / 750000u))
#define SBW_FUSE_LOW_CYCLES  ((uint32_t)(CPU_CLOCK / 100000u))

typedef struct {
    uint16_t id;
    uint16_t main_start;
    bool fast_flash;
} msp430_device_t;

static const msp430_device_t msp430_devices[] = {
    {0x2955u, 0x8000u, true},   /* MSP430G2x55 family, including G2755 */
    {0x2553u, 0xC000u, false},  /* MSP430G2xx3 family, including G2553 */
};

static portMUX_TYPE sbw_mux = portMUX_INITIALIZER_UNLOCKED;
static bool pins_owned;
static bool active;
static bool hold_cpu;
static bool tclk = true;
static TickType_t last_use;
static uint16_t device_id;
static bool device_supported;

static const msp430_device_t *find_device(uint16_t id)
{
    for (size_t i = 0; i < sizeof(msp430_devices) / sizeof(msp430_devices[0]); ++i) {
        if (msp430_devices[i].id == id) {
            return &msp430_devices[i];
        }
    }
    return NULL;
}

/* ---------------------------------------------------------------- GPIO */

static inline void IRAM_ATTR sbw_delay(uint32_t cycles)
{
    uint32_t start = (uint32_t)esp_cpu_get_cycle_count();
    while ((uint32_t)((uint32_t)esp_cpu_get_cycle_count() - start) < cycles) {
    }
}

static inline void IRAM_ATTR sbw_drive_tdio(uint8_t high)
{
    REG_WRITE(high ? GPIO_OUT_W1TS_REG : GPIO_OUT_W1TC_REG, SBW_TDIO_MASK);
}

static inline void IRAM_ATTR sbw_drive_tck(uint8_t high)
{
    REG_WRITE(high ? GPIO_OUT_W1TS_REG : GPIO_OUT_W1TC_REG, SBW_TCK_MASK);
}

static inline void IRAM_ATTR sbw_tdio_output(bool enable)
{
    REG_WRITE(enable ? GPIO_ENABLE_W1TS_REG : GPIO_ENABLE_W1TC_REG, SBW_TDIO_MASK);
}

static inline uint8_t IRAM_ATTR sbw_read_tdio(void)
{
    return (REG_READ(GPIO_IN_REG) & SBW_TDIO_MASK) ? 1u : 0u;
}


/* ------------------------------------------------------------ SBW timing */


static inline void IRAM_ATTR sbw_tdi_slot(uint8_t level)
{
    sbw_drive_tdio(level);
    sbw_delay(SBW_SLOT_HALF_CYCLES);
    sbw_drive_tck(0u);
    sbw_delay(SBW_SLOT_HALF_CYCLES);
    sbw_drive_tck(1u);
}

static inline uint8_t IRAM_ATTR sbw_tdo_slot(bool read)
{
    sbw_tdio_output(false);
    sbw_delay(SBW_SLOT_HALF_CYCLES);
    sbw_drive_tck(0u);
    sbw_delay(SBW_SLOT_HALF_CYCLES);
    uint8_t bit = read ? sbw_read_tdio() : 0u;
    sbw_delay(SBW_SLOT_HALF_CYCLES);
    sbw_drive_tck(1u);
    sbw_delay(SBW_SLOT_HALF_CYCLES);
    sbw_tdio_output(true);
    return bit;
}

/* One complete SBW/JTAG bit: TMS slot, TDI slot, TDO slot. */

static inline void IRAM_ATTR sbw_full_cycle(uint8_t tms, uint8_t tdi, bool read, uint8_t *tdo)
{
    sbw_tdio_output(true);
    sbw_drive_tdio(tms);
    sbw_delay(SBW_SLOT_HALF_CYCLES);
    sbw_drive_tck(0u);
    sbw_delay(SBW_SLOT_HALF_CYCLES);
    sbw_drive_tck(1u);

    sbw_tdi_slot(tdi);
    uint8_t bit = sbw_tdo_slot(read);
    if (tdo) {
        *tdo = bit;
    }
}

static uint16_t IRAM_ATTR sbw_shift_raw(unsigned bits, uint16_t data)
{
    const uint16_t msb = bits == 16u ? 0x8000u : 0x0080u;
    uint16_t result = 0u;

    for (unsigned remaining = bits; remaining > 0u; --remaining) {
        uint8_t bit = (data & msb) ? 1u : 0u;
        uint8_t tdo = 0u;
        sbw_full_cycle(remaining == 1u ? 1u : 0u, bit, true, &tdo);
        result = (uint16_t)((result << 1) | tdo);
        data = (uint16_t)(data << 1);
    }
    /* Update the instruction/data register, then return Run-Test/Idle with
     * SBWTDIO restored to the current TCLK level. */
    sbw_full_cycle(1u, 1u, false, NULL);
    sbw_full_cycle(0u, tclk ? 1u : 0u, false, NULL);
    return result;
}

static uint16_t IRAM_ATTR sbw_ir_shift_raw(uint8_t instruction)
{
    sbw_full_cycle(1u, tclk ? 1u : 0u, false, NULL); /* RTI -> Select-DR */
    sbw_full_cycle(1u, 1u, false, NULL);             /* Select-DR -> Select-IR */
    sbw_full_cycle(0u, 1u, false, NULL);             /* Select-IR -> Capture-IR */
    sbw_full_cycle(0u, 1u, false, NULL);             /* Capture-IR -> Shift-IR */
    return sbw_shift_raw(8u, instruction);
}

static uint16_t IRAM_ATTR sbw_dr_shift16_raw(uint16_t data)
{
    sbw_full_cycle(1u, tclk ? 1u : 0u, false, NULL); /* RTI -> Select-DR */
    sbw_full_cycle(0u, 1u, false, NULL);             /* Select-DR -> Capture-DR */
    sbw_full_cycle(0u, 1u, false, NULL);             /* Capture-DR -> Shift-DR */
    return sbw_shift_raw(16u, data);
}

static uint16_t IRAM_ATTR sbw_ir_shift(uint8_t instruction)
{
    uint16_t result;
    portENTER_CRITICAL(&sbw_mux);
    result = sbw_ir_shift_raw(instruction);
    portEXIT_CRITICAL(&sbw_mux);
    return result;
}

static uint16_t IRAM_ATTR sbw_dr_shift16(uint16_t data)
{
    uint16_t result;
    portENTER_CRITICAL(&sbw_mux);
    result = sbw_dr_shift16_raw(data);
    portEXIT_CRITICAL(&sbw_mux);
    return result;
}

/* TCLK support in Run-Test/Idle, ported from TI's SetTCLK_sbw /
 * ClrTCLK_sbw / TCLKstrobes macros. */
static inline void IRAM_ATTR sbw_prepare_tclk_slot(void)
{
    if (tclk) {
        /* TMSLDH: TMS=0, then return SBWTDIO high in the low TCK phase. */
        sbw_drive_tdio(0u);
        sbw_delay(SBW_SLOT_HALF_CYCLES);
        sbw_drive_tck(0u);
        sbw_delay(SBW_SLOT_HALF_CYCLES);
        sbw_drive_tdio(1u);
        sbw_drive_tck(1u);
    } else {
        /* TMSL: TMS=0 and leave SBWTDIO low. */
        sbw_drive_tdio(0u);
        sbw_delay(SBW_SLOT_HALF_CYCLES);
        sbw_drive_tck(0u);
        sbw_delay(SBW_SLOT_HALF_CYCLES);
        sbw_drive_tck(1u);
    }
}

static void IRAM_ATTR sbw_set_tclk_raw(void)
{
    sbw_prepare_tclk_slot();
    sbw_drive_tdio(1u); /* TCLK rising edge in the TDI slot */
    sbw_tdi_slot(1u);
    (void)sbw_tdo_slot(false);
    tclk = true;
}

static void IRAM_ATTR sbw_clr_tclk_raw(void)
{
    sbw_prepare_tclk_slot();
    sbw_drive_tdio(0u); /* TCLK falling edge in the TDI slot */
    sbw_tdi_slot(0u);
    (void)sbw_tdo_slot(false);
    tclk = false;
}

static void IRAM_ATTR sbw_set_tclk(void)
{
    portENTER_CRITICAL(&sbw_mux);
    sbw_set_tclk_raw();
    portEXIT_CRITICAL(&sbw_mux);
}

static void IRAM_ATTR sbw_clr_tclk(void)
{
    portENTER_CRITICAL(&sbw_mux);
    sbw_clr_tclk_raw();
    portEXIT_CRITICAL(&sbw_mux);
}

static void IRAM_ATTR sbw_tclk_strobes_raw(uint16_t count)
{
    sbw_prepare_tclk_slot();
    for (uint16_t i = 0; i < count; ++i) {
        sbw_drive_tdio(0u);
        sbw_delay(SBW_TCLK_HALF_CYCLES);
        sbw_drive_tdio(1u);
        sbw_delay(SBW_TCLK_HALF_CYCLES);
    }
    /* TI TDIH followed by TDOsbw to exit the TCLK sequence. */
    sbw_drive_tdio(1u);
    sbw_delay(SBW_SLOT_HALF_CYCLES);
    sbw_drive_tck(0u);
    sbw_delay(SBW_SLOT_HALF_CYCLES);
    sbw_drive_tck(1u);
    (void)sbw_tdo_slot(false);
    tclk = true;
}

static void IRAM_ATTR sbw_tclk_strobes(uint16_t count)
{
    portENTER_CRITICAL(&sbw_mux);
    sbw_tclk_strobes_raw(count);
    portEXIT_CRITICAL(&sbw_mux);
}

static void IRAM_ATTR sbw_reset_tap(void)
{
    portENTER_CRITICAL(&sbw_mux);
    for (unsigned i = 0; i < 6u; ++i) {
        sbw_full_cycle(1u, 1u, false, NULL);
    }
    sbw_full_cycle(0u, 1u, false, NULL);
    portEXIT_CRITICAL(&sbw_mux);
}

/* Toggle TMS twice with TDI high. TI requires >=5 us between the TMS edges
 * so the fuse sense current settles; keep SBWTCK high while waiting. */
static void IRAM_ATTR sbw_check_fuse(void)
{
    portENTER_CRITICAL(&sbw_mux);
    sbw_full_cycle(0u, 1u, false, NULL); /* ensure Run-Test/Idle */
    sbw_full_cycle(1u, 1u, false, NULL);
    sbw_full_cycle(0u, 1u, false, NULL);
    sbw_delay(SBW_FUSE_LOW_CYCLES);
    sbw_full_cycle(1u, 1u, false, NULL);
    sbw_full_cycle(0u, 1u, false, NULL);
    sbw_delay(SBW_FUSE_LOW_CYCLES);
    sbw_full_cycle(1u, 1u, false, NULL);
    sbw_full_cycle(1u, 1u, false, NULL);
    sbw_full_cycle(0u, 1u, false, NULL);
    portEXIT_CRITICAL(&sbw_mux);
}

static bool IRAM_ATTR sbw_fuse_blown(void)
{
    for (unsigned i = 0; i < 3u; ++i) {
        (void)sbw_ir_shift(IR_CNTRL_SIG_CAPTURE);
        if (sbw_dr_shift16(0xAAAAu) == 0x5555u) {
            return true;
        }
    }
    return false;
}

/* --------------------------------------------------------- pin ownership */

static void pins_drop(void)
{
    if (!pins_owned) {
        return;
    }
    /* Exit SBW by holding TEST/SBWTCK low for more than 100 us. Keep RST
     * asserted while exiting, then release it high before floating. */
    REG_WRITE(GPIO_ENABLE_W1TS_REG, SBW_TDIO_MASK | SBW_TCK_MASK);
    sbw_drive_tck(0u);
    esp_rom_delay_us(250);
    sbw_drive_tdio(1u);
    esp_rom_delay_us(20);

    gpio_reset_pin(SBW_TDIO);
    gpio_set_pull_mode(SBW_TDIO, GPIO_FLOATING);
    gpio_reset_pin(SBW_TCK);
    gpio_set_pull_mode(SBW_TCK, GPIO_FLOATING);
    pins_owned = false;
}

static void pins_begin(uint8_t tdio_level, uint8_t tck_level)
{
    msp430_release();
    gpio_reset_pin(SBW_TDIO);
    gpio_reset_pin(SBW_TCK);
    gpio_set_pull_mode(SBW_TDIO, GPIO_FLOATING);
    gpio_set_pull_mode(SBW_TCK, GPIO_FLOATING);

    REG_WRITE(GPIO_OUT_W1TS_REG, SBW_TDIO_MASK);
    REG_WRITE(GPIO_OUT_W1TC_REG, SBW_TCK_MASK);
    gpio_set_direction(SBW_TDIO, GPIO_MODE_INPUT_OUTPUT);
    gpio_set_direction(SBW_TCK, GPIO_MODE_INPUT_OUTPUT);
    sbw_drive_tdio(tdio_level);
    sbw_drive_tck(tck_level);
    pins_owned = true;
}

static void sbw_entry_sequence(void)
{
    /* TI EntrySequences_RstHigh_SBW. pins_begin() already set TDIO high and
     * SBWTCK low; hold TEST low for 4 ms to reset the TEST logic. */
    esp_rom_delay_us(4000);
    sbw_drive_tdio(1u);
    sbw_drive_tck(1u);
    esp_rom_delay_us(20000); /* TEST high to first clock edge, >= tSBW,En */
    sbw_drive_tdio(1u);
    esp_rom_delay_us(60);

    /* First clock with SBWTDIO high selects 2-wire SBW mode. */
    portENTER_CRITICAL(&sbw_mux);
    sbw_drive_tck(0u);
    sbw_delay((uint32_t)(CPU_CLOCK / 1000000u));
    sbw_drive_tck(1u);
    portEXIT_CRITICAL(&sbw_mux);
    esp_rom_delay_us(60);
    esp_rom_delay_us(5000);
    tclk = true;
}

static void target_reset_sequence(void)
{
    pins_begin(0u, 0u); /* RST low, TEST low */
    esp_rom_delay_us(5000);
    sbw_drive_tdio(1u); /* release RST while TEST remains low */
    esp_rom_delay_us(5000);
    pins_drop();
}

static void bsl_entry_sequence(void)
{
    pins_begin(0u, 0u); /* RST low, TEST low */
    esp_rom_delay_us(5000);

    sbw_drive_tck(1u); /* first TEST rising edge */
    esp_rom_delay_us(5000);
    sbw_drive_tck(0u); /* falling */
    esp_rom_delay_us(1000);
    sbw_drive_tck(1u); /* second rising edge */
    esp_rom_delay_us(5000);

    sbw_drive_tdio(1u); /* release RST while TEST is high */
    esp_rom_delay_us(5000);
    sbw_drive_tck(0u); /* BSL starts with TEST held low */
    esp_rom_delay_us(5000);
    pins_drop();
}

/* ---------------------------------------------------- JTAG helper blocks */

static uint8_t set_instr_fetch(void)
{
    (void)sbw_ir_shift(IR_CNTRL_SIG_CAPTURE);
    for (unsigned i = 0; i < 50u; ++i) {
        if (sbw_dr_shift16(0x0000u) & 0x0080u) {
            return MSP430_OK;
        }
        sbw_clr_tclk();
        sbw_set_tclk();
    }
    return MSP430_ERR_TIMEOUT;
}

static uint8_t halt_cpu(void)
{
    uint8_t rc = set_instr_fetch();
    if (rc != MSP430_OK) {
        return rc;
    }
    (void)sbw_ir_shift(IR_DATA_16BIT);
    (void)sbw_dr_shift16(0x3FFFu); /* JMP $ */
    sbw_clr_tclk();
    (void)sbw_ir_shift(IR_CNTRL_SIG_16BIT);
    (void)sbw_dr_shift16(0x2409u);
    sbw_set_tclk();
    return MSP430_OK;
}

static void release_cpu(void)
{
    sbw_clr_tclk();
    (void)sbw_ir_shift(IR_CNTRL_SIG_16BIT);
    (void)sbw_dr_shift16(0x2401u);
    (void)sbw_ir_shift(IR_ADDR_CAPTURE);
    sbw_set_tclk();
}

static uint8_t write_mem_word(uint16_t addr, uint16_t data)
{
    uint8_t rc = halt_cpu();
    if (rc != MSP430_OK) {
        return rc;
    }
    sbw_clr_tclk();
    (void)sbw_ir_shift(IR_CNTRL_SIG_16BIT);
    (void)sbw_dr_shift16(0x2408u);
    (void)sbw_ir_shift(IR_ADDR_16BIT);
    (void)sbw_dr_shift16(addr);
    (void)sbw_ir_shift(IR_DATA_TO_ADDR);
    (void)sbw_dr_shift16(data);
    sbw_set_tclk();
    release_cpu();
    return MSP430_OK;
}

static uint16_t read_word_raw(uint16_t addr)
{
    sbw_clr_tclk();
    (void)sbw_ir_shift(IR_CNTRL_SIG_16BIT);
    (void)sbw_dr_shift16(0x2409u);
    (void)sbw_ir_shift(IR_ADDR_16BIT);
    (void)sbw_dr_shift16(addr);
    (void)sbw_ir_shift(IR_DATA_TO_ADDR);
    sbw_set_tclk();
    sbw_clr_tclk();
    return sbw_dr_shift16(0x0000u);
}

static uint8_t read_mem_word(uint16_t addr, uint16_t *value)
{
    uint8_t rc = halt_cpu();
    if (rc != MSP430_OK) {
        return rc;
    }
    *value = read_word_raw(addr);
    release_cpu();
    return MSP430_OK;
}

static uint8_t execute_por(void)
{
    (void)sbw_ir_shift(IR_CNTRL_SIG_16BIT);
    (void)sbw_dr_shift16(0x2C01u); /* apply reset */
    (void)sbw_dr_shift16(0x2401u); /* remove reset */
    sbw_clr_tclk();
    sbw_set_tclk();
    sbw_clr_tclk();
    sbw_set_tclk();
    sbw_clr_tclk();
    uint16_t id = sbw_ir_shift(IR_ADDR_CAPTURE);
    sbw_set_tclk();

    uint8_t rc = write_mem_word(WDTCTL, WDTPW_WDTHOLD);
    if (rc != MSP430_OK) {
        return rc;
    }
    return id == JTAG_ID ? MSP430_OK : MSP430_ERR_HW;
}

static uint8_t enter_session(uint8_t *jtag_id, uint8_t *flags, uint16_t *id_out)
{
    msp430_release();
    bool fuse_blown = false;
    uint16_t id = 0u;

    for (unsigned attempt = 0; attempt < 3u; ++attempt) {
        pins_begin(1u, 0u);
        sbw_entry_sequence();
        sbw_reset_tap();
        sbw_check_fuse();
        id = sbw_ir_shift(IR_BYPASS);
        if (id == JTAG_ID) {
            break;
        }
        pins_drop();
    }
    if (id != JTAG_ID) {
        msp430_release();
        return MSP430_ERR_NO_DEVICE;
    }

    fuse_blown = sbw_fuse_blown();
    uint8_t result_flags = 0u;
    uint16_t did = 0u;

    if (fuse_blown) {
        result_flags |= FUSE_FLAG_BLOWN;
        /* No memory session is possible with the fuse blown. Release the
         * pins immediately so a host that stops after ENTER cannot leave the
         * target in test mode. */
        pins_drop();
    } else {
        (void)sbw_ir_shift(IR_CNTRL_SIG_16BIT);
        (void)sbw_dr_shift16(0x2401u);
        if (sbw_ir_shift(IR_CNTRL_SIG_CAPTURE) != JTAG_ID) {
            msp430_release();
            return MSP430_ERR_HW;
        }

        bool synchronized = false;
        for (unsigned i = 0; i < 50u; ++i) {
            if (sbw_dr_shift16(0x0000u) & 0x0200u) {
                synchronized = true;
                break;
            }
            sbw_clr_tclk();
            sbw_set_tclk();
        }
        if (!synchronized) {
            msp430_release();
            return MSP430_ERR_TIMEOUT;
        }

        uint16_t raw_id;
        uint8_t rc = read_mem_word(DEVICE_ID_ADDR, &raw_id);
        if (rc != MSP430_OK) {
            msp430_release();
            return rc;
        }
        did = (uint16_t)((raw_id << 8) | (raw_id >> 8));
        rc = execute_por();
        if (rc != MSP430_OK) {
            msp430_release();
            return rc;
        }

        device_supported = find_device(did) != NULL;
        if (device_supported) {
            result_flags |= FUSE_FLAG_SUPPORTED;
        }
        result_flags |= FUSE_FLAG_SESSION;
        device_id = did;
        active = true;
        last_use = xTaskGetTickCount();
    }

    *jtag_id = (uint8_t)id;
    *flags = result_flags;
    *id_out = did;
    if (!fuse_blown) {
        tclk = true;
    }
    return MSP430_OK;
}

static uint8_t read_block(uint16_t addr, uint8_t length, uint8_t *data)
{
    if (length == 0u || length > MSP430_MAX_XFER || (addr & 1u) || (length & 1u) ||
        ((uint32_t)addr + length > 0x10000u)) {
        return MSP430_ERR_ADDR;
    }
    if (!hold_cpu) {
        uint8_t rc = halt_cpu();
        if (rc != MSP430_OK) {
            return rc;
        }
    }
    for (uint8_t i = 0u; i < length; i = (uint8_t)(i + 2u)) {
        uint16_t word = read_word_raw((uint16_t)(addr + i));
        data[i] = (uint8_t)(word & 0xFFu);
        data[i + 1u] = (uint8_t)(word >> 8);
    }
    if (!hold_cpu) {
        release_cpu();
    }
    return MSP430_OK;
}

static uint8_t check_infoa_lock(void)
{
    uint16_t fctl3;
    if (hold_cpu) {
        /* CPU is already halted by CMD_FLASH_BEGIN. Do not release it just to
         * inspect FCTL3 between blocks of one programming session. */
        sbw_clr_tclk();
        fctl3 = read_word_raw(FCTL3);
    } else {
        uint8_t rc = read_mem_word(FCTL3, &fctl3);
        if (rc != MSP430_OK) {
            return rc;
        }
    }
    /* LOCKA is toggled by writing 1 and must remain 1. Never write FLASH_KEY
     * plus LOCKA (0xA540) in this driver. */
    return (fctl3 & FCTL3_LOCKA) ? MSP430_OK : MSP430_ERR_UNSAFE;
}

static uint8_t prepare_flash_operation(void)
{
    if (!active) {
        return MSP430_ERR_NO_SESSION;
    }
    if (!device_supported || find_device(device_id) == NULL) {
        return MSP430_ERR_UNSUPPORTED_DEVICE;
    }
    return check_infoa_lock();
}

static uint8_t erase_flash(uint16_t mode, uint16_t erase_addr)
{
    const msp430_device_t *dev = find_device(device_id);
    uint16_t strobes = 4820u;
    uint16_t loops = 1u;

    if (mode == ERASE_MAIN_MODE) {
        if (dev->fast_flash) {
            strobes = 10600u;
            loops = 1u;
        } else {
            strobes = 5300u;
            loops = 19u;
        }
    }

    bool owned_halt = !hold_cpu;
    if (owned_halt) {
        uint8_t rc = halt_cpu();
        if (rc != MSP430_OK) {
            return rc;
        }
    }

    for (uint16_t loop = 0u; loop < loops; ++loop) {
        sbw_clr_tclk();
        (void)sbw_ir_shift(IR_CNTRL_SIG_16BIT);
        (void)sbw_dr_shift16(0x2408u);
        (void)sbw_ir_shift(IR_ADDR_16BIT);
        (void)sbw_dr_shift16(FCTL1);
        (void)sbw_ir_shift(IR_DATA_TO_ADDR);
        (void)sbw_dr_shift16(mode);
        sbw_set_tclk();

        sbw_clr_tclk();
        (void)sbw_ir_shift(IR_ADDR_16BIT);
        (void)sbw_dr_shift16(FCTL2);
        (void)sbw_ir_shift(IR_DATA_TO_ADDR);
        (void)sbw_dr_shift16(0xA540u); /* MCLK source, divider 1 */
        sbw_set_tclk();

        sbw_clr_tclk();
        (void)sbw_ir_shift(IR_ADDR_16BIT);
        (void)sbw_dr_shift16(FCTL3);
        (void)sbw_ir_shift(IR_DATA_TO_ADDR);
        (void)sbw_dr_shift16(FLASH_KEY); /* clear LOCK; LOCKA writes 0 = no change */
        sbw_set_tclk();

        sbw_clr_tclk();
        (void)sbw_ir_shift(IR_ADDR_16BIT);
        (void)sbw_dr_shift16(erase_addr);
        (void)sbw_ir_shift(IR_DATA_TO_ADDR);
        (void)sbw_dr_shift16(0x55AAu);
        sbw_set_tclk();

        sbw_clr_tclk();
        (void)sbw_ir_shift(IR_CNTRL_SIG_16BIT);
        (void)sbw_dr_shift16(0x2409u);
        sbw_tclk_strobes(strobes);

        (void)sbw_ir_shift(IR_CNTRL_SIG_16BIT);
        (void)sbw_dr_shift16(0x2408u);
        (void)sbw_ir_shift(IR_ADDR_16BIT);
        (void)sbw_dr_shift16(FCTL1);
        (void)sbw_ir_shift(IR_DATA_TO_ADDR);
        (void)sbw_dr_shift16(FLASH_KEY);
        sbw_set_tclk();
    }

    sbw_clr_tclk();
    (void)sbw_ir_shift(IR_ADDR_16BIT);
    (void)sbw_dr_shift16(FCTL3);
    (void)sbw_ir_shift(IR_DATA_TO_ADDR);
    (void)sbw_dr_shift16(FLASH_LOCK); /* set LOCK; LOCKA writes 0 = no change */
    sbw_set_tclk();

    if (owned_halt) {
        release_cpu();
    }
    return check_infoa_lock();
}

static uint8_t write_flash_block(uint16_t addr, const uint8_t *data, uint8_t length)
{
    if (length == 0u || length > MSP430_MAX_XFER || (length & 1u) || (addr & 1u)) {
        return MSP430_ERR_ADDR;
    }
    uint8_t rc = prepare_flash_operation();
    if (rc != MSP430_OK) {
        return rc;
    }
    bool owned_halt = !hold_cpu;
    if (owned_halt) {
        rc = halt_cpu();
        if (rc != MSP430_OK) {
            return rc;
        }
    }

    sbw_clr_tclk();
    (void)sbw_ir_shift(IR_CNTRL_SIG_16BIT);
    (void)sbw_dr_shift16(0x2408u);
    (void)sbw_ir_shift(IR_ADDR_16BIT);
    (void)sbw_dr_shift16(FCTL1);
    (void)sbw_ir_shift(IR_DATA_TO_ADDR);
    (void)sbw_dr_shift16(FLASH_WRT);
    sbw_set_tclk();

    sbw_clr_tclk();
    (void)sbw_ir_shift(IR_ADDR_16BIT);
    (void)sbw_dr_shift16(FCTL2);
    (void)sbw_ir_shift(IR_DATA_TO_ADDR);
    (void)sbw_dr_shift16(0xA540u);
    sbw_set_tclk();

    sbw_clr_tclk();
    (void)sbw_ir_shift(IR_ADDR_16BIT);
    (void)sbw_dr_shift16(FCTL3);
    (void)sbw_ir_shift(IR_DATA_TO_ADDR);
    (void)sbw_dr_shift16(FLASH_KEY);
    sbw_set_tclk();

    sbw_clr_tclk();
    (void)sbw_ir_shift(IR_CNTRL_SIG_16BIT);

    for (uint8_t i = 0u; i < length; i = (uint8_t)(i + 2u)) {
        uint16_t word = (uint16_t)data[i] | ((uint16_t)data[i + 1u] << 8);
        if (word == 0xFFFFu) {
            continue;
        }
        (void)sbw_dr_shift16(0x2408u);
        (void)sbw_ir_shift(IR_ADDR_16BIT);
        (void)sbw_dr_shift16((uint16_t)(addr + i));
        (void)sbw_ir_shift(IR_DATA_TO_ADDR);
        (void)sbw_dr_shift16(word);
        sbw_set_tclk();
        sbw_clr_tclk();
        (void)sbw_ir_shift(IR_CNTRL_SIG_16BIT);
        (void)sbw_dr_shift16(0x2409u);
        sbw_tclk_strobes(35u);
    }

    (void)sbw_ir_shift(IR_CNTRL_SIG_16BIT);
    (void)sbw_dr_shift16(0x2408u);
    (void)sbw_ir_shift(IR_ADDR_16BIT);
    (void)sbw_dr_shift16(FCTL1);
    (void)sbw_ir_shift(IR_DATA_TO_ADDR);
    (void)sbw_dr_shift16(FLASH_KEY); /* disable WRT */
    sbw_set_tclk();

    sbw_clr_tclk();
    (void)sbw_ir_shift(IR_ADDR_16BIT);
    (void)sbw_dr_shift16(FCTL3);
    (void)sbw_ir_shift(IR_DATA_TO_ADDR);
    (void)sbw_dr_shift16(FLASH_LOCK); /* set LOCK; preserve LOCKA */
    sbw_set_tclk();

    if (owned_halt) {
        release_cpu();
    }
    return check_infoa_lock();
}

static bool valid_main_write_range(uint16_t addr, uint8_t length)
{
    const msp430_device_t *dev = find_device(device_id);
    return dev != NULL && length != 0u && length <= MSP430_MAX_XFER &&
           (length & 1u) == 0u && (addr & 1u) == 0u &&
           addr >= dev->main_start &&
           (uint32_t)addr + length <= 0x10000u;
}

static bool valid_info_write_range(uint16_t addr, uint8_t length)
{
    if (length == 0u || length > MSP430_MAX_XFER || (length & 1u) || (addr & 1u)) {
        return false;
    }
    if (addr < INFO_START || (uint32_t)addr + length > INFO_END) {
        return false;
    }
    uint16_t first = (uint16_t)((addr - INFO_START) / INFO_SEGMENT_SIZE);
    uint16_t last = (uint16_t)(((uint32_t)addr + length - 1u - INFO_START) / INFO_SEGMENT_SIZE);
    return first == last;
}

static bool valid_info_segment(uint16_t addr)
{
    return addr >= INFO_START && addr < INFO_END &&
           ((addr - INFO_START) % INFO_SEGMENT_SIZE) == 0u;
}

/* --------------------------------------------------------- public API */

void msp430_release(void)
{
    if (active && hold_cpu) {
        release_cpu();
    }
    hold_cpu = false;
    pins_drop();
    active = false;
    device_id = 0u;
    device_supported = false;
    tclk = true;
}

void msp430_poll(void)
{
    if (pins_owned && (!active ||
                      (xTaskGetTickCount() - last_use) >= pdMS_TO_TICKS(2000))) {
        msp430_release();
    }
}

uint16_t msp430_command(const uint8_t *req, size_t size, uint8_t *out, bool busy)
{
    out[0] = 0x9Cu;
    out[1] = MSP430_ERR_PACKET;
    if (size < 4u || req[1] != 'M' || req[2] != 'S' || req[3] > CMD_INFO_WRITE) {
        return 2u;
    }

    switch (req[3]) {
    case CMD_INFO: {
        if (size != 4u) {
            return 2u;
        }
        const uint8_t info[] = {
            MSP430_OK,
            MSP430_EXT_VERSION,
            MSP430_GPIO_NRST,
            MSP430_GPIO_TEST,
            (uint8_t)DAP_UART_TX,
            (uint8_t)DAP_UART_RX,
            MSP430_MAX_XFER,
        };
        memcpy(out + 1, info, sizeof(info));
        return (uint16_t)(1u + sizeof(info));
    }
    case CMD_ENTER: {
        if (size != 4u) {
            return 2u;
        }
        if (busy) {
            out[1] = MSP430_ERR_BUSY;
            return 2u;
        }
        uint8_t id = 0u;
        uint8_t flags = 0u;
        uint16_t did = 0u;
        out[1] = enter_session(&id, &flags, &did);
        if (out[1] != MSP430_OK) {
            return 2u;
        }
        out[2] = id;
        out[3] = flags;
        out[4] = (uint8_t)(did >> 8);
        out[5] = (uint8_t)(did & 0xFFu);
        return 6u;
    }
    case CMD_LEAVE:
        if (size != 4u) {
            return 2u;
        }
        msp430_release();
        out[1] = MSP430_OK;
        return 2u;
    case CMD_READ: {
        if (size != 7u) {
            return 2u;
        }
        if (busy) {
            out[1] = MSP430_ERR_BUSY;
            return 2u;
        }
        if (!active) {
            out[1] = MSP430_ERR_NO_SESSION;
            return 2u;
        }
        uint8_t length = req[6];
        uint16_t addr = (uint16_t)req[4] | ((uint16_t)req[5] << 8);
        out[1] = read_block(addr, length, out + 2);
        if (out[1] != MSP430_OK) {
            return 2u;
        }
        last_use = xTaskGetTickCount();
        return (uint16_t)(2u + length);
    }
    case CMD_ERASE_MAIN: {
        if (size != 4u) {
            return 2u;
        }
        if (busy) {
            out[1] = MSP430_ERR_BUSY;
            return 2u;
        }
        uint8_t rc = prepare_flash_operation();
        if (rc == MSP430_OK) {
            const msp430_device_t *dev = find_device(device_id);
            rc = erase_flash(ERASE_MAIN_MODE, dev->main_start);
        }
        out[1] = rc;
        if (rc == MSP430_OK) {
            last_use = xTaskGetTickCount();
        }
        return 2u;
    }
    case CMD_ERASE_SEGMENT: {
        if (size != 6u) {
            return 2u;
        }
        if (busy) {
            out[1] = MSP430_ERR_BUSY;
            return 2u;
        }
        uint16_t addr = (uint16_t)req[4] | ((uint16_t)req[5] << 8);
        uint8_t rc = prepare_flash_operation();
        const msp430_device_t *dev = find_device(device_id);
        if (rc == MSP430_OK && (dev == NULL || addr < dev->main_start ||
                                ((addr - dev->main_start) % 512u) != 0u)) {
            rc = MSP430_ERR_ADDR;
        }
        if (rc == MSP430_OK) {
            rc = erase_flash(ERASE_SEGMENT_MODE, addr);
        }
        out[1] = rc;
        if (rc == MSP430_OK) {
            last_use = xTaskGetTickCount();
        }
        return 2u;
    }
    case CMD_WRITE_FLASH: {
        if (size < 7u) {
            return 2u;
        }
        uint16_t addr = (uint16_t)req[4] | ((uint16_t)req[5] << 8);
        uint8_t length = req[6];
        if (size != (size_t)(7u + length) || !valid_main_write_range(addr, length)) {
            out[1] = MSP430_ERR_ADDR;
            return 2u;
        }
        if (busy) {
            out[1] = MSP430_ERR_BUSY;
            return 2u;
        }
        uint8_t rc = prepare_flash_operation();
        if (rc == MSP430_OK) {
            rc = write_flash_block(addr, req + 7, length);
        }
        out[1] = rc;
        if (rc == MSP430_OK) {
            last_use = xTaskGetTickCount();
        }
        return 2u;
    }
    case CMD_FLASH_BEGIN:
        if (size != 4u) {
            return 2u;
        }
        if (busy) {
            out[1] = MSP430_ERR_BUSY;
            return 2u;
        }
        if (hold_cpu) {
            out[1] = MSP430_OK;
            return 2u;
        }
        out[1] = prepare_flash_operation();
        if (out[1] == MSP430_OK) {
            out[1] = halt_cpu();
        }
        if (out[1] == MSP430_OK) {
            hold_cpu = true;
            last_use = xTaskGetTickCount();
        }
        return 2u;
    case CMD_FLASH_END:
        if (size != 4u) {
            return 2u;
        }
        if (busy) {
            out[1] = MSP430_ERR_BUSY;
            return 2u;
        }
        if (!active) {
            out[1] = MSP430_ERR_NO_SESSION;
            return 2u;
        }
        if (hold_cpu) {
            release_cpu();
            hold_cpu = false;
        }
        last_use = xTaskGetTickCount();
        out[1] = MSP430_OK;
        return 2u;
    case CMD_INFO_ERASE: {
        if (size != 6u) {
            return 2u;
        }
        if (busy) {
            out[1] = MSP430_ERR_BUSY;
            return 2u;
        }
        uint16_t addr = (uint16_t)req[4] | ((uint16_t)req[5] << 8);
        uint8_t rc = prepare_flash_operation();
        if (rc == MSP430_OK && !valid_info_segment(addr)) {
            rc = MSP430_ERR_ADDR;
        }
        if (rc == MSP430_OK) {
            rc = erase_flash(ERASE_SEGMENT_MODE, addr);
        }
        out[1] = rc;
        if (rc == MSP430_OK) {
            last_use = xTaskGetTickCount();
        }
        return 2u;
    }
    case CMD_INFO_WRITE: {
        if (size < 7u) {
            return 2u;
        }
        uint16_t addr = (uint16_t)req[4] | ((uint16_t)req[5] << 8);
        uint8_t length = req[6];
        if (size != (size_t)(7u + length) || !valid_info_write_range(addr, length)) {
            out[1] = MSP430_ERR_ADDR;
            return 2u;
        }
        if (busy) {
            out[1] = MSP430_ERR_BUSY;
            return 2u;
        }
        uint8_t rc = prepare_flash_operation();
        if (rc == MSP430_OK) {
            rc = write_flash_block(addr, req + 7, length);
        }
        out[1] = rc;
        if (rc == MSP430_OK) {
            last_use = xTaskGetTickCount();
        }
        return 2u;
    }
    case CMD_BSL_ENTRY:
        if (size != 4u) {
            return 2u;
        }
        if (busy) {
            out[1] = MSP430_ERR_BUSY;
            return 2u;
        }
        msp430_release();
        bsl_entry_sequence();
        out[1] = MSP430_OK;
        return 2u;
    case CMD_RESET:
        if (size != 4u) {
            return 2u;
        }
        if (busy) {
            out[1] = MSP430_ERR_BUSY;
            return 2u;
        }
        msp430_release();
        target_reset_sequence();
        out[1] = MSP430_OK;
        return 2u;
    default:
        return 2u;
    }
}
