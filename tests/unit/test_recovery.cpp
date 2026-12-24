// A stop that has to get through, and a controller that is not the one the session identified:
// restarted, replaced, or gone in the middle of startup.
#include "doctest.h"

#include "fake_controller.h"
#include "model_esp_tm2.h"
#include "session.h"

#include <algorithm>
#include <map>
#include <string>
#include <vector>

using namespace esphome::rainbird;

namespace {

using Requests = std::vector<std::string>;

SessionConfig config_with(std::initializer_list<Field> fields) {
  SessionConfig config;
  for (Field field : fields) {
    config.used.add(field);
  }
  return config;
}

Control command(ControlOp op, uint8_t zone = 0, uint16_t value = 0) {
  Control control;
  control.op = op;
  control.zone = zone;
  control.value = value;
  return control;
}

size_t count(const FakeController &fake, const std::string &request) {
  return std::count(fake.requests.begin(), fake.requests.end(), request);
}

std::vector<SessionEvent> events_of(Session &session, SessionEventKind kind) {
  std::vector<SessionEvent> found;
  SessionEvent event;
  while (session.take_event(&event)) {
    if (event.kind == kind) {
      found.push_back(event);
    }
  }
  return found;
}

// A session past startup against the scripted controller, where zone 1 is running.
struct Live {
  EspTm2Model model;
  Session session;
  FakeController fake = FakeController::upgraded_tm2();
  FakeController silent;
  uint32_t now{0};

  explicit Live(const SessionConfig &config) : session(model, config) {
    this->fake.replies["40"] = "01 40";
    this->session.start(0);
    this->run(10000);
    REQUIRE(this->session.stage() == SessionStage::RUNNING);
    this->fake.requests.clear();
    events_of(this->session, SessionEventKind::STAGE);
  }
  void run(uint32_t ms) { this->now = run_session(this->session, this->fake, this->now, ms); }
  void poll() {
    this->session.poll(this->now);
    this->run(10000);
  }
  void lose_link() {
    for (int i = 0; i < 4 && this->session.link().connected; i++) {
      this->session.poll(this->now);
      this->now = run_session(this->session, this->silent, this->now, 10000);
    }
    REQUIRE_FALSE(this->session.link().connected);
    this->silent.requests.clear();
  }
  ControlResult control(const Control &control) { return this->session.control(control, this->now); }
};

// Refuses everything as unsupported until the handshake is done, as SPEC 5.0 records.
struct LockedController {
  FakeController script = FakeController::upgraded_tm2();
  Requests requests;
  bool open{false};
  bool answers_handshake{true};
  std::map<uint8_t, int> lose;  // how many requests of an opcode to leave unanswered

  std::string reply(const std::vector<uint8_t> &request) {
    char text[64];
    auto lost = this->lose.find(request[0]);
    if (lost != this->lose.end() && lost->second > 0) {
      lost->second--;
      return "";
    }
    if (request[0] == 0x06 && this->answers_handshake) {
      uint32_t challenge = 0;
      for (size_t i = 1; i <= 4; i++) {
        challenge = (challenge << 8) | request[i];
      }
      uint32_t answer = handshake_answer(challenge);
      std::snprintf(text, sizeof(text), "86 %02X %02X %02X %02X 12 34 56 78", (answer >> 24) & 0xFFu,
                    (answer >> 16) & 0xFFu, (answer >> 8) & 0xFFu, answer & 0xFFu);
      return text;
    }
    if (request[0] == 0x07 && this->answers_handshake) {
      this->open = true;
      return "87";
    }
    if (!this->open) {
      std::snprintf(text, sizeof(text), "00 %02X 01", static_cast<unsigned>(request[0]));
      return text;
    }
    auto it = this->script.replies.find(to_hex(request.data(), request.size()));
    return it == this->script.replies.end() ? "" : it->second;
  }
};

uint32_t run_locked(Session &session, LockedController &controller, uint32_t now, uint32_t ms, uint32_t poll_every) {
  uint32_t end = now + ms;
  uint32_t next_poll = now + poll_every;
  while (now < end) {
    if (now >= next_poll) {
      session.poll(now);
      next_poll = now + poll_every;
    }
    session.tick(now);
    Transmission tx;
    if (session.next_transmission(now, &tx)) {
      std::vector<uint8_t> request = first_payload(tx);
      controller.requests.push_back(to_hex(request.data(), request.size()));
      std::string reply = controller.reply(request);
      if (!reply.empty()) {
        now += tx.first_copy_ms + 30;
        std::vector<uint8_t> bytes = from_hex(reply.c_str());
        session.on_frame(bytes.data(), bytes.size(), now);
      }
      continue;
    }
    now += 5;
  }
  return now;
}

size_t handshakes(const LockedController &controller) {
  return std::count_if(controller.requests.begin(), controller.requests.end(),
                       [](const std::string &request) { return request.rfind("06 ", 0) == 0; });
}

// Whether the last stop on the wire came after the controller's session was opened again.
bool stopped_in_new_session(const LockedController &controller) {
  size_t opened = 0;
  size_t stopped = 0;
  for (size_t i = 0; i < controller.requests.size(); i++) {
    if (controller.requests[i].rfind("07 ", 0) == 0) {
      opened = i + 1;
    } else if (controller.requests[i] == "40") {
      stopped = i + 1;
    }
  }
  return opened > 0 && stopped > opened;
}

struct LockedLive {
  EspTm2Model model;
  Session session;
  LockedController controller;
  uint32_t now{0};

