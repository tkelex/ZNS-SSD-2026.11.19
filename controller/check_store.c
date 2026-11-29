/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Exercises the controller component independently of guest benchmarking. */
#define _POSIX_C_SOURCE 200809L
#include "sst_store.h"
#include <assert.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

enum { PAGE = 4096, ZONE = 64 * 1024, CAP = 16 * ZONE };

typedef struct {
    SstStore *store;
    const unsigned char *data;
    unsigned offset, file;
    pthread_barrier_t *barrier;
} Writer;

static void *concurrent_writer(void *opaque)
{
    Writer *w = opaque;
    assert(sst_store_hint(w->store, w->offset, PAGE, PAGE, w->file, 0) == 0);
    /* A repeated registration must not consume a second reservation. */
    assert(sst_store_hint(w->store, w->offset, PAGE, PAGE, w->file, 0) == 0);
    pthread_barrier_wait(w->barrier);
    pthread_barrier_wait(w->barrier);
    assert(sst_store_write(w->store, w->offset, w->data, PAGE));
    assert(sst_store_close(w->store, w->file) == 0);
    uint32_t received;
    assert(sst_store_feedback(w->store, w->file, 2, &received) && received == PAGE);
    unsigned char actual[PAGE];
    assert(sst_store_read(w->store, w->offset, actual, PAGE));
    assert(memcmp(actual, w->data, PAGE) == 0);
    return NULL;
}

static void check_concurrent(SstStore *s, bool codesign, const unsigned char *data)
{
    if (codesign) {
        assert(sst_store_hint(s, 5 * ZONE, PAGE, PAGE, 501, 0) == 1);
        for (unsigned i = 0; i < 3; ++i) {
            assert(sst_store_grant(s, 0, i) == 0);
        }
        assert(sst_store_grant(s, 3, 0) == 1);
    }
    pthread_barrier_t barrier;
    assert(pthread_barrier_init(&barrier, NULL, 3) == 0);
    pthread_t threads[2];
    Writer w[2];
    for (unsigned i = 0; i < 2; ++i) {
        unsigned off = (i + 5) * ZONE;
        w[i] = (Writer){s, data + off, off, 501 + i, &barrier};
        assert(pthread_create(&threads[i], NULL, concurrent_writer, &w[i]) == 0);
    }
    pthread_barrier_wait(&barrier);
    assert(sst_store_hint(s, 5 * ZONE, PAGE, PAGE, 900, 0) == -1);
    if (codesign) {
        /* Both outstanding writes already own space in the same heat pool. */
        assert(sst_store_hint(s, 7 * ZONE, PAGE, PAGE, 503, 0) == 1);
    }
    pthread_barrier_wait(&barrier);
    for (unsigned i = 0; i < 2; ++i) {
        assert(pthread_join(threads[i], NULL) == 0);
        sst_store_reset(s, w[i].offset, ZONE);
    }
    pthread_barrier_destroy(&barrier);
}

static void register_range(SstStore *s, unsigned off, unsigned length,
                           unsigned valid, uint64_t file, unsigned level)
{
    uint32_t count, state;
    assert(sst_store_query(s, level, 1, 0, &count));
    int ret = sst_store_hint(s, off, length, valid, file, level);
    for (unsigned i = 0; ret == 1 && i < count; i++) {
        unsigned candidate = (i + count / 3 * (level > 1 ? level - 1 : 0)) % count;
        assert(sst_store_query(s, level, 4, candidate, &state));
        if (!state) {
            assert(sst_store_grant(s, level, candidate) == 0);
            ret = sst_store_hint(s, off, length, valid, file, level);
        }
    }
    assert(ret == 0);
}

int main(int argc, char **argv)
{
    assert(argc == 2);
    unsigned char *ram = calloc(CAP, 1), *want = calloc(CAP, 1);
    unsigned char *got = calloc(CAP, 1);
    uint32_t rng = 731;
    for (int i = 0; i < CAP; i++) {
        rng ^= rng << 13;
        rng ^= rng >> 17;
        rng ^= rng << 5;
        want[i] = rng & 255;
    }
    SstStore *s = sst_store_new(argv[1], ram, CAP, ZONE);
    assert(sst_store_accepts_hints(s));
    check_concurrent(s, !strcmp(argv[1], "codesign"), want);
    /* One registration split across NVMe writes, including nonzero tail bytes. */
    for (int i = 0; i < 3; i++) {
        unsigned off = i * ZONE;
        unsigned level = i == 0 ? 0 : i + 1;
        register_range(s, off, 7 * PAGE, 7 * PAGE - 17, 200 + i, level);
        assert(sst_store_write(s, off, want + off, 2 * PAGE));
        assert(sst_store_close(s, 200 + i) < 0);
        assert(sst_store_write(s, off + 2 * PAGE, want + off + 2 * PAGE, 5 * PAGE));
        assert(sst_store_read(s, off + 53, got, 5 * PAGE + 3));
        assert(!memcmp(got, want + off + 53, 5 * PAGE + 3));
    }
    /* Reuse the first file's dictionary across another logical zone. */
    memcpy(want + 3 * ZONE, want, 4 * PAGE);
    register_range(s, 3 * ZONE, 4 * PAGE, 4 * PAGE, 200, 0);
    assert(sst_store_write(s, 3 * ZONE, want + 3 * ZONE, PAGE));
    assert(sst_store_write(s, 3 * ZONE + PAGE, want + 3 * ZONE + PAGE, 3 * PAGE));
    for (int i = 0; i < 3; i++) {
        assert(sst_store_close(s, 200 + i) == 0);
        {
            uint32_t count, switches;
            assert(sst_store_feedback(s, 200 + i, 2, &count));
            assert(sst_store_feedback(s, 200 + i, 1, &switches));
            assert(count == 7 * PAGE - 17 + (!i ? 4 * PAGE : 0));
            assert(switches > 0);
        }
    }
    /* A single device write crosses raw, valid SST and trailing padding ranges. */
    register_range(s, 4 * ZONE + PAGE, PAGE, PAGE - 73, 206, 3);
    assert(sst_store_write(s, 4 * ZONE, want + 4 * ZONE, 3 * PAGE));
    assert(sst_store_close(s, 206) == 0);
    assert(sst_store_read(s, 4 * ZONE, got, 3 * PAGE));
    assert(!memcmp(got, want + 4 * ZONE, 3 * PAGE));
    sst_store_reset(s, 0, ZONE);
    assert(sst_store_read(s, 0, got, 7 * PAGE));
    for (int i = 0; i < 7 * PAGE; i++) {
        assert(!got[i]);
    }
    assert(sst_store_read(s, 3 * ZONE + 73, got, 4 * PAGE - 73));
    assert(!memcmp(got, want + 3 * ZONE + 73, 4 * PAGE - 73));
    for (int i = 1; i < 3; i++) {
        assert(sst_store_read(s, i * ZONE, got, 7 * PAGE));
        assert(!memcmp(got, want + i * ZONE, 7 * PAGE));
    }
    sst_store_free(s);
    free(want);
    free(got);
    free(ram);
    puts("PASS controller split, mixed-range, padding, cross-zone and post-reset reads");
    return 0;
}
