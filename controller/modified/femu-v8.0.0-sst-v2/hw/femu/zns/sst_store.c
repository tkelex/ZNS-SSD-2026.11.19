/* SPDX-License-Identifier: GPL-2.0-or-later */
#include "sst_store.h"
#include <glib.h>
#include <inttypes.h>
#include "lz4frame.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <zlib.h>
#include <zstd.h>

enum Mode { BASELINE, HEAT_ONLY, CODESIGN };
enum Kind { RAW, HOT, WARM, COLD };
static const char *const kinds[] = {"raw", "hot", "warm", "cold"};
static const char *const codecs[] = {"raw", "lz4", "zstd", "zstd"};

typedef struct {
    uint64_t start, end;  /* Range lookup uses these first two fields. */
} Range;

typedef struct {
    Range range;
    uint64_t valid_end, file, received;
    SstStore *s;
    uint64_t reservation;
    unsigned level;
} Hint;

typedef struct {
    unsigned zone;
    uint64_t pos;
    unsigned len;
} Span;

typedef struct {
    uint64_t used;
    uint64_t grant_order;
    unsigned references;
    int pool;
    bool granted;
} PhysicalZone;

typedef struct {
    GArray *spans;
    unsigned input, encoded;
    uint32_t crc;
} Fragment;

typedef struct {
    SstStore *s;
    unsigned refs, level;
    uint64_t file, sequence;
    uint64_t received;
    uint32_t last_zone, switches;
    enum Kind kind;
    bool streaming;
    LZ4F_cctx *lz4;
    ZSTD_CCtx *zstd;
    GPtrArray *fragments;
} Unit;

typedef struct {
    Range range;
    Unit *unit;
    unsigned index;
} Mapping;

typedef struct {
    uint64_t file, received;
    uint32_t last_zone, switches;
} Feedback;

struct SstStore {
    GMutex lock;
    enum Mode mode;
    unsigned char *ram;
    uint64_t bytes, zone_bytes, logical_zone, io, serial;
    int warm_level, cold_level;
    unsigned zones;
    int active[4];
    uint64_t grants, reserved[4];
    PhysicalZone *physical;
    GSequence *live, *hints;
    GHashTable *open, *closed, *heat_files;
    FILE *trace, *capture;
    uint64_t captured;
    bool failed;
};

typedef struct {
    Unit *unit;
    unsigned next;
    LZ4F_dctx *lz4;
    ZSTD_DCtx *zstd;
    GByteArray *plain;
    uint64_t decoded;
} Reader;

static int range_cmp(gconstpointer a, gconstpointer b, gpointer unused)
{
    const Range *x = a, *y = b;
    return (x->start > y->start) - (x->start < y->start);
}

/* First range covering the address, otherwise the next range. */
static GSequenceIter *at_or_after(GSequence *seq, uint64_t address)
{
    Range target = {address, address};
    GSequenceIter *next = g_sequence_search(seq, &target, range_cmp, NULL);
    if (!g_sequence_iter_is_begin(next)) {
        GSequenceIter *prev = g_sequence_iter_prev(next);
        Range *r = g_sequence_get(prev);
        if (r->end > address) {
            return prev;
        }
    }
    return next;
}

static bool good_range(SstStore *s, uint64_t pos, uint64_t len)
{
    return len && pos < s->bytes && len <= s->bytes - pos;
}

static long env_long(const char *name, long known, long minimum, long maximum)
{
    const char *value = getenv(name);
    char *end = NULL;
    if (!value || !*value) {
        return known;
    }
    long n = strtol(value, &end, 10);
    if (*end || n < minimum || n > maximum) {
        fprintf(stderr, "Invalid %s: %s\n", name, value);
        abort();
    }
    return n;
}

static FILE *output_file(const char *name, const char *mode)
{
    const char *path = getenv(name);
    FILE *fp = path && *path ? fopen(path, mode) : NULL;
    if (path && *path && !fp) {
        perror(path);
        abort();
    }
    return fp;
}

static void free_encoder(Unit *u)
{
    if (u->lz4) {
        LZ4F_freeCompressionContext(u->lz4);
        u->lz4 = NULL;
    }
    if (u->zstd) {
        ZSTD_freeCCtx(u->zstd);
        u->zstd = NULL;
    }
}

