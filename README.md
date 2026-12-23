# Open-source 8BitDo Ultimate firmware updater for Linux

> **Note:** this tool was written by an AI (Claude) and reviewed by a human. It is a single script of under 600 lines, so you can read the whole thing before running it.

A single Python 3 file with no dependencies. It talks to `/dev/hidraw*` directly, with no Wine and no 8BitDo software. Works on any Linux distribution.

**This is an unofficial tool.**

**Newer models:** 8BitDo now offers an official web-based firmware updater at <https://web.8bitdo.com/>. If your controller is supported there, it is probably the safer choice. Older models are not supported by the web updater; this tool is meant for those.

**Tested hardware: only the Ultimate 2.4G controller (PID 0x3012) and its 2.4G receiver/dongle (PID 0x3013).** Both have been successfully reflashed on real hardware with this tool.

## Supported devices

| Device | Bootloader PID | Type for `fetch` |
|---|---|---|
| Ultimate 2.4G — controller | 0x3012 | 43 |
| Ultimate 2.4G — receiver (dongle) | 0x3013 | 44 |

For the firmware type codes of other 8BitDo devices, see [this post on updating 8BitDo firmware](https://ladis.cloud/blog/posts/firmware-update-8bitdo/index.html).

Other 8BitDo models are not supported, and the tool will refuse to flash them. See [Contributing](#contributing) if you'd like to add one.

## Installation

Install the udev rule so the tool can access the device without root:

```sh
sudo cp 71-8bitdo-ultimate.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger
```

Without the rule, run the tool with `sudo`.

## Steps

1. Download the firmware:
   ```sh
   python3 ultimate_fw.py fetch 43 --list   # list versions and changelogs
   python3 ultimate_fw.py fetch 43          # download the latest stable version
   python3 ultimate_fw.py inspect <file>    # check which PID the file is for
   ```
2. Connect the device with a USB cable (directly, preferably without a hub) and switch it into bootloader mode:
   ```sh
   python3 ultimate_fw.py jump
   python3 ultimate_fw.py list    # a "2dc8:3208 BOOTLOADER" line should appear
   ```
   If `jump` doesn't work for your device, enter the bootloader manually: unplug the cable, hold the update-mode button combination (usually **LB+RB** on the Ultimate; check 8BitDo's instructions for your model) and plug the cable back in.
3. First do a dry run without writing anything:
   ```sh
   python3 ultimate_fw.py flash <file> --dry-run
   ```
   It queries the bootloader, checks the PID and the flash layout, and erases nothing.
4. Flash:
   ```sh
   python3 ultimate_fw.py flash <file>
   ```
   Do not unplug the cable until you see `update finished OK`.

The controller and the dongle must be updated one at a time, each device separately.

## Safety checks

The tool refuses to erase flash if:

- the PID in the file does not match the device's PID;
- the bootloader reports a block size other than 4 KB;
- the image size is not a multiple of 4 KB;
- the file is truncated.

After writing, every 4 KB block is verified with a CRC. Only then is the firmware committed, just like the official program does. If verification fails, the device stays in bootloader mode and you can run the flash again.

## Differences from the official program

- No telemetry. The official program sends your MAC address and computer name to 8BitDo's server.
- The downloaded file's size is checked against the server's metadata. The official "MD5 check" hashes a string containing the file length rather than the file itself, so it verifies nothing.
- No automatic cycling through all modes and PIDs to enter the bootloader.

## Contributing

Support for other 8BitDo devices is welcome, **as long as it has been validated on real hardware**. In your pull request, say which device you tested (model, PIDs in normal and bootloader mode, firmware versions before and after) and include the output of a successful `flash` run. Changes based only on decompilation or emulation will not be merged.

Protocol notes for developers (and AI agents) are in [AGENTS.md](AGENTS.md).
