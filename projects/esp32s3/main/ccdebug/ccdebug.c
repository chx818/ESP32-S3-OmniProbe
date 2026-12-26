// SPDX-License-Identifier: GPL-3.0-or-later
// TI CC2510, SWRS055G section 11. Serialized by the DAP task.
#include "ccdebug.h"
#include "DAP_config.h"
#include "esp_rom_sys.h"
#include "swire.h"
#include "driver/rmt_rx.h"
#include "freertos/semphr.h"

static gpio_num_t DD = PIN_SWDIO_TMS;
static gpio_num_t DC = PIN_SWCLK_TCK;

enum { OK, PACKET, BUSY, NO_DEVICE, LOCKED, NOT_HALTED, NO_SESSION, RESET_FAILED };
enum { INFO, ENTER, READ_CODE, LEAVE, STEP, DIAG, TRACE, CAPTURE, IDENTIFY,
       ENTER_DRIVEN, ERASE_GU440, READ_TEST, STAGE, PROGRAM, REPORT, SET_TIME };
enum { ERASE_DONE = 0x80, DEBUG_LOCKED = 4, CMD_ERASE = 0x14, CMD_STATUS = 0x34 };
static bool programmable;
static unsigned staged;
static bool erase_armed;
static bool active;
static TickType_t last_use;
static unsigned half_us = 5;
static uint8_t tx_echo;

static void clock_pin(int level)
{
    gpio_set_level(DC, level);
    esp_rom_delay_us(half_us);
}

static void send_byte(uint8_t value)
{
    for (int i = 7; i >= 0; --i) {
        gpio_set_level(DD, (value >> i) & 1);
        clock_pin(1);
        tx_echo = (tx_echo << 1) | gpio_get_level(DD);
        clock_pin(0);
    }
}

static uint8_t receive_byte(void)
{
    uint8_t data = 0;
    for (int i = 0; i < 8; i++) {
        clock_pin(1);
        data = (data << 1) | gpio_get_level(DD);
        clock_pin(0);
    }
    return data;
}

static uint8_t transaction(uint8_t cmd, const uint8_t *args, unsigned n)
{
    gpio_set_direction(DD, GPIO_MODE_INPUT_OUTPUT);
    send_byte(cmd);
    for (unsigned i = 0; i < n; i++) send_byte(args[i]);
    gpio_set_direction(DD, GPIO_MODE_INPUT);
    esp_rom_delay_us(3);
    return receive_byte();
}

static uint8_t command(uint8_t cmd)
{
    return transaction(cmd, NULL, 0);
}

// Isolated identification test. Never halt or execute target instructions.
// Mode bit 0: drive RESET_N high briefly. Bit 1: AN118 comparison only.
// Bit 2: read status instead of ID. Bit 3: normal DC drive strength.
static int identify_only(uint8_t *r, unsigned mode, unsigned delay_us, bool keep)
{
    swire_release();
    gpio_drive_cap_t old_drive;
    gpio_get_drive_capability(DC, &old_drive);
    gpio_reset_pin(DD);
    gpio_reset_pin(DC);
    gpio_reset_pin(PIN_nRESET);
    gpio_set_direction(DD, GPIO_MODE_INPUT);
    gpio_set_pull_mode(DD, GPIO_PULLUP_ONLY);
    gpio_set_direction(PIN_nRESET, GPIO_MODE_INPUT);
    esp_rom_delay_us(2000);
    if (!gpio_get_level(PIN_nRESET)) return RESET_FAILED;
    int result = RESET_FAILED;
    active = true;
    gpio_set_level(DC, 0);
    gpio_set_pull_mode(DC, GPIO_FLOATING);
    gpio_set_drive_capability(DC, mode & 8 ? GPIO_DRIVE_CAP_2 : GPIO_DRIVE_CAP_3);
    gpio_set_direction(DC, GPIO_MODE_INPUT_OUTPUT);
    gpio_set_level(PIN_nRESET, 0);
    gpio_set_direction(PIN_nRESET, GPIO_MODE_INPUT_OUTPUT);
    esp_rom_delay_us(3000);
    if (gpio_get_level(PIN_nRESET) || gpio_get_level(DC)) goto cleanup;
    for (unsigned i = 0; i < 2; i++) {
        gpio_set_level(DC, 1);
        esp_rom_delay_us(10);
        r[0] |= gpio_get_level(DC) << i;
        gpio_set_level(DC, 0);
        esp_rom_delay_us(10);
        if (gpio_get_level(DC) || gpio_get_level(PIN_nRESET)) goto cleanup;
    }
    if (r[0] != 3) goto cleanup;
    esp_rom_delay_us(100);
    if (mode & 1) {
        gpio_set_level(PIN_nRESET, 1);
        esp_rom_delay_us(10);
        if (!gpio_get_level(PIN_nRESET)) goto cleanup;
    } else {
        PIN_nRESET_OUT(1);
    }
    esp_rom_delay_us(delay_us);
    PIN_nRESET_OUT(1);
    if (!gpio_get_level(PIN_nRESET)) goto cleanup;
    gpio_set_level(DD, 0);
    gpio_set_direction(DD, GPIO_MODE_INPUT_OUTPUT);
    send_byte(mode & 4 ? 0x34 : 0x68);
    gpio_set_direction(DD, GPIO_MODE_INPUT);
    esp_rom_delay_us(2);
    r[1] = tx_echo;
    r[2] = gpio_get_level(DD);
    if (mode & 2) {
        while (gpio_get_level(DD) && r[3] < 16) {
            r[6 + r[3]] = receive_byte();
            r[3]++;
        }
        if (gpio_get_level(DD)) {
            r[2] |= 2; // timeout: do not report a fabricated response
            result = OK;
            goto cleanup;
        }
    }
    r[4] = receive_byte();
    if (!(mode & 4)) r[5] = receive_byte();
    result = OK;
cleanup:
    gpio_set_drive_capability(DC, old_drive);
    if (result != OK || !keep) ccdebug_release();
    return result;
}

