// Shared between the XIAO firmware's parts: main.c (Wi-Fi), link.c (the PC), audio.c (mic).
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define VOLT_FW_VERSION "0.3.0"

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
// Listen mode (an 'L' frame from the PC): record the next thing said without waiting for
// "Hey Volt", up to limit_ms, ending after quiet_ms of silence. Ignored while a prompt is
// already streaming.
void audio_listen(int limit_ms, int quiet_ms);

// The camera (camera.c): a photo for the PC when it asks (a 'P' frame), sent as an 'I' frame.
void camera_start(void);
// face_view: send the image the face detector last ran on instead (to debug presence).
void camera_request(uint32_t id, bool face_view);

// Faces in a JPEG frame, -1 if it couldn't be checked; best = the top score. Also people
// (whichever way they face) and their top score (face.cpp).
#ifdef __cplusplus
extern "C" {
#endif
int face_count(const uint8_t *jpeg, size_t len, float *best, int *people, float *pbest);
// That image (upright, half size) as a JPEG the caller frees with heap_caps_free; 0 if none.
size_t face_view_jpeg(uint8_t **out);
#ifdef __cplusplus
}
#endif