static enum Kind heat(unsigned level)
{
    return level < 2 ? HOT : (level == 2 ? WARM : COLD);
}

static uint64_t pool_available(SstStore *s, enum Kind kind)
{
    uint64_t bytes = 0;
    for (unsigned i = 0; i < s->zones; i++) {
        PhysicalZone *z = &s->physical[i];
        if (z->granted && z->pool == (int)kind) {
            bytes += s->zone_bytes - z->used;
        }
    }
    g_assert(bytes >= s->reserved[kind]);
    return bytes - s->reserved[kind];
}

static void unit_unref(gpointer ptr)
{
    Unit *u = ptr;
    SstStore *s = u->s;
    if (--u->refs) {
        return;
    }
    for (unsigned i = 0; i < u->fragments->len; i++) {
        Fragment *f = g_ptr_array_index(u->fragments, i);
        for (unsigned j = 0; j < f->spans->len; j++) {
            Span span = g_array_index(f->spans, Span, j);
            PhysicalZone *z = &s->physical[span.zone];
            if (--z->references == 0) {
                /* A pending registration can still depend on this zone's tail. */
                if (!z->granted || pool_available(s, z->pool) >= s->zone_bytes - z->used) {
                    if (s->active[z->pool] == (int)span.zone) {
                        s->active[z->pool] = -1;
                    }
                    z->pool = -1;
                    z->granted = false;
                }
                z->used = 0;
            }
        }
        g_array_free(f->spans, TRUE);
        g_free(f);
    }
    g_ptr_array_free(u->fragments, TRUE);
    free_encoder(u);
    g_free(u);
}

static void release_hint(gpointer ptr)
{
    Hint *h = ptr;
    h->s->reserved[heat(h->level)] -= h->reservation;
    g_free(h);
}

static void unmap(gpointer ptr)
{
    Mapping *m = ptr;
    unit_unref(m->unit);
    g_free(m);
}

SstStore *sst_store_new(const char *mode, void *ram, uint64_t bytes,
                        uint64_t logical_zone)
{
    SstStore *s = g_new0(SstStore, 1);
    g_mutex_init(&s->lock);
    if (!strcmp(mode, "baseline")) {
        s->mode = BASELINE;
    } else if (!strcmp(mode, "heat-only")) {
        s->mode = HEAT_ONLY;
    } else if (!strcmp(mode, "codesign")) {
        s->mode = CODESIGN;
    } else {
        fprintf(stderr, "Invalid SSTLAB_MODE: %s\n", mode);
        abort();
    }
    s->ram = ram;
    s->bytes = bytes;
    s->logical_zone = logical_zone;
    s->zone_bytes = env_long("SSTLAB_PHYSICAL_ZONE_BYTES", logical_zone, 4096, bytes);
    if (bytes % s->zone_bytes || s->zone_bytes % 4096) {
        fprintf(stderr, "Physical zone size must divide capacity and align to 4096\n");
        abort();
    }
    s->zones = bytes / s->zone_bytes;
    s->warm_level = env_long("SSTLAB_ZSTD_WARM", 1, ZSTD_minCLevel(), ZSTD_maxCLevel());
    s->cold_level = env_long("SSTLAB_ZSTD_COLD", 5, ZSTD_minCLevel(), ZSTD_maxCLevel());
    s->physical = g_new0(PhysicalZone, s->zones);
    for (unsigned i = 0; i < 4; i++) {
        s->active[i] = -1;
    }
    s->live = g_sequence_new(unmap);
    s->hints = g_sequence_new(release_hint);
    s->open = g_hash_table_new_full(g_int64_hash, g_int64_equal, NULL, unit_unref);
    s->closed = g_hash_table_new_full(g_int64_hash, g_int64_equal, NULL, g_free);
    s->heat_files = g_hash_table_new_full(g_int64_hash, g_int64_equal, NULL, g_free);
    s->trace = output_file("SSTLAB_TRACE", "w");
    s->capture = output_file("SSTLAB_CAPTURE", "wb");
    if (s->capture) {
        setvbuf(s->capture, NULL, _IONBF, 0);
    }
    if (s->trace) {
        setvbuf(s->trace, NULL, _IOLBF, 0);
        fprintf(s->trace, "{\"event\":\"init\",\"abi\":2,\"mode\":\"%s\",\"capacity\":%" PRIu64
                ",\"logical_zone\":%" PRIu64 ",\"physical_zone\":%" PRIu64
                ",\"warm_zstd\":%d,\"cold_zstd\":%d}\n",
                mode, bytes, logical_zone, s->zone_bytes, s->warm_level, s->cold_level);
    }
    return s;
}