void ccdebug_release(void)
{
    erase_armed = false;
    programmable = false;
    if (!active) return;
    // Exit debug mode with no rising clock edges while reset is asserted.
    PIN_nRESET_OUT(0);
    gpio_set_level(DC, 0);
    gpio_set_direction(DD, GPIO_MODE_INPUT);
    esp_rom_delay_us(100);
    PIN_nRESET_OUT(1);
    // P2.2 can become a target output immediately after reset.
    gpio_set_pull_mode(DC, GPIO_FLOATING);
    gpio_set_direction(DC, GPIO_MODE_INPUT);
    gpio_set_pull_mode(DD, GPIO_FLOATING);
    half_us = 5;
    DD = PIN_SWDIO_TMS;
    DC = PIN_SWCLK_TCK;
    active = false;
}

static int driven_session(uint8_t *out)
{
    uint8_t report[22] = {0};
    int rc = identify_only(report, 1, 1500, true);
    if (rc != OK) return rc;
    out[0] = report[4];
    out[1] = report[5];
    if (out[0] != 0x81 || command(0x68) != out[0] || receive_byte() != out[1])
        return NO_DEVICE;
    out[2] = command(CMD_STATUS);
    if ((out[2] & 0xa6) == 0xa6 && out[2] != 0xff) {
        // SWRS055G p.69: refresh the debug lock latch after mass erase.
        const uint8_t nop = 0;
        transaction(0x55, &nop, 1);
        out[2] = command(CMD_STATUS);
    }
    if (out[2] == 0xff || !(out[2] & ERASE_DONE) || command(CMD_STATUS) != out[2])
        return NO_DEVICE;
    erase_armed = out[1] == 4 && out[2] == 0xb6;
    return OK;
}

// SWRA124 section 3.1.8. One issue only, never retry on ambiguous completion.
static int erase_once(uint8_t *out)
{
    if (!erase_armed || !active) return NO_SESSION;
    erase_armed = false;
    if (command(0x68) != 0x81 || receive_byte() != 4 || command(CMD_STATUS) != 0xb6)
        return NO_DEVICE;
    out[0] = command(CMD_ERASE);
    out[1] = 0;
    for (unsigned i = 0; i < 250; ++i) {
        uint8_t s = command(CMD_STATUS);
        if (s == 0xff) return NO_DEVICE;
        if (!(s & ERASE_DONE)) out[1] = 1;
        if ((s & ERASE_DONE) && (out[1] || i >= 20)) {
            out[2] = s;
            out[3] = i;
            return OK;
        }
        vTaskDelay(1);
    }
    return 8;
}

void ccdebug_poll(void)
{
    if (active && xTaskGetTickCount() - last_use >= pdMS_TO_TICKS(5000))
        ccdebug_release();
}

