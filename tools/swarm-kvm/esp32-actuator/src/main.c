/*
 * Swarm KVM ESP32-S3 HID Keyboard Actuator - Main firmware.
 * 
 * Implements:
 * - TinyUSB boot-protocol keyboard (6KRO, BIOS-safe)
 * - WiFi + MQTT client for remote HID commands
 * - Atomic spam_key() macro for BIOS entry windows
 * - JSON command parsing from MQTT topics:
 *     kvm/<id>/hid/key    -> {"key": "DEL", "modifiers": ["ctrl"]}
 *     kvm/<id>/hid/type   -> {"text": "hello"}
 *     kvm/<id>/hid/macro  -> {"key": "DEL", "interval_ms": 150, "duration_ms": 10000}
 * 
 * IMPORTANT: Copy config.h.example to config.h and fill in credentials.
 */

#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "esp_wifi.h"
#include "esp_event.h"
#include "esp_log.h"
#include "nvs_flash.h"
#include "esp_netif.h"
#include "tinyusb.h"
#include "tinyusb_default_config.h"
#include "class/hid/hid.h"
#include "class/hid/hid_device.h"
#include "device/usbd.h"
#include "cJSON.h"

// External MQTT client (placeholder - integrate with esp-mqtt or PubSubClient)
// For now, we'll use a simplified interface and document integration steps in README

#include "hid_keymap.h"
#include "serial_bridge.h"
#include "power_control.h"

// Load credentials from config.h (not committed)
// #include "config.h"  // Uncomment after copying config.h.example to config.h

static const char *TAG = "swarm-kvm-actuator";

// HID report descriptor for boot-protocol keyboard (6KRO)
// This is the standard USB HID boot keyboard descriptor
static const uint8_t hid_report_descriptor[] = {
    0x05, 0x01,        // Usage Page (Generic Desktop)
    0x09, 0x06,        // Usage (Keyboard)
    0xA1, 0x01,        // Collection (Application)
    0x05, 0x07,        //   Usage Page (Keyboard/Keypad)
    0x19, 0xE0,        //   Usage Minimum (0xE0) - LeftControl
    0x29, 0xE7,        //   Usage Maximum (0xE7) - RightGUI
    0x15, 0x00,        //   Logical Minimum (0)
    0x25, 0x01,        //   Logical Maximum (1)
    0x75, 0x01,        //   Report Size (1)
    0x95, 0x08,        //   Report Count (8)
    0x81, 0x02,        //   Input (Data,Var,Abs) - Modifier bytes
    0x95, 0x01,        //   Report Count (1)
    0x75, 0x08,        //   Report Size (8)
    0x81, 0x03,        //   Input (Cnst,Var,Abs) - Reserved byte
    0x95, 0x05,        //   Report Count (5)
    0x75, 0x01,        //   Report Size (1)
    0x05, 0x08,        //   Usage Page (LEDs)
    0x19, 0x01,        //   Usage Minimum (1) - Num Lock
    0x29, 0x05,        //   Usage Maximum (5) - Kana
    0x91, 0x02,        //   Output (Data,Var,Abs) - LED report
    0x95, 0x01,        //   Report Count (1)
    0x75, 0x03,        //   Report Size (3)
    0x91, 0x03,        //   Output (Cnst,Var,Abs) - LED padding
    0x95, 0x06,        //   Report Count (6) - 6KRO
    0x75, 0x08,        //   Report Size (8)
    0x15, 0x00,        //   Logical Minimum (0)
    0x25, 0x65,        //   Logical Maximum (101)
    0x05, 0x07,        //   Usage Page (Keyboard/Keypad)
    0x19, 0x00,        //   Usage Minimum (0)
    0x29, 0x65,        //   Usage Maximum (101)
    0x81, 0x00,        //   Input (Data,Array,Abs) - Keycodes
    0xC0               // End Collection
};

