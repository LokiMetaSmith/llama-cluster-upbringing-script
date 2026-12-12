/*
 * HID key mapping implementation.
 */

#include <string.h>
#include "hid_keymap.h"

typedef struct {
    const char *name;
    uint8_t code;
} key_entry_t;

static const key_entry_t key_table[] = {
    {"A", HID_KEY_A}, {"B", HID_KEY_B}, {"C", HID_KEY_C}, {"D", HID_KEY_D},
    {"E", HID_KEY_E}, {"F", HID_KEY_F}, {"G", HID_KEY_G}, {"H", HID_KEY_H},
    {"I", HID_KEY_I}, {"J", HID_KEY_J}, {"K", HID_KEY_K}, {"L", HID_KEY_L},
    {"M", HID_KEY_M}, {"N", HID_KEY_N}, {"O", HID_KEY_O}, {"P", HID_KEY_P},
    {"Q", HID_KEY_Q}, {"R", HID_KEY_R}, {"S", HID_KEY_S}, {"T", HID_KEY_T},
    {"U", HID_KEY_U}, {"V", HID_KEY_V}, {"W", HID_KEY_W}, {"X", HID_KEY_X},
    {"Y", HID_KEY_Y}, {"Z", HID_KEY_Z},
    {"0", HID_KEY_0}, {"1", HID_KEY_1}, {"2", HID_KEY_2}, {"3", HID_KEY_3},
    {"4", HID_KEY_4}, {"5", HID_KEY_5}, {"6", HID_KEY_6}, {"7", HID_KEY_7},
    {"8", HID_KEY_8}, {"9", HID_KEY_9},
    {"ENTER", HID_KEY_ENTER}, {"ESC", HID_KEY_ESC}, {"BACKSPACE", HID_KEY_BACKSPACE},
    {"TAB", HID_KEY_TAB}, {"SPACE", HID_KEY_SPACE},
    {"F1", HID_KEY_F1}, {"F2", HID_KEY_F2}, {"F3", HID_KEY_F3}, {"F4", HID_KEY_F4},
    {"F5", HID_KEY_F5}, {"F6", HID_KEY_F6}, {"F7", HID_KEY_F7}, {"F8", HID_KEY_F8},
    {"F9", HID_KEY_F9}, {"F10", HID_KEY_F10}, {"F11", HID_KEY_F11}, {"F12", HID_KEY_F12},
    {"INSERT", HID_KEY_INSERT}, {"DELETE", HID_KEY_DELETE}, {"DEL", HID_KEY_DELETE},
    {"HOME", HID_KEY_HOME}, {"END", HID_KEY_END},
    {"PAGEUP", HID_KEY_PAGEUP}, {"PAGEDOWN", HID_KEY_PAGEDOWN},
    {"UP", HID_KEY_UP}, {"DOWN", HID_KEY_DOWN}, {"LEFT", HID_KEY_LEFT}, {"RIGHT", HID_KEY_RIGHT},
    {"NUMLOCK", HID_KEY_NUMLOCK}, {"CAPSLOCK", HID_KEY_CAPSLOCK}, {"SCROLLLOCK", HID_KEY_SCROLLLOCK},
    {NULL, 0}
};

typedef struct {
    const char *name;
    uint8_t bitmask;
} mod_entry_t;

static const mod_entry_t mod_table[] = {
    {"ctrl", HID_MOD_LCTRL},
    {"shift", HID_MOD_LSHIFT},
    {"alt", HID_MOD_LALT},
    {"gui", HID_MOD_LGUI},
    {"meta", HID_MOD_LGUI},
    {NULL, 0}
};

uint8_t hid_keymap_lookup(const char *name) {
    for (const key_entry_t *entry = key_table; entry->name != NULL; entry++) {
        if (strcasecmp(name, entry->name) == 0) {
            return entry->code;
        }
    }
    return 0;
}

uint8_t hid_modifier_lookup(const char *name) {
    for (const mod_entry_t *entry = mod_table; entry->name != NULL; entry++) {
        if (strcasecmp(name, entry->name) == 0) {
            return entry->bitmask;
        }
    }
    return 0;
}
