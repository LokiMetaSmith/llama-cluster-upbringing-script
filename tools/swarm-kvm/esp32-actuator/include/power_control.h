/*
 * Power control stub for ATX power button / reset via GPIO.
 * 
 * Future extension: momentary switch simulation for remote power on/off/reset.
 */

#ifndef POWER_CONTROL_H
#define POWER_CONTROL_H

#if ENABLE_POWER_CONTROL

#include "driver/gpio.h"

void power_control_init(void);
void power_button_press(void);  // Momentary press (500ms pulse)
void reset_button_press(void);

#else

// Stubs when disabled
#define power_control_init()
#define power_button_press()
#define reset_button_press()

#endif

#endif // POWER_CONTROL_H