static int enter(uint8_t *r, bool diag, unsigned flags, unsigned profile)
{
    swire_release();
    if (flags & 64) {
        DD = PIN_SWCLK_TCK;
        DC = PIN_SWDIO_TMS;
    }
    active = true;
    if (profile) {
        gpio_set_level(DC, 0);
        gpio_set_direction(DC, GPIO_MODE_INPUT_OUTPUT_OD);
        esp_rom_delay_us(250);
    }
    PIN_nRESET_OUT(0);
    gpio_set_direction(DD, GPIO_MODE_INPUT);
    if (!profile) gpio_set_direction(DC, GPIO_MODE_INPUT);
    if (diag && !profile) {
        esp_rom_delay_us(1000);
        for (int i = 0; i < 4; i++) {
            gpio_set_pull_mode(DD, i & 1 ? GPIO_PULLUP_ONLY : GPIO_PULLDOWN_ONLY);
            gpio_set_pull_mode(DC, i & 2 ? GPIO_PULLUP_ONLY : GPIO_PULLDOWN_ONLY);
            esp_rom_delay_us(150);
            r[4+i] = gpio_get_level(DD) | (gpio_get_level(DC) << 1);
        }
    }
    // Start a fresh reset after pull tests, which can themselves clock DC.
    gpio_set_pull_mode(DD, GPIO_PULLUP_ONLY);
    gpio_set_pull_mode(DC, GPIO_FLOATING);
    gpio_set_level(DC, 0);
    gpio_set_drive_capability(DC, profile ? GPIO_DRIVE_CAP_0 : GPIO_DRIVE_CAP_2);
    gpio_set_direction(DC, GPIO_MODE_INPUT_OUTPUT);
    if (diag && !profile) {
        PIN_nRESET_OUT(1);
        esp_rom_delay_us(400);
        PIN_nRESET_OUT(0);
    }
    esp_rom_delay_us(profile ? 30000 : 5000);
    if (gpio_get_level(PIN_nRESET)) return RESET_FAILED;
    if (flags & 2) gpio_set_pull_mode(DD, GPIO_PULLDOWN_ONLY);
    unsigned pulse = flags & 16 ? 500 : half_us;
    for (int i = 0; i < (profile ? profile : 2); i++) {
        clock_pin(1);
        esp_rom_delay_us(pulse);
        if (diag && i < 2) r[8+i] = gpio_get_level(DC);
        if (!i || !(flags & 1)) clock_pin(0);
        esp_rom_delay_us(pulse);
    }
    esp_rom_delay_us(50);
    PIN_nRESET_OUT(1);
    unsigned wait = 0;
    while (!gpio_get_level(PIN_nRESET) && wait < 5000) {
        esp_rom_delay_us(1);
        wait++;
    }
    if (flags & 1) esp_rom_delay_us(500);
    clock_pin(0);
    esp_rom_delay_us((flags & 4) ? 500 : 2000);
    if (!gpio_get_level(PIN_nRESET)) return RESET_FAILED;
    gpio_set_pull_mode(DD, flags & 8 ? GPIO_PULLDOWN_ONLY : GPIO_FLOATING);
    r[0] = command(0x68);
    r[1] = receive_byte();
    if (diag) {
        r[10] = tx_echo;
        if (flags & 32) {
            r[12] = wait;
            r[13] = wait >> 8;
            r[14] = command(0x34);
            r[15] = command(0x34);
        }
        gpio_set_pull_mode(DD, GPIO_PULLUP_ONLY);
        r[2] = command(0x68);
        r[3] = receive_byte();
        r[11] = tx_echo;
        return OK;
    }
    if (r[0] != 0x81 || command(0x68) != r[0] || receive_byte() != r[1])
        return NO_DEVICE;
    r[2] = command(0x34);
    if (r[2] == 0xff) return NO_DEVICE;
    if (r[2] & 4) return OK; // ID and lock status only
    for (int i = 0; i < 100 && !(r[2] & 2); i++) r[2] = command(0x34);
    if (!(r[2] & 2)) return NOT_HALTED;
    command(0x44);
    r[2] = command(0x34);
    return (r[2] & 0x20) ? OK : NOT_HALTED;
}

static rmt_symbol_word_t samples[48];
static size_t captured;

static bool capture_done(rmt_channel_handle_t ch, const rmt_rx_done_event_data_t *ev, void *ctx)
{
    BaseType_t wake = pdFALSE;
    captured = ev->num_symbols;
    xSemaphoreGiveFromISR(ctx, &wake);
    return wake == pdTRUE;
}