  static SessionConfig config() {
    SessionConfig config = config_with({Field::ZONES_RUNNING, Field::ACTIVE_ZONE});
    config.handshake = true;
    return config;
  }
  explicit LockedLive(const SessionConfig &with = config()) : session(model, with) {
    this->controller.script.replies["40"] = "01 40";
    this->session.start(0);
    this->run(10000);
    REQUIRE(this->session.stage() == SessionStage::RUNNING);
    REQUIRE(this->session.writes_permitted());
    this->controller.requests.clear();
    events_of(this->session, SessionEventKind::STAGE);
  }
  void run(uint32_t ms) { this->now = run_locked(this->session, this->controller, this->now, ms, 15000); }
};

}  // namespace

TEST_CASE("a stop overtakes unsent starts and cancels them, whatever they are") {
  SessionConfig config = config_with({Field::ZONES_RUNNING, Field::QUEUE});
  config.experimental = true;
  Live live(config);
  REQUIRE(live.control(command(ControlOp::SET_RAIN_DELAY, 0, 2)) == ControlResult::QUEUED);
  REQUIRE(live.control(command(ControlOp::RUN_ZONE, 2, 5)) == ControlResult::QUEUED);
  REQUIRE(live.control(command(ControlOp::QUEUE_ZONE, 3, 5)) == ControlResult::QUEUED);
  REQUIRE(live.control(command(ControlOp::RUN_PROGRAM)) == ControlResult::QUEUED);
  REQUIRE(live.control(command(ControlOp::TEST_ZONES, 0, 1)) == ControlResult::QUEUED);
  REQUIRE(live.control(command(ControlOp::ADVANCE)) == ControlResult::QUEUED);
  const uint8_t raw[] = {0x39, 0x00, 0x04, 0x05};
  REQUIRE(live.session.send_raw(raw, sizeof(raw), live.now) == ControlResult::QUEUED);
  REQUIRE(live.control(command(ControlOp::STOP)) == ControlResult::QUEUED);
  live.fake.replies["37 00 02"] = "01 37";
  live.run(5000);
  REQUIRE(live.fake.requests.size() >= 2);
  // Commands that do not water are kept.
  CHECK(live.fake.requests[0] == "40");
  CHECK(live.fake.requests[1] == "37 00 02");
  for (const std::string &request : live.fake.requests) {
    CHECK((request[0] != '4' || request[1] == '0' || request[1] == 'C'));
    CHECK(request.rfind("38", 0) != 0);
    CHECK(request.rfind("39", 0) != 0);
    CHECK(request.rfind("3A", 0) != 0);
  }
}

TEST_CASE("a start asked for after a stop still runs, after it") {
  Live live(config_with({Field::ZONES_RUNNING}));
  live.fake.replies["39 00 02 05"] = "01 39";
  REQUIRE(live.control(command(ControlOp::STOP)) == ControlResult::QUEUED);
  REQUIRE(live.control(command(ControlOp::RUN_ZONE, 2, 5)) == ControlResult::QUEUED);
  live.run(5000);
  REQUIRE(live.fake.requests.size() >= 2);
  CHECK(live.fake.requests[0] == "40");
  CHECK(live.fake.requests[1] == "39 00 02 05");
}

