// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>

#define SWIRE_GPIO 8
#define SWIRE_MAX 48

enum swire_status { SW_OK, SW_PACKET, SW_BUSY, SW_DRIVER, SW_TIMEOUT, SW_FRAME, SW_LOW };

uint16_t swire_command(const uint8_t *req, size_t size, uint8_t *resp, bool busy);
int swire_transfer(uint32_t addr, bool read, uint8_t *data, size_t count);
void swire_release(void);
void swire_poll(void);
int swire_loopback(uint8_t *out);
int swire_start(uint8_t mode, uint8_t ticks, uint8_t *out);