void sst_store_free(SstStore *s)
{
    if (!s) {
        return;
    }
    g_hash_table_destroy(s->open);
    g_hash_table_destroy(s->closed);
    g_hash_table_destroy(s->heat_files);
    g_sequence_free(s->live);
    g_sequence_free(s->hints);
    if (s->trace) {
        fclose(s->trace);
    }
    if (s->capture) {
        fclose(s->capture);
    }
    g_free(s->physical);
    g_mutex_clear(&s->lock);
    g_free(s);
}

bool sst_store_accepts_hints(SstStore *s)
{
    return s && s->mode != BASELINE;
}

bool sst_store_query(SstStore *s, unsigned level, unsigned selector,
                     uint32_t zone, uint32_t *result)
{
    if (!sst_store_accepts_hints(s) || level > 254) {
        return false;
    }
    g_mutex_lock(&s->lock);
    bool ok = true;
    switch (selector) {
    case 0: *result = s->mode == CODESIGN; break;
    case 1: *result = s->zones; break;
    case 2: *result = s->zone_bytes; break;
    case 3: *result = MIN(pool_available(s, heat(level)), UINT32_MAX); break;
    case 4:
        if (zone >= s->zones) {
            ok = false;
        } else {
            PhysicalZone *z = &s->physical[zone];
            *result = z->granted && z->pool == (int)heat(level) ? 1 :
                      (!z->granted && !z->references ? 0 : 2);
        }
        break;
    default: ok = false;
    }
    g_mutex_unlock(&s->lock);
    return ok;
}

int sst_store_grant(SstStore *s, unsigned level, uint32_t zone)
{
    if (!s || s->mode != CODESIGN || zone >= s->zones || level > 254) {
        return -1;
    }
    g_mutex_lock(&s->lock);
    PhysicalZone *z = &s->physical[zone];
    enum Kind kind = heat(level);
    int ret = 1;
    if (z->granted && z->pool == (int)kind) {
        ret = 0;
    } else if (!z->granted && !z->references) {
        z->granted = true;
        z->pool = kind;
        z->grant_order = ++s->grants;
        ret = 0;
        if (s->trace) {
            fprintf(s->trace, "{\"event\":\"host_grant\",\"level\":%u,\"heat\":\"%s\","
                    "\"zone\":%u,\"order\":%" PRIu64 "}\n", level, kinds[kind], zone, z->grant_order);
        }
    }
    g_mutex_unlock(&s->lock);
    return ret;
}

bool sst_store_feedback(SstStore *s, uint64_t file, unsigned selector, uint32_t *result)
{
    if (!sst_store_accepts_hints(s)) {
        return false;
    }
    g_mutex_lock(&s->lock);
    Unit *u = g_hash_table_lookup(s->open, &file);
    Feedback current;
    Feedback *f = g_hash_table_lookup(s->closed, &file);
    bool closed = f != NULL;
    if (u) {
        current = (Feedback){u->file, u->received, u->last_zone, u->switches};
        f = &current;
    } else if (!f) {
        f = g_hash_table_lookup(s->heat_files, &file);
    }
    bool ok = f && selector <= 3;
    if (ok) {
        switch (selector) {
        case 0: *result = f->last_zone; break;
        case 1: *result = f->switches; break;
        case 2: *result = f->received; break;
        case 3: *result = f->received >> 32; break;
        }
        if (!selector && s->trace) {
            fprintf(s->trace, "{\"event\":\"feedback\",\"file\":%" PRIu64
                    ",\"closed\":%u,\"last_zone\":%u,\"switches\":%u,\"received\":%" PRIu64 "}\n",
                    file, closed, f->last_zone, f->switches, f->received);
        }
    }
    g_mutex_unlock(&s->lock);
    return ok;
}

