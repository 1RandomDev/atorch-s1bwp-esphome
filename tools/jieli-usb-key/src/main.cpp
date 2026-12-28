// Sends the JieLi "USB key", which makes the boot ROM of a JieLi chip (here AC6321A) start its USB download mode
// "UBOOT1.00" instead of the firmware. Nothing is written to the chip.
//
// Wiring, in parallel to the USB cable between the device and the PC:
//   D+   -- 100 ohm --  GPIO6
//   D-   -- 100 ohm --  GPIO7
//   GND  -------------  GND
//   5 V of the device must NOT be connected to the ESP32.
// GPIO18/19 cannot be used on the ESP32-C3, they are its own USB port.
//
// Protocol: 16 bit key 0x16EF, MSB first, D+ is the clock, D- the data, sampled by the chip on the rising edge at
// about 50 kHz. The chip only listens right after a reset. Once it has the key, it connects a pull-up to D+ and
// measures the time between falling edges on D+ to calibrate its clock. It expects the USB frames of the PC there, which
// are 1 ms apart, but any other edge spoils the result and then the PC cannot talk to the chip. This sketch therefore
// sends clean pulses every 1 ms itself, until the chip disconnects to start its real USB interface.
// See https://kagaimiq.github.io/jielie/isp/usb/usb-key.html and https://github.com/vv7r/deck-macropad
//
// Commands (115200 baud, one per line):
//   PING             answers PONG and the version of the command set
//   LINES            shows how often D+ and D- are high
//   SWAP <0|1>       1 if D+ and D- are swapped; detected automatically while a device is connected
//   KEY <seconds> [pause in us]
//                    waits until the device leaves the bus, then sends the key until the chip answers
//                    An unpowered chip gets some current through D+ and D-, which can make it answer by mistake. A pause
//                    after each key reduces that, and answers without a USB connection afterwards are ignored.
#include <Arduino.h>
#include <driver/gpio.h>
#include <hal/gpio_ll.h>

static constexpr int PIN_DPLUS = 6;
static constexpr int PIN_DMINUS = 7;

static constexpr uint16_t USB_KEY = 0x16EF;
static constexpr uint32_t HALF_PERIOD_US = 10;
// After releasing D+, until its level is valid
static constexpr uint32_t SETTLE_US = 4;
// D+ of a connected full speed device is never low for longer than about 1 us, unless the PC resets it
static constexpr uint32_t DISCONNECT_US = 20;
// Pulses that replace the USB frames. Shorter than the 2 us after which the PC sees a disconnected device.
static constexpr uint32_t FRAME_US = 1000;
static constexpr uint32_t PULSE_US = 1;
// Sent with interrupts disabled, the interrupt watchdog allows 300 ms
static constexpr uint32_t MAX_PULSES = 200;
static constexpr uint32_t TRACE_US = 1500000;
static constexpr size_t TRACE_EVENTS = 16;
// The boot ROM connects to the PC about 60 ms after the calibration
static constexpr uint32_t USB_START_US = 120000;
static constexpr uint32_t MAX_PAUSE_US = 20000;
// The idle task has to run now and then, otherwise the watchdog restarts the ESP32
static constexpr uint32_t YIELD_INTERVAL_US = 2000000;

static int pin_clock = PIN_DPLUS;
static int pin_data = PIN_DMINUS;
static portMUX_TYPE mux = portMUX_INITIALIZER_UNLOCKED;

static inline void drive(int pin) { gpio_ll_output_enable(&GPIO, (gpio_num_t) pin); }
static inline void release(int pin) { gpio_ll_output_disable(&GPIO, (gpio_num_t) pin); }
static inline void write(int pin, bool level) { gpio_ll_set_level(&GPIO, (gpio_num_t) pin, level); }
static inline bool read(int pin) { return gpio_ll_get_level(&GPIO, (gpio_num_t) pin); }

static void setup_pin(int pin) {
  gpio_config_t config = {};
  config.pin_bit_mask = 1ULL << pin;
  config.mode = GPIO_MODE_INPUT;
  config.pull_up_en = GPIO_PULLUP_DISABLE;
  config.pull_down_en = GPIO_PULLDOWN_DISABLE;
  config.intr_type = GPIO_INTR_DISABLE;
  gpio_config(&config);
  write(pin, false);
}

static void set_swapped(bool swapped) {
  pin_clock = swapped ? PIN_DMINUS : PIN_DPLUS;
  pin_data = swapped ? PIN_DPLUS : PIN_DMINUS;
}