TEST_CASE("a lost stop is sent again, before a start that came after it") {
  Live live(config_with({Field::ZONES_RUNNING}));
  REQUIRE(live.control(command(ControlOp::STOP)) == ControlResult::QUEUED);
  REQUIRE(live.control(command(ControlOp::RUN_ZONE, 2, 5)) == ControlResult::QUEUED);
  live.now = run_session(live.session, live.silent, live.now, 200);
  CHECK(live.silent.requests == Requests{"40"});
  live.run(5000);
  REQUIRE(live.fake.requests.size() >= 2);
  CHECK(live.fake.requests[0] == "40");
  CHECK(live.fake.requests[1] == "39 00 02 05");
}

TEST_CASE("a stop fits in a full queue, once") {
  SessionConfig config = config_with({Field::ZONES_RUNNING});
  config.experimental = true;
  Live live(config);
  const uint8_t raw[] = {0x02};
  while (live.session.send_raw(raw, sizeof(raw), live.now) == ControlResult::QUEUED) {
  }
  CHECK(live.control(command(ControlOp::STOP)) == ControlResult::QUEUED);
  CHECK(live.control(command(ControlOp::STOP)) == ControlResult::QUEUED);
  CHECK(live.control(command(ControlOp::SET_RAIN_DELAY, 0, 1)) == ControlResult::REFUSED_BUSY);
  live.run(1000);
  CHECK(live.fake.requests[0] == "40");
  CHECK(count(live.fake, "40") == 1);
}

TEST_CASE("a stop survives the link going down, and the commands that do not are reported") {
  Live live(config_with({Field::ZONES_RUNNING}));
  // Two failures already, so the next one takes the link down.
  for (int i = 0; i < 2; i++) {
    live.session.poll(live.now);
    live.now = run_session(live.session, live.silent, live.now, 5000);
  }
  REQUIRE(live.session.link().connected);
  live.silent.requests.clear();
  REQUIRE(live.control(command(ControlOp::RUN_ZONE, 2, 5)) == ControlResult::QUEUED);
  live.now += 50;  // past the gap, so the start goes out before the stop is asked for
  Transmission tx;
  REQUIRE(live.session.next_transmission(live.now, &tx));
  REQUIRE(live.control(command(ControlOp::STOP)) == ControlResult::QUEUED);
  REQUIRE(live.control(command(ControlOp::SET_RAIN_DELAY, 0, 1)) == ControlResult::QUEUED);
  live.now = run_session(live.session, live.silent, live.now, 5000);
  CHECK_FALSE(live.session.link().connected);
  CHECK(live.silent.requests == Requests{"40", "40", "40"});
  std::vector<SessionEvent> dropped = events_of(live.session, SessionEventKind::DROPPED);
  REQUIRE(dropped.size() == 1);
  CHECK(dropped[0].opcode == 0x37);
}

TEST_CASE("every command a lost link drops is reported, and so is the link") {
  Live live(config_with({Field::ZONES_RUNNING}));
  size_t queued = 0;
  while (live.control(command(ControlOp::SET_RAIN_DELAY, 0, 1)) == ControlResult::QUEUED) {
    queued++;
  }
  REQUIRE(queued == LinkCore::QUEUE_CAP);
  size_t dropped = 0;
  bool down = false;
  // One pass at a time, as the hub does it, so the overflow this checks for could happen.
  for (int i = 0; i < 400 && !down; i++) {
    live.now = run_session(live.session, live.silent, live.now, 5);
    SessionEvent event;
    while (live.session.take_event(&event)) {
      dropped += event.kind == SessionEventKind::DROPPED ? 1 : 0;
      down |= event.kind == SessionEventKind::LINK_DOWN;
    }
  }
  CHECK(down);
  CHECK(dropped == queued - 3);
}

TEST_CASE("with the link down a stop is still tried, and turning off a zone that shows on is a stop") {
  Live live(config_with({Field::ZONES_RUNNING}));
  live.lose_link();
  CHECK(live.control(command(ControlOp::RUN_ZONE, 1, 5)) == ControlResult::REFUSED_LINK_DOWN);
  CHECK(live.control(command(ControlOp::VALVE_OFF, 2)) == ControlResult::REFUSED_LINK_DOWN);
  REQUIRE(live.silent.requests.empty());

  REQUIRE(live.control(command(ControlOp::STOP)) == ControlResult::QUEUED);
  live.now = run_session(live.session, live.silent, live.now, 5000);
  CHECK(live.silent.requests == Requests{"40", "40", "40"});
  CHECK(events_of(live.session, SessionEventKind::NO_REPLY).size() == 1);

  live.silent.requests.clear();
  REQUIRE(live.control(command(ControlOp::VALVE_OFF, 1)) == ControlResult::QUEUED);
  live.now = run_session(live.session, live.silent, live.now, 5000);
  CHECK(live.silent.requests == Requests{"40", "40", "40"});

  // Still so after the session has been given up on and is waiting to identify again.
  live.now += 300000;
  live.session.poll(live.now);
  live.now = run_session(live.session, live.silent, live.now, 5000);
  REQUIRE(live.session.stage() == SessionStage::IDLE);
  live.silent.requests.clear();
  REQUIRE(live.control(command(ControlOp::VALVE_OFF, 1)) == ControlResult::QUEUED);
  live.now = run_session(live.session, live.silent, live.now, 5000);
  CHECK(live.silent.requests == Requests{"40", "40", "40"});
}

