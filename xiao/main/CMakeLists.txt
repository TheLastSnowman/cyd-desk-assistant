# secrets.h: this folder's own if there is one, otherwise the CYD's
# (firmware/include/secrets.h), which already holds the Wi-Fi and the token.
idf_component_register(SRCS "main.c" "link.c" "audio.c" "camera.c" "face.cpp"
                       INCLUDE_DIRS "." "../../firmware/include"
                       PRIV_REQUIRES esp_timer esp_wifi nvs_flash esp_netif esp_driver_i2s esp_http_client mbedtls json)

# esp-dl compiles only the ops components ask for; ask for the face detector's.
idf_build_get_property(build_components BUILD_COMPONENTS)
if("espressif__esp-dl" IN_LIST build_components)
    idf_component_get_property(_espdl_dir espressif__esp-dl COMPONENT_DIR)
    include(${_espdl_dir}/cmake/compile_register.cmake)
    esp_dl_compile_add_yml(${CMAKE_CURRENT_LIST_DIR}/face.compile_req.yml)
endif()