int sst_store_hint(SstStore *s, uint64_t pos, uint32_t allocated,
                   uint32_t valid, uint64_t file, unsigned level)
{
    int ret = -1;
    if (!sst_store_accepts_hints(s) || !good_range(s, pos, allocated) ||
        !valid || valid > allocated || !file || level > 254 ||
        pos / s->logical_zone != (pos + allocated - 1) / s->logical_zone) {
        return -1;
    }
    g_mutex_lock(&s->lock);
    GSequenceIter *it = at_or_after(s->hints, pos);
    Hint *other = g_sequence_iter_is_end(it) ? NULL : g_sequence_get(it);
    if (other && other->range.start < pos + allocated) {
        if (other->range.start == pos && other->range.end == pos + allocated &&
                other->valid_end == pos + valid && other->file == file && other->level == level) {
            ret = 0;
        }
    } else {
        uint64_t bound = 0;
        if (s->mode == CODESIGN) {
            /* 4 KiB is the shared namespace LBA. Each split can introduce a
             * separate flush. Allow codec overhead for every possible split. */
            bound = valid + (((uint64_t)allocated + 4095) / 4096) * 256 + 512;
            if (pool_available(s, heat(level)) < bound) {
                g_mutex_unlock(&s->lock);
                return 1;
            }
            s->reserved[heat(level)] += bound;
        }
        Hint *h = g_new0(Hint, 1);
        h->s = s;
        h->reservation = bound;
        h->range = (Range){pos, pos + allocated};
        h->valid_end = pos + valid;
        h->file = file;
        h->level = level;
        g_hash_table_remove(s->closed, &file);
        g_sequence_insert_before(it, h);
        ret = 0;
    }
    if (!ret && s->trace) {
        fprintf(s->trace, "{\"event\":\"register\",\"file\":%" PRIu64
                ",\"level\":%u,\"logical\":%" PRIu64 ",\"allocated\":%u,\"valid\":%u}\n",
                file, level, pos, allocated, valid);
    }
    g_mutex_unlock(&s->lock);
    return ret;
}

static Unit *new_unit(SstStore *s, uint64_t file, unsigned level, enum Kind kind,
                      bool streaming)
{
    Unit *u = g_new0(Unit, 1);
    u->s = s;
    u->refs = 1;
    u->sequence = ++s->serial;
    u->kind = kind;
    u->file = file;
    u->level = level;
    u->streaming = streaming;
    u->last_zone = UINT32_MAX;
    u->fragments = g_ptr_array_new();
    return u;
}

/* Each live SST stream flushes complete input at request boundaries, allowing
 * reads before close. Its final frame trailer is also stored on physical media. */
static GByteArray *encode(Unit *u, const unsigned char *src, size_t len, bool close)
{
    GByteArray *out = g_byte_array_new();
    if (u->kind == RAW) {
        g_byte_array_append(out, src, len);
        return out;
    }
    size_t size = 0;
    if (u->kind == HOT) {
        LZ4F_preferences_t prefs = {0};
        prefs.frameInfo.blockMode = LZ4F_blockLinked;
        prefs.frameInfo.blockSizeID = LZ4F_max64KB;
        prefs.autoFlush = 1;
        size_t bound = LZ4F_compressFrameBound(len, &prefs) +
                       LZ4F_compressBound(len, &prefs) + LZ4F_HEADER_SIZE_MAX + 32;
        g_byte_array_set_size(out, bound);
        if (!u->streaming) {
            size = LZ4F_compressFrame(out->data, bound, src, len, &prefs);
        } else if (close) {
            size = LZ4F_compressEnd(u->lz4, out->data, bound, NULL);
        } else {
            size_t prefix = 0;
            if (!u->lz4) {
                size = LZ4F_createCompressionContext(&u->lz4, LZ4F_VERSION);
                if (LZ4F_isError(size)) {
                    goto fail;
                }
                prefix = LZ4F_compressBegin(u->lz4, out->data, bound, &prefs);
                if (LZ4F_isError(prefix)) {
                    goto fail;
                }
            }
            size = LZ4F_compressUpdate(u->lz4, out->data + prefix, bound - prefix,
                                       src, len, NULL);
            if (LZ4F_isError(size)) {
                goto fail;
            }
            size += prefix;
        }
        if (LZ4F_isError(size)) {
            goto fail;
        }
    } else {
        int level = u->kind == WARM ? u->s->warm_level : u->s->cold_level;
        size_t bound = ZSTD_compressBound(len) + ZSTD_CStreamOutSize() + 16;
        g_byte_array_set_size(out, bound);
        if (!u->streaming) {
            size = ZSTD_compress(out->data, bound, src, len, level);
            if (ZSTD_isError(size)) {
                goto fail;
            }
        } else {
            if (!u->zstd) {
                u->zstd = ZSTD_createCCtx();
                if (!u->zstd || ZSTD_isError(ZSTD_CCtx_setParameter(
                        u->zstd, ZSTD_c_compressionLevel, level))) {
                    goto fail;
                }
            }
            ZSTD_inBuffer in = {src, len, 0};
            ZSTD_outBuffer dest = {out->data, bound, 0};
            size_t remaining;
            do {
                remaining = ZSTD_compressStream2(u->zstd, &dest, &in,
                                                 close ? ZSTD_e_end : ZSTD_e_flush);
                if (ZSTD_isError(remaining) || (remaining && dest.pos == bound)) {
                    goto fail;
                }
            } while (remaining || in.pos != len);
            size = dest.pos;
        }
    }
    g_byte_array_set_size(out, size);
    return out;
fail:
    g_byte_array_unref(out);
    return NULL;
}

