# microSD mod: 2K over the monitor's RTSP

Copy the `wlab_factory_test` folder to the root of the **monitor's** microSD card,
put the card back and restart the monitor. Details, risks and removal are in the
main [README](../../README.md#2k-hd-stream-microsd-mod).

Files:

- `daemon.sh`: the boot script. The monitor runs it from the card at every boot.
- `patches.txt`: one line per change: program, md5 of the whole program, file
  offset, length, md5 of the original bytes, replacement file, name.
- `patches/*.bin`: the replacement instructions (MIPS, little-endian), 52 bytes in
  all. No SwitchBot code is included.
- `mod.log` (created on the card): what the script did at each boot.
