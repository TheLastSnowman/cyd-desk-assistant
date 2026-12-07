// Is someone at the desk? Espressif's face detector (human_face_detect, esp-dl), run on
// the XIAO itself: the frame never leaves the board, only the count goes to the PC.
#include <stdint.h>
#include <stddef.h>
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "human_face_detect.hpp"
#include "pedestrian_detect.hpp"
#include "dl_image_jpeg.hpp"

static const char *TAG = "face";

// How the case holds the camera: your face reaches it turned this far, and the detector
// only finds upright faces. Keep in step with "camera_rotate" on the PC (pc/voice.py).
#define ROTATE_CW 90

static HumanFaceDetect *s_det;
static PedestrianDetect *s_ped;     // people, whichever way they face
static uint8_t *s_small;            // the frame, turned upright and halved: RGB888
static int s_w, s_h;                // its size, once a frame has been checked

// in: RGB888, w x h. out: upright and half size. Only 0 and 90 are needed so far.
static void shrink_turn(const uint8_t *in, int w, int h, uint8_t *out, int *ow, int *oh) {
    if (ROTATE_CW == 90) {
        *ow = h / 2; *oh = w / 2;
        for (int ny = 0; ny < *oh; ny++)
            for (int nx = 0; nx < *ow; nx++) {
                const uint8_t *p = in + ((h - 1 - 2 * nx) * w + 2 * ny) * 3;
                uint8_t *q = out + (ny * *ow + nx) * 3;
                q[0] = p[0]; q[1] = p[1]; q[2] = p[2];
            }
    } else {
        *ow = w / 2; *oh = h / 2;
        for (int ny = 0; ny < *oh; ny++)
            for (int nx = 0; nx < *ow; nx++) {
                const uint8_t *p = in + (2 * ny * w + 2 * nx) * 3;
                uint8_t *q = out + (ny * *ow + nx) * 3;
                q[0] = p[0]; q[1] = p[1]; q[2] = p[2];
            }
    }
}

extern "C" size_t face_view_jpeg(uint8_t **out) {
    *out = NULL;
    if (!s_small || !s_w) return 0;
    dl::image::img_t img = {s_small, (uint16_t)s_w, (uint16_t)s_h, dl::image::DL_IMAGE_PIX_TYPE_RGB888};
    dl::image::jpeg_img_t j = dl::image::sw_encode_jpeg(img, 80);
    *out = (uint8_t *)j.data;
    return j.data ? j.data_len : 0;
}

static int run(dl::detect::Detect *d, const dl::image::img_t &img, float *best) {
    int n = 0;
    *best = 0;
    for (auto &r : d->run(img)) {
        n++;
        if (r.score > *best) *best = r.score;
    }
    return n;
}

// Faces and people in a JPEG frame; -1 if it couldn't be checked. Each best: its top score.
extern "C" int face_count(const uint8_t *jpeg, size_t len, float *best, int *people, float *pbest) {
    *best = *pbest = 0;
    *people = 0;
    if (!s_det) s_det = new HumanFaceDetect();
    if (!s_ped) {
        s_ped = new PedestrianDetect();
        s_ped->set_score_thr(0.3f, 0);   // low: the PC picks the cut-off from the scores
    }
    dl::image::jpeg_img_t j = {(void *)jpeg, len};
    dl::image::img_t full = dl::image::sw_decode_jpeg(j, dl::image::DL_IMAGE_PIX_TYPE_RGB888);
    if (!full.data) {
        ESP_LOGW(TAG, "couldn't decode the frame");
        return -1;
    }
    size_t need = (size_t)(full.width / 2) * (full.height / 2) * 3;
    static size_t cap;
    if (need > cap) {
        heap_caps_free(s_small);
        s_small = (uint8_t *)heap_caps_malloc(need, MALLOC_CAP_SPIRAM);
        cap = s_small ? need : 0;
    }
    if (!s_small) {
        heap_caps_free(full.data);
        return -1;
    }
    int w, h;
    shrink_turn((const uint8_t *)full.data, full.width, full.height, s_small, &w, &h);
    s_w = w; s_h = h;
    heap_caps_free(full.data);
    dl::image::img_t img = {s_small, (uint16_t)w, (uint16_t)h, dl::image::DL_IMAGE_PIX_TYPE_RGB888};
    *people = run(s_ped, img, pbest);
    return run(s_det, img, best);
}