static int writable_zone(SstStore *s, int pool)
{
    int index = s->active[pool];
    if (index >= 0 && s->physical[index].used < s->zone_bytes) {
        return index;
    }
    if (s->mode == CODESIGN && pool != RAW) {
        uint64_t oldest = UINT64_MAX;
        index = -1;
        for (unsigned i = 0; i < s->zones; i++) {
            PhysicalZone *z = &s->physical[i];
            if (z->granted && z->pool == pool && z->used < s->zone_bytes && z->grant_order < oldest) {
                index = i;
                oldest = z->grant_order;
            }
        }
        s->active[pool] = index;
        return index;
    }
    for (unsigned i = 0; i < s->zones; i++) {
        if (!s->physical[i].references && !s->physical[i].granted) {
            s->physical[i].pool = pool;
            s->active[pool] = i;
            return i;
        }
    }
    return -1;
}

static bool place(Unit *u, Fragment *f, GByteArray *out)
{
    SstStore *s = u->s;
    int pool = s->mode == CODESIGN ? u->kind : RAW;
    unsigned done = 0;
    while (done < out->len) {
        int idx = writable_zone(s, pool);
        if (idx < 0) {
            return false;
        }
        PhysicalZone *z = &s->physical[idx];
        Span span = {idx, z->used, MIN(s->zone_bytes - z->used, out->len - done)};
        memcpy(s->ram + (uint64_t)idx * s->zone_bytes + span.pos, out->data + done, span.len);
        g_array_append_val(f->spans, span);
        z->used += span.len;
        z->references++;
        if (u->streaming) {
            u->switches += u->last_zone != UINT32_MAX && u->last_zone != (unsigned)idx;
            u->last_zone = idx;
        }
        done += span.len;
    }
    return true;
}

