// SPDX-License-Identifier: GPL-3.0-or-later
#include "codec.h"
#include "driver/gpio.h"
#include "driver/rmt_rx.h"
#include "driver/rmt_tx.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "esp_rom_sys.h"
#include "DAP_config.h"
static unsigned tx_unit = UNIT;
static TickType_t last_use;

// Only called from the serialized DAP task. Leave RMT unallocated until first use.
static rmt_channel_handle_t tx, rx;
static rmt_encoder_handle_t encoder;
static SemaphoreHandle_t done;
static rmt_symbol_word_t capture[48], wave[10 * (SWIRE_MAX + 6)];
static size_t received;
static bool enabled_tx, enabled_rx;

static bool on_rx(rmt_channel_handle_t ch, const rmt_rx_done_event_data_t *ev, void *ctx)
{
    BaseType_t wake = pdFALSE;
    received = ev->num_symbols;
    xSemaphoreGiveFromISR(done, &wake);
    return wake == pdTRUE;
}

static void shutdown_bus(void)
{
    if (enabled_rx) rmt_disable(rx);
    if (enabled_tx) rmt_disable(tx);
    if (rx) rmt_del_channel(rx);
    if (tx) rmt_del_channel(tx);
    if (encoder) rmt_del_encoder(encoder);
    if (done) vSemaphoreDelete(done);
    rx = tx = NULL;
    encoder = NULL;
    done = NULL;
    enabled_rx = enabled_tx = false;
    tx_unit = UNIT;
    gpio_reset_pin(SWIRE_GPIO);
    gpio_set_pull_mode(SWIRE_GPIO, GPIO_FLOATING);
}

void swire_release(void)
{
    if (enabled_rx) shutdown_bus();
}

void swire_poll(void)
{
    if (enabled_rx && xTaskGetTickCount() - last_use >= pdMS_TO_TICKS(2000))
        swire_release();
}

static bool setup(void)
{
    if (enabled_rx) return true;
    // Invert TX at the matrix so RMT's reset/idle value 0 releases the wire.
    const rmt_tx_channel_config_t t = {
        .gpio_num = SWIRE_GPIO, .resolution_hz = 20000000, .clk_src = RMT_CLK_SRC_DEFAULT,
        .mem_block_symbols = 144, .trans_queue_depth = 1,
        .flags = {.invert_out = true, .io_od_mode = true, .io_loop_back = true}
    };
    const rmt_rx_channel_config_t r = {
        .gpio_num = SWIRE_GPIO, .resolution_hz = 20000000, .clk_src = RMT_CLK_SRC_DEFAULT,
        .mem_block_symbols = 48
    };
    const rmt_copy_encoder_config_t copy = {};
    const rmt_rx_event_callbacks_t cb = {.on_recv_done = on_rx};
    done = xSemaphoreCreateBinary();
    if (!done || rmt_new_copy_encoder(&copy, &encoder) ||
        rmt_new_tx_channel(&t, &tx) || rmt_new_rx_channel(&r, &rx) ||
        gpio_set_pull_mode(SWIRE_GPIO, GPIO_PULLUP_ONLY) ||
        rmt_rx_register_event_callbacks(rx, &cb, NULL) || rmt_enable(tx)) goto fail;
    enabled_tx = true;
    if (rmt_enable(rx)) goto fail;
    enabled_rx = true;
    esp_rom_delay_us(10);
    return true;
fail:
    shutdown_bus();
    return false;
}

static rmt_symbol_word_t symbol(bool bit)
{
    return (rmt_symbol_word_t){.level0 = 1, .duration0 = bit ? 4*tx_unit : tx_unit,
                              .level1 = 0, .duration1 = bit ? tx_unit : 4*tx_unit};
}

static size_t append(size_t pos, uint8_t byte, bool cmd)
{
    uint16_t word = swire_word(byte, cmd);
    for (unsigned mask = 512; mask; mask >>= 1)
        wave[pos++] = symbol(word & mask);
    return pos;
}

static int send_wave(size_t n)
{
    const rmt_transmit_config_t cfg = {0};
    if (rmt_transmit(tx, encoder, wave, n * sizeof(*wave), &cfg) ||
        rmt_tx_wait_all_done(tx, 25)) return SW_DRIVER;
    return SW_OK;
}

