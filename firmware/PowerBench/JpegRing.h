#pragma once

#include <stddef.h>
#include <stdint.h>
#include <string.h>

class JpegRing {
 public:
  JpegRing()
      : memory_(0),
        capacity_(0),
        head_(0),
        tail_(0),
        used_(0),
        count_(0),
        lastSeq_(0) {}

  void init(uint8_t *memory, size_t capacity) {
    if (memory == 0 || capacity < kHeaderSize) {
      memory_ = 0;
      capacity_ = 0;
    } else {
      memory_ = memory;
      capacity_ = capacity;
    }
    head_ = 0;
    tail_ = 0;
    used_ = 0;
    count_ = 0;
    lastSeq_ = 0;
  }

  bool push(uint32_t seq, const uint8_t *data, size_t len) {
    if (memory_ == 0 || capacity_ < kHeaderSize) return false;
    if (seq == 0 || seq <= lastSeq_) return false;
    if (len > 0 && data == 0) return false;
#if SIZE_MAX > UINT32_MAX
    if (len > UINT32_MAX) return false;
#endif
    if (len > capacity_ - kHeaderSize) return false;

    const size_t recordSize = kHeaderSize + len;
    while (capacity_ - used_ < recordSize) {
      if (count_ == 0) return false;
      uint32_t oldSeq = 0;
      uint32_t oldLen = 0;
      readHeader(head_, oldSeq, oldLen);
      if (oldLen > capacity_ - kHeaderSize) return false;
      const size_t oldSize = kHeaderSize + static_cast<size_t>(oldLen);
      head_ = advance(head_, oldSize);
      used_ -= oldSize;
      --count_;
    }

    writeHeader(tail_, seq, static_cast<uint32_t>(len));
    if (len > 0) writeBytes(advance(tail_, kHeaderSize), data, len);
    tail_ = advance(tail_, recordSize);
    used_ += recordSize;
    ++count_;
    lastSeq_ = seq;
    return true;
  }

  bool read(uint32_t seq, uint8_t *dst, size_t capacity, size_t &len) const {
    len = 0;
    if (memory_ == 0 || seq == 0) return false;

    size_t offset = head_;
    for (uint32_t index = 0; index < count_; ++index) {
      uint32_t frameSeq = 0;
      uint32_t frameLen = 0;
      readHeader(offset, frameSeq, frameLen);
      if (frameLen > capacity_ - kHeaderSize) return false;
      if (frameSeq == seq) {
        if (frameLen > capacity) return false;
        if (frameLen > 0 && dst == 0) return false;
        if (frameLen > 0) readBytes(advance(offset, kHeaderSize), dst, frameLen);
        len = frameLen;
        return true;
      }
      offset = advance(offset, kHeaderSize + static_cast<size_t>(frameLen));
    }
    return false;
  }

  uint32_t count() const { return count_; }

  uint32_t oldest() const {
    if (memory_ == 0 || count_ == 0) return 0;
    uint32_t seq = 0;
    uint32_t len = 0;
    readHeader(head_, seq, len);
    return seq;
  }

  size_t used() const { return used_; }

 private:
  static const size_t kHeaderSize = 8;

  size_t advance(size_t offset, size_t amount) const {
    const size_t first = capacity_ - offset;
    return amount < first ? offset + amount : amount - first;
  }

  void writeBytes(size_t offset, const uint8_t *src, size_t count) {
    const size_t first = capacity_ - offset;
    const size_t headCount = count < first ? count : first;
    memcpy(memory_ + offset, src, headCount);
    if (count > headCount) memcpy(memory_, src + headCount, count - headCount);
  }

  void readBytes(size_t offset, uint8_t *dst, size_t count) const {
    const size_t first = capacity_ - offset;
    const size_t headCount = count < first ? count : first;
    memcpy(dst, memory_ + offset, headCount);
    if (count > headCount) memcpy(dst + headCount, memory_, count - headCount);
  }

  void writeHeader(size_t offset, uint32_t seq, uint32_t len) {
    uint8_t header[kHeaderSize];
    encode32(header, seq);
    encode32(header + 4, len);
    writeBytes(offset, header, kHeaderSize);
  }

  void readHeader(size_t offset, uint32_t &seq, uint32_t &len) const {
    uint8_t header[kHeaderSize];
    readBytes(offset, header, kHeaderSize);
    seq = decode32(header);
    len = decode32(header + 4);
  }

  static void encode32(uint8_t *dst, uint32_t value) {
    dst[0] = static_cast<uint8_t>(value);
    dst[1] = static_cast<uint8_t>(value >> 8);
    dst[2] = static_cast<uint8_t>(value >> 16);
    dst[3] = static_cast<uint8_t>(value >> 24);
  }

  static uint32_t decode32(const uint8_t *src) {
    return static_cast<uint32_t>(src[0]) |
           (static_cast<uint32_t>(src[1]) << 8) |
           (static_cast<uint32_t>(src[2]) << 16) |
           (static_cast<uint32_t>(src[3]) << 24);
  }

  uint8_t *memory_;
  size_t capacity_;
  size_t head_;
  size_t tail_;
  size_t used_;
  uint32_t count_;
  uint32_t lastSeq_;
};
