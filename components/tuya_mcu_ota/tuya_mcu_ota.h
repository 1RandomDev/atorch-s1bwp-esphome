#pragma once

#include <memory>

#include "esphome/components/socket/socket.h"
#include "esphome/components/uart/uart_component.h"
#include "esphome/core/component.h"
#include "esphome/core/defines.h"
#include "esphome/core/frame_reader.h"
#include "esphome/core/helpers.h"
#ifdef USE_TEXT_SENSOR
#include "esphome/components/text_sensor/text_sensor.h"
#endif

namespace esphome::tuya_mcu_ota {

/// Sits between the hardware UART and the tuya component. Normally it passes everything through. In update mode it
/// accepts one TCP client, cuts the tuya component off and relays whole Tuya frames between the client and the MCU.
class TuyaMcuOta final : public uart::UARTComponent, public Component {
 public:
  void set_bus(uart::UARTComponent *bus) { this->bus_ = bus; }
  void set_port(uint16_t port) { this->port_ = port; }
  void set_timeout(uint32_t timeout) { this->timeout_ = timeout; }
#ifdef USE_TEXT_SENSOR
  void set_version_text_sensor(text_sensor::TextSensor *sensor) { this->version_text_sensor_ = sensor; }
#endif

  void setup() override;
  void loop() override;
  void dump_config() override;
  float get_setup_priority() const override { return setup_priority::DATA; }

  /// Accept one client on the update port until the timeout expires.
  void enable_update_mode();

  // UART side, used by the tuya component
  void write_array(const uint8_t *data, size_t len) override;
  bool peek_byte(uint8_t *data) override;
  bool read_array(uint8_t *data, size_t len) override;
  size_t available() override;
  uart::UARTFlushResult flush() override { return this->bus_->flush(); }
#ifdef USE_UART_LOAD_SETTINGS
  using uart::UARTComponent::load_settings;
  void load_settings(bool dump_config) override { this->bus_->load_settings(dump_config); }
#endif

 protected:
  void check_logger_conflict() override {}
  bool open_server_();
  void accept_client_();
  void relay_to_mcu_();
  void relay_to_client_();
  void stop_(const char *reason);
#ifdef USE_TEXT_SENSOR
  /// Picks the firmware version out of the product information the MCU sends.
  void inspect_(const uint8_t *data, size_t len);
  bool handle_mcu_frame_(const uint8_t *frame, size_t len);

  // 55 AA, version, command, payload length (2, BE), payload, checksum
  using McuFrame = FrameFormat<FrameHeader<0x55, 0xAA>, PayloadLengthU16BE<LengthField{.offset = 4, .trailer = 1}>>;
  LengthFrameReader<255, McuFrame> reader_;
  text_sensor::TextSensor *version_text_sensor_{nullptr};
#endif

  uart::UARTComponent *bus_{nullptr};
  std::unique_ptr<socket::ListenSocket> server_;
  std::unique_ptr<socket::Socket> client_;
  std::unique_ptr<uint8_t[]> frame_;
  size_t frame_len_{0};
  uint32_t timeout_{0};
  uint32_t enabled_at_{0};
  uint32_t last_activity_{0};
  uint16_t port_{0};
  HighFrequencyLoopRequester high_freq_;
};

}  // namespace esphome::tuya_mcu_ota
