#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""
ultimate_fw.py - open-source Linux firmware updater for 8BitDo Ultimate
controllers built on the JieLi chip (Ultimate 2.4G controller and receiver).

Clean-room re-implementation of the protocol used by the official
"8BitDo Firmware Updater" (Windows, app version 252,
8BitDoFirmwareUpdaterTools.dll, function at 0x1000a4e0). Pure Python 3
standard library, talks to /dev/hidraw* directly. No telemetry.

Commands:
  list                    show connected 8BitDo HID devices (+ version if possible)
  fetch  TYPE [--all]     list / download firmware from 8BitDo's server
  inspect FILE            show the header of a firmware file
  flash  FILE [--dry-run] flash a device that is already in bootloader mode
  jump   [PID]            ask a running controller/receiver to enter bootloader
                          (tested on 0x3012/0x3013; manual entry is the fallback)

THIS IS UNOFFICIAL. Tested on real hardware only with the Ultimate 2.4G
controller (0x3012) and its 2.4G receiver/dongle (0x3013).
Use --dry-run first. Keep the controller charged and the cable plugged in.
"""

import argparse
import errno
import glob
import json
import os
import select
import struct
import sys
import time
import urllib.request

VID = 0x2DC8
BOOT_PID = 0x3208  # "8BitDo Boot" HID bootloader

# Bootloader-reported PID -> (name, server firmware "type")
JL_DEVICES = {
    0x3012: ("Ultimate 2.4G controller", 43),
    0x3013: ("Ultimate 2.4G receiver", 44),
}
# PIDs seen while running normally (application firmware)
APP_PIDS = {
    **{pid: name for pid, (name, _) in JL_DEVICES.items()},
    0x3109: "Ultimate 2.4G (idle/JL)",
    0x3106: "Ultimate 2.4G receiver (X-input mode)",
    BOOT_PID: "BOOTLOADER (ready to flash)",
}
# Running PIDs that answer the version query and the bootloader jump
RUNNING_PIDS = (*JL_DEVICES, 0x3109)

SERVER = "http://dl.8bitdo.com:8080"
HDR_LEN = 0x1C          # firmware file header size
CHUNK = 0x20            # bytes per write packet
VERIFY_BLOCK = 0x1000   # CRC verification block size
READ_TIMEOUT = 0.3      # seconds, same as the official tool

# Command codes (bytes 1..2 of a request)
CMD_WRITE = 0x03
CMD_ERASE = 0x04
CMD_RESET = 0x07
CMD_IDENT = 0x08
CMD_BOOTINFO = 0xC1
CMD_SAVEHEAD = 0xC2
CMD_CRC = 0xC3


class FwError(Exception):
    pass


# --------------------------------------------------------------------------
# CRC-16/MODBUS (poly 0xA001 reflected, init 0xFFFF) - table in the DLL is {0, 0xA001}
def crc16(data, crc=0xFFFF):
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc & 0xFFFF


# --------------------------------------------------------------------------
# hidraw helpers
def hidraw_devices():
    """Yield dicts for every hidraw node with the 8BitDo VID."""
    for node in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            with open(os.path.join(node, "device", "uevent")) as uevent_file:
                uevent = dict(line.strip().split("=", 1) for line in uevent_file if "=" in line)
        except OSError:
            continue
        try:
            _bus, vid, pid = uevent.get("HID_ID", "").split(":")
            vid, pid = int(vid, 16), int(pid, 16)
        except ValueError:
            continue
        if vid != VID:
            continue
        yield {"dev": "/dev/" + os.path.basename(node), "pid": pid,
               "name": uevent.get("HID_NAME", "?")}


class Hid:
    def __init__(self, path):
        try:
            self.fd = os.open(path, os.O_RDWR)
        except OSError as err:
            if err.errno == errno.EACCES:
                raise FwError(f"no permission for {path}: install the udev rule "
                              "(see README) or run with sudo")
            raise

    def close(self):
        os.close(self.fd)

    def drain(self):
        while select.select([self.fd], [], [], 0)[0]:
            os.read(self.fd, 128)

    def write_raw(self, data):
        os.write(self.fd, bytes(data))

    def read(self, timeout=READ_TIMEOUT):
        readable, _, _ = select.select([self.fd], [], [], timeout)
        if not readable:
            return None
        return os.read(self.fd, 128)


# --------------------------------------------------------------------------
# Bootloader protocol
class Boot:
    """
    Request (64 bytes, unnumbered HID report, so hidraw gets a 0x00 prefix):
      [0]=0x05 [1:3]=cmd u16 [3:5]=0 [5:7]=payload_len u16 [7:9]=crc16(payload)
      [9:13]=arg_a u32 [13:17]=arg_b u32 [17:]=payload (<=46 bytes)
    Reply: same marker 0x05 (at offset 1 in what Windows hands back), status
    byte 0, cmd at marker+3, payload at marker+17.
    """

    def __init__(self, hid, verbose=False):
        self.hid = hid
        self.pid = None      # PID reported by bootloader; enables CRC field
        self.verbose = verbose

    def _packet(self, cmd, payload=b"", arg_a=0, arg_b=0, plen=None):
        payload = bytes(payload)[:0x2E]
        pkt = bytearray(64)
        pkt[0] = 0x05
        struct.pack_into("<HH", pkt, 1, cmd, 0)
        ln = len(payload) if plen is None else plen
        crc = crc16(payload) if self.pid in JL_DEVICES else 0
        struct.pack_into("<HHII", pkt, 5, ln, crc, arg_a & 0xFFFFFFFF, arg_b & 0xFFFFFFFF)
        pkt[17:17 + len(payload)] = payload
        return pkt

    def send(self, pkt):
        if self.verbose:
            print("  >>", bytes(pkt[:24]).hex())
        self.hid.write_raw(b"\x00" + bytes(pkt))

    def recv(self, cmd, timeout=READ_TIMEOUT):
        """Return reply payload (bytes from marker+17) or None on timeout/mismatch."""
        buf = self.hid.read(timeout)
        if buf is None:
            return None
        if self.verbose:
            print("  <<", buf[:24].hex())
        for marker in range(3):
            if (len(buf) >= marker + 17 and buf[marker] == 0x05 and buf[marker + 1] == 0
                    and buf[marker + 3] == (cmd & 0xFF)):
                return bytes(buf[marker + 17:])
        return None

    def transact(self, cmd, payload=b"", arg_a=0, arg_b=0, tries=5, sleep=0.0):
        """Send, wait for the matching reply, resend on silence (like FUN_100094d0)."""
        pkt = self._packet(cmd, payload, arg_a, arg_b)
        self.send(pkt)
        if sleep:
            time.sleep(sleep)
        for _ in range(tries):
            reply = self.recv(cmd)
            if reply is not None:
                return reply
            self.send(pkt)
        return None

    # -- steps -------------------------------------------------------------
    def identify(self):
        pkt = self._packet(CMD_IDENT, b"", arg_a=2, arg_b=0, plen=2)
        for _ in range(5):
            self.send(pkt)
            for _ in range(5):
                reply = self.recv(CMD_IDENT)
                if reply is not None:
                    self.pid = struct.unpack_from("<H", reply, 0)[0]
                    return self.pid
                self.send(pkt)
        raise FwError("bootloader did not answer the identify request")

    def boot_info(self):
        reply = self.transact(CMD_BOOTINFO, sleep=0.06)
        if reply is None:
            raise FwError("bootloader did not return its flash layout (cmd 0xC1)")
        addr, length, eoff, align = struct.unpack_from("<IIII", reply, 0)
        return {"upgrade_addr": addr, "upgrade_len": length,
                "upgrade_eoffset": eoff, "flash_alignsize": align}

    def erase(self, offset, size):
        pkt = self._packet(CMD_ERASE, b"", arg_a=size, arg_b=offset)
        for _attempt in range(3):
            self.send(pkt)
            started = time.time()
            while time.time() - started < 8:
                if self.recv(CMD_ERASE) is not None:
                    return
        raise FwError(f"erase failed at offset 0x{offset:x}")

    def write(self, offset, total, chunk):
        pkt = self._packet(CMD_WRITE, chunk, arg_a=total, arg_b=offset)
        for _ in range(10):
            self.send(pkt)
            if self.recv(CMD_WRITE) is not None:
                return
        raise FwError(f"write failed at offset 0x{offset:x}")

    def block_crc(self, addr):
        reply = self.transact(CMD_CRC, struct.pack("<III", addr, VERIFY_BLOCK, 0), arg_a=0x0C)
        if reply is None:
            raise FwError(f"no CRC reply for block 0x{addr:x}")
        return struct.unpack_from("<H", reply, 0)[0]

    def save_head(self):
        return self.transact(CMD_SAVEHEAD) is not None

    def reset(self):
        self.send(self._packet(CMD_RESET))
        self.recv(CMD_RESET)


# --------------------------------------------------------------------------
def parse_fw(path):
    data = open(path, "rb").read()
    if len(data) < HDR_LEN:
        raise FwError("file is too short to be a firmware image")
    words = struct.unpack("<7I", data[:HDR_LEN])
    return {"data": data, "length": words[2], "pid": words[3], "words": words}


def find_boot():
    devs = [dev for dev in hidraw_devices() if dev["pid"] == BOOT_PID]
    if not devs:
        raise FwError("no device in bootloader mode (2dc8:3208) found. Run 'jump' first, "
                      "or unplug it, hold the bootloader button combo (see README) and "
                      "plug the USB cable in.")
    if len(devs) > 1:
        raise FwError("more than one bootloader device connected; keep only one")
    return devs[0]


def cmd_list(_args):
    found = False
    for device in hidraw_devices():
        found = True
        label = APP_PIDS.get(device["pid"], "unknown")
        version = query_version(device["dev"]) if device["pid"] in RUNNING_PIDS else ""
        print(f'{device["dev"]}  2dc8:{device["pid"]:04x}  {label}  "{device["name"]}"  {version}')
    if not found:
        print("No 8BitDo HID devices found. In X-input mode over the 2.4G receiver the "
              "controller may not expose a HID interface; connect it by USB cable.")


def app_report(prefix):
    """64-byte report 0x81 for a device running its normal firmware."""
    report = bytearray(64)
    report[:len(prefix)] = prefix
    return report


def query_version(dev):
    """Report 0x81 version query used for JL devices (newVersion_CMD)."""
    try:
        hid = Hid(dev)
    except (FwError, OSError):
        return "(no access)"
    try:
        request = app_report(b"\x81\x05\x00\x21\x01")
        for _ in range(5):
            try:
                hid.write_raw(request)
            except OSError:
                return ""
            reply = hid.read(0.3)
            # reply comes back as input report 0x02 (Windows code only checks reply[1])
            if reply and len(reply) > 4 and reply[1] == 0x22:
                version = (reply[2] | reply[3] << 8) / 100
                beta = f" beta {reply[4]}" if reply[4] else ""
                return f"firmware v{version:.2f}{beta}"
        return ""
    finally:
        hid.close()


def cmd_jump(args):
    pids = [int(args.pid, 16)] if args.pid else RUNNING_PIDS
    request = app_report(b"\x81\x05\x00\x51\x00")  # changeDinput_CMD with [4]=0
    sent = False
    for device in hidraw_devices():
        if device["pid"] in pids:
            hid = Hid(device["dev"])
            try:
                hid.write_raw(request)
                sent = True
                print(f'sent bootloader request to {device["dev"]} (2dc8:{device["pid"]:04x})')
            except OSError as err:
                print(f'{device["dev"]}: {err}')
            finally:
                hid.close()
    if not sent:
        raise FwError("no matching device; use manual bootloader entry instead")
    time.sleep(2)
    print("bootloader present:", any(dev["pid"] == BOOT_PID for dev in hidraw_devices()))


def http_post_json(url, headers):
    req = urllib.request.Request(url, data=b"", method="POST",
                                 headers=dict(headers, **{"Content-Type": "application/json"}))
    with urllib.request.urlopen(req, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))


def cmd_fetch(args):
    msg = http_post_json(f"{SERVER}/firmware/select",
                         {"Type": str(args.type), "Beta": "1"})
    releases = msg.get("list") or []
    if not releases:
        raise FwError(f"server returned no firmware for type {args.type}")
    releases.sort(key=lambda rel: float(rel.get("version", 0)), reverse=True)
    if not args.beta:
        stable = [rel for rel in releases if not rel.get("beta")]
        releases = stable or releases
    for rel in releases:
        beta = " (beta)" if rel.get("beta") else ""
        print(f'v{str(rel["version"])[:4]}{beta}  {rel.get("date","")}  {rel.get("fileSize")} bytes  '
              f'{os.path.basename(rel.get("fileURL") or rel.get("filePathName",""))}')
        notes = (rel.get("readme_en") or "").strip()
        if notes and (args.all or rel is releases[0]):
            print("   " + notes.replace("\n", "\n   "))
    if args.list:
        return
    fw = releases[0]
    if args.version:
        fw = next((rel for rel in releases if str(rel["version"]).startswith(args.version)), None)
        if fw is None:
            raise FwError("that version is not on the server")
    name = os.path.basename(fw.get("fileURL") or fw.get("filePathName"))
    urls = [f"{SERVER}/firmwareFile/upload/{name}"]
    if fw.get("filePathName"):
        urls.append(SERVER + fw["filePathName"])
    out = args.output or name
    last_error = None
    for url in urls:
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                blob = response.read()
            break
        except Exception as err:  # try the next URL form
            last_error = err
    else:
        raise FwError(f"download failed: {last_error}")
    if fw.get("fileSize") and len(blob) != int(fw["fileSize"]):
        raise FwError(f"size mismatch: got {len(blob)}, server says {fw['fileSize']}")
    with open(out, "wb") as out_file:
        out_file.write(blob)
    print(f"\nsaved {out} ({len(blob)} bytes, v{str(fw['version'])[:4]})")


def cmd_inspect(args):
    fw = parse_fw(args.file)
    words = fw["words"]
    name = JL_DEVICES.get(fw["pid"], ("unknown device",))[0]
    print(f"file size      : {len(fw['data'])} bytes")
    print(f"header         : {fw['data'][:HDR_LEN].hex()}")
    print(f"version        : v{words[0] / 100:.2f}")
    print(f"image length   : 0x{words[2]:x} ({words[2]} bytes)")
    print(f"target PID     : 0x{fw['pid']:04x} ({name})")
    if len(fw["data"]) < HDR_LEN + fw["length"]:
        print("WARNING: file is shorter than header length + 0x1c")


def cmd_flash(args):
    fw = parse_fw(args.file)
    data = fw["data"]
    dev = find_boot()
    hid = Hid(dev["dev"])
    hid.drain()
    boot = Boot(hid, verbose=args.verbose)
    try:
        pid = boot.identify()
        name = JL_DEVICES.get(pid, (None,))[0]
        print(f"bootloader at {dev['dev']} reports PID 0x{pid:04x} ({name or 'unsupported'})")
        if name is None:
            raise FwError("this device does not use the JieLi flow this tool implements")
        if fw["pid"] != pid:
            raise FwError(f"firmware is for PID 0x{fw['pid']:04x}, device is 0x{pid:04x} - refusing")

        info = boot.boot_info()
        print("flash layout   : " + ", ".join(f"{key}=0x{val:x}" for key, val in info.items()))
        addr, align = info["upgrade_addr"], info["flash_alignsize"]
        if addr == 0 or align == 0:
            raise FwError("bootloader reported upgrade_addr or flash_alignsize = 0")
        if align != VERIFY_BLOCK:
            raise FwError(f"flash_alignsize 0x{align:x} != 0x1000; layout not understood, "
                          "refusing to erase")
        if fw["length"] <= addr:
            raise FwError("image is smaller than the bootloader's upgrade address")
        total = fw["length"] - addr
        # The official tool reads straight from the file at 0x1c + upgrade_addr,
        # in 0x20-byte reads, until it has sent at least `total` bytes.
        body = data[HDR_LEN + addr:]
        if len(body) < total:
            raise FwError("file is truncated")
        if total % VERIFY_BLOCK:
            raise FwError(f"image size 0x{total:x} is not a multiple of 4 KiB; the official "
                          "tool's last-block check is ambiguous for such files, refusing "
                          "before erasing anything")
        blocks = (total + align - 1) // align
        print(f"will erase {blocks} x 0x{align:x}, write 0x{total:x} bytes")

        if args.dry_run:
            print("dry run: device answered correctly, nothing was erased or written.")
            print("unplug the cable to leave the bootloader.")
            return
        if not args.yes:
            answer = input("Erase and flash now? Do not unplug during the update. [y/N] ")
            if answer.strip().lower() not in ("y", "yes"):
                print("aborted; nothing changed")
                return

        for block in range(blocks):
            boot.erase(block * align, align)
            progress("erase", block + 1, blocks)
        print()
        off = 0
        while off < total:
            chunk = body[off:off + CHUNK]
            if not chunk:
                raise FwError("ran out of file data while writing")
            boot.write(off, total, chunk)
            off += len(chunk)
            progress("write", min(off, total), total)
        print()

        # Verification reproduces the official tool, including its reuse of a
        # 4 KiB buffer (a short last read keeps bytes from the previous block).
        buf = bytearray(VERIFY_BLOCK)

        def check(idx):
            block_addr = idx * VERIFY_BLOCK
            part = body[block_addr:block_addr + VERIFY_BLOCK]
            buf[:len(part)] = part
            dev_crc = boot.block_crc(block_addr)
            file_crc = crc16(buf)
            if dev_crc != file_crc:
                raise FwError(f"verify failed at block {idx}: device {dev_crc:04x} file "
                              f"{file_crc:04x}. The device stays in bootloader mode; "
                              "run flash again.")

        for idx in range(2, blocks):
            check(idx)
            progress("verify", idx - 1, max(blocks - 2, 1))
        print()
        if not boot.save_head():
            raise FwError("bootloader did not confirm 'save head' (cmd 0xC2); "
                          "device stays in bootloader mode, run flash again")
        check(0)
        check(1)
        boot.reset()
        time.sleep(0.8)
        print("update finished OK. The device restarts; check the version with 'list'.")
    finally:
        hid.close()


def progress(what, done, total):
    pct = done * 100 // total
    sys.stdout.write(f"\r{what:6s} {pct:3d}%")
    sys.stdout.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="cmd", required=True)
    commands.add_parser("list")
    sub = commands.add_parser("fetch")
    sub.add_argument("type", type=int, help="43 = Ultimate 2.4G controller, 44 = its receiver")
    sub.add_argument("--list", action="store_true", help="only list versions")
    sub.add_argument("--all", action="store_true", help="show notes for every version")
    sub.add_argument("--beta", action="store_true", help="include beta firmware")
    sub.add_argument("--version", help="download this version (e.g. 2.04)")
    sub.add_argument("-o", "--output")
    sub = commands.add_parser("inspect")
    sub.add_argument("file")
    sub = commands.add_parser("flash")
    sub.add_argument("file")
    sub.add_argument("--dry-run", action="store_true")
    sub.add_argument("-y", "--yes", action="store_true")
    sub.add_argument("-v", "--verbose", action="store_true")
    sub = commands.add_parser("jump")
    sub.add_argument("pid", nargs="?", help="hex PID, e.g. 3012")
    args = parser.parse_args()
    try:
        {"list": cmd_list, "fetch": cmd_fetch, "inspect": cmd_inspect,
         "flash": cmd_flash, "jump": cmd_jump}[args.cmd](args)
    except FwError as err:
        print(f"\nerror: {err}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