static bool save_fragment(Unit *u, uint64_t logical, const unsigned char *src,
                          unsigned len, bool close, const char *role)
{
    SstStore *s = u->s;
    GByteArray *out = encode(u, src, len, close);
    if (!out) {
        return false;
    }
    Fragment *f = g_new0(Fragment, 1);
    f->input = len;
    f->encoded = out->len;
    f->crc = crc32(0, src, len);
    f->spans = g_array_new(FALSE, FALSE, sizeof(Span));
    unsigned index = u->fragments->len;
    g_ptr_array_add(u->fragments, f);
    bool ok = place(u, f, out);
    if (ok && s->capture && out->len) {
        ok = fwrite(out->data, 1, out->len, s->capture) == out->len;
    }
    g_byte_array_unref(out);
    if (!ok) {
        return false;
    }
    if (!close) {
        Mapping *m = g_new(Mapping, 1);
        m->range = (Range){logical, logical + len};
        m->unit = u;
        m->index = index;
        u->refs++;
        g_sequence_insert_sorted(s->live, m, range_cmp, NULL);
    }
    if (s->trace) {
        fprintf(s->trace, "{\"event\":\"fragment\",\"io\":%" PRIu64 ",\"role\":\"%s\""
                ",\"file\":%" PRIu64 ",\"level\":%u,\"heat\":\"%s\",\"codec\":\"%s\""
                ",\"stream\":%" PRIu64 ",\"index\":%u,\"logical\":%" PRIu64
                ",\"input_bytes\":%u,\"encoded_bytes\":%u,\"crc32\":%u"
                ",\"capture_offset\":%" PRIu64 ",\"spans\":[", s->io, role, u->file,
                u->level, kinds[u->kind], codecs[u->kind], u->sequence, index, logical,
                len, f->encoded, f->crc, s->captured);
        for (unsigned i = 0; i < f->spans->len; i++) {
            Span p = g_array_index(f->spans, Span, i);
            fprintf(s->trace, "%s[%u,%" PRIu64 ",%u]", i ? "," : "", p.zone, p.pos, p.len);
        }
        fputs("]}\n", s->trace);
    }
    s->captured += f->encoded;
    return true;
}

static bool save_piece(SstStore *s, uint64_t pos, const unsigned char *buf, unsigned len,
                       Hint *h, bool padding)
{
    enum Kind kind = (!h || padding) ? RAW : heat(h->level);
    uint64_t file = h ? h->file : 0;
    unsigned level = h ? h->level : 255;
    bool streaming = kind != RAW && s->mode == CODESIGN;
    Unit *u = streaming ? g_hash_table_lookup(s->open, &file) : NULL;
    if (!u) {
        u = new_unit(s, file, level, kind, streaming);
        if (streaming) {
            g_hash_table_insert(s->open, &u->file, u);
        }
    }
    bool ok = u->kind == kind && u->level == level &&
              save_fragment(u, pos, buf, len, false, padding ? "padding" : (h ? "sst" : "raw"));
    if (streaming && ok) {
        Fragment *f = g_ptr_array_index(u->fragments, u->fragments->len - 1);
        if (f->encoded > h->reservation) {
            ok = false;
        } else {
            h->reservation -= f->encoded;
            s->reserved[kind] -= f->encoded;
            u->received += len;
        }
    }
    if (s->mode == HEAT_ONLY && kind != RAW && ok) {
        /* Only counters survive between independent codec frames. */
        Feedback *f = g_hash_table_lookup(s->heat_files, &file);
        if (!f) {
            f = g_new0(Feedback, 1);
            f->file = file;
            f->last_zone = UINT32_MAX;
            g_hash_table_insert(s->heat_files, &f->file, f);
        }
        Fragment *frame = g_ptr_array_index(u->fragments, 0);
        for (unsigned i = 0; i < frame->spans->len; i++) {
            Span p = g_array_index(frame->spans, Span, i);
            f->switches += f->last_zone != UINT32_MAX && f->last_zone != p.zone;
            f->last_zone = p.zone;
        }
        f->received += len;
    }
    if (!streaming) {
        unit_unref(u);
    }
    return ok;
}

static void mark_failed(SstStore *s, const char *where)
{
    s->failed = true;
    fprintf(stderr, "SSTLAB device error during %s, io=%" PRIu64 "\n", where, s->io);
    if (s->trace) {
        fprintf(s->trace, "{\"event\":\"error\",\"where\":\"%s\",\"io\":%" PRIu64 "}\n",
                where, s->io);
    }
}