TEST_CASE("a stop is refused until a controller that takes commands has been identified") {
  EspTm2Model model;
  Session fresh(model, config_with({Field::ZONES_RUNNING}));
  CHECK(fresh.control(command(ControlOp::STOP), 0) == ControlResult::REFUSED_NOT_READY);
  FakeController fake = FakeController::upgraded_tm2();
  fake.replies["02"] = "82 00 06 09 0C";
  fresh.start(0);
  uint32_t now = run_session(fresh, fake, 0, 10000);
  CHECK(fresh.control(command(ControlOp::STOP), now) == ControlResult::REFUSED_NOT_READY);
}

TEST_CASE("a controller that restarts is given a new handshake, and nothing stale is shown meanwhile") {
  LockedLive live;
  REQUIRE(live.session.state().running[0] == true);
  live.controller.open = false;
  live.controller.script.replies["3F 00"] = "BF 00 00 00 00 00";
  live.run(40000);
  CHECK(handshakes(live.controller) == 1);
  CHECK(live.session.stage() == SessionStage::RUNNING);
  CHECK(live.session.writes_permitted());
  CHECK(live.session.capabilities().has(Capability::QUEUE_RUN));
  CHECK(live.session.state().running[0] == false);
  std::vector<SessionEventKind> links;
  SessionEvent event;
  while (live.session.take_event(&event)) {
    if (event.kind == SessionEventKind::LINK_UP || event.kind == SessionEventKind::LINK_DOWN) {
      links.push_back(event.kind);
    }
  }
  // Down first: that is what makes the hub show its entities as unknown.
  CHECK(links == std::vector<SessionEventKind>{SessionEventKind::LINK_DOWN, SessionEventKind::LINK_UP});
}

TEST_CASE("a controller that restarts while the link is down is given a new handshake as well") {
  LockedLive live;
  FakeController silent;
  for (int i = 0; i < 4 && live.session.link().connected; i++) {
    live.session.poll(live.now);
    live.now = run_session(live.session, silent, live.now, 10000);
  }
  REQUIRE_FALSE(live.session.link().connected);
  live.controller.open = false;
  live.run(20000);
  CHECK(handshakes(live.controller) == 1);
  CHECK(live.session.link().connected);
  CHECK(live.session.writes_permitted());
  CHECK(live.session.state().running[0] == true);
}

TEST_CASE("a stop the lost session refused is sent again once there is a new one") {
  LockedLive live;
  live.controller.open = false;
  REQUIRE(live.session.control(command(ControlOp::STOP), live.now) == ControlResult::QUEUED);
  live.run(5000);
  CHECK(std::count(live.controller.requests.begin(), live.controller.requests.end(), "40") == 2);
  auto second = std::find(live.controller.requests.begin() + 1, live.controller.requests.end(), "40");
  auto identified = std::find_if(live.controller.requests.begin(), live.controller.requests.end(),
                                 [](const std::string &request) { return request.rfind("07 ", 0) == 0; });
  CHECK(identified < second);
}

TEST_CASE("a stop asked for during the handshake waits for it") {
  LockedLive live;
  live.controller.open = false;
  live.session.poll(live.now);
  for (int i = 0; i < 400 && live.session.stage() != SessionStage::HANDSHAKE; i++) {
    live.now = run_locked(live.session, live.controller, live.now, 5, 1000000);
  }
  REQUIRE(live.session.stage() == SessionStage::HANDSHAKE);
  live.controller.requests.clear();
  REQUIRE(live.session.control(command(ControlOp::STOP), live.now) == ControlResult::QUEUED);
  live.run(5000);
  CHECK(std::count(live.controller.requests.begin(), live.controller.requests.end(), "40") == 1);
  auto stop = std::find(live.controller.requests.begin(), live.controller.requests.end(), "40");
  CHECK(std::find(live.controller.requests.begin(), stop, "02") != stop);
}

