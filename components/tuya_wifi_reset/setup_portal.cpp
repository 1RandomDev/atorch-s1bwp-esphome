#include "setup_portal.h"

#include "esphome/components/captive_portal/captive_portal.h"
#include "esphome/components/wifi/wifi_component.h"
#include "esphome/core/preferences.h"

namespace esphome::tuya_wifi_reset {

using wifi::WiFiComponent;

// ESPHome can save WiFi credentials, but not erase them on their own: a factory reset also erases all other saved
// states. Closing the access point alone is not possible either. So this reaches protected members of the WiFi
// component. Access checking does not apply to names used in an explicit template instantiation. Should a future
// ESPHome release rename them, the build fails here.
template<typename Tag, typename Tag::type Member> struct Accessor {
  friend typename Tag::type get(Tag) { return Member; }
};
struct SavedCredentials {
  using type = ESPPreferenceObject WiFiComponent::*;
  friend type get(SavedCredentials);
};
struct DisableAp {
  using type = void (WiFiComponent::*)();
  friend type get(DisableAp);
};
template struct Accessor<SavedCredentials, &WiFiComponent::pref_>;
template struct Accessor<DisableAp, &WiFiComponent::disable_ap_>;

bool has_wifi_credentials() { return wifi::global_wifi_component->has_sta(); }

bool erase_wifi_credentials() {
  ESPPreferenceObject &saved = wifi::global_wifi_component->*get(SavedCredentials{});
  // Preferences cannot be deleted, but one with another size is treated as missing
  const uint8_t empty = 0;
  if (!saved.save(&empty, sizeof(empty)) || !saved.sync())
    return false;
  wifi::SavedWifiSettings settings{};
  return !saved.load(&settings);
}

bool is_setup_portal_open() { return captive_portal::global_captive_portal->is_active(); }

void close_setup_portal() {
  if (has_wifi_credentials()) {
    // A network was saved, but could not be connected yet: keep trying
    (wifi::global_wifi_component->*get(DisableAp{}))();
  } else {
    wifi::global_wifi_component->disable();
  }
}

}  // namespace esphome::tuya_wifi_reset
