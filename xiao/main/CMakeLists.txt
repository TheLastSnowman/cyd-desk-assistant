# secrets.h: this folder's own if there is one, otherwise the CYD's
# (firmware/include/secrets.h), which already holds the Wi-Fi and the token.
idf_component_register(SRCS "main.c" "link.c" "audio.c" "camera.c"
                       INCLUDE_DIRS "." "../../firmware/include"
                       PRIV_REQUIRES esp_timer esp_wifi nvs_flash esp_netif esp_driver_i2s esp_http_client mbedtls json)
