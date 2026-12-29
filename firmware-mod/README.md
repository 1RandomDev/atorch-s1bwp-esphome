# Modified MCU firmware

Patches for the original firmware of the primary MCU (JieLi AC6321A). Every change is a small text file in [patches](patches) with the address, the old and new machine code and the reason. The firmware itself is not needed to read or review them.

| Patch | Firmware | Change | Status |
| ----- | -------- | ------ | ------ |
| [bluetooth-off](patches/bluetooth-off.patch) | S1BWP 1.0.7 | Bluetooth is never started. | Start function tested in an emulator, not on a device yet |
| [low-voltage-zero](patches/low-voltage-zero.patch) | S1BWP 1.0.7 | The low voltage protection can be set to 0.0 V, which turns it off. Without it, the error message covers the menu when the device runs without mains. | Tested in an emulator, not on a device yet |

## Building and installing
Run the commands in this directory.
```sh
# Apply all patches. The input can be a flash dump, a firmware file or an unpacked file.
python3 apply_patches.py mcu_backup.bin firmware_patched.bin

# or only some of them
python3 apply_patches.py mcu_backup.bin firmware_patched.bin low-voltage-zero

# Install it over WiFi (press "Enable MCU update mode" first) or over USB
python3 ../tools/mcu_ota_update.py atorch-s1bwp.local firmware_patched.bin
python3 ../tools/mcu_usb_update.py firmware_patched.bin
```
The script checks the original bytes before it changes them and refuses a patch that does not fit. It also updates the checksums and encrypts the result. The version number stays the same. See [Updating the primary MCU](../README.md#updating-the-primary-mcu) before installing, to go back write the original dump the same way.

### Using bluetooth-off
There is no setting, Bluetooth is off as long as the patched firmware is installed. The Bluetooth connection to the Atorch app and PC software no longer works. WiFi, USB and the updates over both do not use this part of the firmware. To keep Bluetooth, build the firmware without this patch (name only the others).

### Using low-voltage-zero
Set *Low voltage threshold* to 0 in Home Assistant or `25.Low_Voltage Protect` to 0.0 V in the settings of the device. The threshold is stored in the settings, so installing the patch does not change it. If the error message already covers the menu, use Home Assistant.

With 0 V the device no longer switches off when the voltage is too low. The other protections are not affected.

## Patch format
```diff
# Comment
@ 01E0D6D6 what this place does
- 00e04cc0      jgt r0,#0x0,0x01e0d772
+ 00e04ca0      jge r0,#0x0,0x01e0d772
  00f6e0c0      lw r0,[r12 + 0xe0]
```
- `@` starts a change at a CPU address. File offset `0x4000` of an unpacked file is address `0x1E00000`.
- `-` original bytes, `+` new bytes, a space marks bytes that stay the same. Only the hex digits are used, the text behind them is a comment.
- Old and new code need the same length. Bytes are in the order of the file.

## Finding the right place
1. Unpack the firmware with `../tools/jieli_image.py unpack` and cut off the first `0x4000` bytes.
2. Load the rest as raw binary at `0x1E00000` in Ghidra. The AC632N core is `q32s`, the processor module is in [e2control-bt-kindle-page-turner](https://github.com/felipe-dos-santos81/e2control-bt-kindle-page-turner) (`ghidra/JieLi`). The automatic analysis misses a lot of code, disassemble `0x1E00120`-`0x1E54000` completely.
3. Start from a text of the menu or from a Tuya data point. The number of a data point is loaded into `r0` before a call of `0x01E0618A` (value) or `0x01E061C6` (enum).

Known variables of firmware 1.0.7, the settings start at `0x8A0`:

| Address | Type | Content |
| ------- | ---- | ------- |
| `0x90C` | float | Over voltage threshold |
| `0x910` | float | Over current threshold |
| `0x914` | float | Over power threshold |
| `0x918` | float | Low voltage threshold |
| `0x948` | float | Measured voltage |
| `0x94C` | float | Measured current |
| `0x950` | float | Measured power |
| `0x4689` | byte | Current screen, `0x50`-`0x57` are the fault and switch-off screens (`0x57` low voltage) |
