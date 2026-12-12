/*
 * HID key mapping for USB boot protocol keyboard.
 * 
 * Boot protocol uses 6KRO (6-key rollover) with fixed HID usage codes.
 * This is the safest mode for BIOS/UEFI compatibility.
 */

#ifndef HID_KEYMAP_H
#define HID_KEYMAP_H

#include <stdint.h>

// USB HID Usage IDs (Keyboard/Keypad page 0x07)
#define HID_KEY_A        0x04
#define HID_KEY_B        0x05
#define HID_KEY_C        0x06
#define HID_KEY_D        0x07
#define HID_KEY_E        0x08
#define HID_KEY_F        0x09
#define HID_KEY_G        0x0A
#define HID_KEY_H        0x0B
#define HID_KEY_I        0x0C
#define HID_KEY_J        0x0D
#define HID_KEY_K        0x0E
#define HID_KEY_L        0x0F
#define HID_KEY_M        0x10
#define HID_KEY_N        0x11
#define HID_KEY_O        0x12
#define HID_KEY_P        0x13
#define HID_KEY_Q        0x14
#define HID_KEY_R        0x15
#define HID_KEY_S        0x16
#define HID_KEY_T        0x17
#define HID_KEY_U        0x18
#define HID_KEY_V        0x19
#define HID_KEY_W        0x1A
#define HID_KEY_X        0x1B
#define HID_KEY_Y        0x1C
#define HID_KEY_Z        0x1D

#define HID_KEY_1        0x1E
#define HID_KEY_2        0x1F
#define HID_KEY_3        0x20
#define HID_KEY_4        0x21
#define HID_KEY_5        0x22
#define HID_KEY_6        0x23
#define HID_KEY_7        0x24
#define HID_KEY_8        0x25
#define HID_KEY_9        0x26
#define HID_KEY_0        0x27

#define HID_KEY_ENTER    0x28
#define HID_KEY_ESC      0x29
#define HID_KEY_BACKSPACE 0x2A
#define HID_KEY_TAB      0x2B
#define HID_KEY_SPACE    0x2C

#define HID_KEY_MINUS    0x2D
#define HID_KEY_EQUAL    0x2E
#define HID_KEY_LEFTBRACE 0x2F
#define HID_KEY_RIGHTBRACE 0x30
#define HID_KEY_BACKSLASH 0x31
#define HID_KEY_HASH     0x32
#define HID_KEY_SEMICOLON 0x33
#define HID_KEY_QUOTE    0x34
#define HID_KEY_GRAVE    0x35
#define HID_KEY_COMMA    0x36
#define HID_KEY_DOT      0x37
#define HID_KEY_SLASH    0x38

#define HID_KEY_CAPSLOCK 0x39
#define HID_KEY_F1       0x3A
#define HID_KEY_F2       0x3B
#define HID_KEY_F3       0x3C
#define HID_KEY_F4       0x3D
#define HID_KEY_F5       0x3E
#define HID_KEY_F6       0x3F
#define HID_KEY_F7       0x40
#define HID_KEY_F8       0x41
#define HID_KEY_F9       0x42
#define HID_KEY_F10      0x43
#define HID_KEY_F11      0x44
#define HID_KEY_F12      0x45

#define HID_KEY_PRINTSCREEN 0x46
#define HID_KEY_SCROLLLOCK  0x47
#define HID_KEY_PAUSE       0x48
#define HID_KEY_INSERT      0x49
#define HID_KEY_HOME        0x4A
#define HID_KEY_PAGEUP      0x4B
#define HID_KEY_DELETE      0x4C  // DEL key (BIOS entry)
#define HID_KEY_END         0x4D
#define HID_KEY_PAGEDOWN    0x4E
#define HID_KEY_RIGHT       0x4F
#define HID_KEY_LEFT        0x50
#define HID_KEY_DOWN        0x51
#define HID_KEY_UP          0x52

#define HID_KEY_NUMLOCK     0x53
#define HID_KEY_KP_SLASH    0x54
#define HID_KEY_KP_ASTERISK 0x55
#define HID_KEY_KP_MINUS    0x56
#define HID_KEY_KP_PLUS     0x57
#define HID_KEY_KP_ENTER    0x58
#define HID_KEY_KP_1        0x59
#define HID_KEY_KP_2        0x5A
#define HID_KEY_KP_3        0x5B
#define HID_KEY_KP_4        0x5C
#define HID_KEY_KP_5        0x5D
#define HID_KEY_KP_6        0x5E
#define HID_KEY_KP_7        0x5F
#define HID_KEY_KP_8        0x60
#define HID_KEY_KP_9        0x61
#define HID_KEY_KP_DOT      0x62

// Modifier bitmasks
#define HID_MOD_LCTRL    0x01
#define HID_MOD_LSHIFT   0x02
#define HID_MOD_LALT     0x04
#define HID_MOD_LGUI     0x08  // Windows/Command key
#define HID_MOD_RCTRL    0x10
#define HID_MOD_RSHIFT   0x20
#define HID_MOD_RALT     0x40
#define HID_MOD_RGUI     0x80

/**
 * Convert a key name (e.g., "DEL", "F2", "A") to HID usage code.
 * Returns 0 if key not found.
 */
uint8_t hid_keymap_lookup(const char *name);

/**
 * Convert a modifier name (e.g., "ctrl", "shift") to bitmask.
 * Returns 0 if modifier not found.
 */
uint8_t hid_modifier_lookup(const char *name);

#endif // HID_KEYMAP_H