// RMT samples the clock pin at 20 MHz during reset, independently of CPU timing.
static int capture_dc(uint8_t *out, unsigned us)
{
    swire_release();
    active = true;
    PIN_nRESET_OUT(0);
    gpio_set_level(DC, 0);
    gpio_set_direction(DC, GPIO_MODE_INPUT_OUTPUT);
    rmt_channel_handle_t rx = NULL;
    const rmt_rx_channel_config_t cfg = {
        .gpio_num = DC, .resolution_hz = 20000000, .mem_block_symbols = 48,
        .clk_src = RMT_CLK_SRC_DEFAULT
    };
    const rmt_rx_event_callbacks_t cb = {.on_recv_done = capture_done};
    const rmt_receive_config_t rec = {.signal_range_max_ns = 300000};
    SemaphoreHandle_t done = xSemaphoreCreateBinary();
    int result = NO_DEVICE;
    bool enabled = false;
    if (!done || rmt_new_rx_channel(&cfg, &rx) ||
        rmt_rx_register_event_callbacks(rx, &cb, done) || rmt_enable(rx)) goto cleanup;
    enabled = true;
    gpio_set_pull_mode(DC, GPIO_FLOATING);
    esp_rom_delay_us(2000);
    if (gpio_get_level(PIN_nRESET) || rmt_receive(rx, samples, sizeof(samples), &rec))
        goto cleanup;
    esp_rom_delay_us(10);
    for (unsigned i = 0; i < 2; ++i) {
        gpio_set_level(DC, 1);
        esp_rom_delay_us(us);
        gpio_set_level(DC, 0);
        esp_rom_delay_us(us);
    }
    if (!xSemaphoreTake(done, pdMS_TO_TICKS(20))) goto cleanup;
    memset(out, 0, 49);
    out[0] = captured;
    memcpy(out+1, samples, (captured > 12 ? 12 : captured) * sizeof(samples[0]));
    result = OK;
cleanup:
    if (enabled) rmt_disable(rx);
    if (rx) rmt_del_channel(rx);
    if (done) vSemaphoreDelete(done);
    // Exit debug with a clean second reset after the two-edge test.
    PIN_nRESET_OUT(1);
    esp_rom_delay_us(2000);
    ccdebug_release();
    return result;
}

static int check_halted(void)
{
    uint8_t status = command(CMD_STATUS);
    // A disconnected DD line reads FF. Never infer lock from a single bit
    // in an invalid sample or resume programming after a disrupted session.
    if (status == 0xff || status == 0 || !(status & ERASE_DONE))
        return 11;
    if (status & DEBUG_LOCKED)
        return command(CMD_STATUS) == status ? LOCKED : 11;
    return (status & 0x22) == 0x22 ? OK : NOT_HALTED;
}

// Passive DD samples after reset. No debug commands or Flash transactions.
static int trace_reset(uint8_t *out, uint8_t edges)
{
    swire_release();
    active = true;
    PIN_nRESET_OUT(0);
    gpio_set_direction(DD, GPIO_MODE_INPUT);
    gpio_set_pull_mode(DD, GPIO_PULLUP_ONLY);
    gpio_set_level(DC, 0);
    gpio_set_direction(DC, GPIO_MODE_INPUT_OUTPUT);
    esp_rom_delay_us(5000);
    if (gpio_get_level(PIN_nRESET)) return RESET_FAILED;
    for (unsigned i = 0; i < edges; ++i) {
        clock_pin(1);
        clock_pin(0);
    }
    esp_rom_delay_us(50);
    PIN_nRESET_OUT(1);
    gpio_set_direction(DC, GPIO_MODE_INPUT);
    gpio_set_pull_mode(DC, GPIO_FLOATING);
    for (unsigned i = 0; i < 48; ++i) {
        out[i] = gpio_get_level(DD) | (gpio_get_level(DC) << 1) |
                 (gpio_get_level(PIN_nRESET) << 2);
        esp_rom_delay_us(200);
    }
    return OK;
}

static int read_code(const uint8_t *p, uint8_t *out)
{
    const uint8_t dptr[] = {0x90, p[4], p[5]};
    const uint8_t clear = 0xe4, movc = 0x93, inc = 0xa3;
    transaction(0x57, dptr, 3);
    for (unsigned i = 0; i < p[6]; ++i) {
        transaction(0x55, &clear, 1);
        out[i] = transaction(0x55, &movc, 1);
        if (i + 1 < p[6]) transaction(0x55, &inc, 1);
    }
    return check_halted();
}