/// How often both pins are high, in percent.
static void sample_lines(uint32_t &dplus, uint32_t &dminus) {
  constexpr uint32_t SAMPLES = 2000;
  dplus = dminus = 0;
  for (uint32_t i = 0; i < SAMPLES; i++) {
    dplus += read(PIN_DPLUS);
    dminus += read(PIN_DMINUS);
    delayMicroseconds(10);
  }
  dplus = dplus * 100 / SAMPLES;
  dminus = dminus * 100 / SAMPLES;
}

static void yield_sometimes(uint32_t &last) {
  if (micros() - last < YIELD_INTERVAL_US)
    return;
  delay(2);
  last = micros();
}

/// The clock line was driven low and is released here: only the pull-up of a connected chip can make it high.
static bool chip_connected() {
  release(pin_clock);
  delayMicroseconds(SETTLE_US);
  if (!read(pin_clock))
    return false;
  delayMicroseconds(3);
  return read(pin_clock);
}

/// Returns true as soon as the chip has connected to the bus. Both lines are released then.
/// last_edge is the CPU cycle count of the last falling edge on the clock line.
static bool send_key_once(uint32_t &last_edge) {
  bool connected = false;
  portENTER_CRITICAL(&mux);
  for (int bit = 15; bit >= 0 && !connected; bit--) {
    write(pin_data, (USB_KEY >> bit) & 1);
    write(pin_clock, false);
    drive(pin_clock);
    delayMicroseconds(HALF_PERIOD_US);
    write(pin_clock, true);
    delayMicroseconds(HALF_PERIOD_US);
    last_edge = ESP.getCycleCount();
    write(pin_clock, false);
    connected = chip_connected();
  }
  if (connected)
    release(pin_data);
  portEXIT_CRITICAL(&mux);
  return connected;
}

/// Keeps both lines low, so that they do not supply an unpowered chip. Returns true if the chip has connected.
static bool pause_connected(uint32_t pause_us, uint32_t &last_edge) {
  const uint32_t start = micros();
  write(pin_data, false);
  while (micros() - start < pause_us) {
    last_edge = ESP.getCycleCount();
    drive(pin_clock);
    delayMicroseconds(HALF_PERIOD_US);
    if (chip_connected()) {
      release(pin_data);
      return true;
    }
  }
  return false;
}

/// Sends a short low pulse on D+ every 1 ms, counted from last_edge because the chip may have seen that edge already.
/// Returns the number of pulses sent until D+ went low (disconnected by the chip or bus reset by the PC).
static uint32_t send_frame_pulses(uint32_t last_edge) {
  const uint32_t cycles_per_us = ESP.getCpuFreqMHz();
  uint32_t next = last_edge;
  uint32_t pulses = 0;
  bool connected = true;
  portENTER_CRITICAL(&mux);
  while (pulses < MAX_PULSES) {
    next += FRAME_US * cycles_per_us;
    uint32_t now = ESP.getCycleCount();
    uint32_t last_high = now;
    while (connected && (int32_t) (now - next) < 0) {
      if (read(pin_clock)) {
        last_high = now;
      } else if (now - last_high >= DISCONNECT_US * cycles_per_us) {
        connected = false;
      }
      now = ESP.getCycleCount();
    }
    if (!connected)
      break;
    write(pin_clock, false);
    drive(pin_clock);
    while (ESP.getCycleCount() - now < PULSE_US * cycles_per_us) {
    }
    write(pin_clock, true);  // actively, for a single clean rising edge
    release(pin_clock);
    pulses++;
  }
  portEXIT_CRITICAL(&mux);
  return pulses;
}

/// Records for a while when D+ goes high (H) or low (L), to see what the chip and the PC do.
/// Returns false early and without output if D+ stays low, then the chip has not really started.
static bool trace_clock_line() {
  struct {
    uint32_t time;
    bool level;
  } events[TRACE_EVENTS];
  size_t count = 0;
  const uint32_t start = micros();
  uint32_t last_high = start;
  bool level = true;
  uint32_t now;
  while ((now = micros()) - start < TRACE_US && count < TRACE_EVENTS) {
    if (read(pin_clock)) {
      last_high = now;
      if (!level)
        events[count++] = {now - start, level = true};
    } else if (level && now - last_high >= DISCONNECT_US) {
      events[count++] = {last_high - start, level = false};
    }
    if (!level && count == 1 && now - start >= USB_START_US)
      return false;
  }
  Serial.print("TRACE D+ [ms]:");
  for (size_t i = 0; i < count; i++)
    Serial.printf(" %c@%.2f", events[i].level ? 'H' : 'L', events[i].time / 1000.0f);
  Serial.println("");
  return true;
}

