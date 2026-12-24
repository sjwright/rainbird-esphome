#pragma once

#include <cstddef>
#include <cstdint>

#include "sip_commands.h"
#include "sip_frame.h"

namespace esphome::rainbird {

// The transport (PLAN 6.3), without ESPHome: one request in flight, a priority
// queue, timeouts from the end of the first copy, retries, reply matching and
// duplicate-reply counting. The hub passes the time in and sends whatever
// next_transmission() returns, so all of this runs in host tests.

// STOP is for the stop command alone: it goes ahead of everything and has a queue slot of its own.
enum class Priority : uint8_t { STOP = 0, USER, FOLLOW_UP, POLL };

struct LinkTiming {
  uint32_t timeout_ms{400};  // after the end of the first copy (SPEC 2.3: reply ~30 ms later)
  uint8_t retries{2};        // extra sends after a timeout, for Delivery::NORMAL. A NAK is not retried.
  uint32_t gap_ms{20};       // quiet time between transactions
  bool repeat_short{true};   // send 2-byte requests twice, back to back, as the LNK2 does
};

// How one request goes out.
enum class Delivery : uint8_t {
  // Retried after a timeout. A 2-byte request goes as two back-to-back copies, as the LNK2 sends it.
  NORMAL,
  // The same copies, never retried. send_raw: the bytes go out as the LNK2 would send them, once.
  NO_RETRY,
  // One copy, never retried. Commands (stop aside) and page writes: the controller may act on every copy it
  // hears, and a lost reply does not mean it did nothing.
  ONCE,
};

// Frames to send now, both copies already concatenated with no gap.
struct Transmission {
  ByteBuf payload{};  // the request, unescaped, for logging
  uint8_t bytes[2 * MAX_FRAME_BYTES]{};
  size_t size{0};
  uint32_t first_copy_ms{0};  // air time of the first copy
  uint32_t total_ms{0};       // air time of everything in bytes
};

enum class Outcome : uint8_t { REPLY, NAK, FAILED };

struct Completion {
  uint32_t tag{0};
  Outcome outcome{Outcome::FAILED};
  uint8_t opcode{0};
  Reply reply{};            // set for REPLY and NAK
  uint32_t response_ms{0};  // end of the first copy to the reply
  uint8_t attempts{0};
};

// Air time at 2400 bit/s, rounded up to whole milliseconds.
uint32_t frame_air_ms(size_t bytes);

class LinkCore {
 public:
  static constexpr size_t QUEUE_CAP = 32;  // and one more that only Priority::STOP can take
  static constexpr size_t DONE_CAP = 4;

  explicit LinkCore(const LinkTiming &timing = LinkTiming{});

  // False when the queue is full or the request is empty or too long.
  bool enqueue(const ByteBuf &request, Priority priority, uint32_t tag, Delivery delivery = Delivery::NORMAL);
  // Times out the request in flight. Call before next_transmission().
  void tick(uint32_t now_ms);
  // True when out holds frames to send now.
  bool next_transmission(uint32_t now_ms, Transmission *out);
  // Every valid frame from the controller's receiver. True if it answered the request in flight.
  bool on_frame(const uint8_t *payload, size_t size, uint32_t now_ms);
  // The same, with the reply already parsed, so it is parsed once. Null: it did not parse.
  bool on_frame(const uint8_t *payload, size_t size, const Reply *parsed, uint32_t now_ms);
  bool pop_completion(Completion *out);

  bool in_flight() const { return this->busy_; }
  bool in_flight(uint32_t tag) const { return this->busy_ && this->current_.tag == tag; }
  size_t queued() const { return this->count_; }
  size_t queued(Priority priority) const;
  // Drops every queued request of this priority. The one in flight still completes.
  void drop_queued(Priority priority);
  // Cancel unsent requests with this tag. No completion is produced; the caller owns the cancellation.
  size_t cancel_queued(uint32_t tag);
  // Cancels every unsent request `match(request, tag)` accepts, in the same way.
  template<typename Match> size_t cancel_queued_if(Match match) {
    size_t kept = 0;
    for (size_t i = 0; i < this->count_; i++) {
      if (!match(this->queue_[i].request, this->queue_[i].tag)) {
        this->queue_[kept++] = this->queue_[i];
      }
    }
    size_t cancelled = this->count_ - kept;
    this->count_ = kept;
    return cancelled;
  }
  // Nothing queued, nothing in flight, nothing waiting to be collected.
  bool idle() const { return !this->busy_ && this->count_ == 0 && this->done_count_ == 0; }

  uint32_t link_errors() const { return this->link_errors_; }
  uint32_t replies() const { return this->replies_; }        // answers matched to a request
  uint32_t duplicates() const { return this->duplicates_; }  // a second answer to the same request
  uint32_t unexpected() const { return this->unexpected_; }  // answers to nothing in flight
  uint8_t consecutive_failures() const { return this->consecutive_failures_; }

 private:
  struct Pending {
    ByteBuf request{};
    Priority priority{Priority::POLL};
    uint32_t tag{0};
    uint8_t attempts{0};
    Delivery delivery{Delivery::NORMAL};
  };

  static size_t capacity_(Priority priority) { return priority == Priority::STOP ? QUEUE_CAP + 1 : QUEUE_CAP; }
  bool take_next_(Pending *out);
  bool push_front_(const Pending &pending);
  void complete_(const Completion &completion);
  void fail_(const Pending &pending);

  LinkTiming timing_;
  Pending queue_[QUEUE_CAP + 1]{};
  size_t count_{0};
  Completion done_[DONE_CAP]{};
  size_t done_count_{0};

  Pending current_{};
  bool busy_{false};
  // Every wait is "elapsed since a start time >= a delay", in unsigned arithmetic.
  // That stays right across the 49-day millis() wrap and after any idle spell.
  uint32_t sent_at_{0};
  uint32_t first_copy_ms_{0};
  uint32_t total_ms_{0};
  uint32_t ready_from_{0};
  uint32_t ready_delay_{0};

  uint8_t last_reply_[MAX_PAYLOAD]{};
  size_t last_reply_size_{0};
  uint32_t last_reply_at_{0};

  uint32_t link_errors_{0};
  uint32_t replies_{0};
  uint32_t duplicates_{0};
  uint32_t unexpected_{0};
  uint8_t consecutive_failures_{0};
};

}  // namespace esphome::rainbird