// USB device descriptor (single HID interface, self-contained device class 0)
static const tusb_desc_device_t hid_device_descriptor = {
    .bLength            = sizeof(tusb_desc_device_t),
    .bDescriptorType    = TUSB_DESC_DEVICE,
    .bcdUSB             = 0x0200,
    .bDeviceClass       = 0x00,
    .bDeviceSubClass    = 0x00,
    .bDeviceProtocol    = 0x00,
    .bMaxPacketSize0    = CFG_TUD_ENDPOINT0_SIZE,
    .idVendor           = 0xC0DE,
    .idProduct          = 0x4005,
    .bcdDevice          = 0x0100,
    .iManufacturer      = 0x01,
    .iProduct           = 0x02,
    .iSerialNumber      = 0x03,
    .bNumConfigurations = 0x01,
};

// Full-speed configuration descriptor: config + HID interface
// (bInterfaceSubClass=BOOT, bInterfaceProtocol=KEYBOARD via the TUD macro)
// + HID descriptor + interrupt EP IN. No Report ID field in the report
// descriptor -> boot protocol, Report ID 0.
static const uint8_t hid_fs_config_descriptor[] = {
    TUD_CONFIG_DESCRIPTOR(1, 1, 0,
                          TUD_CONFIG_DESC_LEN + TUD_HID_DESC_LEN,
                          0, 100),
    TUD_HID_DESCRIPTOR(0, 0, HID_ITF_PROTOCOL_KEYBOARD,
                       sizeof(hid_report_descriptor), 0x81, 16, 10),
};

// TinyUSB HID event callbacks
// NOTE: These MUST be non-static with the exact tud_* names. A leading
// underscore or `static` linkage means the linker never binds them and the
// stack's defaults (or link errors) apply instead.
uint8_t const *tud_hid_descriptor_report_cb(uint8_t instance);
uint16_t tud_hid_get_report_cb(uint8_t instance, uint8_t report_id, hid_report_type_t report_type, uint8_t *buffer, uint16_t reqlen);
void tud_hid_set_report_cb(uint8_t instance, uint8_t report_id, hid_report_type_t report_type, uint8_t const *buffer, uint16_t bufsize);
void tud_hid_set_protocol_cb(uint8_t instance, uint8_t protocol);

// Command queue for MQTT -> HID
typedef struct {
    char topic[128];
    char payload[512];
} kvm_command_t;

static QueueHandle_t command_queue = NULL;

// Macro state for spam_key()
typedef struct {
    uint8_t keycode;
    uint32_t interval_ms;
    uint32_t duration_ms;
    uint32_t start_time;
    bool active;
} spam_macro_t;

static spam_macro_t current_macro = {0};

/**
 * Send a HID keyboard report (boot protocol, 8 bytes).
 */
void send_hid_report(uint8_t modifier, uint8_t keycode[6]) {
    uint8_t report[8] = {modifier, 0x00, keycode[0], keycode[1], keycode[2], keycode[3], keycode[4], keycode[5]};
    tud_hid_report(0, report, sizeof(report));
    ESP_LOGD(TAG, "HID report: mod=0x%02x keys=%02x %02x %02x %02x %02x %02x",
             modifier, keycode[0], keycode[1], keycode[2], keycode[3], keycode[4], keycode[5]);
}

/**
 * Press and release a single key.
 */
void press_key(uint8_t modifier, uint8_t keycode) {
    uint8_t keys[6] = {keycode, 0, 0, 0, 0, 0};
    send_hid_report(modifier, keys);
    vTaskDelay(pdMS_TO_TICKS(50));
    
    // Release
    uint8_t no_keys[6] = {0, 0, 0, 0, 0, 0};
    send_hid_report(0, no_keys);
    vTaskDelay(pdMS_TO_TICKS(50));
}

/**
 * Type a string character by character.
 */
void type_string(const char *str) {
    for (const char *p = str; *p; p++) {
        uint8_t code = hid_keymap_lookup((char[]){*p, 0});
        if (code != 0) {
            press_key(0, code);
        }
    }
}

/**
 * Start a spam_key() macro (non-blocking, runs in background task).
 */
