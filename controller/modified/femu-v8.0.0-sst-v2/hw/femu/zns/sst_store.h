#ifndef SSTLAB_STORE_H
#define SSTLAB_STORE_H

#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>

typedef struct SstStore SstStore;

/* RAM is the sole namespace data store. The caller owns it and its lifetime. */
SstStore *sst_store_new(const char *mode, void *ram, uint64_t bytes,
                        uint64_t logical_zone);
void sst_store_free(SstStore *s);
/* Zero = accepted, one = more host-granted capacity needed, negative = error. */
int sst_store_hint(SstStore *s, uint64_t offset, uint32_t allocated,
                   uint32_t valid, uint64_t file, unsigned level);
int sst_store_close(SstStore *s, uint64_t file);
bool sst_store_query(SstStore *s, unsigned level, unsigned selector,
                     uint32_t zone, uint32_t *result);
int sst_store_grant(SstStore *s, unsigned level, uint32_t zone);
bool sst_store_feedback(SstStore *s, uint64_t file, unsigned selector,
                        uint32_t *result);
bool sst_store_accepts_hints(SstStore *s);
bool sst_store_write(SstStore *s, uint64_t offset, const void *buf, size_t len);
bool sst_store_read(SstStore *s, uint64_t offset, void *buf, size_t len);
void sst_store_reset(SstStore *s, uint64_t offset, uint64_t len);
#endif