TEST_CASE("a controller that never lets the session back in is tried once a poll, not in a loop") {
  LockedLive live;
  live.controller.open = false;
  live.controller.answers_handshake = false;
  live.run(150000);
  // 06 and 02 each time, both refused.
  CHECK(handshakes(live.controller) >= 9);
  CHECK(handshakes(live.controller) <= 11);
  CHECK(live.controller.requests.size() <= 30);
  CHECK_FALSE(live.session.state().running[0].has_value());
  // It answers every request, but with nothing to show: that is not connected.
  CHECK_FALSE(live.session.link().connected);
  CHECK(events_of(live.session, SessionEventKind::LINK_UP).empty());
}

TEST_CASE("a refused stop is kept through a handshake that fails") {
  LockedLive live;
  live.controller.open = false;
  live.controller.lose[0x06] = 3;
  REQUIRE(live.session.control(command(ControlOp::STOP), live.now) == ControlResult::QUEUED);
  live.run(40000);
  CHECK(live.session.stage() == SessionStage::RUNNING);
  CHECK(stopped_in_new_session(live.controller));
}

TEST_CASE("one lost frame does not end the handshake after a lost session") {
  LockedLive live;
  live.controller.open = false;
  live.controller.lose[0x06] = 1;
  REQUIRE(live.session.control(command(ControlOp::STOP), live.now) == ControlResult::QUEUED);
  live.run(5000);
  CHECK(live.session.stage() == SessionStage::RUNNING);
  CHECK(stopped_in_new_session(live.controller));
}

TEST_CASE("a stop refused by a second lost session, soon after the first, is kept as well") {
  LockedLive live;
  live.controller.open = false;
  REQUIRE(live.session.control(command(ControlOp::STOP), live.now) == ControlResult::QUEUED);
  live.run(5000);
  REQUIRE(live.session.stage() == SessionStage::RUNNING);
  live.controller.open = false;
  live.controller.requests.clear();
  REQUIRE(live.session.control(command(ControlOp::STOP), live.now) == ControlResult::QUEUED);
  live.run(3000);
  // Not at once a second time, but polled fast until it is through.
  CHECK(live.session.stage() == SessionStage::IDLE);
  CHECK(live.session.desired_interval(live.now) == 3000);
  live.run(20000);
  CHECK(stopped_in_new_session(live.controller));
  CHECK(live.session.desired_interval(live.now) == 3000);  // zone 1 is running
}

TEST_CASE("a stop asked for between two attempts to identify a locked controller gets through") {
  LockedLive live;
  live.controller.open = false;
  live.controller.answers_handshake = false;
  live.run(40000);
  REQUIRE(live.session.stage() == SessionStage::IDLE);
  live.controller.answers_handshake = true;
  live.controller.requests.clear();
  REQUIRE(live.session.control(command(ControlOp::STOP), live.now) == ControlResult::QUEUED);
  live.now = run_locked(live.session, live.controller, live.now, 5000, 1000000);
  // The refusal shows that it answers, so there is no wait for the next poll.
  CHECK(live.session.stage() == SessionStage::RUNNING);
  CHECK(stopped_in_new_session(live.controller));
}

TEST_CASE("a stop queued when the hub starts over goes after the new handshake") {
  LockedLive live;
  FakeController silent;
  for (int i = 0; i < 4 && live.session.link().connected; i++) {
    live.session.poll(live.now);
    live.now = run_session(live.session, silent, live.now, 10000);
  }
  REQUIRE_FALSE(live.session.link().connected);
  live.controller.open = false;
  live.now += 300000;
  REQUIRE(live.session.control(command(ControlOp::STOP), live.now) == ControlResult::QUEUED);
  live.session.poll(live.now);
  live.run(5000);
  CHECK(std::count(live.controller.requests.begin(), live.controller.requests.end(), "40") == 1);
  CHECK(stopped_in_new_session(live.controller));
}

TEST_CASE("a stop no session will take is given up on and reported, not sent much later") {
  LockedLive live;
  live.controller.open = false;
  live.controller.answers_handshake = false;
  REQUIRE(live.session.control(command(ControlOp::STOP), live.now) == ControlResult::QUEUED);
  live.run(150000);
  std::vector<SessionEvent> dropped = events_of(live.session, SessionEventKind::DROPPED);
  REQUIRE(dropped.size() == 1);
  CHECK(dropped[0].opcode == 0x40);
  live.controller.answers_handshake = true;
  live.controller.requests.clear();
  live.run(40000);
  REQUIRE(live.session.stage() == SessionStage::RUNNING);
  CHECK(std::count(live.controller.requests.begin(), live.controller.requests.end(), "40") == 0);
}

