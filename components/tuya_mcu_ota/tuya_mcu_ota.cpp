#include "tuya_mcu_ota.h"

#include <algorithm>
#include <cerrno>
#include <new>

#include "esphome/core/application.h"
#include "esphome/core/hal.h"
#include "esphome/core/log.h"
#ifdef USE_TEXT_SENSOR
#include "esphome/components/json/json_util.h"
#endif

namespace esphome::tuya_mcu_ota {

static const char *const TAG = "tuya_mcu_ota";

static constexpr size_t HEADER_SIZE = 6;  // 55 AA, version, command, payload length (2, BE)
// Header, 4 byte offset, the largest chunk an MCU can ask for, checksum
static constexpr size_t MAX_FRAME_SIZE = HEADER_SIZE + 4 + 4096 + 1;
static constexpr uint32_t CLIENT_IDLE_TIMEOUT = 60000;
#ifdef USE_TEXT_SENSOR
static constexpr uint8_t CMD_PRODUCT_QUERY = 0x01;
#endif

void TuyaMcuOta::setup() {
  this->baud_rate_ = this->bus_->get_baud_rate();
  this->data_bits_ = this->bus_->get_data_bits();
  this->stop_bits_ = this->bus_->get_stop_bits();
  this->parity_ = this->bus_->get_parity();
  this->rx_buffer_size_ = this->bus_->get_rx_buffer_size();
  this->disable_loop();
}

void TuyaMcuOta::dump_config() {
  ESP_LOGCONFIG(TAG,
                "Tuya MCU OTA:\n"
                "  Port: %u\n"
                "  Update mode timeout: %us",
                this->port_, (unsigned) (this->timeout_ / 1000));
#ifdef USE_TEXT_SENSOR
  LOG_TEXT_SENSOR("  ", "MCU version", this->version_text_sensor_);
#endif
}

void TuyaMcuOta::enable_update_mode() {
  if (this->client_ != nullptr) {
    ESP_LOGW(TAG, "An update client is already connected");
    return;
  }
  if (this->server_ == nullptr && !this->open_server_()) {
    ESP_LOGE(TAG, "Could not listen on port %u, errno %d", this->port_, errno);
    this->server_ = nullptr;
    return;
  }
  this->enabled_at_ = millis();
  this->enable_loop();
  ESP_LOGW(TAG, "Update mode enabled, waiting for a client on port %u", this->port_);
}

bool TuyaMcuOta::open_server_() {
  this->server_ = socket::socket_listen(socket::IP_DOMAIN, SOCK_STREAM, 0);
  if (this->server_ == nullptr)
    return false;
  int enable = 1;
  this->server_->setsockopt(SOL_SOCKET, SO_REUSEADDR, &enable, sizeof(enable));
  struct sockaddr_storage addr;
  const socklen_t len = socket::set_sockaddr_any((struct sockaddr *) &addr, sizeof(addr), this->port_);
  return len != 0 && this->server_->setblocking(false) == 0 &&
         this->server_->bind((struct sockaddr *) &addr, len) == 0 && this->server_->listen(1) == 0;
}

void TuyaMcuOta::loop() {
  if (this->client_ == nullptr) {
    this->accept_client_();
    if (this->client_ == nullptr && millis() - this->enabled_at_ >= this->timeout_)
      this->stop_("no client connected in time");
    return;
  }
  this->relay_to_mcu_();
  if (this->client_ != nullptr)
    this->relay_to_client_();
  if (this->client_ != nullptr && millis() - this->last_activity_ >= CLIENT_IDLE_TIMEOUT)
    this->stop_("client idle");
}

void TuyaMcuOta::accept_client_() {
  struct sockaddr_storage addr;
  socklen_t len = sizeof(addr);
  auto client = this->server_->accept((struct sockaddr *) &addr, &len);
  if (client == nullptr)
    return;
  this->frame_.reset(new (std::nothrow) uint8_t[MAX_FRAME_SIZE]);
  if (this->frame_ == nullptr || client->setblocking(false) != 0) {
    this->stop_("out of resources");
    return;
  }
  int enable = 1;
  client->setsockopt(IPPROTO_TCP, TCP_NODELAY, &enable, sizeof(enable));
  this->client_ = std::move(client);
  this->server_ = nullptr;  // one client per activation
  this->frame_len_ = 0;
  this->last_activity_ = millis();
  this->high_freq_.start();
  ESP_LOGW(TAG, "Update client connected, tuya component paused");
}

void TuyaMcuOta::relay_to_mcu_() {
  // Frames are collected first, so that the MCU never sees a gap inside of one
  while (true) {
    size_t wanted = HEADER_SIZE;
    if (this->frame_len_ >= HEADER_SIZE) {
      wanted = HEADER_SIZE + encode_uint16(this->frame_[4], this->frame_[5]) + 1;
      if (this->frame_[0] != 0x55 || this->frame_[1] != 0xAA || wanted > MAX_FRAME_SIZE) {
        this->stop_("client sent invalid data");
        return;
      }
    }
    const ssize_t received = this->client_->read(this->frame_.get() + this->frame_len_, wanted - this->frame_len_);
    if (received == 0) {
      this->stop_("client disconnected");
      return;
    }
    if (received < 0) {
      if (errno != EAGAIN && errno != EWOULDBLOCK)
        this->stop_("connection lost");
      return;
    }
    this->last_activity_ = millis();
    this->frame_len_ += received;
    if (this->frame_len_ > HEADER_SIZE && this->frame_len_ == wanted) {
      this->bus_->write_array(this->frame_.get(), this->frame_len_);
      this->frame_len_ = 0;
      return;  // one frame per loop
    }
  }
}

void TuyaMcuOta::relay_to_client_() {
  uint8_t buffer[128];
  size_t len;
  while ((len = std::min(this->bus_->available(), sizeof(buffer))) != 0) {
    if (!this->bus_->read_array(buffer, len))
      return;
#ifdef USE_TEXT_SENSOR
    this->inspect_(buffer, len);
#endif
    // MCU answers are a few bytes long, a full send buffer means that the client is gone
    if (this->client_->write(buffer, len) != (ssize_t) len) {
      this->stop_("connection lost");
      return;
    }
  }
}

void TuyaMcuOta::stop_(const char *reason) {
  ESP_LOGW(TAG, "Update mode ended: %s", reason);
  this->client_ = nullptr;
  this->server_ = nullptr;
  this->frame_ = nullptr;
  this->frame_len_ = 0;
  this->high_freq_.stop();
  this->disable_loop();
}

void TuyaMcuOta::write_array(const uint8_t *data, size_t len) {
  if (this->client_ == nullptr)
    this->bus_->write_array(data, len);
}

bool TuyaMcuOta::peek_byte(uint8_t *data) { return this->client_ == nullptr && this->bus_->peek_byte(data); }

bool TuyaMcuOta::read_array(uint8_t *data, size_t len) {
  if (this->client_ != nullptr || !this->bus_->read_array(data, len))
    return false;
#ifdef USE_TEXT_SENSOR
  this->inspect_(data, len);
#endif
  return true;
}

size_t TuyaMcuOta::available() { return this->client_ == nullptr ? this->bus_->available() : 0; }

#ifdef USE_TEXT_SENSOR
void TuyaMcuOta::inspect_(const uint8_t *data, size_t len) {
  if (this->version_text_sensor_ == nullptr)
    return;
  auto handler = [this](const uint8_t *frame, size_t frame_len) { return this->handle_mcu_frame_(frame, frame_len); };
  for (size_t i = 0; i < len; i++)
    this->reader_.feed(data[i], handler);
}

bool TuyaMcuOta::handle_mcu_frame_(const uint8_t *frame, size_t len) {
  uint8_t checksum = 0;
  for (size_t i = 0; i < len - 1; i++)
    checksum += frame[i];
  if (checksum != frame[len - 1])
    return false;
  if (frame[3] != CMD_PRODUCT_QUERY)
    return true;
  // {"p":"<product key>","v":"<firmware version>",...}
  json::parse_json(frame + HEADER_SIZE, len - HEADER_SIZE - 1, [this](JsonObject root) -> bool {
    const char *version = root["v"];
    if (version == nullptr)
      return false;
    if (!this->version_text_sensor_->has_state() || this->version_text_sensor_->get_state() != version)
      this->version_text_sensor_->publish_state(version);
    return true;
  });
  return true;
}
#endif

}  // namespace esphome::tuya_mcu_ota
