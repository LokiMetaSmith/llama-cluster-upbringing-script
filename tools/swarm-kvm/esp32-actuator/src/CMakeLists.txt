idf_component_register(
    SRCS "main.c" "hid_keymap.c" "cJSON.c"
    INCLUDE_DIRS "../include" "."
    REQUIRES
        esp_wifi
        esp_netif
        esp_event
        esp_timer
        nvs_flash
        driver
        esp_driver_gpio
        esp_tinyusb
)