TEST_CASE("a stop a working session refused is not sent to a later one") {
  LockedLive live;
  live.controller.script.replies["40"] = "00 40 01";
  live.controller.lose[0x02] = 3;
  REQUIRE(live.session.control(command(ControlOp::STOP), live.now) == ControlResult::QUEUED);
  live.run(20000);
  live.controller.script.replies["40"] = "01 40";
  live.controller.open = false;
  live.controller.requests.clear();
  live.run(40000);
  REQUIRE(handshakes(live.controller) == 1);
  CHECK(std::count(live.controller.requests.begin(), live.controller.requests.end(), "40") == 0);
}

TEST_CASE("a model check that times out is asked again, even when nothing else is polled") {
  SessionConfig config;
  config.handshake = true;
  LockedLive live(config);
  live.controller.open = false;
  live.controller.lose[0x02] = 3;
  REQUIRE(live.session.control(command(ControlOp::STOP), live.now) == ControlResult::QUEUED);
  live.run(40000);
  CHECK(live.session.stage() == SessionStage::RUNNING);
  CHECK(handshakes(live.controller) == 1);
  CHECK(stopped_in_new_session(live.controller));
}

TEST_CASE("send_raw does not go ahead of a new handshake") {
  SessionConfig config = LockedLive::config();
  config.experimental = true;
  LockedLive live(config);
  FakeController silent;
  for (int i = 0; i < 4 && live.session.link().connected; i++) {
    live.session.poll(live.now);
    live.now = run_session(live.session, silent, live.now, 10000);
  }
  REQUIRE_FALSE(live.session.link().connected);
  live.controller.open = false;
  const uint8_t raw[] = {0x39, 0x00, 0x04, 0x05};
  for (int i = 0; i < 3; i++) {
    REQUIRE(live.session.send_raw(raw, sizeof(raw), live.now) == ControlResult::QUEUED);
  }
  live.run(5000);
  REQUIRE(live.session.stage() == SessionStage::RUNNING);
  // The first shows that the session is gone. The others were meant for it.
  CHECK(std::count(live.controller.requests.begin(), live.controller.requests.end(), "39 00 04 05") == 1);
  CHECK(events_of(live.session, SessionEventKind::DROPPED).size() == 2);
}

TEST_CASE("whatever is lost, a stop is answered or reported, and soon") {
  uint32_t random = 1;
  auto roll = [&random](uint32_t sides) {
    random = random * 1664525u + 1013904223u;
    return (random >> 8) % sides;
  };
  for (int round = 0; round < 400; round++) {
    LockedLive live;
    // Restarts and lost frames, then a stop at any moment of the recovery.
    for (int i = 0; i < 3; i++) {
      live.controller.open = roll(2) == 0;
      for (uint8_t opcode : {0x02, 0x06, 0x07, 0x40, 0x3F}) {
        live.controller.lose[opcode] = static_cast<int>(roll(5));
      }
      live.run(roll(12000));
    }
    live.controller.requests.clear();
    events_of(live.session, SessionEventKind::STAGE);
    bool was_open = live.controller.open;
    REQUIRE(live.session.control(command(ControlOp::STOP), live.now) == ControlResult::QUEUED);
    live.run(130000);
    bool taken = false;
    bool open = was_open;
    for (const std::string &request : live.controller.requests) {
      open |= request.rfind("07 ", 0) == 0;
      taken |= open && request == "40";
    }
    SessionEvent event;
    bool reported = false;
    while (live.session.take_event(&event)) {
      reported |=
          event.opcode == 0x40 && (event.kind == SessionEventKind::NO_REPLY || event.kind == SessionEventKind::DROPPED);
    }
    CAPTURE(round);
    CHECK((taken || reported));
    CHECK(live.session.stage() == SessionStage::RUNNING);
    CHECK(live.session.link().connected);
  }
}