bool sst_store_write(SstStore *s, uint64_t pos, const void *buf, size_t len)
{
    if (!good_range(s, pos, len)) {
        return false;
    }
    const unsigned char *src = buf;
    uint64_t end = pos + len;
    g_mutex_lock(&s->lock);
    s->io++;
    if (s->mode == BASELINE) {
        memcpy(s->ram + pos, src, len);
        if (s->trace) {
            fprintf(s->trace, "{\"event\":\"raw_write\",\"io\":%" PRIu64
                    ",\"logical\":%" PRIu64 ",\"input_bytes\":%zu,\"media_bytes\":%zu}\n",
                    s->io, pos, len, len);
        }
    } else if (!s->failed) {
        GSequenceIter *already = at_or_after(s->live, pos);
        if (!g_sequence_iter_is_end(already) && ((Mapping *)g_sequence_get(already))->range.start < end) {
            mark_failed(s, "write overlaps a live mapping");
        }
        while (pos < end && !s->failed) {
            GSequenceIter *it = at_or_after(s->hints, pos);
            Hint *h = g_sequence_iter_is_end(it) ? NULL : g_sequence_get(it);
            uint64_t stop = end;
            bool padding = false;
            if (h && pos < h->range.start) {
                stop = MIN(stop, h->range.start);
                h = NULL;
            } else if (h) {
                padding = pos >= h->valid_end;
                stop = MIN(stop, padding ? h->range.end : h->valid_end);
            }
            unsigned piece = stop - pos;
            if (!save_piece(s, pos, src, piece, h, padding)) {
                mark_failed(s, "encode or physical allocation");
                break;
            }
            if (h && (h->received += piece) == h->range.end - h->range.start) {
                g_sequence_remove(it);
            }
            pos = stop;
            src += piece;
        }
    }
    bool ok = !s->failed;
    g_mutex_unlock(&s->lock);
    return ok;
}

int sst_store_close(SstStore *s, uint64_t file)
{
    if (!sst_store_accepts_hints(s) || !file) {
        return -1;
    }
    g_mutex_lock(&s->lock);
    for (GSequenceIter *it = g_sequence_get_begin_iter(s->hints);
         !g_sequence_iter_is_end(it); it = g_sequence_iter_next(it)) {
        if (((Hint *)g_sequence_get(it))->file == file) {
            g_mutex_unlock(&s->lock);
            return -1;
        }
    }
    Unit *u = g_hash_table_lookup(s->open, &file);
    Feedback *heat_file = g_hash_table_lookup(s->heat_files, &file);
    if (heat_file) {
        g_hash_table_steal(s->heat_files, &file);
        g_hash_table_replace(s->closed, &heat_file->file, heat_file);
    }
    if (u && !s->failed) {
        if (pool_available(s, u->kind) < 64) {
            g_mutex_unlock(&s->lock);
            return 1;
        }
        if (!save_fragment(u, 0, NULL, 0, true, "trailer")) {
            mark_failed(s, "frame trailer");
        }
        Feedback *f = g_new(Feedback, 1);
        *f = (Feedback){u->file, u->received, u->last_zone, u->switches};
        g_hash_table_replace(s->closed, &f->file, f);
        free_encoder(u);
        g_hash_table_remove(s->open, &file);
    }
    if (s->trace) {
        fprintf(s->trace, "{\"event\":\"close\",\"file\":%" PRIu64 "}\n", file);
    }
    bool ok = !s->failed;
    g_mutex_unlock(&s->lock);
    return ok ? 0 : -1;
}

static void reader_clear(Reader *r)
{
    if (r->lz4) {
        LZ4F_freeDecompressionContext(r->lz4);
    }
    ZSTD_freeDCtx(r->zstd);
    if (r->plain) {
        g_byte_array_unref(r->plain);
    }
    r->lz4 = NULL;
    r->zstd = NULL;
    r->plain = NULL;
    r->unit = NULL;
    r->next = 0;
}

/* No plaintext mirror or persistent decompression cache. Rebuild from the
 * real physical spans; a sequential NVMe read reuses its temporary decoder. */
