import esphome.codegen as cg
from esphome.components import socket, uart
import esphome.config_validation as cv
from esphome.const import CONF_ID, CONF_PORT, CONF_TIMEOUT

DEPENDENCIES = ["network", "uart"]
AUTO_LOAD = ["socket"]

tuya_mcu_ota_ns = cg.esphome_ns.namespace("tuya_mcu_ota")
TuyaMcuOta = tuya_mcu_ota_ns.class_("TuyaMcuOta", uart.UARTComponent, cg.Component)

CONFIG_SCHEMA = cv.All(
    cv.Schema(
        {
            cv.GenerateID(): cv.declare_id(TuyaMcuOta),
            cv.Required(uart.CONF_UART_ID): cv.use_id(uart.UARTComponent),
            cv.Optional(CONF_PORT, default=6054): cv.port,
            cv.Optional(CONF_TIMEOUT, default="5min"): cv.positive_time_period_milliseconds,
        }
    ).extend(cv.COMPONENT_SCHEMA),
    socket.consume_sockets(1, "tuya_mcu_ota"),
    socket.consume_sockets(1, "tuya_mcu_ota", socket.SocketType.TCP_LISTEN),
)


async def to_code(config):
    var = cg.new_Pvariable(config[CONF_ID])
    await cg.register_component(var, config)
    bus = await cg.get_variable(config[uart.CONF_UART_ID])
    cg.add(var.set_bus(bus))
    cg.add(var.set_port(config[CONF_PORT]))
    cg.add(var.set_timeout(config[CONF_TIMEOUT]))