TEST_CASE("one unsupported command is not a lost session") {
  Live live(config_with({Field::ZONES_RUNNING, Field::ACTIVE_ZONE}));
  live.fake.replies["3B 00"] = "00 3B 01";
  for (int i = 0; i < 5; i++) {
    live.poll();
  }
  CHECK(live.session.stage() == SessionStage::RUNNING);
  CHECK(live.session.link().connected);
  CHECK(live.session.state().running[0] == true);
  CHECK(count(live.fake, "02") == 5);
  CHECK(count(live.fake, "0B") == 0);
  CHECK(events_of(live.session, SessionEventKind::NOTICE).empty());
}

TEST_CASE("a refused 02 at startup is tried again rather than leaving the hub read-only") {
  EspTm2Model model;
  Session session(model, config_with({Field::ZONES_RUNNING}));
  FakeController fake = FakeController::upgraded_tm2();
  fake.replies["02"] = "00 02 08";
  session.start(0);
  uint32_t now = run_session(session, fake, 0, 5000);
  CHECK(session.stage() == SessionStage::IDLE);
  CHECK(fake.requests == Requests{"02"});
  CHECK(session.link().connected_known);
  CHECK_FALSE(session.link().connected);
  fake.replies["02"] = "82 00 0A 09 0C";
  session.poll(now);
  run_session(session, fake, now, 10000);
  CHECK(session.stage() == SessionStage::RUNNING);
  CHECK(session.writes_permitted());
}

TEST_CASE("a stop is not sent to another model once it is known not to be one that takes commands") {
  Live live(config_with({Field::ZONES_RUNNING}));
  live.lose_link();
  live.fake.replies["02"] = "82 00 06 09 0C";
  live.session.poll(live.now);
  // Until the new model has been heard, and no further: the identification after it is lost.
  for (int i = 0; i < 400 && live.session.stage() == SessionStage::RUNNING; i++) {
    live.now = run_session(live.session, live.fake, live.now, 5);
  }
  REQUIRE(live.session.stage() == SessionStage::IDENTIFY);
  live.fake.requests.clear();
  CHECK(live.control(command(ControlOp::STOP)) == ControlResult::REFUSED_NOT_READY);
  live.now = run_session(live.session, live.silent, live.now, 5000);
  REQUIRE(live.session.stage() == SessionStage::IDLE);
  CHECK(live.control(command(ControlOp::STOP)) == ControlResult::REFUSED_NOT_READY);
  live.run(5000);
  CHECK(count(live.silent, "40") == 0);
  CHECK(count(live.fake, "40") == 0);
}

TEST_CASE("another model answering after an outage is identified before it gets a command") {
  Live live(config_with({Field::ZONES_RUNNING}));
  live.lose_link();
  live.fake.replies["02"] = "82 00 06 09 0C";
  live.poll();
  CHECK(live.session.link().connected);
  CHECK(live.session.identity().model.model_id == 0x0006);
  CHECK_FALSE(live.session.writes_permitted());
  CHECK(live.control(command(ControlOp::RUN_ZONE, 1, 5)) == ControlResult::REFUSED_NOT_READY);
  // Everything about the old one was read again.
  CHECK(count(live.fake, "03 00") == 1);
  CHECK(count(live.fake, "04 4C") == 1);
}

TEST_CASE("after an outage, commands wait until 02 has named the same controller") {
  Live live(config_with({Field::ZONES_RUNNING}));
  live.lose_link();
  std::string model = live.fake.replies["02"];
  live.fake.replies.erase("02");
  live.session.poll(live.now);
  live.run(150);  // the probe is answered; 02 is not
  REQUIRE(live.session.link().connected);
  CHECK(live.control(command(ControlOp::RUN_ZONE, 2, 5)) == ControlResult::REFUSED_NOT_READY);
  CHECK(live.control(command(ControlOp::STOP)) == ControlResult::QUEUED);
  live.run(10000);
  live.fake.replies["02"] = model;
  live.poll();
  CHECK(live.control(command(ControlOp::RUN_ZONE, 2, 5)) == ControlResult::QUEUED);
}

TEST_CASE("a valve that shows on can be turned off before 02 has answered") {
  Live live(config_with({Field::ZONES_RUNNING}));
  live.lose_link();
  live.fake.replies.erase("02");
  live.session.poll(live.now);
  live.run(150);
  REQUIRE(live.session.state().running[0] == true);
  REQUIRE_FALSE(live.session.ready_for_command());
  live.fake.requests.clear();
  CHECK(live.control(command(ControlOp::VALVE_OFF, 1)) == ControlResult::QUEUED);
  live.run(5000);
  CHECK(count(live.fake, "40") == 1);
}