void start_macro(uint8_t keycode, uint32_t interval_ms, uint32_t duration_ms) {
    current_macro.keycode = keycode;
    current_macro.interval_ms = interval_ms;
    current_macro.duration_ms = duration_ms;
    current_macro.start_time = xTaskGetTickCount() * portTICK_PERIOD_MS;
    current_macro.active = true;
    ESP_LOGI(TAG, "Macro started: key=0x%02x interval=%lums duration=%lums",
             keycode, interval_ms, duration_ms);
}

/**
 * Background task for running spam_key() macros.
 */
void macro_task(void *pvParameter) {
    while (1) {
        if (current_macro.active) {
            uint32_t now = xTaskGetTickCount() * portTICK_PERIOD_MS;
            uint32_t elapsed = now - current_macro.start_time;
            
            if (elapsed >= current_macro.duration_ms) {
                current_macro.active = false;
                ESP_LOGI(TAG, "Macro completed");
            } else {
                uint8_t keys[6] = {current_macro.keycode, 0, 0, 0, 0, 0};
                send_hid_report(0, keys);
                vTaskDelay(pdMS_TO_TICKS(50));
                
                uint8_t no_keys[6] = {0, 0, 0, 0, 0, 0};
                send_hid_report(0, no_keys);
                vTaskDelay(pdMS_TO_TICKS(current_macro.interval_ms - 50));
            }
        }
        vTaskDelay(pdMS_TO_TICKS(10));
    }
}

/**
 * MQTT message callback (placeholder).
 * Integrate with esp-mqtt or PubSubClient library.
 */
void mqtt_message_handler(const char *topic, const char *payload, uint16_t payload_len) {
    ESP_LOGI(TAG, "MQTT received: %s -> %.*s", topic, payload_len, payload);
    
    // Parse topic: kvm/<actuator_id>/hid/<command>
    // Parse payload as JSON
    cJSON *root = cJSON_Parse(payload);
    if (root == NULL) {
        ESP_LOGE(TAG, "Failed to parse JSON");
        return;
    }
    
    if (strstr(topic, "/hid/key")) {
        const cJSON *key_item = cJSON_GetObjectItem(root, "key");
        const cJSON *mods_item = cJSON_GetObjectItem(root, "modifiers");
        
        if (cJSON_IsString(key_item)) {
            uint8_t keycode = hid_keymap_lookup(key_item->valuestring);
            uint8_t modifier = 0;
            
            if (cJSON_IsArray(mods_item)) {
                int size = cJSON_GetArraySize(mods_item);
                for (int i = 0; i < size; i++) {
                    const cJSON *mod = cJSON_GetArrayItem(mods_item, i);
                    if (cJSON_IsString(mod)) {
                        modifier |= hid_modifier_lookup(mod->valuestring);
                    }
                }
            }
            
            if (keycode != 0) {
                press_key(modifier, keycode);
            }
        }
    } else if (strstr(topic, "/hid/type")) {
        const cJSON *text_item = cJSON_GetObjectItem(root, "text");
        if (cJSON_IsString(text_item)) {
            type_string(text_item->valuestring);
        }
    } else if (strstr(topic, "/hid/macro")) {
        const cJSON *key_item = cJSON_GetObjectItem(root, "key");
        const cJSON *interval_item = cJSON_GetObjectItem(root, "interval_ms");
        const cJSON *duration_item = cJSON_GetObjectItem(root, "duration_ms");
        
        if (cJSON_IsString(key_item) && cJSON_IsNumber(interval_item) && cJSON_IsNumber(duration_item)) {
            uint8_t keycode = hid_keymap_lookup(key_item->valuestring);
            if (keycode != 0) {
                start_macro(keycode, interval_item->valueint, duration_item->valueint);
            }
        }
    }
    
    cJSON_Delete(root);
}

/**
 * WiFi event handler.
 */
