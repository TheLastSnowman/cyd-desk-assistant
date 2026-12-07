// Shared between the XIAO firmware's parts: main.c (Wi-Fi), link.c (the PC), audio.c (mic).
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define VOLT_FW_VERSION "0.2.0"

// Wi-Fi (main.c). Blocks until connected; returns at once if already.
void wifi_wait_connected(void);

// The voice link to the desk listener (link.c); protocol in pc/voice.py.
void link_start(void);
bool link_up(void);
// Queue one frame for the PC. Never blocks on the network: false if the link is down
// or its buffer is full (the frame is dropped).
bool link_send(char type, const void *data, size_t len);
bool link_send_json(char type, const char *json);

// The microphone, "Hey Volt" and end-of-speech detection (audio.c).
void audio_start(void);

// The camera (camera.c): a photo for the PC when it asks (a 'P' frame), sent as an 'I' frame.
void camera_start(void);
void camera_request(uint32_t id);