TEST_CASE("turning off a zone not read again since an outage stops, and never starts the next one") {
  SessionConfig config = config_with({Field::ZONES_RUNNING, Field::QUEUE});
  config.experimental = true;
  config.valve_queue = true;
  Live live(config);
  live.lose_link();
  live.fake.replies.erase("3F 00");
  for (int i = 0; i < 3 && !live.session.state().queue.has_value(); i++) {
    live.poll();
  }
  REQUIRE(live.session.ready_for_command());
  REQUIRE(live.session.state().queue.has_value());
  REQUIRE_FALSE(live.session.state().running[0].has_value());
  live.fake.requests.clear();
  CHECK(live.control(command(ControlOp::VALVE_OFF, 1)) == ControlResult::QUEUED);
  live.run(1000);
  REQUIRE_FALSE(live.fake.requests.empty());
  CHECK(live.fake.requests[0] == "40");
}

TEST_CASE("a start whose lost reply takes the link down can be turned off again") {
  Live live(config_with({Field::ZONES_RUNNING}));
  for (int i = 0; i < 2; i++) {
    live.session.poll(live.now);
    live.now = run_session(live.session, live.silent, live.now, 5000);
  }
  REQUIRE(live.session.link().connected);
  REQUIRE(live.control(command(ControlOp::RUN_ZONE, 2, 5)) == ControlResult::QUEUED);
  live.now = run_session(live.session, live.silent, live.now, 5000);
  REQUIRE_FALSE(live.session.link().connected);
  live.silent.requests.clear();
  CHECK(live.control(command(ControlOp::VALVE_OFF, 2)) == ControlResult::QUEUED);
  live.now = run_session(live.session, live.silent, live.now, 5000);
  CHECK(live.silent.requests == Requests{"40", "40", "40"});
}

TEST_CASE("which zones exist is read as soon as a controller lost during startup is back") {
  EspTm2Model model;
  Session session(model, config_with({Field::ZONES_RUNNING}));
  FakeController only_model;
  only_model.replies["02"] = "82 00 0A 09 0C";
  session.start(0);
  uint32_t now = run_session(session, only_model, 0, 60000);
  REQUIRE_FALSE(session.link().connected);
  FakeController fake = FakeController::upgraded_tm2();
  session.poll(now);
  now = run_session(session, fake, now, 5000);
  REQUIRE(session.link().connected);
  CHECK(session.control(command(ControlOp::RUN_ZONE, 7, 5), now) == ControlResult::REFUSED_NO_ZONE);
}

TEST_CASE("a controller lost during startup is not sent the rest of it, and is read in full later") {
  EspTm2Model model;
  SessionConfig config = config_with({Field::ZONES_RUNNING, Field::FREQUENCY});
  for (uint8_t page : {0x10, 0x11, 0x12, 0x80}) {
    config.pages.add(page);
  }
  Session session(model, config);
  FakeController only_model;
  only_model.replies["02"] = "82 00 0A 09 0C";
  session.start(0);
  uint32_t now = run_session(session, only_model, 0, 60000);
  CHECK_FALSE(session.link().connected);
  // 02, three startup reads three times each, then one probe.
  CHECK(only_model.requests.size() == 11);

  FakeController fake = FakeController::upgraded_tm2();
  for (int i = 0; i < 6; i++) {
    session.poll(now);
    now = run_session(session, fake, now, 10000);
  }
  CHECK(session.link().connected);
  CHECK(session.identity().firmware_known);
  CHECK(session.identity().serial_known);
  CHECK(session.state().available[0] == true);
  CHECK(session.state().frequency[0].has_value());
  CHECK(session.capabilities().has(Capability::COMBINED));
  CHECK(session.control(command(ControlOp::RUN_ZONE, 7, 5), now) == ControlResult::REFUSED_NO_ZONE);
}

TEST_CASE("a startup read that timed out is asked again by refresh") {
  EspTm2Model model;
  Session session(model, config_with({Field::ZONES_RUNNING}));
  FakeController fake = FakeController::upgraded_tm2();
  std::string zones = fake.replies["03 00"];
  fake.replies.erase("03 00");
  session.start(0);
  uint32_t now = run_session(session, fake, 0, 10000);
  REQUIRE_FALSE(session.state().available[0].has_value());
  fake.replies["03 00"] = zones;
  fake.requests.clear();
  REQUIRE(session.refresh(now) == ControlResult::QUEUED);
  run_session(session, fake, now, 10000);
  CHECK(session.state().available[0] == true);
  CHECK(count(fake, "0B") == 0);
}