// CC2510 unified SRAM. Check every byte before allowing execution.
static int upload(unsigned addr, const uint8_t *data, unsigned count)
{
    const uint8_t ptr[] = {0x90, addr >> 8, addr};
    const uint8_t store = 0xf0, load = 0xe0, inc = 0xa3;
    transaction(0x57, ptr, 3);
    for (unsigned i = 0; i < count; ++i) {
        uint8_t mov[] = {0x74, data[i]};
        transaction(0x56, mov, 2);
        transaction(0x55, &store, 1);
        if (transaction(0x55, &load, 1) != data[i]) return 9;
        transaction(0x55, &inc, 1);
        // The onboard page routine also goes through this loop without USB gaps.
        if ((i + 1) % 12 == 0 && i + 1 < count) vTaskDelay(pdMS_TO_TICKS(20));
    }
    return check_halted();
}

// SWRS055G 12.3.2, reset RC clock 13 MHz. No USB pauses between words.
// One aligned page per invocation. Never touch the final lock page.
static int program_page(unsigned page, bool replace)
{
    const uint8_t clock_read[] = {0xe5, 0xc6};
    if ((transaction(0x56, clock_read, 2) & 0x47) != 0x41) return NOT_HALTED;
    const uint8_t code[] = {
        0x75,0xab,17, 0x75,0xad,page*2, 0x75,0xac,0,
        0x75,0xae,replace ? 1 : 0,       // optional page erase
        0xe5,0xae,0x20,0xe7,0xfb,        // while BUSY
        0x90,0xf0,0, 0x7f,2, 0x7e,0,     // 2 x 256 words
        0x75,0xae,2,
        0xe0,0xa3,0xf5,0xaf, 0xe0,0xa3,0xf5,0xaf,
        0xe5,0xae,0x20,0xe6,0xfb,        // while SWBSY
        0xde,0xf1,0xdf,0xef,
        0xe5,0xae,0x20,0xe7,0xfb,0xa5
    };
    int rc = upload(0xf400, code, sizeof(code));
    if (rc != OK) return rc;
    const uint8_t jump[] = {0x02,0xf4,0};
    transaction(0x57, jump, 3);
    command(0x4c);
    esp_rom_delay_us(2000);
    for (unsigned i=0; i<300; ++i) {
        uint8_t status = command(CMD_STATUS);
        if (status & 0x20) return check_halted();
        esp_rom_delay_us(100);
    }
    return 10;
}

