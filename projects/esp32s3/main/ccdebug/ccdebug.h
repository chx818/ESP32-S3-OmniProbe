// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

uint16_t ccdebug_command(const uint8_t *req, size_t size, uint8_t *out, bool busy);
void ccdebug_release(void);
void ccdebug_poll(void);
