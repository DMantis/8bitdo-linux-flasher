# AGENTS.md — notes for developers and AI agents

`ultimate_fw.py` reimplements the update protocol of the official Windows "8BitDo Firmware Updater" (version 252), recovered by decompilation. User-facing docs are in [README.md](README.md); keep protocol details here.

## Ground rules

- Keep it a single Python 3 file with no third-party dependencies, under 600 lines.
- Only the Ultimate 2.4G controller (0x3012) and its dongle (0x3013) are validated on real hardware. Don't add a device to the supported list unless someone has flashed it successfully on real hardware.
- Never weaken the pre-erase safety checks (PID match, 4 KB block size, image size alignment, truncation).

## Protocol

Request: a 64-byte HID report without a report ID.

```
[0]=05 [1:3]=cmd [3:5]=0 [5:7]=data length [7:9]=CRC16/MODBUS(data)
[9:13]=arg_a [13:17]=arg_b [17:]=data (≤46 bytes)
```

Response: `[1]=05 [2]=00 [4]=cmd`, data starts at offset 18.

Commands:

- `08` — identify (returns the PID);
- `C1` — flash layout (upgrade_addr, len, eoffset, alignsize);
- `04` — erase block;
- `03` — write 32 bytes;
- `C3` — CRC16 of a 4 KB block;
- `C2` — save header (sent only after every block's CRC has been verified);
- `07` — reboot.

The bootloader enumerates as `2dc8:3208`.

### Entering the bootloader (`jump`)

A raw 64-byte report `81 05 00 51 00 …` (the official program's `changeDinput_CMD` with byte `[4]=0`) is sent to the running device. Tested working on 0x3012 and 0x3013.

## Firmware file format

A 0x1C-byte header (`+0` version ×100, `+8` image length, `+0xC` PID) followed by the image. The part of the image starting at `upgrade_addr` (from `C1`) is written.

## 8BitDo server

- `POST http://dl.8bitdo.com:8080/firmware/select` with headers `Type: <n>`, `Beta: 1` returns the firmware list.
- The official program also posts the MAC address and computer name to `firmware/Activity`. This tool deliberately does not.
- The official "MD5 check" hashes a string containing the file length, not the file; this tool checks the file size against the server's metadata instead.