static void wifi_event_handler(void *arg, esp_event_base_t event_base,
                               int32_t event_id, void *event_data) {
    if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_DISCONNECTED) {
        ESP_LOGW(TAG, "WiFi disconnected, reconnecting...");
        esp_wifi_connect();
    } else if (event_base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *event = (ip_event_got_ip_t *) event_data;
        ESP_LOGI(TAG, "Got IP: " IPSTR, IP2STR(&event->ip_info.ip));
        // TODO: Connect to MQTT broker here
    }
}

/**
 * Initialize WiFi in station mode.
 */
void wifi_init_sta(void) {
    esp_netif_init();
    esp_event_loop_create_default();
    esp_netif_create_default_wifi_sta();
    
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    esp_wifi_init(&cfg);
    
    esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID, &wifi_event_handler, NULL, NULL);
    esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP, &wifi_event_handler, NULL, NULL);
    
    wifi_config_t wifi_config = {
        .sta = {
            // .ssid = WIFI_SSID,
            // .password = WIFI_PASSWORD,
        },
    };
    
    esp_wifi_set_mode(WIFI_MODE_STA);
    esp_wifi_set_config(WIFI_IF_STA, &wifi_config);
    
    // Disable WiFi modem sleep for instant wake (critical for responsive HID commands)
    esp_wifi_set_ps(WIFI_PS_NONE);
    
    esp_wifi_start();
}

/**
 * Application main entry point.
 */
void app_main(void) {
    ESP_LOGI(TAG, "Swarm KVM ESP32-S3 Actuator starting...");
    
    // Initialize NVS (required for WiFi)
    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);
    
    // Initialize command queue
    command_queue = xQueueCreate(10, sizeof(kvm_command_t));
    
    // Initialize TinyUSB HID keyboard (esp_tinyusb v3 API)
    tinyusb_config_t tusb_cfg = TINYUSB_DEFAULT_CONFIG();
    tusb_cfg.descriptor.device = &hid_device_descriptor;
    tusb_cfg.descriptor.full_speed_config = hid_fs_config_descriptor;
    // ESP32-S3 USB is full-speed only: no qualifier/high-speed config needed.
    ESP_ERROR_CHECK(tinyusb_driver_install(&tusb_cfg));
    
    // Start macro task
    xTaskCreate(macro_task, "macro_task", 4096, NULL, 5, NULL);
    
    // Initialize optional components
    serial_bridge_init();
    power_control_init();
    
    // Initialize WiFi
    wifi_init_sta();
    
    // Main loop (placeholder for MQTT message processing)
    while (1) {
        kvm_command_t cmd;
        if (xQueueReceive(command_queue, &cmd, portMAX_DELAY) == pdTRUE) {
            mqtt_message_handler(cmd.topic, cmd.payload, strlen(cmd.payload));
        }
        vTaskDelay(pdMS_TO_TICKS(10));
    }
}

// TinyUSB HID callbacks (application-implemented; the stack references them)
uint8_t const *tud_hid_descriptor_report_cb(uint8_t instance) {
    (void)instance;
    return hid_report_descriptor;
}

uint16_t tud_hid_get_report_cb(uint8_t instance, uint8_t report_id, hid_report_type_t report_type, uint8_t *buffer, uint16_t reqlen) {
    (void)instance;
    (void)report_id;
    (void)report_type;
    (void)buffer;
    (void)reqlen;
    // Not used for keyboard (we only send reports, never receive)
    return 0;
}

void tud_hid_set_report_cb(uint8_t instance, uint8_t report_id, hid_report_type_t report_type, uint8_t const *buffer, uint16_t bufsize) {
    (void)instance;
    (void)report_id;
    (void)report_type;
    (void)buffer;
    (void)bufsize;
    // LED state updates (NumLock, CapsLock, etc.) - ignore for now
}

void tud_hid_set_protocol_cb(uint8_t instance, uint8_t protocol) {
    (void)instance;
    // BIOS/UEFI may request protocol switch (boot vs report).
    // We always use boot protocol (HID_ITF_PROTOCOL_KEYBOARD) for maximum BIOS compatibility.
    ESP_LOGD(TAG, "HID protocol callback: %d (0=boot, 1=report)", protocol);
    // No action needed - we stay in boot protocol mode
}