static bool decode_one(Reader *r, Unit *u, Fragment *f)
{
    SstStore *s = u->s;
    GByteArray *encoded = g_byte_array_sized_new(f->encoded);
    for (unsigned i = 0; i < f->spans->len; i++) {
        Span p = g_array_index(f->spans, Span, i);
        g_byte_array_append(encoded, s->ram + (uint64_t)p.zone * s->zone_bytes + p.pos, p.len);
    }
    g_byte_array_set_size(r->plain, f->input + 1);
    size_t produced = 0, consumed = 0;
    bool ok = true;
    if (u->kind == RAW) {
        ok = encoded->len == f->input;
        if (ok) {
            memcpy(r->plain->data, encoded->data, f->input);
            produced = f->input;
        }
    } else if (u->kind == HOT) {
        while (ok && consumed < encoded->len) {
            size_t add_in = encoded->len - consumed;
            size_t add_out = r->plain->len - produced;
            size_t ret = LZ4F_decompress(r->lz4, r->plain->data + produced, &add_out,
                                         encoded->data + consumed, &add_in, NULL);
            ok = !LZ4F_isError(ret) && (add_in || add_out);
            consumed += add_in;
            produced += add_out;
        }
    } else {
        ZSTD_inBuffer in = {encoded->data, encoded->len, 0};
        ZSTD_outBuffer dest = {r->plain->data, r->plain->len, 0};
        while (ok && in.pos < in.size) {
            size_t before_in = in.pos, before_out = dest.pos;
            size_t ret = ZSTD_decompressStream(r->zstd, &dest, &in);
            ok = !ZSTD_isError(ret) && (in.pos != before_in || dest.pos != before_out);
        }
        produced = dest.pos;
    }
    g_byte_array_unref(encoded);
    r->decoded += u->kind != RAW;
    return ok && produced == f->input && crc32(0, r->plain->data, produced) == f->crc;
}

static bool read_piece(Reader *r, Mapping *m, uint64_t pos, unsigned char *out, size_t len)
{
    Unit *u = m->unit;
    if (r->unit != u || m->index + 1 < r->next) {
        reader_clear(r);
        r->unit = u;
        r->plain = g_byte_array_new();
        if (u->kind == HOT && LZ4F_isError(LZ4F_createDecompressionContext(&r->lz4, LZ4F_VERSION))) {
            return false;
        }
        if (u->kind >= WARM && !(r->zstd = ZSTD_createDCtx())) {
            return false;
        }
    }
    while (r->next <= m->index) {
        if (!decode_one(r, u, g_ptr_array_index(u->fragments, r->next++))) {
            return false;
        }
    }
    memcpy(out, r->plain->data + (pos - m->range.start), len);
    return true;
}

bool sst_store_read(SstStore *s, uint64_t pos, void *buf, size_t len)
{
    if (!good_range(s, pos, len)) {
        return false;
    }
    const uint64_t start = pos, end = pos + len;
    unsigned char *dest = buf;
    Reader r = {0};
    g_mutex_lock(&s->lock);
    s->io++;
    if (s->mode == BASELINE) {
        memcpy(dest, s->ram + pos, len);
    } else {
        while (pos < end && !s->failed) {
            GSequenceIter *it = at_or_after(s->live, pos);
            Mapping *m = g_sequence_iter_is_end(it) ? NULL : g_sequence_get(it);
            size_t n;
            if (!m || m->range.start > pos) {
                n = (m ? MIN(end, m->range.start) : end) - pos;
                memset(dest, 0, n);
            } else {
                n = MIN(end, m->range.end) - pos;
                if (!read_piece(&r, m, pos, dest, n)) {
                    mark_failed(s, "physical read, decode or CRC");
                    break;
                }
            }
            dest += n;
            pos += n;
        }
    }
    bool ok = !s->failed;
    if (s->trace && ok) {
        fprintf(s->trace, "{\"event\":\"read\",\"io\":%" PRIu64 ",\"logical\":%" PRIu64
                ",\"bytes\":%zu,\"decoded_fragments\":%" PRIu64 "}\n", s->io, start, len, r.decoded);
    }
    reader_clear(&r);
    g_mutex_unlock(&s->lock);
    return ok;
}

void sst_store_reset(SstStore *s, uint64_t pos, uint64_t len)
{
    if (!s || !good_range(s, pos, len)) {
        return;
    }
    g_mutex_lock(&s->lock);
    if (s->mode != BASELINE) {
        GSequence *ranges[] = {s->live, s->hints};
        for (unsigned i = 0; i < G_N_ELEMENTS(ranges); i++) {
            GSequenceIter *first = at_or_after(ranges[i], pos);
            GSequenceIter *last = at_or_after(ranges[i], pos + len);
            g_sequence_remove_range(first, last);
        }
    }
    if (s->trace) {
        fprintf(s->trace, "{\"event\":\"reset\",\"logical\":%" PRIu64
                ",\"bytes\":%" PRIu64 "}\n", pos, len);
    }
    g_mutex_unlock(&s->lock);
}