static bool wait_for_disconnect(uint32_t start, uint32_t timeout_us) {
  uint32_t last_yield = micros();
  uint32_t last_high = last_yield;
  while (micros() - start < timeout_us) {
    const uint32_t now = micros();
    if (read(pin_clock)) {
      last_high = now;
    } else if (now - last_high >= DISCONNECT_US) {
      return true;
    }
    yield_sometimes(last_yield);
  }
  return false;
}

static void command_key(uint32_t seconds, uint32_t pause_us) {
  uint32_t dplus, dminus;
  sample_lines(dplus, dminus);
  const bool attached = dplus > 50 || dminus > 50;
  if (dplus > 50 && dminus > 50) {
    Serial.println("DONE ERROR both lines are high, check the wiring");
    return;
  }
  if (attached)
    set_swapped(dminus > 50);
  Serial.printf("ARMED device=%s swapped=%d\n", attached ? "connected" : "none", pin_clock != PIN_DPLUS);
  Serial.flush();

  const uint32_t timeout_us = seconds * 1000000UL;
  const uint32_t start = micros();
  if (!wait_for_disconnect(start, timeout_us)) {
    Serial.println("DONE TIMEOUT the device did not leave the bus");
    return;
  }
  const uint32_t key_start = micros();
  uint32_t last_yield = key_start;
  uint32_t last_edge = 0;
  uint32_t keys = 0;
  uint32_t ignored = 0;
  while (micros() - start < timeout_us) {
    write(pin_data, false);
    drive(pin_data);
    keys++;
    if (!send_key_once(last_edge) && !pause_connected(pause_us, last_edge)) {
      yield_sometimes(last_yield);
      continue;
    }
    const uint32_t duration = micros() - key_start;
    const uint32_t pulses = send_frame_pulses(last_edge);
    if (!trace_clock_line()) {
      ignored++;
      continue;
    }
    Serial.printf("SYNC %lu pulses%s\n", (unsigned long) pulses, pulses == MAX_PULSES ? ", D+ never went low" : "");
    Serial.printf("DONE CONNECTED after %lu keys, %lu ms, %lu false answers ignored\n", (unsigned long) keys,
                  (unsigned long) (duration / 1000), (unsigned long) ignored);
    return;
  }
  release(pin_clock);
  release(pin_data);
  Serial.printf("DONE TIMEOUT no chip connected after %lu keys, %lu false answers ignored\n", (unsigned long) keys,
                (unsigned long) ignored);
}

static void handle_line(const String &line) {
  if (line == "PING") {
    Serial.println("PONG 2");
  } else if (line == "LINES") {
    uint32_t dplus, dminus;
    sample_lines(dplus, dminus);
    Serial.printf("DONE D+ %lu%% D- %lu%% swapped=%d\n", (unsigned long) dplus, (unsigned long) dminus,
                  pin_clock != PIN_DPLUS);
  } else if (line == "SWAP 0" || line == "SWAP 1") {
    set_swapped(line == "SWAP 1");
    Serial.println("DONE OK");
  } else if (line.startsWith("KEY ")) {
    unsigned long seconds = 0, pause_us = 0;
    sscanf(line.c_str(), "KEY %lu %lu", &seconds, &pause_us);
    if (seconds < 1 || seconds > 60 || pause_us > MAX_PAUSE_US) {
      Serial.println("DONE ERROR usage: KEY <1-60 seconds> [0-20000 us pause]");
    } else {
      command_key(seconds, pause_us);
    }
  } else if (line.length() != 0) {
    Serial.println("DONE ERROR commands: PING, LINES, SWAP <0|1>, KEY <1-60 seconds> [pause in us]");
  }
}

void setup() {
  setup_pin(PIN_DPLUS);
  setup_pin(PIN_DMINUS);
  Serial.begin(115200);
}

void loop() {
  static String line;
  while (Serial.available() > 0) {
    const char c = Serial.read();
    if (c == '\n' || c == '\r') {  // terminals send either or both, empty lines are ignored
      line.trim();
      handle_line(line);
      line = "";
    } else if (line.length() < 32) {
      line += c;
    }
  }
  delay(2);
}