uint16_t ccdebug_command(const uint8_t *p, size_t n, uint8_t *out, bool busy)
{
    out[0] = 0x9d;
    out[1] = PACKET;
    if (n < 4 || p[1] != 'C' || p[2] != 'C' || p[3] > SET_TIME) return 2;
    if (p[3] == ERASE_GU440) {
        if (n != 13 || memcmp(p+4, "ERASE-F32", 9)) return 2;
        if (busy) { out[1] = BUSY; return 2; }
        out[1] = erase_once(out+2);
        ccdebug_release();
        return out[1] == OK ? 6 : 2;
    }
    erase_armed = false;
    if (p[3] == IDENTIFY) {
        if (n != 7 || p[4] > 15 || p[5] < 1 || p[5] > 50 ||
            p[6] < 5 || p[6] > 20) return 2;
        if (busy || active) { out[1] = BUSY; return 2; }
        memset(out + 2, 0, 22);
        half_us = p[5];
        out[1] = identify_only(out + 2, p[4], p[6]*100U, false);
        half_us = 5;
        return out[1] == OK ? 24 : 2;
    }
    if (p[3] == CAPTURE) {
        if (n != 5 || !p[4] || p[4] > 100) return 2;
        if (busy || active) { out[1] = BUSY; return 2; }
        out[1] = capture_dc(out + 2, p[4]);
        return out[1] == OK ? 51 : 2;
    }
    if (p[3] == TRACE) {
        if (n != 5 || (p[4] != 0 && p[4] != 2)) return 2;
        if (busy || active) { out[1] = BUSY; return 2; }
        out[1] = trace_reset(out + 2, p[4]);
        ccdebug_release();
        return out[1] == OK ? 50 : 2;
    }
    if (p[3] == SET_TIME) {
        if (n != 7 || p[4]>=24 || p[5]>=60 || p[6]>=60) return 2;
    } else if (p[3] == STAGE) {
        if (n < 7 || n > 54 || p[4]*256+p[5]+n-6 > 1024) return 2;
    } else if (p[3] == PROGRAM) {
        if (n != 11 || p[4] >= 31 || p[5] > 1 || memcmp(p+6, "WRITE", 5)) return 2;
    } else if (p[3] == READ_CODE) {
        if (n != 7 || !p[6] || p[6] > 48 || (p[4]*256 + p[5] + p[6]) > 0x8000)
            return 2;
    } else if (p[3] == DIAG && n >= 5 && n <= 7) {
        if (!p[4] || p[4] > 100 || (n >= 6 && p[5] > 127) ||
            (n == 7 && (p[6] < 1 || p[6] > 4 || (p[5] & 1)))) return 2;
    } else if (n != 4) return 2;
    if (p[3] == INFO) {
        const uint8_t info[] = {OK, 'C', 'C', 1, PIN_SWDIO_TMS, PIN_SWCLK_TCK, PIN_nRESET, 48};
        memcpy(out + 1, info, sizeof(info));
        return 1 + sizeof(info);
    }
    if (busy) { out[1] = BUSY; return 2; }
    last_use = xTaskGetTickCount();
    if (p[3] == LEAVE) {
        ccdebug_release();
        out[1] = OK;
        return 2;
    }
    if (p[3] == ENTER || p[3] == ENTER_DRIVEN) {
        out[1] = p[3] == ENTER_DRIVEN ? driven_session(out+2) : enter(out + 2, false, 0, 0);
        staged = 0;
        programmable = p[3] == ENTER_DRIVEN && out[1] == OK && out[3] == 4 && out[4] == 0xb2;
        if (out[1] != OK) ccdebug_release();
        return out[1] == OK ? 5 : 2;
    }
    if (p[3] == DIAG) {
        half_us = n >= 5 ? p[4] : 5;
        memset(out+2, 0, 16);
        out[1] = enter(out + 2, true, n >= 6 ? p[5] : 0, n == 7 ? p[6] : 0);
        gpio_set_drive_capability(DC, GPIO_DRIVE_CAP_2);
        ccdebug_release();
        return out[1] == OK ? ((n >= 6 && (p[5] & 32)) ? 18 : 14) : 2;
    }
    if (!active) { out[1] = NO_SESSION; return 2; }
    out[1] = check_halted();
    if (out[1] != OK) {
        programmable = false;
        staged = 0;
        return 2;
    }
    if (p[3] == SET_TIME) {
        const uint8_t t[] = {'G','U','4','4', p[4],p[5],p[6]};
        out[1] = programmable ? upload(0xfe60,t,sizeof(t)) : PACKET;
        return 2;
    }
    if (p[3] == REPORT) {
        const uint8_t ptr[] = {0x90,0xfe,0x80}, load=0xe0, inc=0xa3;
        transaction(0x57, ptr, 3);
        for (unsigned i=0; i<32; ++i) {
            out[2+i] = transaction(0x55, &load, 1);
            transaction(0x55, &inc, 1);
        }
        return 34;
    }
    if (p[3] == STAGE || p[3] == PROGRAM) {
        out[1] = PACKET;
        if (!programmable) return 2;
        if (p[3] == STAGE) {
            if (staged != p[4]*256U + p[5]) return 2;
            out[1] = upload(0xf000+staged, p+6, n-6);
            if (out[1] == OK) staged += n-6;
            else {
                programmable = false;
                staged = 0;
            }
        } else if (staged == 1024) {
            staged = 0;
            out[1] = program_page(p[4], p[5]);
        }
        return 2;
    }
    if (p[3] == READ_TEST) {
        // Validate accumulator return path without touching RAM or Flash.
        const uint8_t a[] = {0x74, 0x5a}, b[] = {0x74, 0xa5};
        out[2] = transaction(0x56, a, 2);
        out[3] = transaction(0x56, b, 2);
        return 4;
    }
    if (p[3] == STEP) {
        command(0x5c);
        out[1] = check_halted();
        if (out[1] != OK) return 2;
        out[2] = command(0x28);
        out[3] = receive_byte();
        return 4;
    }
    out[1] = read_code(p, out + 2);
    return out[1] == OK ? 2 + p[6] : 2;
}
