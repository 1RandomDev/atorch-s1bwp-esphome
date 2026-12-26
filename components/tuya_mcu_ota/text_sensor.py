import esphome.codegen as cg
from esphome.components import text_sensor
import esphome.config_validation as cv
from esphome.const import ENTITY_CATEGORY_DIAGNOSTIC

from . import TuyaMcuOta

DEPENDENCIES = ["tuya_mcu_ota"]
AUTO_LOAD = ["json"]

CONF_TUYA_MCU_OTA_ID = "tuya_mcu_ota_id"

# Firmware version reported by the MCU
CONFIG_SCHEMA = text_sensor.text_sensor_schema(
    icon="mdi:chip",
    entity_category=ENTITY_CATEGORY_DIAGNOSTIC,
).extend({cv.GenerateID(CONF_TUYA_MCU_OTA_ID): cv.use_id(TuyaMcuOta)})


async def to_code(config):
    var = await text_sensor.new_text_sensor(config)
    hub = await cg.get_variable(config[CONF_TUYA_MCU_OTA_ID])
    cg.add(hub.set_version_text_sensor(var))