static int receive_byte(uint8_t *result, bool loopback, uint8_t pattern)
{
    const rmt_receive_config_t cfg = {.signal_range_min_ns = 100, .signal_range_max_ns = 60000};
    size_t n_tx = append(0, pattern, false);
    if (rmt_receive(rx, capture, sizeof(capture), &cfg) || send_wave(loopback ? n_tx : 1) ||
        !xSemaphoreTake(done, pdMS_TO_TICKS(20))) return SW_DRIVER;

    // Depending on the first sampled level, RMT can include leading idle.
    uint16_t low[10], high[10] = {0};
    size_t n = 0;
    for (size_t i = 0; i < received; i++) {
        rmt_symbol_word_t s = capture[i];
        for (int j = 0; j < 2; ++j) {
            unsigned ticks = j ? s.duration1 : s.duration0;
            if (!ticks) break;
            if (j ? s.level1 : s.level0) {
                if (n) high[n-1] = ticks;
            } else {
                if (n == 10) return SW_FRAME;
                low[n++] = ticks;
            }
        }
    }
    if (n) low[0] = low[0] * UNIT / tx_unit;
    return swire_decode(low, high, n, result);
}

// mode 0 measures a single low pulse, 1 resets and stops CPU, 2 resets only.
int swire_start(uint8_t mode, uint8_t ticks, uint8_t *out)
{
    if (!setup()) return SW_DRIVER;
    last_use = xTaskGetTickCount();
    tx_unit = ticks;
    memset(out, 0, 8);
    out[0] = gpio_get_level(PIN_nRESET);
    out[1] = gpio_get_level(SWIRE_GPIO);
    if (!mode) {
        uint8_t unused;
        int status = receive_byte(&unused, false, 0);
        if (status == SW_DRIVER) {
            shutdown_bus();
            return status;
        }
        out[2] = received;
        out[3] = status;
        for (size_t i = 0; i < received; i++) {
            rmt_symbol_word_t s = capture[i];
            unsigned w = s.level0 ? s.duration1 : s.duration0;
            if (w) {
                out[4] = w;
                out[5] = w >> 8;
                break;
            }
        }
    } else {
        PIN_nRESET_OUT(0);
        vTaskDelay(pdMS_TO_TICKS(25));
        out[2] = gpio_get_level(PIN_nRESET);
        out[3] = gpio_get_level(SWIRE_GPIO);
        PIN_nRESET_OUT(1);
        for (unsigned i = 0; i < 500 && !gpio_get_level(PIN_nRESET); ++i)
            esp_rom_delay_us(10);
        out[4] = gpio_get_level(PIN_nRESET);
        if (mode == 1 && !out[2] && out[4]) {
            uint8_t stop = 5;
            for (int i = 0; i < 64; i++) {
                int status = swire_transfer(0x602, false, &stop, 1);
                if (status == SW_DRIVER) return status;
                if (status == SW_OK) out[5]++;
                else esp_rom_delay_us(100);
            }
        }
    }
    out[6] = gpio_get_level(SWIRE_GPIO);
    out[7] = ticks;
    return SW_OK;
}

int swire_loopback(uint8_t *out)
{
    if (!setup()) return SW_DRIVER;
    int status = SW_OK;
    const uint8_t test[] = {0, 0x55, 0xaa, 0xff};
    for (unsigned i = 0; i < sizeof(test); i++) {
        status = receive_byte(out + i, true, test[i]);
        if (status != SW_OK) break;
        if (out[i] != test[i]) {
            status = SW_FRAME;
            break;
        }
    }
    swire_release();
    return status;
}

int swire_transfer(uint32_t addr, bool read, uint8_t *data, size_t count)
{
    if (!setup()) return SW_DRIVER;
    last_use = xTaskGetTickCount();
    if (!gpio_get_level(SWIRE_GPIO)) return SW_LOW;
    size_t n = append(0, 0x5a, true);
    for (int shift = 16; shift >= 0; shift -= 8)
        n = append(n, addr >> shift, false);
    n = append(n, read ? 0x80 : 0, false);
    if (!read) {
        for (size_t i = 0; i < count; i++) n = append(n, data[i], false);
        n = append(n, 0xff, true);
    }
    int status = send_wave(n);
    if (read) {
        for (size_t i = 0; i < count && status == SW_OK; ++i)
            status = receive_byte(data + i, false, 0);
        if (status != SW_DRIVER && send_wave(append(0, 0xff, true))) status = SW_DRIVER;
    }
    if (status == SW_DRIVER) shutdown_bus();
    return status;
}
