# ESP32-CAM over Wi-Fi — how the HMI uses the camera

## The choice: Wi-Fi, not USB

The camera sends its picture over Wi-Fi. The HMI never uses a USB camera.

Reasons:

1. The ESP32-CAM (AI-Thinker) has **no USB socket**. A USB cable can only reach
   its serial port through a USB-to-serial adapter or the ESP32-CAM-MB shield.
   That link carries the flash, not the picture.
2. The HMI runs on the UNO Q. It reads frames from a web address:
   `http://<camera-ip>:81/stream`. Any link that gives the UNO Q this address
   works, and Wi-Fi is the only one we have.
3. The hub has no free USB port. Wi-Fi needs no port.

So the USB port is needed **one time only**, to flash the camera. After the
flash, unplug it.

## Rule: same network as the UNO Q

The camera must join the same Wi-Fi as the UNO Q: SSID `CMF`, 2.4 GHz band.
The board is at `10.123.4.128`. The camera gets an address like
`10.123.4.57` on the same network.

The laptop does not have to be on that Wi-Fi. It only helps for the checks in
step 4.

## Current camera

The camera in use was flashed from this PC on COM15 and joined `CMF`:

- address: `10.123.4.97` (the board before it was `10.123.4.96`)
- board model: `AI_THINKER_ESP32CAM`, sensor OV2640
- stream: `http://10.123.4.97:81/stream`

The sketch sets this address itself (`USE_STATIC_IP` 1), so the hotspot can
never change it. Gateway and DNS are `10.123.4.5`. If another device ever takes
`.97`, change `CAM_IP` in the sketch and the same address in the HMI vision
config.

## Steady picture, no flicker

The photo LED is a steady light, so the picture should not move in brightness.
Measured on the live stream, 15 frames 0.6 s apart:

| Setting | Gray level | Spread |
| --- | --- | --- |
| Auto exposure (default) | 126.5 | 0.3 |
| Fixed exposure | 129.0 | 0.4 |

Both are steady, so the flicker seen on the older camera did not come back on
this board. If a picture ever flickers again, set `FIXED_EXPOSURE` to 1 at the
top of the sketch: it turns auto exposure off and uses `EXPOSURE_VALUE` and
`GAIN_VALUE` instead. `EXPOSURE_VALUE` 400 with gain 8 gave a white picture;
120 with gain 2 was right for this cell.

## Steps

1. **Set the Wi-Fi names.** In `janatics_cam/janatics_cam.ino`, edit
   `WIFI_SSID` and `WIFI_PASS` at the top. They are already `CMF` /
   `123456789`.
2. **Flash once over serial.** Connect a USB-to-serial adapter (5 V, FTDI or
   CH340) to the camera: `5V`, `GND`, `U0R` (RX), `U0T` (TX), and join `IO0`
   to `GND` while you power up. Then:

   ```bash
   arduino-cli compile --fqbn esp32:esp32:esp32cam janatics_cam
   arduino-cli upload  --fqbn esp32:esp32:esp32cam -p COM5 janatics_cam
   ```

   Remove the `IO0` to `GND` link and press RESET after the upload.
   If you use an ESP32-CAM-MB shield, plug the USB cable into the shield and
   no extra wiring is needed.
3. **Read the address.** Open the serial monitor at 115200 baud. The sketch
   prints:

   ```
   IP address: http://10.123.4.57
   CAMERA READY  model=AI_THINKER_ESP32CAM  stream=http://10.123.4.57:81/stream
   ```

   If you cannot see the serial port, run the finder on the board:

   ```bash
   ssh arduino@10.123.4.128 'python3 ~/janatics/tools/find_cam.py 10.123.4'
   ```
4. **Check the picture.** In the laptop browser open
   `http://<camera-ip>:81/capture` (one still) or
   `http://<camera-ip>:81/stream` (live).
5. **Tell the HMI the address.** Open the HMI, go to **Settings**, and change
   `stream_url` to `http://<camera-ip>:81/stream`. Press Save. The same change
   is possible without the screen:

   ```bash
   curl -X PUT http://10.123.4.128:8000/config -H 'Content-Type: application/json' \
     -d '{"vision":{"stream_url":"http://10.123.4.57:81/stream"}}'
   ```
6. **Confirm.** `curl http://10.123.4.128:8000/diagnostics` shows
   `"camera": {"status": "READY", ...}` and `frame_count` grows. Before this,
   the status is `ERROR` with `Camera stream URL is still a placeholder`.

## The onboard light

The flash LED on GPIO4 is the light for the bearing cell. The sketch turns it
on at boot, so the ring and the steel balls are lit before the first frame. It
is also sharper now (`set_sharpness` 2), which keeps the small balls apart from
the ring.

Control it over the network:

```bash
curl http://<camera-ip>:81/led          # {"on":1}
curl 'http://<camera-ip>:81/led?on=0'   # light off
curl 'http://<camera-ip>:81/led?on=1'   # light on
```

Only one client can use the camera at a time: while the HMI reads `/stream`, a
`/capture` or `/led` call is refused. Read a still from the HMI with
`/vision/latest.jpg` instead.

## Power

The camera needs a stable 5 V at about 0.5 A. A weak supply gives brownout
resets and a broken picture. Use the 5 V output of the relay module or a
separate 5 V supply, not the 3.3 V pin.

## If something is wrong

| What you see | What to do |
| --- | --- |
| `Wi-Fi failed` on the serial port | The SSID or the password is wrong, or the router is 5 GHz only. This chip does 2.4 GHz only. |
| `CAMERA INIT FAILED on every pin map` | The ribbon cable is loose or turned, or the supply is weak. |
| Camera found by ping but `:81` is closed | The sketch is not on the board (the old demo sketch runs). Flash again. |
| HMI camera `ERROR` but the browser shows the stream | `stream_url` still has `TBD_ESP32_CAM_IP`, or it has the laptop address instead of the camera address. |
| Picture freezes after some minutes | Weak Wi-Fi signal. Move the camera or the router. |
| `ESP32-CAM stream read interrupted` | The part header was cut to 64 bytes. It is 160 bytes now. Flash the sketch again. |

## Files

- `janatics_cam/janatics_cam.ino` — camera node: joins Wi-Fi, tries four pin
  maps, serves `/stream` and `/capture` on port 81.
- `../tools/find_cam.py` — runs on the board, finds the camera on the network.
